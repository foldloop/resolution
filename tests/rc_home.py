#!/usr/bin/env python3
"""发行验收环境：临时 HOME 沙箱（**禁止接触真实 ~/.codex / ~/.claude / data/**）。

所有发行测试都用它。它负责：
  · 建一个临时 HOME（含 `.codex/` `.claude/` 与"别人的配置"夹具）与临时数据根；
  · 让宿主配置解析、`RESOLUTION_ROOT` 都指向临时目录（**进程内改环境变量**即可，
    因为适配器的 `config_path()` 每次都重新 `expanduser`）；
  · 退出时断言：**真实的 ~/.codex、~/.claude 与真实数据根逐字节未变，且没多出备份**。

⚠ 上一轮出过两次"测试写真实配置"的事故，所以这里的断言是**硬门禁**：
   一旦任何用例越界，测试立即红，而不是安静地把用户配置改掉。
"""

import contextlib
import hashlib
import os
import shutil
import sys
import tempfile

CODE_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, CODE_ROOT)

#: 真实的三个地方（**只读**，用于前后比对）
REAL_CODEX = os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")
REAL_CLAUDE = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
REAL_DATA = CODE_ROOT

#: 别人的配置（用来证明"我们的写入不碰它"）
FOREIGN = {"hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "vendor --audit"}]}]}}


def _sha(p):
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _tree_bak_count(root):
    d = os.path.join(root, ".claude")
    return sorted(f for f in os.listdir(d) if ".bak-" in f) if os.path.isdir(d) else []


def snapshot():
    """记录三个真实位置的现状。"""
    return {"codex": _sha(REAL_CODEX), "claude": _sha(REAL_CLAUDE),
            "claude_exists": os.path.exists(REAL_CLAUDE),
            "claude_baks": _tree_bak_count(os.path.expanduser("~")),
            "codex_baks": sorted(f for f in os.listdir(os.path.join(os.path.expanduser("~"), ".codex"))
                             if ".bak-" in f)
            if os.path.isdir(os.path.join(os.path.expanduser("~"), ".codex")) else [],
            "data": _sha(os.path.join(REAL_DATA, "resolution.db"))}


def assert_untouched(before, label=""):
    """断言真实环境与 data 根**逐字节未变**。返回是否通过（并打印细节）。"""
    now = snapshot()
    bad = []
    if now["codex"] != before["codex"]:
        bad.append("~/.codex/hooks.json 被改")
    if now["claude_exists"] != before["claude_exists"] or now["claude"] != before["claude"]:
        bad.append("~/.claude/settings.json 被创建或被改")
    if now["claude_baks"] != before["claude_baks"]:
        bad.append("~/.claude 多了备份 %r" % (set(now["claude_baks"]) - set(before["claude_baks"]),))
    if now["codex_baks"] != before["codex_baks"]:
        bad.append("~/.codex 多了备份 %r" % (set(now["codex_baks"]) - set(before["codex_baks"]),))
    if now["data"] != before["data"]:
        bad.append("真实数据根 resolution.db 被改")
    print("  %s 真实环境零改动：%s" % (label or "✓", "通过" if not bad else "**失败** " + "；".join(bad)))
    return not bad


@contextlib.contextmanager
def release_home(seed_claude=True, seed_codex=True):
    """临时 HOME + 临时数据根。退出时**自动清理**并（可选）断言真实环境未被碰。"""
    home = tempfile.mkdtemp(prefix="rc-home-")
    data = tempfile.mkdtemp(prefix="rc-data-")
    for sub in (".codex", ".claude"):
        os.makedirs(os.path.join(home, sub), exist_ok=True)
    os.makedirs(os.path.join(data, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(data, "runtime"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(data, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(data, "data", "experiences", "local.jsonl"), "w").close()
    import json
    if seed_codex:
        json.dump(FOREIGN, open(os.path.join(home, ".codex", "hooks.json"), "w",
                   encoding="utf-8"), ensure_ascii=False, indent=2)
    if seed_claude:
        json.dump(FOREIGN, open(os.path.join(home, ".claude", "settings.json"), "w",
                   encoding="utf-8"), ensure_ascii=False, indent=2)
    before = snapshot()
    old = {k: os.environ.get(k) for k in ("USERPROFILE", "HOMEDRIVE", "HOMEPATH",
                                          "RESOLUTION_ROOT")}
    os.environ["USERPROFILE"] = home
    os.environ["HOMEDRIVE"] = ""
    os.environ["HOMEPATH"] = ""
    os.environ["RESOLUTION_ROOT"] = data
    try:
        yield {"home": home, "data": data}
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        assert_untouched(before, "（沙箱退出）")
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)


def codex_cfg(home):
    return os.path.join(home, ".codex", "hooks.json")


def claude_cfg(home):
    return os.path.join(home, ".claude", "settings.json")


def entries(path):
    """配置文件里 [(事件, 命令)] 列表。"""
    import json
    if not os.path.isfile(path):
        return []
    d = json.load(open(path, encoding="utf-8"))
    out = []
    for ev, groups in (d.get("hooks") or {}).items():
        for g in groups or []:
            for it in g.get("hooks") or []:
                out.append((ev, it.get("command") or ""))
    return out
