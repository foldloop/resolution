"""Agent Doctor —— **纯只读**的统一诊断（V2.2 第一项）。

回答一个问题：**"我装好了吗？采集到底在不在工作？"** —— 用一条命令、一个人话结论回答。

本模块的自我约束（比功能更重要）
────────────────────────────────────────────────────────────────────────
**只读**：不写宿主配置、不写数据根、不产生 failure/event、不启动 Web、不起任何子进程。
凡是要"动手"才能得到的结论，Doctor 一律不给 —— 它只**如实报告现状**。

**不认识具体宿主**：宿主专属的知识（配置文件在哪、配置长什么样、哪条命令是我们的）
全部由适配器通过契约的 `describe()` / `locate_hook()` 提供；本模块只做**跨宿主一致**的检查：

    1. 宿主装了没、hook 能力被声明了没      ← describe()
    2. 配置里有没有我们那条、有没有指向别处   ← locate_hook()
    3. 配置里的解释器 / 脚本文件还在不在
    4. 数据根可不可读、schema 正常不正常
    5. 汇总成 healthy（布尔）+ reason（人话，含下一步）

新增一个宿主时，**本模块一行都不用改** —— 只要那个适配器实现了契约，
`run_all()` 就会自动带上它。本模块刻意**不点名任何宿主**：它不认识它们，
只是把适配器交上来的信息按同一套标准核对一遍。
"""

import hashlib
import importlib
import os
import sqlite3
import sys

CODE_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if CODE_ROOT not in sys.path:          # 支持 `python adapters/doctor.py` 直接运行
    sys.path.insert(0, CODE_ROOT)

from adapters import base  # noqa: E402
from adapters import registry  # noqa: E402

# 宿主名单的**唯一来源**是 `adapters/registry.py`（M8 起）。
# doctor 只消费它的**三元素视图**（名字 / 模块路径 / 属性名）—— 自身不再持有宿主表。
PROVIDERS = registry.providers()

# 结果字段（**跨宿主统一**，doctor 与宿主数量无关）
FIELDS = ("agent_name", "display_name", "installed", "config_path", "hook_supported",
          "hook_configured", "script_path", "script_exists", "interpreter_exists",
          "version", "data_root", "state", "healthy", "reason")

#: 四种统一状态（跨宿主同一套说法；`state` 是给人看的，`healthy` 给脚本用）
STATE_MISSING = "未安装"      # 宿主装了，但找不到它的配置文件
STATE_UNWIRED = "未配置"      # 配置在，但没有属于我们的条目
STATE_BROKEN = "异常"         # 条目在，但指向的东西坏了 / 数据根或 schema 不对
STATE_READY = "已连接"        # 一切正常，确实在记录


# ── 只读小工具 ───────────────────────────────────────────────────────────────

def _sha12(path):
    """文件摘要前 12 位（用来判断"指向的是不是这一份安装"）。读不到就 ``None``。"""
    try:
        d = hashlib.sha256()
        with open(path, "rb") as fh:
            for c in iter(lambda: fh.read(1 << 20), b""):
                d.update(c)
        return d.hexdigest()[:12]
    except Exception:                                          # noqa: BLE001
        return None


def _install_version():
    """本安装的标识：**只读**解析 `.git/HEAD`（不起子进程）；非 git 安装退回接线层摘要。"""
    try:
        head = os.path.join(CODE_ROOT, ".git", "HEAD")
        with open(head, encoding="utf-8") as fh:
            ref = fh.read().strip()
        if ref.startswith("ref:"):
            ref_path = os.path.join(CODE_ROOT, ".git", ref.split(" ", 1)[1].strip())
            with open(ref_path, encoding="utf-8") as fh:
                return fh.read().strip()[:12]
        return ref[:12]
    except Exception:                                          # noqa: BLE001
        return _sha12(os.path.join(CODE_ROOT, "adapters", "wiring.py")) or "unknown"


def data_root():
    """数据根：环境变量优先，其次当前 venv 所属数据根，最后代码目录（只读）。"""
    env_root = os.environ.get("RESOLUTION_ROOT")
    if env_root:
        return env_root
    try:
        exe = os.path.abspath(sys.executable)
        venv_dir = os.path.dirname(os.path.dirname(exe))
        if os.path.basename(venv_dir).lower() == "venv":
            cand = os.path.dirname(venv_dir)
            if os.path.isfile(os.path.join(cand, "install.json")) or os.path.isfile(os.path.join(cand, "resolution.db")):
                return cand
    except Exception:
        pass
    return CODE_ROOT


