"""输入 / 落库 / 日志的体积上限（M7 Step 2）。

**它只决定"存多少、读多少"，不决定"判不判、允不允许"** ——
本模块里的任何常量都不得进入 `core/decision.py`、matcher 或 `selection_rank`。

为什么必须有（Step 2 实测，`tools/repro_input_bounds.py`）：

  stdin 8.39 MB → Hook 端到端 **135.67 s**，其中 **99.6% 是 `redact_event`**
  （对每个字符串跑 6 组正则，正则常数成本 ≈ **16 s/MB**）；
  一次 4.19 MB 事件让 `events` 表 **+8.4 MB（输入的 2.00 倍，同一段填充存 3 份）**；
  `runtime/hook.log` 与 `runtime/injected-state.jsonl` **永不轮转**，且每次读取都全量扫描。

三条上限的分工：

  `MAX_STDIN_BYTES`   单次 Hook 从 stdin **最多读多少字节**（内存护栏）。
                      读超了**不抛错、不阻塞**：如实用尽余量计数后丢弃，并留一行
                      `stage=input_truncated` 的日志。
  `MAX_STORED_BYTES`  单条事件**落库**的总量预算（跨列合计）。
                      单个文本列最多 `MAX_STORED_BYTES // MAX_FIELD_SHARES`。
  `MAX_LOG_BYTES`     `runtime/` 下 append-only 文件的体积上限；超了只保留**最近**的完整行。

超限时的取舍（刻意选择，如实说明）：

  * **截断而非拒绝**：Hook 是 fail-open 的，拒绝等于丢事件；截断后事件仍可被检索。
  * **头尾都留**（默认头 60% / 尾 40%）：命令在头部、异常行在尾部（Python traceback
    的异常在最后、Node stack 的错误在最前），只留一半会丢掉可诊断信息。
  * **计数如实**：`info["original_bytes"]` 永远等于**原始**字节数（读超的部分会被
    读掉只为了计数），落库后仍可从 `events.stdin_bytes` 查到"曾经有多大"。
"""

import os

#: 单次 Hook 从 stdin 最多读多少字节。超出的部分被读掉但**只用于计数**。
MAX_STDIN_BYTES = 8 * 1024 * 1024

#: 单条事件落库的总量预算（`raw` + `tool_input` + `tool_response` 等文本列合计）。
#:
#: **256 KB 是算出来的，不是拍的**：实测 `redact_event` 的成本 ≈ **18 ms/KB 字符串**
#: （对每个字符串跑 6 组正则），而"输入 2 MB ⇒ 端到端 ≤ 6 s"是本项目的验收上界。
#:   单字段 32 KB → 三个文本列合计 ≈ 131 KB（`raw` 里含 tool_input/tool_response 全文，
#:   所以实测落盘约为单字段上限的 4 倍）⇒ 脱敏 ≈ 1.0 s，加冷启动 0.96 s + 落库 0.3 s
#:   ≈ **2.4 s**，对 6 s 上界有 2.5 倍余量。
#:   32 KB/字段 ≈ 200 行文本：命令在头部、异常行在尾部，头尾都留 ⇒ 足够定位问题
#:   （指纹本来就只用异常类名 / 错误码这类稳定标识，不用全文）。
MAX_STORED_BYTES = 256 * 1024

#: `runtime/` 下 append-only 文件（`hook.log` / `injected-state.jsonl`）的体积上限。
MAX_LOG_BYTES = 4 * 1024 * 1024

#: 单个文本列最多占 `MAX_STORED_BYTES` 的几份（其余留给其它列与元数据）。
MAX_FIELD_SHARES = 8

#: 派生：单个文本列的夹紧上限（128 KB）。
MAX_FIELD_BYTES = MAX_STORED_BYTES // MAX_FIELD_SHARES

#: 截断标记（**必须自带原始字节数**：截断后的文本不再是可信的原始证据）。
MARKER_TEMPLATE = "\n…[resolution 已截断：原始 %d 字节，保留 %d 字节]…\n"

#: 头部保留比例（其余给尾部）。
HEAD_SHARE = 0.6

_MAX_DEPTH = 32


def nbytes(text):
    """文本的 UTF-8 字节数（None → 0，非字符串 → 0）。"""
    if not isinstance(text, str):
        return 0
    return len(text.encode("utf-8", errors="replace"))


def _info(original_bytes, truncated, limit):
    return {"original_bytes": int(original_bytes),
            "truncated": bool(truncated),
            "limit": int(limit)}


def _resolve(limit, default):
    """上限取值：`None` → 默认值；非正数 → 默认值（**0 不表示"不读"**）。"""
    if limit is None:
        return int(default)
    try:
        v = int(limit)
    except (TypeError, ValueError):
        return int(default)
    return v if v > 0 else int(default)


