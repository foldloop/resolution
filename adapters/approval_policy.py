"""MCP 三档确认策略的本地持久化读写（供 mcp_server 与 serve.py 共用，纯标准库）。"""

import json
import os
import time

POLICY_FILENAME = "mcp-approval-policy.json"


def norm_project_root(path):
    """将项目根目录规范化为可比对的绝对路径。"""
    if not path:
        return ""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path).strip())))


def policy_path(data_root):
    return os.path.join(data_root, "runtime", POLICY_FILENAME)


def load_policy(data_root):
    path = policy_path(data_root)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("trusted_projects"), list):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"trusted_projects": []}


def save_policy(data_root, data):
    path = policy_path(data_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def is_trusted(data_root, project_root):
    norm_root = norm_project_root(project_root)
    if not norm_root:
        return False
    return any(
        isinstance(item, dict)
        and norm_project_root(item.get("normalized_root") or item.get("project_root")) == norm_root
        for item in load_policy(data_root).get("trusted_projects", [])
    )


def grant_project(data_root, project_root):
    norm_root = norm_project_root(project_root)
    data = load_policy(data_root)
    entries = [
        item for item in data.get("trusted_projects", [])
        if isinstance(item, dict)
        and norm_project_root(item.get("normalized_root") or item.get("project_root")) != norm_root
    ]
    entries.append({
        "project_root": project_root,
        "normalized_root": norm_root,
        "granted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    data["trusted_projects"] = entries
    save_policy(data_root, data)
    return norm_root


def revoke_project(data_root, project_root):
    norm_root = norm_project_root(project_root)
    data = load_policy(data_root)
    before = len(data.get("trusted_projects", []))
    kept = [
        item for item in data.get("trusted_projects", [])
        if isinstance(item, dict)
        and norm_project_root(item.get("normalized_root") or item.get("project_root")) != norm_root
    ]
    data["trusted_projects"] = kept
    save_policy(data_root, data)
    return before - len(kept)
