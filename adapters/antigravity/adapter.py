"""Antigravity 适配器：把 Resolution MCP 插件接入 Antigravity 并纳入统一健康检查与 Agent 管理页。"""

import json
import os
import sys

from adapters import base

_HERE = os.path.dirname(os.path.abspath(__file__))
_CODE_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_MCP_SCRIPT = os.path.join(_CODE_ROOT, "mcp_server.py")
_SERVER_KEY = "resolution-memory"


class AntigravityAdapter(base.AgentAdapter):
    """Antigravity MCP 插件适配器（~/.gemini/config/plugins/resolution/mcp_config.json）。"""

    name = "antigravity"
    display_name = "Antigravity"

    def parse(self, stdin_str, stdin_info=None):
        try:
            return json.loads(stdin_str) or {}
        except Exception:
            return {}

    def normalize(self, safe_obj):
        p = safe_obj if isinstance(safe_obj, dict) else {}
        return base.AgentEvent(
            raw=p,
            tool_name=p.get("tool_name"),
            tool_input=p.get("tool_input"),
            tool_result_text=p.get("tool_result_text") or p.get("error_text") or "",
            session_id=p.get("session_id"),
            turn_id=p.get("turn_id"),
            tool_use_id=p.get("tool_use_id"),
            host=self.name,
            cwd=p.get("cwd"),
        )

    def wrap_injection(self, text):
        return text or None

    def event_map(self):
        return {"on_tool_result": "mcp", "on_tool_failure": None}

    def describe(self):
        return {
            "host": self.name,
            "display_name": self.display_name,
            "config_path": self.config_path(),
            "supported": True,
            "note": "MCP Server 插件（resolution-memory），支持查询记忆、记录失败与三档确认修复",
        }

    def is_ours(self, item):
        if not isinstance(item, dict):
            return False
        cmd = str(item.get("command") or "").lower()
        args = " ".join(str(x) for x in (item.get("args") or [])).lower()
        return "mcp_server.py" in args or ("resolution" in cmd and "mcp_server.py" in args)

    def build_entry(self, interpreter=None):
        interp = interpreter or sys.executable
        env_root = os.environ.get("RESOLUTION_ROOT")
        if not env_root:
            try:
                venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(interp)))
                if os.path.basename(venv_dir).lower() == "venv":
                    cand = os.path.dirname(venv_dir)
                    if os.path.isfile(os.path.join(cand, "install.json")) or os.path.isfile(os.path.join(cand, "resolution.db")):
                        env_root = cand
            except Exception:
                pass
        entry = {
            "command": interp,
            "args": [_MCP_SCRIPT],
            "env": {"PYTHONUTF8": "1"},
        }
        if env_root:
            entry["env"]["RESOLUTION_ROOT"] = env_root
        return entry

    def apply_config(self, config, mode):
        cfg = json.loads(json.dumps(config)) if config else {}
        servers = cfg.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
        actions = []

        if mode == "install":
            entry = self.build_entry()
            hit_key = next((k for k, v in servers.items() if self.is_ours(v)), None)
            if hit_key and servers.get(hit_key) == entry:
                actions.append("配置已指向当前安装，无需改动")
            elif hit_key:
                servers[hit_key] = entry
                actions.append("已把旧配置升级到当前安装（路径/解释器已更新）")
            else:
                servers[_SERVER_KEY] = entry
                actions.append("已写入 Resolution MCP Server 配置")
        else:
            removed = [k for k, v in list(servers.items()) if self.is_ours(v)]
            for k in removed:
                servers.pop(k, None)
            actions.append("已移除 Resolution MCP Server 配置" if removed else "本来就没有 Resolution 的条目")

        if servers:
            cfg["mcpServers"] = servers
        else:
            cfg.pop("mcpServers", None)
        return cfg, actions

    def config_path(self):
        return os.path.join(
            os.path.expanduser("~"), ".gemini", "config", "plugins", "resolution", "mcp_config.json"
        )

    def locate_hook(self):
        path = self.config_path()
        out = {
            "config_path": path,
            "config_exists": os.path.isfile(path),
            "entry_found": False,
            "script_path": None,
            "interpreter": None,
            "own_script": _MCP_SCRIPT,
            "reason": "",
        }
        if not out["config_exists"]:
            out["reason"] = "找不到 Antigravity Resolution 插件配置（%s）" % path
            return out
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh) or {}
        except Exception as e:
            out["reason"] = "读取 Antigravity 插件配置失败（%s）" % type(e).__name__
            return out

        servers = cfg.get("mcpServers") if isinstance(cfg, dict) else None
        if not isinstance(servers, dict):
            out["reason"] = "配置里没有 mcpServers 节点"
            return out

        for srv in servers.values():
            if self.is_ours(srv):
                out["entry_found"] = True
                out["interpreter"] = srv.get("command")
                args = srv.get("args") or []
                out["script_path"] = args[0] if args else None
                return out

        out["reason"] = "配置里没有 Resolution MCP Server 条目"
        return out


ADAPTER = AntigravityAdapter()