def head_tail(text, limit, original_bytes=None):
    """把 `text` 夹紧到不超过 `limit` 字节：**头 + 标记 + 尾**。

    返回 `(新文本, 是否截断)`。未超限时**逐字节原样返回**。
    """
    limit = _resolve(limit, MAX_FIELD_BYTES)
    if not isinstance(text, str) or not text:
        return text, False
    data = text.encode("utf-8", errors="replace")
    if len(data) <= limit:
        return text, False
    original = len(data) if original_bytes is None else int(original_bytes)
    marker = (MARKER_TEMPLATE % (original, limit)).encode("utf-8")
    if len(marker) >= limit:
        return marker[:limit].decode("utf-8", "ignore"), True
    room = limit - len(marker)
    head_n = int(room * HEAD_SHARE)
    tail_n = room - head_n
    head = data[:head_n]
    tail = data[-tail_n:] if tail_n > 0 else b""
    out = (head + marker + tail)[:limit]
    return out.decode("utf-8", errors="replace"), True


def clamp_stdin(text, limit=None):
    """单条文本的夹紧 → `(text, info)`。

    `info = {"original_bytes", "truncated", "limit"}`：
    `original_bytes` 永远是**原始**字节数（截断后仍可如实回答"原来多大"）。
    """
    limit = _resolve(limit, MAX_STDIN_BYTES)
    if not isinstance(text, str):
        return "", _info(0, False, limit)
    original = nbytes(text)
    out, truncated = head_tail(text, limit, original_bytes=original)
    return out, _info(original, truncated, limit)


def read_stdin_bounded(stream, limit=None):
    """从 `stream` 最多读 `limit` 字节 → `(text, info)`。

    **读超的部分会被读掉但只用于计数**（读取本身很便宜，贵的是后续对大文本跑正则）。
    任何异常都 fail-open：返回 `("", info(read_error=True))`，绝不阻塞调用方。
    """
    limit = _resolve(limit, MAX_STDIN_BYTES)
    try:
        chunk = stream.read(limit + 1)
    except Exception:
        return "", dict(_info(0, False, limit), read_error=True)
    if chunk is None:
        chunk = ""
    if isinstance(chunk, (bytes, bytearray)):
        chunk = bytes(chunk).decode("utf-8", errors="replace")
    original = nbytes(chunk)
    if original > limit:
        try:
            while True:
                more = stream.read(1 << 20)
                if not more:
                    break
                if isinstance(more, (bytes, bytearray)):
                    more = bytes(more).decode("utf-8", errors="replace")
                original += nbytes(more)
        except Exception:
            pass
        kept = chunk.encode("utf-8", errors="replace")[:limit]
        return kept.decode("utf-8", errors="ignore"), _info(original, True, limit)
    return chunk, _info(original, False, limit)


def clamp_event_fields(node, limit=None, _depth=0, _stats=None):
    """递归夹紧事件结构里的**所有字符串** → `(新结构, stats)`。

    这是**真正给成本上闸**的那一步：`json.loads` 几 MB 只要几十毫秒，而
    `redact_event` 要对每个字符串跑 6 组正则（≈16 s/MB）。先夹紧再脱敏，
    才能把 Hook 的耗时与输入规模**解耦**。

    `stats = {"clamped_fields", "original_bytes", "kept_bytes"}`。
    """
    limit = _resolve(limit, MAX_FIELD_BYTES)
    if _stats is None:
        _stats = {"clamped_fields": 0, "original_bytes": 0, "kept_bytes": 0}
    if _depth > _MAX_DEPTH:
        return node, _stats
    if isinstance(node, str):
        original = nbytes(node)
        out, truncated = head_tail(node, limit, original_bytes=original)
        _stats["original_bytes"] += original
        _stats["kept_bytes"] += nbytes(out)
        if truncated:
            _stats["clamped_fields"] += 1
        return out, _stats
    if isinstance(node, list):
        return ([clamp_event_fields(v, limit, _depth + 1, _stats)[0] for v in node], _stats)
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            out[k] = clamp_event_fields(v, limit, _depth + 1, _stats)[0]
        return out, _stats
    return node, _stats


def read_tail_lines(path, max_bytes=None, encoding="utf-8"):
    """只读文件**末尾**不超过 `max_bytes` 字节，逐行产出（丢弃被切断的首行）。

    读取侧的有界读法：append-only 文件里**越新的行越重要**，所以取尾部。
    文件不存在 / 读失败 → 产出空（调用方按"没有数据"处理）。
    """
    limit = _resolve(max_bytes, MAX_LOG_BYTES)
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    try:
        with open(path, "rb") as fh:
            if limit and size > limit:
                fh.seek(size - limit)
                blob = fh.read(limit)
                nl = blob.find(b"\n")           # 丢掉被切断的首行
                if nl >= 0:
                    blob = blob[nl + 1:]
            else:
                blob = fh.read()
    except OSError:
        return
    for line in blob.decode(encoding, errors="replace").splitlines():
        yield line


def cap_file(path, limit=None):
    """把 append-only 文件保持在 `limit` 字节内：超了**只保留最近的完整行**。

    返回是否发生了截断。任何异常都吞掉（调用方是 fail-open 的日志路径）。
    """
    limit = _resolve(limit, MAX_LOG_BYTES)
    try:
        if os.path.getsize(path) <= limit:
            return False
        with open(path, "rb") as fh:
            fh.seek(-limit, os.SEEK_END)
            tail = fh.read(limit)
        nl = tail.find(b"\n")
        if nl >= 0:
            tail = tail[nl + 1:]
        with open(path, "wb") as fh:
            fh.write(tail)
        return True
    except Exception:
        return False
