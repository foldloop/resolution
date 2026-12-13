#!/usr/bin/env python3
"""Resolution 安装/运行环境（四平台共用的唯一实现）。

设计原则
--------
1. **一份逻辑，四套壳**：Windows 的 .bat、Linux/macOS 的 .sh 都只是几行
   定位解释器 + 转发的**薄壳**，真正的判断全在本文件里。避免四套重复实现。
2. **纯标准库**：Resolution 运行时零第三方依赖（全项目只用 Python 自带库），
   所以本文件也只 import 标准库 —— 在没有网络、没有 pip 的机器上照样能跑。
3. **幂等**：`setup` 可以反复执行，只补缺、绝不覆盖已有数据。
   `uninstall` 之后可以直接再 `setup`，不需要任何手工清理。
4. **运行数据与开发文件分离**：
     · 代码根（code root）＝ 你 clone/解压出来的那个目录，安装过程**不往里写**；
     · 数据根（data root）＝ 用户目录下的独立目录，库存、日志、venv 全在这里。
   两者靠 `RESOLUTION_ROOT` 环境变量连接（这是项目**既有**的机制，
   本文件不修改任何核心逻辑）。
5. **不越权**：不改代码、不改数据库 schema、不碰 Decision/Trust/Pipeline/Hook 语义、
   不重构 Web Admin。所有工作都通过调用项目**已有**的入口完成
   （`cli.py init` / `serve.py` / `adapters/installer.py`）。

用法
----
    python packaging/resolution_env.py check                  # 只体检，不写任何东西
    python packaging/resolution_env.py setup                  # 安装（幂等）
    python packaging/resolution_env.py setup --portable       # 便携模式（数据放在 ./user-data）
    python packaging/resolution_env.py start                  # 启动 Web Admin
    python packaging/resolution_env.py uninstall [--purge]    # 卸载
    python packaging/resolution_env.py hook plan|install|uninstall|verify [--host codex,claude_code]
    python packaging/resolution_env.py info                   # 打印解析出的路径

退出码：0 成功 / 2 拒绝（环境不满足或用户取消）/ 3 用法错误。
"""

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import venv

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

MIN_PY = (3, 10)
HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.dirname(HERE)          # packaging/ 的上一级 = 代码根
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 2, 3

#: doctor 检查项的三档状态（**只有这三档**，人话输出与 --json 共用）
ST_OK, ST_WARN, ST_FAIL = "ok", "warn", "fail"

#: 便携模式的数据目录名（与代码根同级，已被 .gitignore 忽略）
PORTABLE_DIRNAME = "user-data"
#: 数据根里记录本次安装选择的元信息
META_NAME = "install.json"

#: **产品版本的唯一来源**。
#:
#: 为什么不用 git（`serve.version_info()` 那套）：**交付包不是 git 仓库**，
#: 实测在交付副本里它返回 `{'git_commit': None, 'source': None}` ——
#: 也就是说**装出去的副本没有任何版本身份**。所以这里给一个显式常量，
#: 它随代码走，装到 `install.json` 里，升级时据此比对。
PRODUCT_VERSION = "1.0.0"


# --------------------------------------------------------------------------
# 输出小工具
# --------------------------------------------------------------------------

def _p(msg=""):
    sys.stdout.write(str(msg) + "\n")
    sys.stdout.flush()


def _warn(msg):
    sys.stderr.write("[警告] " + str(msg) + "\n")
    sys.stderr.flush()


def _err(msg):
    sys.stderr.write("[错误] " + str(msg) + "\n")
    sys.stderr.flush()


def _hr(title=""):
    _p("\n" + "=" * 64)
    if title:
        _p("  " + title)
        _p("=" * 64)


# --------------------------------------------------------------------------
# 平台与路径
# --------------------------------------------------------------------------

def system_name():
    """返回 windows / macos / linux / other。"""
    s = platform.system().lower()
    if s.startswith("win"):
        return "windows"
    if s == "darwin":
        return "macos"
    return "linux"


def code_root():
    return CODE_ROOT


def default_data_root(portable=False):
    """解析默认数据根。

    便携模式 → 代码根下的 user-data/（跟着文件夹走，删文件夹即干净）
    安装模式 → 各平台标准的"用户数据目录"
    """
    if portable:
        return os.path.join(CODE_ROOT, PORTABLE_DIRNAME)
    sysname = system_name()
    if sysname == "windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "Resolution")
    if sysname == "macos":
        return os.path.expanduser("~/Library/Application Support/Resolution")
    # Linux / 其它 POSIX：遵循 XDG 规范
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "resolution")


def resolve_data_root(args):
    """优先级：--data-root > RESOLUTION_ROOT > 平台默认。"""
    if getattr(args, "data_root", None):
        return os.path.abspath(os.path.expanduser(args.data_root))
    if os.environ.get("RESOLUTION_ROOT"):
        return os.path.abspath(os.path.expanduser(os.environ["RESOLUTION_ROOT"]))
    return default_data_root(portable=getattr(args, "portable", False))


def venv_dir(data_root):
    return os.path.join(data_root, "venv")


def venv_python(data_root):
    if system_name() == "windows":
        return os.path.join(venv_dir(data_root), "Scripts", "python.exe")
    return os.path.join(venv_dir(data_root), "bin", "python3")


# --------------------------------------------------------------------------
# Python 检测
# --------------------------------------------------------------------------

