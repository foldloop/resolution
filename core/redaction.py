"""Redaction 层（Step 5B）：进入 SQLite / fingerprint / log 之前统一脱敏。

设计原则（任务书 A–D、G、K）：
  1. 递归覆盖 dict / list / tuple / str / 数字 / bool / None，嵌套结构不遗漏；
  2. 只删除 credential 本身，尽量保留诊断信息（异常类型、错误文本、模块名、
     命令名、路径、端口、exit/error 标识、Git 信息、运行时版本）；
  3. 4 类识别手段叠加：
     - 键名识别（API_KEY / TOKEN / SECRET / PASSWORD / ...）
     - 内联赋值识别（API_KEY=xxx、secret: "xxx"、JSON 片段）
     - credential 值格式识别（sk- / ghp_ / github_pat_ / npm_ / Bearer / AKIA...）
     - 多行材料识别（PEM private key 整块）
     - URL credential（scheme://user:password@host，保留 scheme/user/host/port/path）
  4. 异常安全：内部异常绝不带原始内容外泄（调用方负责 fail-open）。
"""

import re

REDACTED_MARK = "<REDACTED>"

# ---------------------------------------------------------------------------
# 1. 键名识别（inline key 与 dict key 共用同一套判定，避免两套标准打架）
# ---------------------------------------------------------------------------

# 强敏感词：出现在复合键尾部即视为敏感（MY_API_KEY / DB_PASSWORD / AWS_SECRET_ACCESS_KEY）；
# 裸键同样敏感。注意 pwd **不在此列**：shell 的 PWD 是工作目录，见 _WEAK_WORDS。
_STRONG_TAIL_WORDS = {
    "secret", "secrets", "password", "passwd",
    "credential", "credentials", "passphrase",
}

# 强敏感复合词：键名（去分隔符后）以这些词结尾即敏感
_STRONG_COMPOUND_TAILS = (
    "apikey", "secretkey", "accesskey", "privatekey", "signingkey", "encryptionkey",
    "clientsecret", "accesstoken", "refreshtoken", "sessiontoken", "authtoken",
    "idtoken", "bearertoken", "authkey", "apisecret",
)

# "key" 作为尾段时，前一段必须是下列限定词之一（api_key / access_key / secret_key ...）
_KEY_TAIL_QUALIFIERS = {
    "api", "access", "secret", "private", "signing", "encryption", "master",
    "client", "auth", "application", "service", "ssh", "host",
}

# 弱敏感词：值 = 裸词本身是否敏感。带前缀时必须限定词可识别。
#   token：裸 "token" 敏感；github_token 敏感；monkey_token / token_count 不敏感
#   pwd  ：裸 "PWD" **不敏感**（shell 工作目录变量）；db_pwd / mysql_pwd 敏感
_WEAK_WORDS = {"token": True, "pwd": False}
_WEAK_WORD_QUALIFIERS = {
    "api", "github", "gitlab", "gitea", "npm", "pypi", "nuget", "maven",
    "slack", "discord", "telegram", "wechat", "dingtalk", "feishu",
    "bot", "deploy", "ci", "cd", "aws", "azure", "gcp", "alibaba", "tencent",
    "oauth", "oauth2", "oidc", "sso", "jwt", "pat", "auth", "access", "refresh",
    "session", "bearer", "user", "app", "client", "service", "integration",
    "webhook", "git", "personal", "signing",
    # pwd 的限定词（数据库/服务口令场景）
    "db", "sql", "mysql", "mariadb", "postgres", "postgresql", "pg", "redis",
    "mongo", "mongodb", "database", "admin", "root", "server", "host",
    "smtp", "ftp", "ssh", "proxy", "mail",
}

# 独立敏感词：作为完整词段出现即敏感
_EXACT_WORDS = {"authorization", "auth", "cookie", "cookies", "apikey", "secretkey",
                "accesskey", "privatekey", "clientsecret"}

_KEY_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _key_parts(key):
    return [p for p in _KEY_SPLIT_RE.split(key.lower()) if p]


