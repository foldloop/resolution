"""Claude Code 适配器：翻译事件 / 归一结果 / 包装回注。

**所有 Claude 专属知识都在这个文件里**：配置在哪、条目长什么样、回注协议叫什么、
失败事件叫什么。接线层与 core 一概不知。

与已接入那位宿主的两个实质差异
────────────────────────────────────────────────────────────────────────
① **失败是独立事件**：工具成功 → `PostToolUse`；工具失败 → `PostToolUseFailure`。
   两条都要接进同一条统一链路，否则"失败"根本收不到。
   ⚠ 回注时 `hookEventName` **必须报本次真正触发的事件**（宿主据此决定这段上下文算哪类事件的补充）。
② **工具结果是对象**：Bash 工具给 ``{stdout, stderr, interrupted, isImage}``，
   不是字符串 ⇒ 必须在这里归一成一段文本，否则下游拿不到错误文本。

本适配器**不判断失败的业务含义**（不认错误类型、不算指纹、不看是不是失败）——
那是 `core` 的事。它只负责"把形状翻译对"。
"""

import json
import os
import sys

from adapters import base

#: 本宿主认识的工具结果文本字段（按顺序拼接；布尔/标志位不进文本）
TEXT_KEYS = ("stdout", "stderr")

#: 本宿主的事件名
EV_RESULT = "PostToolUse"
EV_FAILURE = "PostToolUseFailure"


