"""WorkBuddy 适配器：翻译事件 / 归一结果 / 包装回注 / 配置读写。

**所有 WorkBuddy 专属知识都在这个文件里**：配置在哪、条目长什么样、回注协议叫什么、
工具结果长什么形状。接线层与 core 一概不知。

三条实测事实（决定了本类的全部职责）
────────────────────────────────────────────────────────────────────────
来源：`V1.4-WorkBuddy-Hook-接入盘点.md` 实测附录（真实 WorkBuddy 会话，
`client=WorkBuddy version=5.6.2`），不是照文档猜的。

① **失败与成功走同一个事件**：工具失败时 `PostToolUse` **照常触发**，
   失败信息在 `tool_response.error`（并有 `is_error: true`）。
   ⇒ 本宿主**没有**独立失败事件，`event_map()` 的 `on_tool_failure` 为 `None`，
     与另一位"失败同一通道"的宿主同姿态。
② **工具结果是对象**，且**形状随工具而变**：命令类工具给
   ``{exitCode, signal, interrupted, sandboxDenied, …, error}``，文件读取类工具给**字符串**；
   且**成功时对象里没有输出文本**（只有 `*BytesTruncated` 计数）。
   ⇒ 必须在这里归一成一段文本，否则下游拿不到错误文本。
③ **生效的配置是 `~/.workbuddy/settings.json` 的 `hooks` 字段**（实测：
   同一份探针写进 `~/.codebuddy/settings.json` 时一次都没触发）。

本适配器**不判断失败的业务含义**（不认错误类型、不算指纹）—— 那是 `core` 的事。
它只负责"把形状翻译对、把配置写对"。
"""

import json
import os
import sys

from adapters import base

#: 本宿主的名字（注册表键、事件里的 host 值）。
NAME = "workbuddy"
DISPLAY_NAME = "WorkBuddy"

#: 本宿主认识的事件名（实测：失败也走它）。
EV_TOOL = "PostToolUse"

#: 工具结果对象里**属于"输出文本"**的字段（按顺序拼接；标志位不进文本）。
#: `error` 排在最前 —— 失败时它就是错误原文（下游取错误文本全靠它）。
TEXT_KEYS = ("error", "stdout", "stderr")


