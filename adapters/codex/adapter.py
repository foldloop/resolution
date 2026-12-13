"""Codex 适配器：把 Codex 的 `PostToolUse` 事件翻译成统一事件 / 把注入文本包装成 Codex 协议。

只做**形状**与**协议**两件事：判定、记录、注入编排都不在这里（在 `adapters/wiring.py`）。
"""

import json
import os
import sys

from adapters import base


class CodexAdapter(base.AgentAdapter):
    """Codex 宿主适配器。

    Codex 侧的三个事实（决定了本类的全部职责）：
      1. 投递通道是 **stdin 上的一个 JSON 文本**；
      2. 事件里带 `tool_name` / `tool_input` / `tool_response`（**字符串**）/ `session_id` /
         `turn_id` / `tool_use_id` / `cwd`；
      3. 回注协议是 stdout 上的
         ``{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": …}}``。
    """

    name = "codex"
    display_name = "Codex"

    def parse(self, stdin_str, stdin_info=None):
        """stdin 文本 → 事件对象。**解析失败返回 ``{}``**，不抛异常（fail-open）。"""
        try:
            return json.loads(stdin_str) or {}
        except Exception:
            return {}

    def normalize(self, safe_obj):
        """已脱敏的事件对象 → 统一事件。

        `tool_response` 逐字透传（Codex 侧它就是字符串），归一化在这里**不做任何内容改写**。
        规模字段（`stdin_bytes` / `truncated` / `clamp_stats`）由接线层盖章 —— 它们是卫生事实，
        不是宿主字段映射。
        """
        p = safe_obj if isinstance(safe_obj, dict) else {}
        return base.AgentEvent(
            raw=p,
            tool_name=p.get("tool_name"),
            tool_input=p.get("tool_input"),
            tool_result_text=p.get("tool_response") or "",
            session_id=p.get("session_id"),
            turn_id=p.get("turn_id"),
            tool_use_id=p.get("tool_use_id"),
            host=self.name,
            cwd=p.get("cwd"),
        )

    def wrap_injection(self, text):
        """注入文本 → Codex 认识的 stdout 载荷。**逐字节复刻迁移前的写法**。"""
        if not text:
            return None
        return json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": text,
            }
        }, ensure_ascii=False)

    def event_map(self):
        """Codex **没有**独立的失败事件：命令失败时 `PostToolUse` 照样触发
        （失败与否由 core 判定，这里只决定"这次要不要跑"）。"""
        return {"on_tool_result": "PostToolUse", "on_tool_failure": None}

    def describe(self):
        return {"host": self.name, "display_name": self.display_name,
                "config_path": self.config_path(), "supported": True,
                "note": "PostToolUse 命令钩子；失败事件走同一通道"}

    # ---- 安装面：条目长什么样、怎么改（宿主专属知识只在这里）--------------
    def is_ours(self, item):
        """这条配置是不是**我们的**（定位/替换/卸载都只认它自己）。"""
        cmd = str((item or {}).get("command") or "").lower()
        return "hook.py" in cmd and ("resolution" in cmd or "adapters" in cmd)

    def build_entry(self, interpreter=None):
        """属于我们的那一条（Codex 形状：PostToolUse 组里的 command 钩子）。"""
        interp = interpreter or sys.executable
        hook = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py")
        return {"type": "command", "command": "%s %s inject" % (interp, hook)}

    def apply_config(self, config, mode):
        """把配置改成"有/没有我们那条"的目标状态，**其余条目一律不动**。"""
        cfg = json.loads(json.dumps(config)) if config else {}
        hooks = cfg.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        groups = hooks.get("PostToolUse")
        if not isinstance(groups, list):
            groups = []
        actions = []

        if mode == "install":
            entry = self.build_entry()
            hit = None
            for gi, g in enumerate(groups):
                if not isinstance(g, dict):
                    continue
                for ii, it in enumerate(g.get("hooks") or []):
                    if self.is_ours(it):
                        hit = (gi, ii, it)
                        break
                if hit:
                    break
            if hit and (hit[2] or {}).get("command") == entry["command"]:
                actions.append("配置已指向当前安装，无需改动")
            elif hit:
                groups[hit[0]]["hooks"][hit[1]] = entry
                actions.append("已把旧配置升级到当前安装（路径/解释器已更新）")
            else:
                groups.append({"hooks": [entry]})
                actions.append("已写入 Resolution 的 hook 条目")
        else:
            removed = 0
            for g in groups:
                if not isinstance(g, dict):
                    continue
                items = g.get("hooks") or []
                keep = [it for it in items if not self.is_ours(it)]
                removed += len(items) - len(keep)
                g["hooks"] = keep
            actions.append("已移除 Resolution 的 hook 条目" if removed
                           else "本来就没有 Resolution 的条目")

        # 不给用户留下空壳（但绝不删除别人的组）
        groups[:] = [g for g in groups if isinstance(g, dict) and g.get("hooks")]
        if groups:
            hooks["PostToolUse"] = groups
        else:
            hooks.pop("PostToolUse", None)
        if hooks:
            cfg["hooks"] = hooks
        else:
            cfg.pop("hooks", None)
        return cfg, actions

    # ---- 只读定位（供 doctor 使用；**只读，不写配置**）----------------------
    def config_path(self):
        return os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")

    def locate_hook(self):
        """在 `~/.codex/hooks.json` 里找出**属于 Resolution 的那一条**。

        只读：只 `isfile` + 读文件；找不到就如实说找不到，**绝不代写**。
        `own_script` 告诉 doctor "我这份实现的 hook.py 在哪"，由它去核对配置是否指向同一份安装
        —— **doctor 因此不需要知道任何宿主路径**。
        """
        path = self.config_path()
        out = {"config_path": path, "config_exists": os.path.isfile(path),
               "entry_found": False, "script_path": None, "interpreter": None,
               "own_script": os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py"),
               "reason": ""}
        if not out["config_exists"]:
            out["reason"] = "找不到 Codex 配置文件（%s）" % path
            return out
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception as e:                                # noqa: BLE001
            out["reason"] = "配置文件读不出来（%s: %s）" % (type(e).__name__, path)
            return out
        for group in ((doc or {}).get("hooks") or {}).get("PostToolUse") or []:
            for item in (group or {}).get("hooks") or []:
                cmd = str((item or {}).get("command") or "")
                if "hook.py" not in cmd:
                    continue
                out["entry_found"] = True
                parts = cmd.split()
                out["interpreter"] = parts[0] if parts else None
                out["script_path"] = next((p for p in parts[1:] if p.endswith("hook.py")), None)
        if not out["entry_found"]:
            out["reason"] = "配置文件里没有 Resolution 的 hook 条目"
        return out


ADAPTER = CodexAdapter()


def emit(adapter, text):
    """宿主输出通道：包装 → 写 stdout → flush。**写失败向上抛**，由调用方按 fail-open 处理。"""
    payload = adapter.wrap_injection(text)
    if payload:
        sys.stdout.write(payload)
        sys.stdout.flush()