def _check_data_root(root):
    """返回 ``(ok, human_reason)``：数据根可读 + schema 正常。**只读打开数据库**。"""
    if not os.path.isdir(root):
        return False, "数据根不存在（%s）" % root
    if not os.access(root, os.R_OK):
        return False, "数据根不可读（%s）" % root
    db = os.path.join(root, "resolution.db")
    if not os.path.isfile(db):
        return False, "数据根里没有 resolution.db（还没初始化？跑 python cli.py init）"
    try:
        conn = sqlite3.connect("file:" + db.replace("\\", "/") + "?mode=ro", uri=True)
    except Exception as e:                                     # noqa: BLE001
        return False, "数据库打不开（%s）" % type(e).__name__
    try:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        # 本项目的 schema 版本记在 `schema_meta` 表里（不是 PRAGMA user_version），
        # 如实读它；读不到再退回 user_version。
        if "schema_meta" in names:
            row = conn.execute("SELECT value FROM schema_meta "
                               "WHERE key='schema_version'").fetchone()
            if row and row[0] is not None:
                ver = row[0]
    except Exception as e:                                     # noqa: BLE001
        return False, "schema 读不出来（%s：%s）" % (type(e).__name__, db)
    finally:
        conn.close()
    missing = {"events", "failures", "experiences", "repair_attempts",
               "repair_results"} - names
    if missing:
        return False, "schema 不完整：缺表 %s" % "、".join(sorted(missing))
    return True, "schema 正常（schema_version=%s，6 张表齐全）" % ver


# ── 单个宿主的诊断 ───────────────────────────────────────────────────────────

def probe(adapter):
    """**只读**探测一个宿主，返回原始事实（不解释、不下结论）。

    这是"读"的唯一入口：doctor 用它下结论，installer 用它做写后验证。
    抽出来是为了**只读逻辑只有一份** —— 两边各写一遍，迟早会漂移。
    """
    out = {"agent_name": getattr(adapter, "name", "") or "unknown",
           "display_name": getattr(adapter, "display_name", "") or "",
           "config_path": None, "config_exists": False, "entry_found": False,
           "script_path": None, "script_exists": False, "own_script": None,
           "interpreter": None, "interpreter_exists": False, "reason": "", "error": None}
    try:
        desc = adapter.describe() or {}
        out["agent_name"] = desc.get("host") or out["agent_name"]
        out["display_name"] = desc.get("display_name") or out["agent_name"]
        loc = adapter.locate_hook() or {}
    except Exception as e:                                     # noqa: BLE001
        out["error"] = type(e).__name__
        out["reason"] = "读取适配器声明时出错（%s）" % type(e).__name__
        return out
    out["config_path"] = loc.get("config_path") or desc.get("config_path")
    out["config_exists"] = bool(loc.get("config_exists"))
    out["entry_found"] = bool(loc.get("entry_found"))
    out["script_path"] = loc.get("script_path")
    out["own_script"] = loc.get("own_script")
    out["interpreter"] = loc.get("interpreter")
    out["reason"] = loc.get("reason") or ""
    if out["script_path"]:
        out["script_exists"] = os.path.isfile(out["script_path"])
    if out["interpreter"]:
        out["interpreter_exists"] = bool(os.path.isfile(out["interpreter"])) or bool(
            _which(out["interpreter"]))
    return out


def _which(name):
    """只读地判断一个解释器**名字**（而非路径）能否在 PATH 里找到。"""
    if os.path.sep in name or (os.path.altsep and os.path.altsep in name):
        return False
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if d and os.path.isfile(os.path.join(d.strip('"'), name)):
            return True
    return False