def is_sensitive_key(key):
    """键名是否为敏感键（inline 与 dict 共用）。

    规则（词段级匹配，禁止子串误判）：
      1. 末段是强敏感词（secret / password / credential ...）→ 敏感；
      2. 去分隔符后以强复合词结尾（apikey / accesskey / clientsecret ...）→ 敏感；
      3. 末段是 key 且前一段是限定词（api_key / access_key / secret_key ...）→ 敏感；
      4. 末段是弱敏感词：裸词按该词自身的裸词语义（token 敏感 / pwd 不敏感）；
         带前缀时须前缀为已知限定词（github_token ✓ / db_pwd ✓ / monkey_token ✗）；
      5. 任一词段是独立敏感词（authorization / cookie ...）→ 敏感。
    明确不敏感：tokenizer_name、token_count、secretary、monkey_token、keys_count、
                PWD（shell 工作目录变量）。
    """
    if not isinstance(key, str) or not key:
        return False
    parts = _key_parts(key)
    if not parts:
        return False
    joined = "".join(parts)
    last = parts[-1]

    if last in _STRONG_TAIL_WORDS:
        return True
    if joined.endswith(_STRONG_COMPOUND_TAILS):
        return True
    if last == "key" and len(parts) >= 2 and parts[-2] in _KEY_TAIL_QUALIFIERS:
        return True
    if last in _WEAK_WORDS:
        if len(parts) == 1:
            return _WEAK_WORDS[last]
        return any(p in _WEAK_WORD_QUALIFIERS for p in parts[:-1])
    if any(p in _EXACT_WORDS for p in parts):
        return True
    return False


def _marker(key):
    """生成 <REDACTED_API_KEY> 形式的标记（保留键名，便于诊断）。"""
    if not isinstance(key, str) or not key.strip():
        return REDACTED_MARK
    safe = re.sub(r"[^A-Za-z0-9]+", "_", key.strip()).strip("_").upper()
    return f"<REDACTED_{safe}>" if safe else REDACTED_MARK


# ---------------------------------------------------------------------------
# 2. 值格式识别（顺序有意义：先多行材料，再 URL，再内联，再 token 格式）
# ---------------------------------------------------------------------------

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
# M6 性能修复（ReDoS → 线性）：
#   原 `*` 无界贪婪量词在"无分隔长文本"上呈 O(n²)——每个起点贪婪吞掉 O(n) 字符再逐级
#   回溯（实测 8KB≈7s、16KB≈29s、32KB>30s，而 Hook 每次工具调用后都跑一遍脱敏）。
#   改为有界量词后每个起点最多回溯 32/64 次 → 整体 O(64n)，线性。
#   语义说明（不改变真实脱敏行为，实测 63 例等价矩阵逐项一致，见
#   tests/test_redaction.py Q9）：
#   - 真实协议名（https/postgres/mysql/ftp…，IANA 最长者远小于 32）与真实凭据键名
#     （API_KEY/DB_PASSWORD/github_token…，均 < 64）都远在边界之内，照常匹配；
#   - 仅当"名字/协议名"本身超过 64/32 字符时不再构成一次匹配——而此类输入本是
#     病态数据（基线行为也是回溯 O(n) 后整体替换为同一标记或原样返回，无安全增益）；
#   - 这不是对输出的截断：值、密码、token 的识别与替换完全不受影响。
_URL_CRED_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{0,31})://(?P<user>[^:/@\s]+):(?P<pw>[^@/\s]+)@"
)
_URL_QUERY_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|apikey|token|access[_-]?token|secret|password|passwd|pwd|sig|signature)=)([^&\s\"']+)"
)
# 内联赋值候选：任意 identifier[:=]value（**判定交给 is_sensitive_key**，
# 避免正则里用子串匹配导致 tokenizer_name / secretary / monkey_token 误判）。
# 值不能已经以 <REDACTED 开头 —— 避免把已脱敏的标记二次包裹。
# name 上界 64：见上方 _URL_CRED_RE 处的 M6 性能修复说明（O(n²) → O(64n)）。
_INLINE_KV_RE = re.compile(
    r"""(?ix)
    (?P<quote>["']?)
    (?P<name>[A-Za-z0-9_][A-Za-z0-9_\-]{0,63})
    (?P=quote)
    \s*[:=]\s*
    (?P<vquote>["']?)
    (?!<REDACTED)
    (?P<value>[^\s"',;)}{\]]+)
    """,
)
# credential 值格式。长度下限取 16，避免误伤 npm_lifecycle_event 这类普通标识
_TOKEN_FMT_RE = re.compile(
    r"\b(?:sk|ghp|gho|ghu|ghs|ghr|glpat|npm|xoxb|xoxp|xoxa|xoxr)[-_][A-Za-z0-9_\-]{16,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{16,}"
)
_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/=]{12,}")
# 命令行参数：--token xxx / --api-key=xxx（值不带键名时唯一的识别手段）
_CLI_FLAG_RE = re.compile(
    r"(?i)(--?(?:api[-_]?key|apikey|token|secret|password|passwd|pwd|credential)[=\s]\s*)(\S+)"
)