def python_version_ok(exe):
    """返回 (ok, 版本字符串或错误)。"""
    try:
        r = subprocess.run(
            [exe, "-c", "import sys;print('%d.%d.%d' % sys.version_info[:3])"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception as e:                                    # noqa: BLE001
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or "").strip()[:120]
    ver = (r.stdout or "").strip()
    try:
        parts = tuple(int(x) for x in ver.split(".")[:3])
    except Exception:                                         # noqa: BLE001
        return False, "无法解析版本 %r" % ver
    return parts[:2] >= MIN_PY, ver


def find_python():
    """找一个能用的 Python（>= MIN_PY）。返回 (exe or None, 版本描述)。"""
    cands = []
    # 当前解释器优先（最可靠）
    cands.append(sys.executable)
    if system_name() == "windows":
        cands += ["python", "py", "python3"]
    else:
        cands += ["python3", "python"]

    seen = set()
    for c in cands:
        if not c:
            continue
        exe = c if os.path.isabs(c) else (shutil.which(c) or c)
        if exe in seen:
            continue
        seen.add(exe)
        if os.path.isabs(exe) and not os.path.exists(exe):
            continue
        ok, ver = python_version_ok(exe)
        if ok:
            return exe, ver
    return None, ""


# --------------------------------------------------------------------------
# 安装元信息（幂等判断的依据）
# --------------------------------------------------------------------------

def meta_path(data_root):
    return os.path.join(data_root, META_NAME)


def read_meta(data_root):
    try:
        with open(meta_path(data_root), encoding="utf-8") as f:
            return json.load(f)
    except Exception:                                         # noqa: BLE001
        return {}


def write_meta(data_root, **kw):
    cur = read_meta(data_root)
    cur.update(kw)
    cur["platform"] = system_name()
    cur["code_root"] = CODE_ROOT
    # 版本号永远盖上当前产品版本（显式传 version= 可覆盖，仅供测试/特殊场景）
    cur["version"] = kw.get("version", PRODUCT_VERSION)
    try:
        os.makedirs(data_root, exist_ok=True)
        with open(meta_path(data_root), "w", encoding="utf-8", newline="\n") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2, sort_keys=True)
    except OSError as e:
        _warn("无法写入安装元信息（不影响功能）：%s" % e)


def read_installed_version(data_root):
    """读出**已安装**的版本；旧版 install.json 没有这个键时返回 None（向后兼容）。"""
    v = read_meta(data_root).get("version")
    return str(v) if isinstance(v, str) and v.strip() else None


def compare_versions(a, b):
    """比较两个版本号：a>b 返回 1，a<b 返回 -1，相等返回 0。

    点分数字逐段比；位数不同按缺 0 处理（1.10 > 1.9）；
    非数字后缀（如 ``1.0.0-beta``）**忽略不计**，不因此判为新或旧。
    任一为空 ⇒ 当作 ``0``，于是"没记版本的旧安装"自然被判定为更旧。
    """
    def _key(v):
        out = []
        for part in str(v or "").strip().lstrip("vV").split("."):
            num = ""
            for ch in part:
                if ch.isdigit():
                    num += ch
                else:
                    break
            out.append(int(num) if num else 0)
        return out

    ka, kb = _key(a), _key(b)
    for i in range(max(len(ka), len(kb))):
        x = ka[i] if i < len(ka) else 0
        y = kb[i] if i < len(kb) else 0
        if x != y:
            return 1 if x > y else -1
    return 0


# --------------------------------------------------------------------------
# check：只读体检
# --------------------------------------------------------------------------

def cmd_check(args):
    root = resolve_data_root(args)
    _hr("环境体检（只读，不写任何文件）")

    ok_all = True

    exe, ver = find_python()
    if exe:
        _p("  [OK ] Python        : %s（版本 %s）" % (exe, ver))
    else:
        _p("  [!! ] Python        : 未找到 %d.%d 以上版本" % MIN_PY)
        ok_all = False

    _p("  [OK ] 操作系统      : %s" % system_name())
    _p("  [OK ] 代码根        : %s" % CODE_ROOT)
    _p("  [%s] 数据根        : %s" % ("OK " if os.path.isdir(root) else "new", root))
    _p("  [%s] 便携模式      : %s" % ("OK " if args.portable else "   ", "开" if args.portable else "关"))

    vp = venv_python(root)
    _p("  [%s] 运行环境      : %s" % ("OK " if os.path.exists(vp) else "new",
                                    vp if os.path.exists(vp) else "尚未创建（setup 时创建）"))

    db = os.path.join(root, "resolution.db")
    _p("  [%s] 数据库        : %s" % ("OK " if os.path.exists(db) else "new",
                                    db if os.path.exists(db) else "尚未初始化"))

    # 入口文件必须存在，否则说明这个目录不是完整的 Resolution 代码根
    for rel in ("cli.py", "serve.py", os.path.join("adapters", "installer.py")):
        p = os.path.join(CODE_ROOT, rel)
        if not os.path.exists(p):
            _p("  [!! ] 缺失        : %s" % rel)
            ok_all = False
    if ok_all:
        _p("  [OK ] 项目文件      : cli.py / serve.py / adapters 齐全")

    # 第三方依赖：本项目运行时为零依赖，这里如实报告
    _p("  [OK ] 第三方依赖    : 无（运行时纯标准库，无需 pip install）")

    _hr()
    if ok_all:
        _p("体检通过。下一步：python packaging/resolution_env.py setup")
        return EXIT_OK
    _p("体检未通过：请先解决上面标 [!] 的项。")
    return EXIT_REFUSED


# --------------------------------------------------------------------------
# setup：安装（幂等）
# --------------------------------------------------------------------------

def _create_venv(data_root, base_python):
    """创建虚拟环境。已存在且可用 → 直接复用（幂等）。"""
    vdir = venv_dir(data_root)
    vpy = venv_python(data_root)
    if os.path.exists(vpy):
        ok, ver = python_version_ok(vpy)
        if ok:
            _p("  · 运行环境已存在，复用：%s" % vdir)
            return vpy
        _warn("已有运行环境不可用，重建：%s" % vdir)

    _p("  · 创建独立运行环境：%s" % vdir)
    try:
        os.makedirs(data_root, exist_ok=True)
        builder = venv.EnvBuilder(with_pip=True, clear=False, upgrade_deps=False)
        builder.create(vdir)
    except Exception as e:                                    # noqa: BLE001
        _warn("创建虚拟环境失败（%s）。" % e)
        _warn("因为本项目运行时零第三方依赖，将回退使用系统 Python —— 功能不受影响。")
        return None
    if os.path.exists(vpy):
        return vpy
    _warn("虚拟环境创建后找不到解释器，回退系统 Python。")
    return None