class WorkBuddyAdapter(base.AgentAdapter):
    """WorkBuddy 宿主适配器。"""

    name = NAME
    display_name = DISPLAY_NAME

    # ---- 必需方法 ----------------------------------------------------------
    def parse(self, stdin_str, stdin_info=None):
        """stdin 文本 → 事件对象。**解析失败返回 `{}`**，不抛（fail-open）。"""
        try:
            doc = json.loads(stdin_str) or {}
        except Exception:                                      # noqa: BLE001
            return {}
        return doc if isinstance(doc, dict) else {}

    def normalize(self, safe_obj):
        """已脱敏的事件对象 → 统一事件。

        这里做两件事，**都是"把形状翻译对"**，不涉及任何业务判断：
        1. `tool_response` 归一成文本（字符串逐字；对象取 `error`/`stdout`/`stderr`；
           其它结构落成紧凑 JSON），供下游取错误文本；
        2. `raw` 里的 `tool_response` **也**替换成同一段文本 —— 否则落库那一步会拿到
           一个对象，而证据表那一列只收文本。
           （脱敏已经在这之前完成，所以文本化不会带出任何敏感内容。）
        """
        p = safe_obj if isinstance(safe_obj, dict) else {}
        text = _text_of(p.get("tool_response"))
        raw = dict(p)
        raw["tool_response"] = text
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
        """注入文本 → WorkBuddy 认识的回注载荷（与另一位宿主同形，实测确认可用）。"""
        if not text:
            return None
        return json.dumps({
            "hookSpecificOutput": {
                "hookEventName": EV_TOOL,
                "additionalContext": text,
            }
        }, ensure_ascii=False)

    # ---- 能力声明 ----------------------------------------------------------
    def event_map(self):
        """**单通道**：失败也走 `PostToolUse`（实测），故没有独立的失败事件。"""
        return {"on_tool_result": EV_TOOL, "on_tool_failure": None}

    def describe(self):
        return {"host": self.name, "display_name": self.display_name,
                "config_path": self.config_path(), "supported": True,
                "note": "%s 命令钩子（失败走同一通道；用户级配置在 ~/.workbuddy/settings.json）"
                        % EV_TOOL}

    # ---- 只读定位（供 doctor 使用；**只读，不写配置**）----------------------
    def config_path(self):
        """用户级设置文件（实测：WorkBuddy 桌面版读的就是这一个）。"""
        return os.path.join(os.path.expanduser("~"), ".workbuddy", "settings.json")

    def locate_hook(self):
        """在设置文件里找出**属于 Resolution 的那一条**。

        只读：只 `isfile` + 读文件；找不到就如实说找不到，**绝不代写**。
        """
        path = self.config_path()
        out = {"config_path": path, "config_exists": os.path.isfile(path),
               "entry_found": False, "script_path": None, "interpreter": None,
               "own_script": self.own_script(), "events": [], "reason": ""}
        if not out["config_exists"]:
            out["reason"] = "找不到 WorkBuddy 配置文件（%s）" % path
            return out
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception as e:                                  # noqa: BLE001
            out["reason"] = "配置文件读不出来（%s: %s）" % (type(e).__name__, path)
            return out
        for group in ((doc or {}).get("hooks") or {}).get(EV_TOOL) or []:
            for item in (group or {}).get("hooks") or []:
                if not self.is_ours(item):
                    continue
                out["entry_found"] = True
                out["events"].append(EV_TOOL)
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
        """这条配置是不是**我们的**（定位/替换/卸载都只认它自己）。

        只认"我们这份实现"：命令里既要有 `hook.py`，又要带 `resolution` 或 `adapters`
        路径特征。**同事件里的第三方 hook（别的插件）一律不认。**
        """
        cmd = str((item or {}).get("command") or "").lower()
        return "hook.py" in cmd and ("resolution" in cmd or "adapters" in cmd)

    def build_entry(self, interpreter=None):
        """属于我们的那一条（**事件组里的 command 钩子**）。

        注意：`matcher` 是**组级**字段（见 `apply_config`），不在条目里 ——
        条目只放 `type` / `command`，与另两位宿主同形。
        """
        interp = interpreter or sys.executable
        return {"type": "command", "command": "%s %s inject" % (interp, self.own_script())}

    def apply_config(self, config, mode):
        """把配置改成"有/没有我们那条"的目标状态，**其余条目一律不动**。"""
        cfg = json.loads(json.dumps(config)) if config else {}
        hooks = cfg.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        groups = hooks.get(EV_TOOL)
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
                # ★ 新建的组**显式带 `matcher: ""`**：官方文档明示空串 = 匹配所有工具，
                #   而本机 3 个真实插件在工具类事件上也都显式设了 matcher。
                #   省掉该键会留下"到底匹不匹配"的歧义 —— 显式空串把语义钉死。
                groups.append({"matcher": "", "hooks": [entry]})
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
            hooks[EV_TOOL] = groups
        else:
            hooks.pop(EV_TOOL, None)
        if hooks:
            cfg["hooks"] = hooks
        else:
            cfg.pop("hooks", None)
        return cfg, actions

    # ---- 内部 --------------------------------------------------------------
    def own_script(self):
        """这份实现的 hook.py 在哪（交给 doctor 核对"配置指向的是不是这一份安装"）。"""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py")


def _text_of(resp):
    """把任意形状的工具结果归一成**一段文本**（本适配器唯一的"理解"动作）。

    * 字符串 ⇒ 逐字返回（文件读取类工具就是这种，实测）；
    * 对象 ⇒ 取文本字段（`error` / `stdout` / `stderr`）按顺序拼接 ——
      `exitCode` / `interrupted` / `sandboxDenied` 这类标志位**不进文本**，它们不是输出；
    * 其它（数字 / 列表 / 未知结构）⇒ 紧凑 JSON 文本，**不猜语义**。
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


ADAPTER = WorkBuddyAdapter()


def emit(adapter, text):
    """宿主输出通道：包装 → 写 stdout → flush。**写失败向上抛**，由接线层按 fail-open 处理。"""
    payload = adapter.wrap_injection(text)
    if payload:
        sys.stdout.write(payload)
        sys.stdout.flush()