class ClaudeAdapter(base.AgentAdapter):
    """Claude Code 宿主适配器。"""

    name = "claude_code"
    display_name = "Claude Code"

    def __init__(self):
        # 一次进程只处理一个事件 ⇒ 记住本次事件名是安全的（回注协议需要它）。
        self.last_event = EV_RESULT

    # ---- 必需方法 ----------------------------------------------------------
    def parse(self, stdin_str, stdin_info=None):
        """stdin 文本 → 事件对象。**解析失败返回 `{}`**，不抛（fail-open）。

        顺手记住本次事件名：回注协议要求 `hookEventName` 与实际触发的事件一致。
        """
        try:
            doc = json.loads(stdin_str) or {}
        except Exception:                                      # noqa: BLE001
            return {}
        if not isinstance(doc, dict):
            return {}
        evt = doc.get("hook_event_name")
        self.last_event = evt if evt in (EV_RESULT, EV_FAILURE) else EV_RESULT
        return doc

    def normalize(self, safe_obj):
        """已脱敏的事件对象 → 统一事件。

        这里做两件事，**都是"把形状翻译对"**，不涉及任何业务判断：
        1. `tool_response` 归一成文本，供下游取错误文本；
        2. `raw` 里的 `tool_response` **也**替换成同一段文本 ——
           否则落库那一步会拿到一个对象，而证据表那一列只收文本（既有行为，不在本轮改动范围）。
           代价是证据里看不到 `interrupted` / `isImage` 这类标志位；换来的是
           "当时到底输出了什么"以**可读文本**留档。
           （脱敏已经在这之前完成，所以文本化不会带出任何敏感内容。）
        """
        p = safe_obj if isinstance(safe_obj, dict) else {}
        text = _text_of(p.get("tool_response"))
        raw = dict(p)
        raw["tool_response"] = text
        evt = p.get("hook_event_name")
        self.last_event = evt if evt in (EV_RESULT, EV_FAILURE) else self.last_event
        return base.AgentEvent(
            raw=raw,
            tool_name=p.get("tool_name"),
            tool_input=p.get("tool_input"),
            tool_result_text=text,
            session_id=p.get("session_id"),
            turn_id=p.get("turn_id"),
            tool_use_id=p.get("tool_use_id"),
            host=self.name,
            cwd=p.get("cwd"),
        )

    def wrap_injection(self, text):
        """注入文本 → Claude 认识的回注载荷。`hookEventName` 报**本次事件**。"""
        if not text:
            return None
        return json.dumps({
            "hookSpecificOutput": {
                "hookEventName": self.last_event,
                "additionalContext": text,
            }
        }, ensure_ascii=False)

    # ---- 能力声明 ----------------------------------------------------------
    def event_map(self):
        """两个通道都真实存在：成功一个、失败一个。"""
        return {"on_tool_result": EV_RESULT, "on_tool_failure": EV_FAILURE}

    def describe(self):
        return {"host": self.name, "display_name": self.display_name,
                "config_path": self.config_path(), "supported": True,
                "note": "PostToolUse + PostToolUseFailure 双通道命令钩子"}

    # ---- 只读定位（供 doctor 使用；**只读，不写配置**）----------------------
    def config_path(self):
        return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")

    def locate_hook(self):
        """在配置文件里找出**属于 Resolution 的那一条**（两个事件都找）。

        只读：只 `isfile` + 读文件；找不到就如实说找不到，**绝不代写**。
        """
        path = self.config_path()
        out = {"config_path": path, "config_exists": os.path.isfile(path),
               "entry_found": False, "script_path": None, "interpreter": None,
               "own_script": self.own_script(), "events": [], "reason": ""}
        if not out["config_exists"]:
            out["reason"] = "找不到 Claude 配置文件（%s）" % path
            return out
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception as e:                                  # noqa: BLE001
            out["reason"] = "配置文件读不出来（%s: %s）" % (type(e).__name__, path)
            return out
        for evt in (EV_RESULT, EV_FAILURE):
            for group in ((doc or {}).get("hooks") or {}).get(evt) or []:
                for item in (group or {}).get("hooks") or []:
                    if not self.is_ours(item):
                        continue
                    out["entry_found"] = True
                    out["events"].append(evt)
                    parts = str(item.get("command") or "").split()
                    if not out["interpreter"] and parts:
                        out["interpreter"] = parts[0]
                    if not out["script_path"]:
                        out["script_path"] = next((x for x in parts[1:]
                                                   if x.endswith("hook.py")), None)
        if not out["entry_found"]:
            out["reason"] = "配置文件里没有 Resolution 的 hook 条目"
        return out

    # ---- 安装面：条目长什么样、怎么改（宿主专属知识只在这里）--------------
    def is_ours(self, item):
        """这条配置是不是**我们的**（定位/替换/卸载都只认它自己）。"""
        cmd = str((item or {}).get("command") or "").lower()
        return "hook.py" in cmd and ("resolution" in cmd or "adapters" in cmd)

    def build_entry(self, interpreter=None):
        """属于我们的那一条（Claude 形状：事件组里的 command 钩子，不设 matcher ⇒ 对所有工具生效）。"""
        interp = interpreter or sys.executable
        return {"type": "command", "command": "%s %s inject" % (interp, self.own_script())}

    def apply_config(self, config, mode):
        """把配置改成"两个事件里都有/都没有我们那条"的目标状态，**其余条目一律不动**。"""
        cfg = json.loads(json.dumps(config)) if config else {}
        hooks = cfg.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        actions = []
        entry = self.build_entry()

        for evt in (EV_RESULT, EV_FAILURE):
            groups = hooks.get(evt)
            if not isinstance(groups, list):
                groups = []
            if mode == "install":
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
                    continue                                   # 已是目标状态，不动
                if hit:
                    groups[hit[0]]["hooks"][hit[1]] = entry
                else:
                    groups.append({"hooks": [entry]})
            else:
                for g in groups:
                    if isinstance(g, dict) and g.get("hooks"):
                        g["hooks"] = [it for it in g["hooks"] if not self.is_ours(it)]
            groups[:] = [g for g in groups if isinstance(g, dict) and g.get("hooks")]
            if groups:
                hooks[evt] = groups
            else:
                hooks.pop(evt, None)

        if hooks:
            cfg["hooks"] = hooks
        else:
            cfg.pop("hooks", None)
        if mode == "install":
            actions.append("已在 %s 与 %s 两个事件里登记 Resolution 的 hook"
                           % (EV_RESULT, EV_FAILURE))
        else:
            actions.append("已从两个事件里移除 Resolution 的 hook")
        return cfg, actions

    # ---- 内部 --------------------------------------------------------------
    def own_script(self):
        """这份实现的 hook.py 在哪（交给 doctor 核对"配置指向的是不是这一份安装"）。"""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py")


def _text_of(resp):
    """把任意形状的工具结果归一成**一段文本**（本适配器唯一的"理解"动作）。

    * 字符串 ⇒ 逐字返回；
    * 对象 ⇒ 取文本字段（`stdout` / `stderr`）按顺序拼接 —— 布尔标志位（`interrupted`、
      `isImage`）**不进文本**，它们不是输出；
    * 其它（数字 / 列表 / 未知结构）⇒ 紧凑 JSON 文本，**不猜语义**，
      只保证"下游拿得到可读的东西"。
    """
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        parts = [resp[k] for k in TEXT_KEYS
                 if isinstance(resp.get(k), str) and resp.get(k)]
        if parts:
            return "\n".join(parts)
    try:
        return json.dumps(resp, ensure_ascii=False, default=str)
    except Exception:                                          # noqa: BLE001
        return str(resp)


ADAPTER = ClaudeAdapter()


def emit(adapter, text):
    """宿主输出通道：包装 → 写 stdout → flush。**写失败向上抛**，由接线层按 fail-open 处理。"""
    payload = adapter.wrap_injection(text)
    if payload:
        sys.stdout.write(payload)
        sys.stdout.flush()