def _copy_seed_tree(data_root):
    """把代码根 data/ 下的种子文件复制到数据根（只补缺、不覆盖）。

    注意：`cli.py init` 自己会复制 builtin.jsonl；这里补齐其余种子
    （主要是 data/failures/failures.jsonl，让首次打开就有示例失败可看）。
    """
    src_root = os.path.join(CODE_ROOT, "data")
    if not os.path.isdir(src_root):
        return 0
    copied = 0
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        rel = os.path.relpath(dirpath, src_root)
        dst_dir = os.path.join(data_root, "data", rel) if rel != "." else os.path.join(data_root, "data")
        for fn in filenames:
            src = os.path.join(dirpath, fn)
            dst = os.path.join(dst_dir, fn)
            if os.path.exists(dst):
                continue
            try:
                os.makedirs(dst_dir, exist_ok=True)
                shutil.copyfile(src, dst)
                copied += 1
            except OSError as e:
                _warn("种子文件复制失败 %s：%s" % (fn, e))
    return copied


def _run_init(python_exe, data_root):
    """调用项目既有的 `cli.py init`（幂等）。"""
    cli = os.path.join(CODE_ROOT, "cli.py")
    return subprocess.run(
        [python_exe, cli, "init", "--root", data_root],
        cwd=CODE_ROOT, capture_output=True, text=True, timeout=300,
    )