# 参与"全局值替换"的最小长度：太短的值（如 "1"）全局替换会毁掉正常文本
MIN_GLOBAL_SECRET_LEN = 6


def _is_auth_keyword(value):
    """认证方案关键字（Bearer/Basic/...）：真正的 credential 在其后，本身不算 secret。"""
    return value.strip().strip("\"'").lower() in {"bearer", "basic", "digest", "token",
                                                 "negotiate", "oauth", "apikey", "none"}


def _inline_sub(m):
    """内联赋值替换：只有键名通过 is_sensitive_key 才脱敏，否则原样返回。"""
    name = m.group("name")
    if not is_sensitive_key(name):
        return m.group(0)
    if _is_auth_keyword(m.group("value")):
        return m.group(0)  # 值只是认证方案名，真正的 token 由 BEARER 规则处理
    return f"{name}={_marker(name)}"


def _pattern_redact(text):
    """值格式级脱敏（不依赖键名）。

    顺序有意义：先处理结构性材料与认证方案（PEM / URL / Bearer），
    再处理键值对与独立 credential 格式，最后才做通用 inline 兜底。
    """
    out = _PEM_RE.sub("<REDACTED_PRIVATE_KEY>", text)
    out = _URL_CRED_RE.sub(
        lambda m: f"{m.group('scheme')}://{m.group('user')}:<REDACTED_PASSWORD>@", out)
    out = _URL_QUERY_RE.sub(lambda m: f"{m.group(1)}<REDACTED_SECRET_PARAM>", out)
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} <REDACTED_TOKEN>", out)   # 必须早于 inline
    out = _CLI_FLAG_RE.sub(lambda m: f"{m.group(1)}{_marker(m.group(1))}", out)
    out = _TOKEN_FMT_RE.sub("<REDACTED_TOKEN>", out)
    out = _AWS_ACCESS_KEY_RE.sub("<REDACTED_AWS_ACCESS_KEY>", out)
    out = _INLINE_KV_RE.sub(_inline_sub, out)                              # 兜底放最后
    return out


# ---------------------------------------------------------------------------
# 已知 secret 的"值级"清洗：同一个 secret 可能在多处出现，其中一些位置
# 没有键名也没有可识别格式（如自由文本提及、CLI 参数）。因此先从整个事件里
# 收集"已知 secret 值"，再对每一处字符串做全局值替换。
# ---------------------------------------------------------------------------

def _remember(out, key_derived, value, marker, from_key):
    """登记已知 secret 值 → 标记。

    键名派生的标记优先级最高且"先到先得"（稳定、可预测）；
    格式派生的标记只在没有键名标记时兜底。
    """
    if not value:
        return
    if from_key:
        if value not in key_derived:
            out[value] = marker
            key_derived.add(value)
    else:
        out.setdefault(value, marker)


