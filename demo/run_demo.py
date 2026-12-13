#!/usr/bin/env python3
"""Resolution V0.1 端到端演示 —— Python 依赖错误：从捕获到经验沉淀，再到二次命中。

一条命令跑完全流程（**不联网**）：

    python demo/run_demo.py            # 用当前解释器
    python cli.py demo                 # 同一个演示的另一种入口

演示剧本（与 spec Part 4 逐条对应）
----------------------------------
    [1]  准备演示工作目录
    [2]  造一个本地 wheel（纯标准库手搓，**不需要联网**）
    [3]  建一个"错误项目"：requirements.txt 声明了依赖，但环境里没装
    [4]  复现失败：用项目自己的解释器跑 app.py → ModuleNotFoundError（**真实输出**）
    [5]  初始化 Resolution 数据根
    [6]  预置一条本地经验（**为什么必须**：只有本地经验能授权自动修复）
    [7]  投喂失败事件 → 捕获 / 诊断 / 决策 / 计划 / 开一张待确认单
    [8]  查看待确认队列
    [9]  批准并执行（真实 pip install + 真实 import 验证）
    [10] 查看结果：Repair Timeline + 学到的经验 + **可信度等级**
    [11] 第二次踩同样的坑 → 仍命中**用户手写**的经验（Milestone 5：仲裁）+ 决策解释
    [12] 移除手写的 local 经验 → 学出来的经验接手，且**只注入、不授权修复**
    [13] 小结

设计原则
--------
  - **全真实**：失败输出、pip 安装、import 验证、经验沉淀全部走生产代码路径，
    不 mock、不伪造数据。唯一的"人为准备"是第 6 步那条授权经验（脚本里明确说明理由）。
  - **全离线**：依赖来自本地 wheel（requirements 用 PEP 508 的 file:// 直接引用），
    pip 不会访问任何索引；虚拟环境由标准库 ensurepip 创建。
  - **可重复**：每次运行前清空 demo/.work/，因此结果确定。
  - 只依赖 Python 标准库 + 本仓库代码。
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.store import ResolutionStore  # noqa: E402

PY = sys.executable
CLI = os.path.join(CODE_ROOT, "cli.py")
HOOK = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")

#: 每次运行使用**全新**的工作目录（见 `make_work_dir`）—— 因此不需要删除任何东西，
#: 也就不依赖任何平台的删除能力（某些受管沙箱会拦截删除，届时"先清空再跑"会失败）。
WORK = ROOT = PROJ = VENV = WHL_DIR = WHEEL_PATH = None

PKG, PKG_VER = "mypkg", "1.0.0"

SESSION_ID = "demo-session"
TOTAL_STEPS = 13
_checks = []


def make_work_dir(base=None):
    """建一个全新的工作目录（**只创建、不删除**）。返回 (work, 是否复用目录)。"""
    base = base or os.path.join(HERE, ".work")
    os.makedirs(base, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    work = os.path.join(base, stamp)
    i = 1
    while os.path.exists(work):
        i += 1
        work = os.path.join(base, "%s-%d" % (stamp, i))
    os.makedirs(work)
    return work


def set_work(work):
    global WORK, ROOT, PROJ, VENV, WHL_DIR, WHEEL_PATH
    WORK = work
    ROOT = os.path.join(work, "root")
    PROJ = os.path.join(work, "proj")
    VENV = os.path.join(work, "venv")
    WHL_DIR = os.path.join(work, "wheelhouse")
    WHEEL_PATH = os.path.join(WHL_DIR, "%s-%s-py3-none-any.whl" % (PKG, PKG_VER))



# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def head(n, title):
    print()
    print("=" * 74)
    print("  [%d/%d] %s" % (n, TOTAL_STEPS, title))
    print("=" * 74)


def say(text=""):
    print(text)


def note(text):
    print("       " + text)


def check(name, ok, detail=""):
    _checks.append((name, ok, detail))
    print("   %s %s%s" % ("✔" if ok else "✘", name,
                          "  | " + str(detail) if detail and not ok else ""))


def child_env(root=None):
    """子进程环境：只保留必要变量，统一 UTF-8，不写 .pyc。"""
    env = {k: v for k, v in os.environ.items() if k.upper() != "NODE_OPTIONS"}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    if root:
        env["RESOLUTION_ROOT"] = root
    return env


def run(argv, cwd=None, env=None, stdin=None, echo=False):
    """跑子进程并返回 (rc, stdout, stderr)，统一 UTF-8 解码（Windows 下默认是 GBK）。"""
    p = subprocess.run(argv, cwd=cwd, env=env or child_env(),
                       input=(stdin.encode("utf-8") if stdin is not None else None),
                       capture_output=True, timeout=600)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    if echo:
        for line in (out + err).splitlines():
            note(line)
    return p.returncode, out, err


def rsl(*argv, echo=False, stdin=None, root=None):
    """调用统一 CLI。"""
    return run([PY, "-B", CLI, "--root", root or ROOT] + list(argv),
               cwd=CODE_ROOT, env=child_env(root or ROOT), echo=echo, stdin=stdin)


# ---------------------------------------------------------------------------
# [1] 工作目录
# ---------------------------------------------------------------------------

def step_1():
    head(1, "准备演示工作目录")
    for d in (ROOT, PROJ, WHL_DIR):
        os.makedirs(d, exist_ok=True)
    note("演示目录 : %s" % WORK)
    note("（每次运行都会新建一个带时间戳的目录 —— 只创建、不删除，")
    note("  因此不依赖任何平台的删除能力，也不会污染上一次的结果）")
    check("演示目录已就绪", os.path.isdir(WORK))


# ---------------------------------------------------------------------------
# [2] 本地 wheel（离线）
# ---------------------------------------------------------------------------

def _rec_hash(data):
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def step_2():
    head(2, "造一个本地 wheel（纯标准库，不联网）")
    dist = "%s-%s.dist-info" % (PKG, PKG_VER)
    files = {
        "%s/__init__.py" % PKG: ('__version__ = "%s"\n\n\ndef ping():\n    return "pong"\n'
                                 % PKG_VER).encode(),
        "%s/METADATA" % dist: ("Metadata-Version: 2.1\nName: %s\nVersion: %s\n"
                               "Summary: Resolution demo dependency\n"
                               % (PKG, PKG_VER)).encode(),
        "%s/WHEEL" % dist: ("Wheel-Version: 1.0\nGenerator: resolution-demo\n"
                            "Root-Is-Purelib: true\nTag: py3-none-any\n").encode(),
        "%s/top_level.txt" % dist: ("%s\n" % PKG).encode(),
    }
    rec = ["%s,%s,%d" % (p, _rec_hash(d), len(d)) for p, d in sorted(files.items())]
    rec.append("%s/RECORD,," % dist)
    files["%s/RECORD" % dist] = ("\n".join(rec) + "\n").encode()

    with zipfile.ZipFile(WHEEL_PATH, "w", zipfile.ZIP_DEFLATED) as z:
        for p, d in sorted(files.items()):
            z.writestr(zipfile.ZipInfo(p, date_time=(2026, 1, 1, 0, 0, 0)), d)
    note("wheel : %s (%d bytes)" % (os.path.basename(WHEEL_PATH), os.path.getsize(WHEEL_PATH)))
    note("内容  : mypkg/__init__.py（一个只有 __version__ 与 ping() 的迷你包）")
    check("wheel 已生成", os.path.isfile(WHEEL_PATH))


# ---------------------------------------------------------------------------
# [3] 错误项目
# ---------------------------------------------------------------------------

def req_line():
    """requirements 里那一行：PEP 508 直接引用本地 wheel（离线可解析）。"""
    return "%s @ file:///%s" % (PKG, WHEEL_PATH.replace("\\", "/"))


def step_3():
    head(3, "建一个『错误项目』：声明了依赖，但环境里没装")
    with open(os.path.join(PROJ, "requirements.txt"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(req_line() + "\n")
    with open(os.path.join(PROJ, "app.py"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("import %s\n\nprint('%s ok:', %s.__version__)\n" % (PKG, PKG, PKG))

    note("requirements.txt :")
    note("    " + req_line())
    note("    （PEP 508 直接引用本地 wheel —— 这是本演示能够**离线**复现的关键："
         "pip 不需要访问任何索引）")
    note("app.py           : import %s" % PKG)

    rc, out, err = run([PY, "-m", "venv", VENV])
    venv_py = venv_python()
    check("虚拟环境已创建（标准库 ensurepip，离线）", rc == 0 and os.path.isfile(venv_py),
          f"rc={rc} {err[-200:]}")
    return venv_py


def venv_python():
    return os.path.join(VENV, "Scripts" if os.name == "nt" else "bin",
                        "python.exe" if os.name == "nt" else "python")


# ---------------------------------------------------------------------------
# [4] 复现失败
# ---------------------------------------------------------------------------

def step_4(venv_py):
    head(4, "复现失败：用项目自己的解释器跑 app.py")
    note("$ %s app.py" % os.path.relpath(venv_py, WORK))
    rc, out, err = run([venv_py, "app.py"], cwd=PROJ, echo=True)
    check("退出码非 0（真的一次失败）", rc != 0, f"rc={rc}")
    check("输出里有 ModuleNotFoundError（指纹规则能识别）", "ModuleNotFoundError" in err)
    return err


# ---------------------------------------------------------------------------
# [5] 初始化数据根
# ---------------------------------------------------------------------------

def step_5():
    head(5, "初始化 Resolution 数据根")
    rc, out, err = rsl("init")
    for line in out.splitlines():
        note(line)
    check("resolution init 成功", rc == 0, err[-300:])
    st = ResolutionStore(ROOT)
    n = st.experiences.builtin_count()
    st.close()
    check("内置经验已播种（>0 条）", n > 0, f"builtin={n}")


# ---------------------------------------------------------------------------
# [6] 预置授权经验
# ---------------------------------------------------------------------------

#: 预置经验的 id。刻意用产品同款的 `local-*` 前缀（自动生成的 id 就是这个形状）。
SEED_ID = "local-demo-autofix"


def step_6():
    head(6, "预置一条本地经验（这一步为什么必须存在）")
    note("V0.1 的授权规则：")
    note("  · builtin 经验里即使写了 repair_policy，5D 也一律忽略（POLICY_IGNORED_BUILTIN）")
    note("  · 只有 **local** 经验声明 mode=auto_fix_candidate，5D 才可能给出 AUTO_FIX")
    note("  · 也就是说：'这一类问题可以先做计划、再让我确认' 是**人**写进本地经验的授权，")
    note("    不是系统自己推出来的。下面这条就是那份授权（演示用）。")
    st = ResolutionStore(ROOT)
    try:
        st.experiences.create_local({
            "id": SEED_ID,
            "category": "dependency",
            "title": "【演示·预置】已声明的依赖未安装",
            "common_causes": ["新克隆 / 新环境后没有装依赖"],
            "checks": ["目标依赖已在 requirements.txt 中声明"],
            "hints": ["按现有声明文件安装（不修改声明）"],
            "repair_policy": {
                "mode": "auto_fix_candidate",
                "required_preconditions": ["目标依赖已在 requirements.txt 中声明"],
            },
        })
    finally:
        st.close()
    note("已写入 local 经验：%s（policy=auto_fix_candidate）" % SEED_ID)
    check("授权经验已就位", True)


# ---------------------------------------------------------------------------
# [7] 第一次投喂失败事件
# ---------------------------------------------------------------------------

def event_of(tool_response):
    return {
        "session_id": SESSION_ID, "turn_id": "turn-1", "tool_use_id": "toolu-1",
        "transcript_path": os.path.join(PROJ, "rollout.jsonl"),
        "cwd": PROJ, "hook_event_name": "PostToolUse", "model": "gpt-5",
        "permission_mode": "default", "tool_name": "Bash",
        "tool_input": {"command": "%s app.py" % os.path.basename(venv_python())},
        "tool_response": tool_response,
    }


def hook_once(tool_response, mode="inject"):
    return run([PY, "-B", HOOK, mode], cwd=CODE_ROOT,
               env=child_env(ROOT), stdin=json.dumps(event_of(tool_response)))


def pipeline_lines():
    path = os.path.join(ROOT, "runtime", "hook.log")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as fh:
        rows = [json.loads(l) for l in fh if l.strip()]
    return [r for r in rows if r.get("kind") == "pipeline"]


def step_7(failure_text):
    head(7, "投喂失败事件 → 捕获 / 诊断 / 决策 / 计划 / 开单（第一次）")
    rc, out, err = hook_once(failure_text)
    check("hook 退出码 0（fail-open 是底线）", rc == 0, err[-200:])

    rows = pipeline_lines()
    check("hook.log 里出现了 pipeline 结论行", len(rows) == 1, f"rows={len(rows)}")
    row = rows[-1] if rows else {}
    note("Resolution 的判定（这行是 hook.log 的原文摘要）：")
    for k in ("stage", "stopped_reason", "decision", "context_verdict", "repair_verdict",
              "category", "confidence", "plan_status", "plan_id", "awaiting_confirmation"):
        note("    %-20s %s" % (k, row.get(k)))
    check("决策为 AUTO_FIX（= 允许进入修复链路，≠ 执行）", row.get("decision") == "AUTO_FIX",
          str(row.get("decision")))
    check("链路停在 HUMAN_CONFIRMATION_REQUIRED（READY ≠ CONFIRMED）",
          row.get("stopped_reason") == "HUMAN_CONFIRMATION_REQUIRED",
          str(row.get("stopped_reason")))
    check("计划 READY", row.get("plan_status") == "READY", str(row.get("plan_status")))

    rid = row.get("confirmation_request_id")
    check("已开出一张待确认单", bool(rid), str(rid))
    if out.strip():
        try:
            ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
            note("")
            note("首次失败时注入给 Agent 的上下文（来自预置经验，节选）：")
            for line in ctx.splitlines()[:6]:
                note("    " + line)
        except Exception:
            pass
    return rid


# ---------------------------------------------------------------------------
# [8] 待确认队列
# ---------------------------------------------------------------------------

def step_8():
    head(8, "查看待确认队列（resolution repairs）")
    rc, out, err = rsl("repairs")
    for line in out.splitlines():
        note(line)
    check("队列里有待确认项", rc == 0 and "pending" in out, err[-200:])


# ---------------------------------------------------------------------------
# [9] 批准并执行
# ---------------------------------------------------------------------------

def step_9(rid, venv_py):
    head(9, "批准并执行（真实 pip install + 真实 import 验证）")
    note("这一条命令就是『把 READY 变成 CONFIRMED』——批准者是你，不是系统。")
    note("$ resolution --root <root> confirm approve %s --project-root <项目> --python-path <venv>" % rid)
    note("")
    rc, out, err = rsl("confirm", "approve", rid,
                       "--project-root", PROJ, "--python-path", venv_py)
    for line in out.splitlines():
        note(line)
    if err.strip():
        for line in err.splitlines():
            note(line)
    check("批准 + 执行返回 0", rc == 0, f"rc={rc}")
    check("5G 独立验证通过（VERIFIED）", "VERIFIED" in out, out[-300:])
    return out


# ---------------------------------------------------------------------------
# [10] 结果
# ---------------------------------------------------------------------------

def learned_ids():
    st = ResolutionStore(ROOT)
    try:
        return [e["id"] for e in st.experiences.list()
                if str(e["id"]).startswith("learned-")]
    finally:
        st.close()


def step_10(rid):
    head(10, "查看结果：Repair Timeline + 学到的经验 + 可信度")
    rc, out, err = rsl("repairs", "show", rid)
    for line in out.splitlines():
        note(line)
    check("Repair Timeline 走到 Verification=VERIFIED", "VERIFIED" in out, out[-300:])

    note("")
    rc, out, err = rsl("experiences", "list", "--source", "learned")
    for line in out.splitlines():
        note(line)
    ids = learned_ids()
    check("已沉淀出 learned-* 经验", len(ids) == 1, f"ids={ids}")
    if not ids:
        return None

    note("")
    rc, out, err = rsl("experiences", "show", ids[0])
    for line in out.splitlines():
        note(line)
    rc, js, err = rsl("experiences", "show", ids[0], "--json")
    prof = json.loads(js)
    check("学出来的经验：来源 learned、可信等级 low",
          prof.get("source") == "learned" and prof.get("trust_level") == "low",
          json.dumps({k: prof.get(k) for k in ("source", "trust_level")}, ensure_ascii=False))
    check("它还没被**引用**过（usage 0）—— 但『产出它的那次修复』记在 learned_from 上",
          prof.get("usage_count") == 0 and prof.get("success_count") == 0
          and prof.get("last_verified_source") == "learned_from"
          and bool(prof.get("last_verified")),
          json.dumps({k: prof.get(k) for k in ("usage_count", "success_count",
                                               "last_verified", "last_verified_source")},
                     ensure_ascii=False))

    rc, js, err = rsl("experiences", "show", SEED_ID, "--json")
    seed_prof = json.loads(js)
    check("对照：人写的那条是 manual_local / high（**等级来自来源，不由成功次数提升**）",
          seed_prof.get("source") == "manual_local" and seed_prof.get("trust_level") == "high",
          json.dumps({k: seed_prof.get(k) for k in ("source", "trust_level")}, ensure_ascii=False))
    return ids[0]


# ---------------------------------------------------------------------------
# [11] 第二次触发
# ---------------------------------------------------------------------------

def step_11(failure_text, learned_id):
    head(11, "第二次踩同样的坑 → 仍命中**用户手写**的经验（Milestone 5：经验仲裁）")
    note("（同一会话、同一条失败再次出现；库里现在既有手写的 local，也有刚学出来的 learned）")
    note("（Milestone 5 的选择次序：手写 local > learned > builtin > 未声明策略的 local）")
    note("（learned-* 的 id 字典序虽小于 local-*，但它已不再与手写经验同档竞争）")
    rc, out, err = hook_once(failure_text)
    check("hook 退出码 0", rc == 0, err[-200:])
    rows = pipeline_lines()
    check("hook.log 多了一条 pipeline 行", len(rows) == 2, f"rows={len(rows)}")
    row = rows[-1] if rows else {}
    note("本次判定：decision=%s · context_verdict=%s · experience_id=%s"
         % (row.get("decision"), row.get("context_verdict"), row.get("experience_id")))

    ctx = ""
    try:
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except Exception:
        pass
    check("命中的是**手写**的那条经验（用户明确配置的优先，M5 的核心验收）",
          row.get("experience_id") == SEED_ID and row.get("experience_id") != learned_id,
          f"got={row.get('experience_id')} seed={SEED_ID} learned={learned_id}")
    check("用户配置的修复授权继续生效：decision 仍是 AUTO_FIX / repair=ALLOW",
          row.get("decision") == "AUTO_FIX" and row.get("repair_verdict") == "ALLOW",
          f"{row.get('decision')}/{row.get('repair_verdict')}")
    check("仍然注入了上下文（第二次自动提示历史经验）", bool(ctx), out[:200])
    check("这次注入的是**历史证据**块：手写经验在第一轮已经注入过，"
          "同一 session 不重复注入（去重生效，不是因为被 learned 顶掉）",
          "历史证据" in ctx and "【演示·预置】" not in ctx, ctx[:200])

    note("")
    rc, js, err = rsl("experiences", "show", learned_id, "--json")
    prof = json.loads(js)
    check("被冷落的 learned 不会被自动提权：可信等级仍是 low",
          prof.get("trust_level") == "low", json.dumps(prof.get("trust_level")))
    return row


def step_12(failure_text, learned_id):
    head(12, "移除手写的 local → 学出来的经验接手，且**只注入、不授权修复**")
    note("Milestone 5 验收的另一半：**没有**用户配置时，learned 必须能正常工作（spec Case 7）。")
    store = ResolutionStore(ROOT)
    try:
        store.experiences.delete_local(SEED_ID)
    finally:
        store.close()
    note("已移除 local 经验：%s（只删 experiences 表里的这一行）" % SEED_ID)

    rc, hook_out, err = hook_once(failure_text)
    check("hook 退出码 0", rc == 0, err[-200:])
    rows = pipeline_lines()
    check("hook.log 又多了第三条 pipeline 行", len(rows) == 3, f"rows={len(rows)}")
    row = rows[-1] if rows else {}
    note("本次判定：decision=%s · context_verdict=%s · experience_id=%s"
         % (row.get("decision"), row.get("context_verdict"), row.get("experience_id")))
    check("这次命中的是学出来的那条（learned 正常工作）",
          learned_id and row.get("experience_id") == learned_id,
          f"got={row.get('experience_id')} want={learned_id}")
    check("★权限没有被扩大：decision = INJECT（不是 AUTO_FIX）、repair = DENY",
          row.get("decision") == "INJECT" and row.get("repair_verdict") == "DENY",
          f"{row.get('decision')}/{row.get('repair_verdict')}")

    ctx = ""
    try:
        ctx = json.loads(hook_out)["hookSpecificOutput"]["additionalContext"]
    except Exception:
        ctx = ""
    check("learned 仍然把排查方向注入给了 Agent（它的价值就在这条）",
          "learned" in ctx or "验证通过" in ctx, ctx[:200])
    note("")
    note("注入内容节选：")
    for line in ctx.splitlines()[:8]:
        note("    " + line)

    note("")
    rc, out, err = rsl("decisions", "--limit", "1")
    for line in out.splitlines():
        note(line)
    check("解释给出**真实**原因（策略档位不够，而不是『系统不信任自动执行』）",
          "repair_policy.mode" in out and "inject" in out, out[:400])
    check("解释里带上该经验的可信度（learned → low）", "low" in out and "learned" in out, out[:400])
    return row


# ---------------------------------------------------------------------------
# [13] 小结
# ---------------------------------------------------------------------------

def step_13(rid, learned_id):
    head(13, "小结")
    st = ResolutionStore(ROOT)
    try:
        counts = {"builtin": st.experiences.builtin_count(),
                  "local": st.experiences.count("local"),
                  "failures": st.failures.count()}
    finally:
        st.close()
    note("数据根        : %s" % ROOT)
    note("确认请求      : %s（已批准并执行）" % rid)
    note("学到的经验    : %s（trust=low / 来源 learned）" % learned_id)
    note("经验构成      : builtin %d / local %d" % (counts["builtin"], counts["local"]))
    note("失败指纹记录  : %d 条" % counts["failures"])
    note("")
    note("完整链路（全部发生在**本地**，没有任何网络请求）：")
    note("    Failure → Diagnosis → Decision → RepairPlan → Confirmation(人批准)")
    note("            → Execution(pip) → Verification(import) → Experience(learned-*)")
    note("")
    note("经验仲裁（Milestone 5）—— 谁应该被选择：")
    note("    手写 local > learned > builtin > 未声明策略的 local")
    note("    · 用户明确配置的经验**永远**压过系统学出来的（修复前 learned-* 会抢走它）")
    note("    · 没有手写 local 时 learned 正常工作，但只给 INJECT —— 权限没有被扩大")
    note("")
    note("可信度与解释（Milestone 4）：")
    note("    · 可信等级来自**来源**：手写 local = high / builtin = medium / learned = low")
    note("    · 等级**不因成功次数自动提升** —— 系统不能靠历史给自己提权")
    note("    · 每个决策都能解释，且解释只复述 5D 真正评估过的条件")
    note("")
    note("下一步可以自己动手：")
    note("    python cli.py --root %s status" % ROOT)
    note("    python cli.py --root %s repairs --all" % ROOT)
    note("    python cli.py --root %s decisions            # 决策解释" % ROOT)
    note("    python cli.py --root %s experiences show %s" % (ROOT, learned_id))
    note("    python cli.py --root %s serve     # 管理后台：Repair Timeline / 可信度 / 决策解释" % ROOT)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="run_demo.py",
                                 description="Resolution V0.1 端到端演示（不联网）")
    ap.add_argument("--work", default=None,
                    help="工作目录的父目录（默认 demo/.work；每次运行会在其中新建一个时间戳子目录）")
    args = ap.parse_args(argv)
    set_work(make_work_dir(args.work))

    print()
    print("Resolution V0.1 —— 端到端演示：Python 依赖错误")
    print("场景：一个新克隆的项目忘了装依赖。Resolution 捕获失败 → 生成诊断与修复计划")
    print("      → 等你确认 → 执行 → 独立验证 → 沉淀经验 → 下次自动提示。")

    step_1()
    step_2()
    venv_py = step_3()
    failure_text = step_4(venv_py)
    step_5()
    step_6()
    rid = step_7(failure_text)
    step_8()
    if rid:
        step_9(rid, venv_py)
        learned_id = step_10(rid)
        step_11(failure_text, learned_id)
        step_12(failure_text, learned_id)
        step_13(rid, learned_id)
    else:
        print("\n演示中断：没有开出确认请求（见上）。")
        return 1

    n_pass = sum(1 for _, ok, _ in _checks if ok)
    print()
    print("=" * 74)
    print("  演示自检：%d/%d 通过" % (n_pass, len(_checks)))
    print("  工作目录：%s（可手动删除）" % WORK)
    print("=" * 74)
    return 0 if n_pass == len(_checks) else 1


if __name__ == "__main__":
    sys.exit(main())