def _verify_install(python_exe, data_root):
    """装完自检：直接用 Store 打开一次库，确认 builtin 经验在里面。"""
    probe = (
        "import sys, json\n"
        "sys.path.insert(0, r'%s')\n"
        "from core.store import ResolutionStore\n"
        "s = ResolutionStore(r'%s')\n"
        "out = {'schema': s.schema_version(),\n"
        "       'builtin': s.experiences.builtin_count(),\n"
        "       'local': s.experiences.count('local'),\n"
        "       'failures': s.failures.count(),\n"
        "       'members': len(s.experiences.list())}\n"
        "s.close()\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    ) % (CODE_ROOT, data_root)
    try:
        r = subprocess.run([python_exe, "-c", probe], capture_output=True,
                           text=True, timeout=120)
    except Exception as e:                                    # noqa: BLE001
        return False, {"error": str(e)}
    if r.returncode != 0:
        return False, {"error": (r.stderr or "").strip()[-400:]}
    try:
        return True, json.loads((r.stdout or "{}").strip().splitlines()[-1])
    except Exception as e:                                    # noqa: BLE001
        return False, {"error": "自检输出无法解析：%s" % e}


def _detect_agents():
    """检测本机装了哪些 Agent（只读，不写任何配置）。

    复用项目既有的 `adapters.installer.load_adapters()` 与
    `adapters.doctor.check_agent()`，不自己实现探测逻辑。
    返回 ``[(名字, 状态, 原因, 是否可自动接入)]``。
    """
    sys.path.insert(0, CODE_ROOT)
    try:
        from adapters import doctor as D          # noqa: E402
        from adapters import installer as I       # noqa: E402
        from adapters import registry as R        # noqa: E402
    except Exception as e:                        # noqa: BLE001
        return [("?", "unknown", "无法加载 adapters：%s" % e, False)]

    out = []
    try:
        adapters = I.load_adapters()
    except Exception as e:                        # noqa: BLE001
        return [("?", "unknown", "无法加载适配器：%s" % e, False)]

    for name, ad in adapters.items():
        auto = bool(R.auto_capable(name))
        if ad is None:
            out.append((name, "unknown", "适配器加载失败", auto))
            continue
        try:
            st = D.check_agent(ad)
            out.append((name, st.get("state", "unknown"), st.get("reason", ""), auto))
        except Exception as e:                    # noqa: BLE001
            out.append((name, "unknown", "%s: %s" % (type(e).__name__, e), auto))
    return out


def _parse_agent_choice(raw, choices):
    """把用户输入解析成选中列表。

    接受：``1,2``（序号）/ ``codex,claude_code``（名字）/ 空串（=全部可自动接入的）。
    """
    picked = []
    for tok in str(raw).replace("，", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        if tok.isdigit() and 1 <= int(tok) <= len(choices):
            picked.append(choices[int(tok) - 1])
        elif tok in choices:
            picked.append(tok)
    return list(dict.fromkeys(picked))


def _select_agents(args):
    """**检测 → 让用户选**（M9）。返回选中的宿主名单（可能为空 = 不接任何 Agent）。

    安全默认：**不选就不接** —— 与"默认什么都不执行"同一条姿态。
    """
    _hr("可接入的 Agent（检测为只读；接入会改配置，故此步由你决定）")
    agents = _detect_agents()
    if not agents:
        _p("  （没检测到）")
        return []

    # 只有"可自动接入"的宿主才进候选（未声明安装面的宿主会如实标为"未支持"）
    candidates = [(n, st, rs) for (n, st, rs, auto) in agents if auto]
    unsupported = [(n, st, rs) for (n, st, rs, auto) in agents if not auto]

    for i, (n, st, rs) in enumerate(candidates, 1):
        _p("  %d) %-14s %-8s %s" % (i, n, st, rs[:60]))
    if not candidates:
        _p("  （没有可自动接入的 Agent）")
    for n, st, rs in unsupported:
        _p("  -  %-14s %-8s %s" % (n, st, rs[:60]))

    if not candidates:
        return []

    # 参数优先（支持脚本化 / CI）；否则交互询问
    raw = getattr(args, "with_agent", None)
    if raw is None:
        _p("")
        _p("  接入哪些？（输入序号或名字，逗号分隔；回车 = 暂不接入任何 Agent）")
        try:
            raw = input("  > ").strip()
        except EOFError:
            raw = ""
    if not raw:
        _p("  → 暂不接入任何 Agent。以后随时可以：python packaging/resolution_env.py hook install --host <名字>")
        return []
    picked = _parse_agent_choice(raw, [c[0] for c in candidates])
    if not picked:
        _warn("无法识别的选择（%r），本次不接入任何 Agent。" % raw)
    return picked


def _show_plan_and_confirm(picked):
    """**安装前显示将修改什么**（M9）：调用既有 installer 的只读预览。

    返回 (是否继续, 预览字典)。用户拒绝时**一个字节都不写**。
    """
    if not picked:
        return False, {}
    run_py, _ = find_python()
    if not run_py:
        return False, {}
    ins = os.path.join(CODE_ROOT, "adapters", "installer.py")
    _hr("将要修改的配置（只读预览，尚未写入任何东西）")
    r = subprocess.run([run_py, ins, "plan", "--host", ",".join(picked)],
                       cwd=CODE_ROOT, capture_output=True, text=True, timeout=300)
    sys.stdout.write(r.stdout or "")
    if r.returncode != 0:
        _warn("预览失败（退出码 %d）：%s" % (r.returncode, (r.stderr or "").strip()[:200]))
        return False, {}
    _p("")
    _p("  写入前会先**备份**原配置；写完立即**验证**；验证不通过会**自动还原**。")
    _p("  别人的配置条目一律原样保留。")
    return True, {}


def _apply_agents(picked, assume_yes=False):
    """**接入 + 自动 verify**（M9）。全程委托 `adapters/installer.py`。

    失败自动回滚由 installer 保证（备份 → 原子写 → 验证 → 不通过即还原）。
    """
    if not picked:
        return True
    if not assume_yes:
        _p("")
        try:
            ans = input("  确认写入以上修改？(y/N) ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            _p("  已取消，什么都没改。")
            return True

    run_py, _ = find_python()
    ins = os.path.join(CODE_ROOT, "adapters", "installer.py")

    _hr("接入 Agent Hook")
    r = subprocess.run([run_py, ins, "install", "--host", ",".join(picked)],
                       cwd=CODE_ROOT, capture_output=True, text=True, timeout=600)
    sys.stdout.write(r.stdout or "")
    if r.stderr and r.stderr.strip():
        sys.stderr.write(r.stderr)
    ok = (r.returncode == 0)

    # 安装后自动 verify（只读）
    _hr("装完自检（verify）")
    v = subprocess.run([run_py, ins, "verify", "--host", ",".join(picked)],
                       cwd=CODE_ROOT, capture_output=True, text=True, timeout=300)
    sys.stdout.write(v.stdout or "")
    if v.stderr and v.stderr.strip():
        sys.stderr.write(v.stderr)
    return ok and (v.returncode == 0)


def cmd_setup(args):
    root = resolve_data_root(args)
    _hr("Resolution 安装（幂等，可反复执行）")

    # 0) doctor 预检（只读）：FAIL 即止，**一个文件都不写**。
    #    这是"一键安装"的第一步——用户双击入口后，先知道环境缺什么，
    #    而不是装到一半才报错。三个平台入口共用这一段。
    _hr("预检（doctor · 只读）")
    _pre = collect_doctor(root, port=8765)
    _mark = {ST_OK: "OK ", ST_WARN: "WARN", ST_FAIL: "FAIL"}
    for _it in _pre["items"]:
        if _it["status"] == ST_OK:
            continue
        _p("  [%s] %-14s: %s" % (_mark[_it["status"]], _it["label"], _it["detail"]))
        if _it["fix"]:
            _p("           → %s" % _it["fix"])
    _s = _pre["summary"]
    _p("  预检合计：OK %d · WARN %d · FAIL %d" % (_s["ok"], _s["warn"], _s["fail"]))
    if _s["fail"]:
        _err("预检发现 %d 个必须先解决的问题，安装已取消（未写入任何文件）。" % _s["fail"])
        return EXIT_REFUSED
    _p("  预检通过。")

    # 1) Python
    base_py, ver = find_python()
    if not base_py:
        _err("找不到 Python %d.%d 或更高版本。" % MIN_PY)
        _err("请先从 https://www.python.org/downloads/ 安装，"
             "Windows 上安装时务必勾选 “Add python.exe to PATH”。")
        return EXIT_REFUSED
    _p("  1/5 解释器      : %s（%s）" % (base_py, ver))

    # 2) 数据根（运行数据与代码分离）
    if os.path.abspath(root) == os.path.abspath(CODE_ROOT):
        _warn("数据根与代码根相同 —— 运行数据会写进代码目录。"
              "建议用 --portable 或让数据根指向独立目录。")
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as e:
        _err("无法创建数据根 %s：%s" % (root, e))
        return EXIT_REFUSED
    _p("  2/5 数据根      : %s" % root)

    # 3) 运行环境
    if args.no_venv:
        _p("  3/5 运行环境    : 跳过（--no-venv），直接用系统 Python")
        run_py = base_py
    else:
        run_py = _create_venv(root, base_py)
        if run_py is None:
            run_py = base_py
            _p("  3/5 运行环境    : 回退系统 Python（零依赖，功能不受影响）")
        else:
            _p("  3/5 运行环境    : %s" % run_py)

    # 4) 种子 + 初始化
    n_copied = _copy_seed_tree(root)
    _p("  4/5 种子文件    : 补齐 %d 个（已存在的不动）" % n_copied)

    r = _run_init(run_py, root)
    if r.returncode != 0:
        _err("初始化失败（cli.py init 退出码 %d）：" % r.returncode)
        sys.stderr.write((r.stderr or r.stdout or "")[-1200:] + "\n")
        _err("提示：若提示 legacy 迁移问题，说明数据根里有格式不对的旧数据，"
             "可换一个空目录：--data-root <新目录>")
        return EXIT_REFUSED
    _p("        初始化      : OK（建库 / 迁移 / 播种内置经验）")

    # 5) 自检
    ok, info = _verify_install(run_py, root)
    if not ok:
        _err("装完自检失败：%s" % info.get("error"))
        return EXIT_REFUSED
    _p("  5/5 装完自检    : OK  schema=%s 内置经验=%s 本地经验=%s 失败记录=%s"
       % (info.get("schema"), info.get("builtin"), info.get("local"), info.get("failures")))
    if info.get("builtin", 0) == 0:
        _warn("内置经验为 0 —— 可能种子文件缺失，请检查 data/experiences/builtin.jsonl")

    # 6) Agent 接入（M9：选择 → 预览 → 写 → 自动 verify → 失败回滚）
    #    ★ 安全默认：**不选就不改**。这一步之前一个宿主配置都没碰过。
    picked = _select_agents(args)
    if picked:
        _show_plan_and_confirm(picked)
        _apply_agents(picked, assume_yes=getattr(args, "yes", False))
    else:
        _p("")
        _p("  未接入任何 Agent —— 采集不会开始。")
        _p("  随时可接入：python packaging/resolution_env.py hook install --host <名字>")

    write_meta(root, python=run_py, base_python=base_py, mode="portable" if args.portable else "installed",
               venv=venv_dir(root) if os.path.exists(venv_python(root)) else None,
               agents=picked)

    # 装后健康检查（doctor）：明确告诉用户"装完之后到底是什么状态"。
    # 复用与预检同一份 collect_doctor；WARN 不算失败，FAIL 才提示去看修复建议。
    _hr("装后健康检查（doctor · 只读）")
    _post = collect_doctor(root, port=8765)
    for _it in _post["items"]:
        if _it["status"] == ST_OK:
            continue
        _p("  [%s] %-14s: %s" % (_mark[_it["status"]], _it["label"], _it["detail"]))
        if _it["fix"]:
            _p("           → %s" % _it["fix"])
    _ps = _post["summary"]
    _p("  健康检查合计：OK %d · WARN %d · FAIL %d"
       % (_ps["ok"], _ps["warn"], _ps["fail"]))

    _hr()
    _p("安装完成。")
    _p("")
    if system_name() == "windows":
        _p("  ── 下一步（Windows，直接双击根目录的文件）──")
        _p("     双击  start.bat       → 打开管理后台 http://127.0.0.1:8765")
        _p("     双击  uninstall.bat   → 卸载（只删运行数据）")
        _p("     双击  install.bat     → 重新安装（幂等）")
        _p("")
        _p("  ── 命令行等价写法 ──")
        _p("     python packaging/resolution_env.py start --open")
        _p("     python packaging/resolution_env.py hook install --host codex --yes")
    else:
        _p("  ── 下一步（Linux / macOS）──")
        _p("     sh start.sh --open        → 打开管理后台 http://127.0.0.1:8765")
        _p("     sh uninstall.sh           → 卸载（只删运行数据）")
        _p("     接入 Codex Hook            → sh install.sh --with-agent codex")
        _p("")
        _p("  提示：本仓库 core.fileMode=false，git 不保存可执行位。")
        _p("        所以请用 `sh <脚本>` 调用，或先执行一次：chmod +x *.sh")
    _p("")
    _p("  数据根：%s" % root)
    _p("  （删掉这个目录即可清除全部运行数据；代码目录不会被写入）")
    return EXIT_OK


# --------------------------------------------------------------------------
# start：启动 Web Admin
# --------------------------------------------------------------------------

def _pick_run_python(root):
    vp = venv_python(root)
    if os.path.exists(vp):
        return vp
    exe, _ = find_python()
    return exe


def cmd_start(args):
    root = resolve_data_root(args)
    if not os.path.exists(os.path.join(root, "resolution.db")):
        _err("数据根尚未初始化：%s" % root)
        _err("请先运行：python packaging/resolution_env.py setup")
        return EXIT_REFUSED

    run_py = _pick_run_python(root)
    if not run_py:
        _err("找不到可用的 Python 解释器。")
        return EXIT_REFUSED

    serve = os.path.join(CODE_ROOT, "serve.py")
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = root
    env["PYTHONUTF8"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")

    cmd = [run_py, serve, "--port", str(args.port), "--data-root", root]
    _hr("启动 Web 管理后台")
    _p("  地址    : http://127.0.0.1:%d" % args.port)
    _p("  数据根  : %s" % root)
    _p("  解释器  : %s" % run_py)
    _p("  停止    : Ctrl+C")
    _p("")
    _p("  注：插件的失败记录链路**不依赖**本服务；关掉它不影响 Hook。")
    _hr()

    if args.open:
        import threading
        import webbrowser

        def _later():
            try:
                webbrowser.open("http://127.0.0.1:%d" % args.port)
            except Exception:                                 # noqa: BLE001
                pass

        threading.Timer(1.5, _later).start()
        _p("  已安排：1.5 秒后自动打开浏览器。")

    try:
        return subprocess.call(cmd, cwd=CODE_ROOT, env=env)
    except KeyboardInterrupt:
        _p("\n已停止。")
        return EXIT_OK


# --------------------------------------------------------------------------
# hook：接/卸 Agent Hook（转发给项目既有的 adapters/installer.py）
# --------------------------------------------------------------------------

def cmd_hook(args):
    """转发给项目既有的 adapters/installer.py（本函数**不自己写任何配置**）。

    关键：用"运行环境里的解释器"去调用安装器。项目既有的 `build_entry()` 会把
    **调用进程的 sys.executable** 写进 Hook 条目的 command 里，所以这样调用之后，
    以后就算系统 Python 换版本，Hook 指向的仍是这个稳定的解释器。
    """
    run_py = _pick_run_python(resolve_data_root(args))
    if not run_py:
        _err("找不到可用的 Python 解释器。")
        return EXIT_REFUSED
    ins = os.path.join(CODE_ROOT, "adapters", "installer.py")
    if not os.path.exists(ins):
        _err("找不到 adapters/installer.py —— 这个目录不是完整的 Resolution 代码根。")
        return EXIT_REFUSED

    argv = [run_py, ins, args.action]
    if args.host:
        argv += ["--host", args.host]
    if args.yes:
        argv.append("--yes")
    if args.dry_run:
        argv.append("--dry-run")
    if args.uninstall:
        argv.append("--uninstall")

    root = resolve_data_root(args)
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = root
    env["PYTHONUTF8"] = "1"
    rc = subprocess.call(argv, cwd=CODE_ROOT, env=env)
    if rc == 0 and args.action in ("install", "uninstall") and not args.dry_run and os.path.isdir(root):
        try:
            res = subprocess.run(
                [run_py, ins, "verify"], cwd=CODE_ROOT, env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            active = []
            for line in (res.stdout or "").splitlines():
                if line.startswith("[OK ] "):
                    parts = line[6:].split()
                    if parts:
                        active.append(parts[0])
            write_meta(root, agents=active)
        except Exception:                                     # noqa: BLE001
            pass
    return rc


# --------------------------------------------------------------------------
# uninstall：卸载
# --------------------------------------------------------------------------

def cmd_uninstall(args):
    root = resolve_data_root(args)
    _hr("卸载 Resolution")
    _p("  数据根  : %s" % root)
    _p("  代码目录: %s（**不会**被删除）" % CODE_ROOT)
    _p("")
    _p("  将要删除：")
    for item in ("venv/（独立运行环境）", "resolution.db*（失败与经验数据）",
                 "runtime/（判定日志）", "data/（种子副本）", "install.json（安装信息）"):
        _p("    - %s" % item)

    if not args.yes:
        _p("")
        try:
            ans = input("确认删除以上运行数据？输入 yes 继续：").strip().lower()
        except EOFError:
            ans = ""
        if ans != "yes":
            _p("已取消，什么都没删。")
            return EXIT_REFUSED

    removed = []
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root)):
            p = os.path.join(root, entry)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=False)
                else:
                    os.remove(p)
                removed.append(entry)
            except OSError as e:
                _warn("删除失败 %s：%s" % (entry, e))
        try:
            os.rmdir(root)
        except OSError:
            pass
    _p("")
    _p("  已删除 %d 项：%s" % (len(removed), ", ".join(removed) or "（数据根本就为空）"))

    if not args.keep_hook:
        _p("")
        _p("  提示：Agent Hook 配置（~/.codex/hooks.json 等）默认**保留**。")
        _p("       若要一并撤销，运行：")
        _p("       python packaging/resolution_env.py hook uninstall --yes")
    _hr()
    _p("卸载完成。重新安装：python packaging/resolution_env.py setup")
    return EXIT_OK


# --------------------------------------------------------------------------
# info
# --------------------------------------------------------------------------

def cmd_info(args):
    root = resolve_data_root(args)
    _p("平台      : %s" % system_name())
    _p("产品版本  : %s（已安装 %s）"
       % (PRODUCT_VERSION, read_installed_version(root) or "未记录"))
    _p("代码根    : %s" % CODE_ROOT)
    _p("数据根    : %s" % root)
    _p("运行环境  : %s" % venv_dir(root))
    _p("解释器    : %s" % (venv_python(root) if os.path.exists(venv_python(root)) else (find_python()[0] or "未找到")))
    _p("安装信息  : %s" % (json.dumps(read_meta(root), ensure_ascii=False) if read_meta(root) else "（尚未安装）"))
    return EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# doctor：独立健康检查（只读）
# --------------------------------------------------------------------------
# 与既有 `check` 的分工：
#   check   = "能不能装"（装**之前**的一次性体检，Python 在不在、入口齐不齐）
#   doctor  = "现在到底正不正常"（装前预检 **和** 装后体检**共用**同一份实现）
# 它是纯新增、**只读**：不写任何文件、不改任何配置、不装任何东西。

def _mk(key, label, status, detail, fix=""):
    """构造一个检查项（三档状态 + 人话细节 + 修复建议）。"""
    return {"key": key, "label": label, "status": status, "detail": detail, "fix": fix}


def _port_busy(port):
    """端口是否被占用 —— **只读探测**：bind 一次立刻放开，不真的 listen。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", int(port)))
        return False
    except OSError:
        return True
    finally:
        s.close()


def collect_doctor(data_root, port=8765):
    """只读健康检查 → 结构化报告。

    返回 ``{"ok", "platform", "machine", "data_root", "port", "items", "summary"}``，
    其中每个 item 是 ``{"key","label","status","detail","fix"}``，status ∈ ok/warn/fail。

    **绝不写盘** —— 这是它能被"装前预检"和"装后体检"同时复用的前提。
    """
    items = []

    # 1) 系统与架构（产品要求"自动识别系统和架构"）
    items.append(_mk("platform", "系统与架构", ST_OK,
                     "%s / %s" % (system_name(), platform.machine())))

    # 2) Python 解释器
    exe, ver = find_python()
    items.append(_mk("python", "Python 解释器",
                     ST_OK if exe else ST_FAIL,
                     ("%s（%s）" % (exe, ver)) if exe
                     else "未找到 %d.%d 以上版本" % MIN_PY,
                     "" if exe else "到 https://www.python.org/downloads/ 安装"
                                  "（Windows 务必勾选 Add python.exe to PATH）"))

    # 3) 代码根完整性（缺了就说明这不是一份完整的包）
    _need = ("cli.py", "serve.py", os.path.join("adapters", "installer.py"))
    _miss = [r for r in _need if not os.path.exists(os.path.join(CODE_ROOT, r))]
    items.append(_mk("codebase", "代码根完整性", ST_OK if not _miss else ST_FAIL,
                     "齐全（cli.py / serve.py / adapters）" if not _miss
                     else "缺 %s" % "、".join(_miss),
                     "" if not _miss else "这个目录不是完整的 Resolution 代码根，请重新解压安装包"))

    # 4) 数据根：分"没建"（warn，装的时候会建）与"建了但不可写"（fail，装不进去）
    if os.path.isdir(data_root):
        _w = os.access(data_root, os.W_OK)
        items.append(_mk("dataroot", "数据根", ST_OK if _w else ST_FAIL,
                         "%s（%s）" % (data_root, "可写" if _w else "不可写"),
                         "" if _w else "换到可写目录，或用 --data-root 指定"))
    else:
        _parent = os.path.dirname(os.path.abspath(data_root)) or "."
        _pok = os.path.isdir(_parent) and os.access(_parent, os.W_OK)
        items.append(_mk("dataroot", "数据根", ST_WARN if _pok else ST_FAIL,
                         "%s（尚未创建）" % data_root,
                         "安装时会自动创建" if _pok else "父目录不可写，请换位置或用 --data-root"))

    # 5) 运行环境（venv）
    vp = venv_python(data_root)
    _has_vp = os.path.exists(vp)
    items.append(_mk("runtime", "运行环境", ST_OK if _has_vp else ST_WARN,
                     vp if _has_vp else "尚未创建（安装时创建）",
                     "" if _has_vp else "运行 setup 安装时会自动建 venv（无需 pip 下载）"))

    # 6) 数据库：存在还不够，**必须真的能只读打开**
    db = os.path.join(data_root, "resolution.db")
    if not os.path.exists(db):
        items.append(_mk("database", "数据库", ST_WARN, "%s（尚未初始化）" % db,
                         "运行 setup 安装时自动建库并播种内置经验"))
    else:
        _st, _dt, _fx = ST_OK, db, ""
        try:
            import sqlite3
            _c = sqlite3.connect("file:" + db.replace("\\", "/") + "?mode=ro", uri=True)
            try:
                _n = _c.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                _dt = "%s（可打开，%d 张表）" % (db, _n)
            finally:
                _c.close()
        except Exception as e:                                   # noqa: BLE001
            _st, _fx = ST_FAIL, "数据库读不出来（%s）—— 建议先备份再重装" % e
        items.append(_mk("database", "数据库", _st, _dt, _fx))

    # 7) 服务端口（8765 被占通常意味着"后台已经开着"，不是故障）
    _busy = _port_busy(port)
    items.append(_mk("port", "服务端口", ST_WARN if _busy else ST_OK,
                     ("%d 已被占用（后台可能已经在运行）" % port) if _busy else "%d 空闲" % port,
                     "" if not _busy else "换个端口：start --port N；或先关掉已开的后台"))

    # 8) Agent 接入（复用既有探测，不另写一套）
    _prev_rroot = os.environ.get("RESOLUTION_ROOT")
    if not _prev_rroot and data_root:
        os.environ["RESOLUTION_ROOT"] = data_root
    try:
        _ags = _detect_agents()
    except Exception as e:                                       # noqa: BLE001
        _ags = []
        items.append(_mk("agents", "Agent 接入", ST_WARN, "探测失败：%s" % e,
                         "检查 adapters/ 是否完整"))
    finally:
        if _prev_rroot is None:
            os.environ.pop("RESOLUTION_ROOT", None)
        else:
            os.environ["RESOLUTION_ROOT"] = _prev_rroot
    if _ags:
        _all_ok = all(x[1] == "已连接" for x in _ags)
        items.append(_mk("agents", "Agent 接入", ST_OK if _all_ok else ST_WARN,
                         "；".join("%s=%s" % (x[0], x[1]) for x in _ags),
                         "" if _all_ok else
                         "接入：install.bat --with-agent codex（POSIX 用 sh install.sh --with-agent codex）"))

    # 9) Hook 入口脚本（三个宿主各一份）
    _hooks = [os.path.join("adapters", d, "hook.py")
              for d in ("codex", "claude_code", "workbuddy")]
    _hmiss = [h for h in _hooks if not os.path.exists(os.path.join(CODE_ROOT, h))]
    items.append(_mk("hookscript", "Hook 入口脚本", ST_OK if not _hmiss else ST_FAIL,
                     "三个宿主入口齐全" if not _hmiss else "缺 %s" % "、".join(_hmiss),
                     "" if not _hmiss else "重新解压安装包"))

    return {
        "ok": not any(it["status"] == ST_FAIL for it in items),
        "platform": system_name(),
        "machine": platform.machine(),
        "product_version": PRODUCT_VERSION,
        "installed_version": read_installed_version(data_root),
        "data_root": data_root,
        "port": int(port),
        "items": items,
        "summary": {
            "ok": sum(1 for it in items if it["status"] == ST_OK),
            "warn": sum(1 for it in items if it["status"] == ST_WARN),
            "fail": sum(1 for it in items if it["status"] == ST_FAIL),
        },
    }


def cmd_doctor(args):
    """`doctor` 子命令：人话输出或 `--json`。**只读**。"""
    root = resolve_data_root(args)
    port = getattr(args, "port", 8765)
    rep = collect_doctor(root, port=port)

    if getattr(args, "json", False):
        _p(json.dumps(rep, ensure_ascii=False, indent=2))
        return EXIT_OK if rep["ok"] else EXIT_REFUSED

    _hr("Resolution 健康检查（doctor · 只读，不写任何文件）")
    _mark = {ST_OK: "OK ", ST_WARN: "WARN", ST_FAIL: "FAIL"}
    for it in rep["items"]:
        _p("  [%s] %-14s: %s" % (_mark[it["status"]], it["label"], it["detail"]))
        if it["fix"]:
            _p("           → %s" % it["fix"])
    _s = rep["summary"]
    _hr()
    _p("  合计：OK %d · WARN %d · FAIL %d" % (_s["ok"], _s["warn"], _s["fail"]))
    if rep["ok"]:
        _p("  健康检查通过。")
        return EXIT_OK
    _p("  有 FAIL 项：请按上面的 → 提示处理，或看 README §十四 故障排查。")
    return EXIT_REFUSED


def cmd_upgrade(args):
    """`upgrade`：把已安装副本对齐到当前包（**幂等、非破坏性**）。

    它做的事**只有一件**：用当前代码把"venv / 种子 / 初始化"这三步**重跑一遍**。
    因为这三步本身幂等，所以同一个包跑多少次结果都一样。

    它**不做**什么（这些是刻意的边界，不是遗漏）：
      · 不删数据根、不删数据库、不动用户数据
      · 不碰任何 Agent 配置文件（要改 hook 请显式 `hook install`）
      · 不需要确认（没有破坏性步骤，所以没有 `--yes` 这种开关）

    fail-safe：`install.json` **最后**才写，且写前先备份；前面任何一步失败都直接
    返回非 0，此时磁盘上的 install.json **仍是旧的有效 JSON**，不会留半截。
    """
    root = resolve_data_root(args)
    port = getattr(args, "port", 8765)
    installed = read_installed_version(root)
    current = PRODUCT_VERSION

    _hr("Resolution 升级（幂等；不删数据、不改配置）")
    _p("  当前包版本    : %s" % current)
    _p("  已安装版本    : %s" % (installed if installed else "未记录（旧版安装）"))
    if installed and compare_versions(installed, current) == 0:
        _p("  结论          : 已是最新，仅做幂等校验（不会重复破坏性初始化）")
    elif installed and compare_versions(installed, current) > 0:
        _p("  结论          : 已安装版本**更新**（可能是回退测试），仍只做幂等校验")
    else:
        _p("  结论          : 需要升级")
    _p("  数据根        : %s" % root)

    base_py, ver = find_python()
    if not base_py:
        _err("找不到 Python %d.%d 或更高版本。" % MIN_PY)
        return EXIT_REFUSED

    # 1) 运行环境（不存在才建；已存在则原样保留）
    run_py = base_py
    if not getattr(args, "no_venv", False):
        run_py = _create_venv(root, base_py) or base_py
    _p("  1/3 运行环境  : %s" % run_py)

    # 2) 种子（只补缺，不覆盖）
    n = _copy_seed_tree(root)
    _p("  2/3 种子文件  : 补齐 %d 个（已存在的不动）" % n)

    # 3) 初始化（迁移是幂等的；**失败就在这里停下，绝不碰 install.json**）
    r = _run_init(run_py, root)
    if r.returncode != 0:
        _err("初始化失败（退出码 %d）—— 已安装数据未被改动，安装元信息保持原样。" % r.returncode)
        sys.stderr.write((r.stderr or r.stdout or "")[-1200:] + "\n")
        return EXIT_REFUSED
    _p("  3/3 初始化    : OK")

    # 全部成功 ⇒ 才更新版本记录（先备份旧文件）
    meta = meta_path(root)
    if os.path.isfile(meta):
        try:
            shutil.copy2(meta, meta + ".bak")
            _p("  已备份旧元信息: %s.bak" % os.path.basename(meta))
        except OSError as e:
            _warn("备份安装元信息失败（不影响升级）：%s" % e)
    write_meta(root, python=run_py, base_python=base_py,
               mode=(read_meta(root).get("mode") or "installed"))

    _hr()
    _p("升级完成：已安装版本 %s → %s" % (installed or "未记录", current))
    _p("下一步：doctor   # 复核健康状况")
    return EXIT_OK


def build_parser():
    ap = argparse.ArgumentParser(
        prog="resolution_env",
        description="Resolution 安装/运行环境（四平台共用实现）",
    )
    sub = ap.add_subparsers(dest="cmd")

    def add_common(sp):
        sp.add_argument("--data-root", default=None, help="数据根（默认取 RESOLUTION_ROOT 或平台默认目录）")
        sp.add_argument("--portable", action="store_true", help="便携模式：数据放在代码根下的 user-data/")

    sp = sub.add_parser("check", help="只读体检（不写任何文件）")
    add_common(sp)
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser("setup", help="安装（幂等）")
    add_common(sp)
    sp.add_argument("--no-venv", action="store_true", help="不创建虚拟环境，直接用系统 Python")
    sp.add_argument("--with-agent", default=None,
                    help="安装时接入哪些 Agent（逗号分隔，如 codex,claude_code）；不给则交互询问，"
                         "回车=不接入任何 Agent（安全默认）")
    sp.add_argument("--yes", action="store_true", help="接入 Agent 时跳过确认（配合 --with-agent 用）")
    sp.set_defaults(func=cmd_setup)

    sp = sub.add_parser("start", help="启动 Web 管理后台（127.0.0.1）")
    add_common(sp)
    sp.add_argument("--port", type=int, default=8765, help="端口（默认 8765）")
    sp.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    sp.set_defaults(func=cmd_start)

    sp = sub.add_parser("uninstall", help="卸载（只删运行数据，不删代码）")
    add_common(sp)
    sp.add_argument("--yes", action="store_true", help="不再询问，直接删")
    sp.add_argument("--keep-hook", action="store_true", help="保留 Agent Hook 配置（默认即保留）")
    sp.set_defaults(func=cmd_uninstall)

    sp = sub.add_parser("hook", help="接入/撤销 Agent Hook（转发给 adapters/installer.py）")
    add_common(sp)
    sp.add_argument("action", choices=["install", "uninstall", "verify", "plan"],
                    help="install=接入 uninstall=撤销 verify=自检 plan=只预览")
    sp.add_argument("--host", default=None, help="宿主名单，逗号分隔（如 codex,claude_code）")
    sp.add_argument("--yes", action="store_true", help="跳过交互确认")
    sp.add_argument("--dry-run", action="store_true", help="只预览，不写")
    sp.add_argument("--uninstall", action="store_true", help="配合 plan 使用：预览卸载")
    sp.set_defaults(func=cmd_hook)

    sp = sub.add_parser("info", help="打印解析出的路径")
    add_common(sp)
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser("doctor", help="独立健康检查（只读；可 --json 机器读）")
    add_common(sp)
    sp.add_argument("--port", type=int, default=8765, help="要检查的端口（默认 8765）")
    sp.add_argument("--json", action="store_true", help="输出机器可读 JSON（给诊断包用）")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("upgrade", help="把已安装副本对齐到当前包（幂等；不删数据、不改配置）")
    add_common(sp)
    sp.add_argument("--port", type=int, default=8765, help="升级后自检用的端口（默认 8765）")
    sp.add_argument("--no-venv", action="store_true", help="不创建虚拟环境，直接用系统 Python")
    sp.set_defaults(func=cmd_upgrade)

    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "cmd", None):
        ap.print_help()
        return EXIT_USAGE
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _p("\n已中断。")
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