def _collect_known_secrets(node, out, key_derived, key=None):
    """递归收集已知 secret 值（供残留清扫阶段使用）。"""
    if isinstance(node, dict):
        for k, v in node.items():
            _collect_known_secrets(v, out, key_derived, k if isinstance(k, str) else None)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _collect_known_secrets(v, out, key_derived, key)
    elif isinstance(node, str) and node:
        if is_sensitive_key(key) and node.strip():
            _remember(out, key_derived, node.strip(), _marker(key), True)
        for m in _PEM_RE.finditer(node):
            _remember(out, key_derived, m.group(0), "<REDACTED_PRIVATE_KEY>", False)
        for m in _URL_CRED_RE.finditer(node):
            _remember(out, key_derived, m.group("pw"), "<REDACTED_PASSWORD>", False)
        for m in _INLINE_KV_RE.finditer(node):
            if is_sensitive_key(m.group("name")) and not _is_auth_keyword(m.group("value")):
                _remember(out, key_derived, m.group("value"), _marker(m.group("name")), False)
        for m in _CLI_FLAG_RE.finditer(node):
            _remember(out, key_derived, m.group(2), _marker(m.group(1)), False)
        for m in _TOKEN_FMT_RE.finditer(node):
            _remember(out, key_derived, m.group(0), "<REDACTED_TOKEN>", False)
        for m in _AWS_ACCESS_KEY_RE.finditer(node):
            _remember(out, key_derived, m.group(0), "<REDACTED_AWS_ACCESS_KEY>", False)


def _apply_known_secrets(text, secrets):
    """残留清扫：把仍未脱敏的已知 secret 值替换掉（长的先替换）。"""
    if not text or not secrets:
        return text
    for value, mark in sorted(secrets.items(), key=lambda kv: -len(kv[0])):
        if len(value) >= MIN_GLOBAL_SECRET_LEN and value in text:
            text = text.replace(value, mark)
    return text


def redact_string(text, key=None):
    """对单个字符串脱敏（单遍；不跨字段做值级清洗）。"""
    if not isinstance(text, str):
        return text
    if text == "":
        return text

    if is_sensitive_key(key):
        patterned = _pattern_redact(text)
        if patterned != text:
            return patterned
        return _marker(key)

    return _pattern_redact(text)


# ---------------------------------------------------------------------------
# 3. 递归入口
# ---------------------------------------------------------------------------

def redact_value(value, key=None):
    """递归脱敏：None / str / dict / list / tuple / 数字 / bool。

    - dict：按 key 判断敏感性，递归处理 value
    - list / tuple：保持原容器类型，逐项递归
    - 数字 / bool / None：原样返回
    - 其他类型（bytes/datetime 等）：转为安全占位，绝不外泄内容
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return redact_string(value, key)
    if isinstance(value, dict):
        return {k: redact_value(v, key=k if isinstance(k, str) else None)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [redact_value(v, key=key) for v in value]
        return tuple(items) if isinstance(value, tuple) else items
    return f"<UNSUPPORTED_TYPE:{type(value).__name__}>"


def redact_event(event):
    """对整条宿主事件脱敏（dict 入 → dict 出）。

    两阶段：
      1) 收集"已知 secret 值"（键名敏感的值 / URL 密码 / PEM 块 / token 格式 / CLI 参数值）；
      2) 逐节点做**位置感知脱敏**（键名/格式规则各自给出恰当标记），
         再对每处字符串做**残留清扫**（把同一 secret 在无键名位置的残余替换掉，
         例如自由文本提及）。
    """
    if not isinstance(event, dict):
        return {REDACTED_MARK: "non-dict event"}
    secrets, key_derived = {}, set()
    _collect_known_secrets(event, secrets, key_derived)
    return _redact_node(event, None, secrets)


def _redact_node(node, key, secrets):
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, (int, float)):
        return node
    if isinstance(node, str):
        # 位置感知优先（API_KEY 位置就写 API_KEY 的标记），再清扫无键名位置的残余
        return _apply_known_secrets(redact_string(node, key), secrets)
    if isinstance(node, dict):
        return {k: _redact_node(v, k if isinstance(k, str) else None, secrets)
                for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        items = [_redact_node(v, key, secrets) for v in node]
        return tuple(items) if isinstance(node, tuple) else items
    return f"<UNSUPPORTED_TYPE:{type(node).__name__}>"


def contains_secret(text, secret):
    """泄漏检测辅助（测试用）：判断文本是否仍包含指定 secret。"""
    return isinstance(text, str) and secret in text