def check_agent(adapter):
    """诊断一个适配器，返回 :data:`FIELDS` 那 13 个字段（**顺序固定**）。

    全程只读；任何一步读不到都变成 `healthy=False` + 人话原因，**绝不抛异常**。
    """
    res = dict.fromkeys(FIELDS)
    res["data_root"] = data_root()
    res["version"] = _install_version()
    res.update({"installed": False, "hook_supported": False, "hook_configured": False,
                 "script_exists": False, "interpreter_exists": False, "healthy": False,
                 "state": STATE_BROKEN, "reason": ""})
    p = probe(adapter)
    res["agent_name"] = p["agent_name"]
    res["display_name"] = p["display_name"]
    res["config_path"] = p["config_path"]
    res["installed"] = p["config_exists"]
    res["hook_configured"] = p["entry_found"]
    res["script_path"] = p["script_path"]
    res["script_exists"] = p["script_exists"]
    res["interpreter_exists"] = p["interpreter_exists"]
    if p["error"]:
        res["reason"] = p["reason"]
        return res

    try:
        supported = bool((adapter.describe() or {}).get("supported"))
    except Exception:                                          # noqa: BLE001
        supported = False
    res["hook_supported"] = supported

    problems = []
    if not supported:
        problems.append("该宿主未声明可自动接入的 hook 能力（只能手工配置）")
    if not res["installed"]:
        problems.append(p["reason"] or "找不到宿主的配置文件")
    elif not res["hook_configured"]:
        problems.append(p["reason"] or "配置文件里没有 Resolution 的 hook 条目")
    if res["hook_configured"] and not res["script_path"]:
        problems.append("配置里读不出 hook 脚本路径")
    elif not res["script_exists"] and res["script_path"]:
        problems.append("配置指向的 hook.py 不存在（%s）" % res["script_path"])
    if p["interpreter"] and not res["interpreter_exists"]:
        problems.append("配置里的解释器不存在（%s）" % p["interpreter"])
    elif res["hook_configured"] and not p["interpreter"]:
        problems.append("配置里读不出解释器路径")

    # 「是不是这一份安装」：由适配器自己回答（它知道自己的 hook.py 在哪），
    # doctor **不持有任何宿主的路径知识**。
    if res["script_exists"] and p["own_script"]:
        if not _same_path(res["script_path"], p["own_script"]):
            problems.append("配置指向的是**另一处**安装（%s ≠ 本机 %s）⇒ 你改的代码不会生效"
                            % (res["script_path"], p["own_script"]))
    elif res["script_exists"] and not p["own_script"]:
        problems.append("适配器没有声明自己的脚本位置，无法核对是否同一份安装")

    ok_data, why_data = _check_data_root(res["data_root"])
    if not ok_data:
        problems.append(why_data)

    res["healthy"] = not problems
    if not problems:
        res["state"] = STATE_READY
        res["reason"] = "一切正常：%s 已接入并在记录｜%s｜数据根 %s" % (
            res["display_name"], why_data, res["data_root"])
    else:
        # 四态归类：**没装** > **没接线** > **异常**（装了也用不了） > 已连接
        if not res["installed"]:
            res["state"] = STATE_MISSING
        elif not res["hook_configured"]:
            res["state"] = STATE_UNWIRED
        else:
            res["state"] = STATE_BROKEN
        res["reason"] = "；".join(problems)
    return res


def _same_path(a, b):
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except Exception:                                          # noqa: BLE001
        return False


# ── 全部宿主 ─────────────────────────────────────────────────────────────────

def run_all(providers=None):
    """诊断所有已接入的宿主（本阶段只接一个）。

    :returns: ``{"agents": {agent_name: 结果…}, "summary": {…}}``
    """
    agents = {}
    for name, mod_path, attr in (providers or PROVIDERS):
        try:
            adapter = getattr(importlib.import_module(mod_path), attr)
            agents[name] = check_agent(adapter)
        except Exception as e:                                 # noqa: BLE001
            agents[name] = dict.fromkeys(FIELDS, None)
            agents[name].update({
                "agent_name": name, "display_name": name, "installed": False,
                "hook_supported": False, "hook_configured": False,
                "script_exists": False, "interpreter_exists": False,
                "data_root": data_root(), "version": _install_version(),
                "healthy": False, "state": STATE_BROKEN,
                "reason": "适配器加载失败（%s: %s）" % (type(e).__name__, mod_path)})
    healthy = [n for n, r in agents.items() if r.get("healthy")]
    by_state = {}
    for n, r in agents.items():
        by_state.setdefault(r.get("state") or STATE_BROKEN, []).append(n)
    return {"agents": agents,
            "summary": {"total": len(agents), "healthy": len(healthy),
                        "unhealthy": [n for n in agents if n not in healthy],
                        "by_state": by_state,
                        "states": [STATE_READY, STATE_BROKEN, STATE_UNWIRED, STATE_MISSING],
                        "version": _install_version(), "data_root": data_root()}}


def main(argv=None):
    """命令行入口：只打印结论，**退出码 0 = 全部健康，1 = 有不健康**。"""
    import sys
    rep = run_all()
    lines = ["Resolution Agent Doctor（只读诊断）",
             "  数据根 : %s" % rep["summary"]["data_root"],
             "  本安装 : %s" % rep["summary"]["version"], ""]
    for name, r in rep["agents"].items():
        lines.append("[%s] %-12s %s（%s）"
                     % ("OK " if r.get("healthy") else "-- ",
                        r.get("state") or "?", name, r.get("display_name")))
        lines.append("     %s" % r.get("reason"))
    lines.append("")
    lines.append("合计 %d 个宿主：%s"
                 % (rep["summary"]["total"],
                    "、".join("%s %d" % (s, len(rep["summary"]["by_state"].get(s, [])))
                              for s in rep["summary"]["states"])))
    sys.stdout.write("\n".join(lines) + "\n")
    return 0 if not rep["summary"]["unhealthy"] else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
