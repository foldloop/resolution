"""Context 层（Step 5B）：最小 runtime metadata，绝不采集整张环境变量表。

约束（任务书 E / I）：
  - **不保存 os.environ**：只读取显式 allowlist 的键，且只保留"是否设置"这类派生信息；
  - 任何一项信息获取失败 → 该字段 None，**绝不影响 event 主链路**（永不抛错）；
  - 采集要快：版本类信息走 TTL 缓存（默认 1 小时），避免每次 hook 都起子进程。

字段：
  project_root / git_root / shell / python_version / node_version / npm_version /
  os / platform_release / cwd / collected_at / cached
"""

import json
import os
import platform
import subprocess
import sys
import time

# 明确允许读取的环境变量（只做布尔化处理，不落值）
ALLOWED_ENV_KEYS = ("VIRTUAL_ENV", "CONDA_PREFIX", "RESOLUTION_ROOT")

CACHE_TTL_SECONDS = 3600
_PROBE_TIMEOUT = 3


def _run(cmd, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=_PROBE_TIMEOUT, cwd=cwd)
        if p.returncode == 0:
            return (p.stdout or "").strip().splitlines()[0].strip() or None
    except Exception:
        return None
    return None


def _env_flags():
    """只记录 allowlist 键是否存在，不记录值（E：不保存环境变量表）。"""
    out = {}
    for k in ALLOWED_ENV_KEYS:
        try:
            out[f"{k.lower()}_set"] = bool(os.environ.get(k))
        except Exception:
            out[f"{k.lower()}_set"] = None
    return out


def _probe_static(cwd):
    return {
        "project_root": _safe(lambda: os.path.abspath(cwd)) if cwd else None,
        "git_root": _run(["git", "-C", cwd, "rev-parse", "--show-toplevel"]) if cwd else None,
        "shell": _safe(lambda: os.path.basename(os.environ.get("COMSPEC") or os.environ.get("SHELL") or "") or None),
        "python_version": _safe(lambda: sys.version.split()[0]),
        "node_version": _run(["node", "--version"]),
        "npm_version": _run(["npm", "--version"]),
        "os": _safe(lambda: platform.system()),
        "platform_release": _safe(lambda: platform.release()),
    }


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def collect_context(cwd=None, cache_path=None, use_cache=True, now=None):
    """采集 runtime metadata。任何失败都降级为 None，绝不抛错。"""
    cwd = cwd or os.getcwd()
    now = now if now is not None else time.time()

    if use_cache and cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f)
            if now - float(cached.get("_cached_at", 0)) < CACHE_TTL_SECONDS:
                data = cached.get("data") or {}
                if data.get("project_root") == os.path.abspath(cwd):
                    out = dict(data)
                    out["cached"] = True
                    out["collected_at"] = cached.get("collected_at")
                    return out
        except Exception:
            pass  # 缓存坏了就当没有，直接重采

    ctx = {}
    try:
        probe = _probe_static(cwd)
    except Exception:
        probe = {}
    for k in ("project_root", "git_root", "shell", "python_version", "node_version",
              "npm_version", "os", "platform_release"):
        ctx[k] = probe.get(k)
    try:
        ctx.update(_env_flags())
    except Exception:
        pass
    ctx["cwd"] = _safe(lambda: os.path.abspath(cwd))
    ctx["collected_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    ctx["cached"] = False

    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"_cached_at": now, "collected_at": ctx["collected_at"], "data": ctx},
                          f, ensure_ascii=False)
        except Exception:
            pass  # 缓存写入失败不影响本次上下文
    return ctx
