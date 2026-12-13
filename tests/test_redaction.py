#!/usr/bin/env python3
"""Step 5B 测试（一）：Redaction 单元测试（A–D、F、G、K）。

覆盖：递归处理、URL credential、token 格式、PEM 多行材料、
      诊断保真度、fingerprint 不变量、异常安全。
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.redaction import (  # noqa: E402
    is_sensitive_key, redact_string, redact_value, redact_event, REDACTED_MARK,
)
from core.fingerprint import analyze  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


SECRET = "SECRET123"

# ============================================================ A. 输入类型与递归
check("A1 None 原样", redact_value(None) is None)
check("A2 bool 原样", redact_value(True) is True and redact_value(False) is False)
check("A3 数字原样", redact_value(42) == 42 and redact_value(3.14) == 3.14)
check("A4 普通字符串原样", redact_value("hello world") == "hello world")

nested = {
    "command": "deploy.sh",
    "env": {"API_KEY": SECRET, "HOST": "example.com"},
    "layers": [
        {"deep": {"token": "abc"}},
        [{"password": "p@ss"}],
        ("tuple_item", {"SECRET": "s"}),
    ],
    "count": 3,
    "flag": True,
    "nothing": None,
}
red = redact_value(nested)
check("A5 嵌套 dict 的 secret 被脱敏",
      red["env"]["API_KEY"] == "<REDACTED_API_KEY>" and red["env"]["HOST"] == "example.com",
      f"got {red['env']}")
check("A6 深层嵌套（dict→list→dict→list）不漏",
      red["layers"][0]["deep"]["token"] == "<REDACTED_TOKEN>"
      and red["layers"][1][0]["password"] == "<REDACTED_PASSWORD>"
      and red["layers"][2][1]["SECRET"] == "<REDACTED_SECRET>",
      f"got {red['layers']}")
check("A7 非敏感字段与非字符串类型保持不变",
      red["command"] == "deploy.sh" and red["count"] == 3 and red["flag"] is True
      and red["nothing"] is None)
check("A8 容器类型保持（list 仍 list、tuple 仍 tuple）",
      isinstance(red["layers"], list) and isinstance(red["layers"][2], tuple))
check("A9 secret 不出现在序列化结果里", SECRET not in json.dumps(red, ensure_ascii=False))

check("A10 键名识别：区分敏感与非敏感",
      is_sensitive_key("API_KEY") and is_sensitive_key("GITHUB_TOKEN")
      and is_sensitive_key("aws_secret_access_key") and is_sensitive_key("DB_PASSWORD")
      and not is_sensitive_key("HOST") and not is_sensitive_key("command")
      and not is_sensitive_key("tokenizer_name") and not is_sensitive_key("keys_count"),
      f"tokenizer_name={is_sensitive_key('tokenizer_name')}")

# ============================================================ B. URL credential
urls = {
    "https": "https://alice:s3cr3t@example.com:8443/api/v1/items?x=1",
    "postgres": "postgres://dbuser:pgpass@db.internal:5432/mydb",
    "mysql": "mysql://root:rootpw@127.0.0.1:3306/app",
}
ru = {k: redact_string(v) for k, v in urls.items()}
check("B1 https URL 密码脱敏且保留 scheme/user/host/port/path",
      ru["https"] == "https://alice:<REDACTED_PASSWORD>@example.com:8443/api/v1/items?x=1", f"got {ru['https']}")
check("B2 postgres URL 密码脱敏，保留 host/port/db",
      ru["postgres"] == "postgres://dbuser:<REDACTED_PASSWORD>@db.internal:5432/mydb", f"got {ru['postgres']}")
check("B3 mysql URL 密码脱敏", "<REDACTED_PASSWORD>" in ru["mysql"] and "rootpw" not in ru["mysql"])
check("B4 URL 密码未泄漏", all(p not in json.dumps(ru) for p in ("s3cr3t", "pgpass", "rootpw")))
check("B5 非 credential URL 不被粗暴替换（无密码则原样保留）",
      redact_string("https://example.com/health") == "https://example.com/health")
check("B6 URL query 中的 token 参数被脱敏",
      "token=<REDACTED_SECRET_PARAM>" in redact_string("https://x.com/a?token=abc123def456&page=2")
      and "abc123def456" not in redact_string("https://x.com/a?token=abc123def456&page=2"))

# ============================================================ C. 常见 token 格式
TOKENS = [
    ("sk-", "sk-abcdefghijklmnopqrstuvwxyz012345"),
    ("ghp_", "ghp_0123456789abcdefghijklmnopqrstuvwx"),
    ("github_pat_", "github_pat_11ABCDEFG0abcdefghijklmnop"),
    ("npm_", "npm_0123456789abcdefghijklmnopqrstuvwx"),
]
for label, tok in TOKENS:
    out = redact_string(f"using credential {tok} to auth")
    check(f"C.{label} 值格式被识别", tok not in out and "<REDACTED_TOKEN>" in out, f"got {out}")

b = redact_string("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig")
check("C.Bearer 被脱敏且保留 Bearer 字样", "Bearer <REDACTED_TOKEN>" in b and "eyJhbGci" not in b, f"got {b}")

aws_a = redact_string("aws_access_key_id=AKIAIOSFODNN7EXAMPLE")
check("C.AWS access key 被脱敏（含键名形式）",
      "AKIAIOSFODNN7EXAMPLE" not in aws_a and "REDACTED" in aws_a, f"got {aws_a}")
aws_s = redact_value({"AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"})
check("C.AWS secret key（键名识别）被脱敏",
      aws_s["AWS_SECRET_ACCESS_KEY"] == "<REDACTED_AWS_SECRET_ACCESS_KEY>", f"got {aws_s}")

check("C.误伤控制：普通文本与普通标识不受影响",
      redact_string("npm_lifecycle_event=build") != "" and
      "npm_lifecycle_event" in redact_string("npm_lifecycle_event=build") and
      redact_string("ModuleNotFoundError: No module named 'requests'")
      == "ModuleNotFoundError: No module named 'requests'" and
      redact_string("EADDRINUSE: address already in use :::3000")
      == "EADDRINUSE: address already in use :::3000")
check("C.误伤控制：普通 key=value 不脱敏",
      redact_string("code=EADDRINUSE port=3000 host=localhost") == "code=EADDRINUSE port=3000 host=localhost")

# ============================================================ D. 多行敏感材料
for label, header in (
    ("PRIVATE KEY", "-----BEGIN PRIVATE KEY-----"),
    ("RSA PRIVATE KEY", "-----BEGIN RSA PRIVATE KEY-----"),
    ("EC PRIVATE KEY", "-----BEGIN EC PRIVATE KEY-----"),
    ("OPENSSH PRIVATE KEY", "-----BEGIN OPENSSH PRIVATE KEY-----"),
):
    body = "\n".join([header, "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ" + "A" * 40,
                      "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ" + "B" * 30,
                      "-----END " + label + "-----"])
    out = redact_string(f"loaded key:\n{body}\nthen continued")
    check(f"D.{label} 整块替换为 <REDACTED_PRIVATE_KEY>",
          out == "loaded key:\n<REDACTED_PRIVATE_KEY>\nthen continued", f"got {out!r}")
    check(f"D.{label} 中间内容未残留", "MIIEvQIBADAN" not in out and "b3BlbnNzaC1r" not in out)

pem_in_dict = redact_value({"private_key": "-----BEGIN RSA PRIVATE KEY-----\nQQQQ\n-----END RSA PRIVATE KEY-----"})
check("D.PEM 在嵌套结构中同样被整块替换（保留 PEM 语义标记）",
      pem_in_dict["private_key"] == "<REDACTED_PRIVATE_KEY>", f"got {pem_in_dict}")
check("D.PEM 无残留", "QQQQ" not in json.dumps(pem_in_dict))
check("D.无结构的裸 secret（含多行）整体替换为键名标记",
      redact_value({"api_key": "AAAABBBBCCCC\nDDDDEEEE"})["api_key"] == "<REDACTED_API_KEY>")

# ============================================================ G. 诊断信息保真度
g = redact_string("ModuleNotFoundError: No module named 'requests'\nAPI_KEY=SECRET123")
check("G1 异常类型与错误文本保留",
      "ModuleNotFoundError: No module named 'requests'" in g, f"got {g!r}")
check("G2 键名保留、值被替换为标记",
      "API_KEY=<REDACTED_API_KEY>" in g and SECRET not in g, f"got {g!r}")
check("G3 不是整体 <REDACTED> 粗暴替换", g != REDACTED_MARK and len(g) > 40)

diag = ("fatal: CONFLICT (content): Merge conflict in src/app.py\n"
        "ERROR: EADDRINUSE: address already in use :::8080\n"
        "code=EADDRINUSE exit_code=1 port=8080\n"
        "CommandNotFoundException: this-command-does-not-exist\n"
        "gh: Not Found (HTTP 404) token=ghp_0123456789abcdefghijklmnopqrstuvwx\n"
        "node v22.22.2 / npm 10.9.0")
d = redact_string(diag)
kept = ["fatal: CONFLICT", "src/app.py", "EADDRINUSE", "::8080", "exit_code=1", "port=8080",
        "CommandNotFoundException", "this-command-does-not-exist", "HTTP 404",
        "node v22.22.2", "npm 10.9.0"]
check("G4 Git/端口/exit/命令名/版本等诊断信息全部保留",
      all(k in d for k in kept), f"missing={[k for k in kept if k not in d]}")
check("G5 同段文本中的 token 仍被脱敏",
      "ghp_0123456789abcdefghijklmnopqrstuvwx" not in d)

# ============================================================ F. Fingerprint 不变量
CASE1 = "ModuleNotFoundError: No module named 'requests'\nsecret=A"
CASE2 = "ModuleNotFoundError: No module named 'requests'\nsecret=B"
r1, r2 = redact_string(CASE1), redact_string(CASE2)
f1 = analyze("Bash", {"command": "python app.py"}, CASE1)["inference"]
f2 = analyze("Bash", {"command": "python app.py"}, CASE2)["inference"]
fr1 = analyze("Bash", {"command": "python app.py"}, r1)["inference"]
fr2 = analyze("Bash", {"command": "python app.py"}, r2)["inference"]
check("F1 不同 secret 的真实故障 → 脱敏后文本一致", r1 == r2, f"{r1!r} vs {r2!r}")
check("F2 不同 secret → 相同 fingerprint",
      fr1["fingerprint"] == fr2["fingerprint"] and fr1["fingerprint"] == f1["fingerprint"],
      f"{fr1['fingerprint']} vs {fr2['fingerprint']}")
check("F3 脱敏不改变真实故障的判定",
      fr1["is_failure"] == f1["is_failure"] == True and fr1["failure_type"] == "PYTHON_DEP")

# Case 3：真实样本语料上，脱敏前后的 fingerprint 必须逐条一致
# （golden fixture 只存期望输出，输入语料在 real_failures.jsonl）
real_path = os.path.join(CODE_ROOT, "tests", "fixtures", "real_failures.jsonl")
samples = []
if os.path.exists(real_path):
    for line in open(real_path, encoding="utf-8"):
        line = line.strip()
        if line:
            try:
                samples.append(json.loads(line))
            except Exception:
                pass
diffs = []
for s in samples:
    tn = s.get("tool_name") or "Bash"
    tin = s.get("tool_input") or {}
    tr = s.get("tool_response") or ""
    before = analyze(tn, tin, tr)["inference"]
    after = analyze(tn, redact_value(tin), redact_string(tr))["inference"]
    if (before["fingerprint"], before["failure_type"], before["is_failure"]) != \
       (after["fingerprint"], after["failure_type"], after["is_failure"]):
        diffs.append((before["fingerprint"], after["fingerprint"]))
check(f"F4 {len(samples)} 条真实语料：脱敏前后 fingerprint/failure_type/is_failure 完全一致",
      bool(samples) and not diffs, f"差异: {diffs}")

# 同一份语料再验证一遍：逐条 redact 后与 raw 文本等值（未含 secret 的样本不应被改动）
untouched = [s["sample_ref"] for s in []]
changed = 0
for s in samples:
    tr = s.get("tool_response") or ""
    if redact_string(tr) != tr:
        changed += 1
        untouched.append((tr[:40], redact_string(tr)[:40]))
check("F5 真实语料不含 secret 时脱敏保持原文（零误伤）", changed == 0, f"被改动: {untouched[:2]}")

# ============================================================ K. 异常安全
class Boom:
    def __str__(self):
        raise RuntimeError("boom")


try:
    redact_value({"weird": Boom()})
    k1 = True
except Exception:
    k1 = False
check("K1 不支持的输入类型不抛异常（转为安全占位）", k1)

check("K2 非 dict 输入不抛异常", isinstance(redact_event(["not", "a", "dict"]), dict))
check("K3 占位符不含原始内容", "Boom" in json.dumps(redact_value({"weird": Boom()})))

big = {"a": [1] * 1000, "s": "x" * 10000}
ok_k = False
try:
    redact_value(big)
    ok_k = True
except Exception:
    pass
check("K4 大对象递归不抛异常", ok_k)

# ============================================================ P. inline key false-positive
# 必须脱敏
MUST_REDACT = [
    ("API_KEY", "API_KEY=value123456"),
    ("MY_API_KEY", "MY_API_KEY=value123456"),
    ("GITHUB_TOKEN", "GITHUB_TOKEN=value123456"),
    ("DB_PASSWORD", "DB_PASSWORD=value123456"),
    ("AWS_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY=value123456"),
]
for name, sample in MUST_REDACT:
    out = redact_string(sample)
    check(f"P1 inline 必须脱敏：{name}", "value123456" not in out and "<REDACTED_" in out, f"got {out!r}")
    check(f"P1b 键名保留：{name}", name in out, f"got {out!r}")

# 不应脱敏（false-positive）
MUST_NOT_REDACT = [
    "tokenizer_name=build",
    "token_count=3",
    "secretary=alice",
    "monkey_token=abc",
    "keys_count=7",
]
for sample in MUST_NOT_REDACT:
    out = redact_string(sample)
    check(f"P2 inline 不应脱敏：{sample}", out == sample, f"got {out!r}")

# 与 is_sensitive_key 判定一致（单一标准，不允许两套规则打架）
AGREE = [n for n, _ in MUST_REDACT] + [s.split("=")[0] for s in MUST_NOT_REDACT]
mismatch = [(n, is_sensitive_key(n), redact_string(f"{n}=v") != f"{n}=v") for n in AGREE
            if is_sensitive_key(n) != (redact_string(f"{n}=v") != f"{n}=v")]
check("P3 inline 判定与 is_sensitive_key 完全一致", not mismatch, f"不一致: {mismatch}")
check("P3b dict 键名同样遵循新规则",
      is_sensitive_key("tokenizer_name") is False and is_sensitive_key("token_count") is False
      and is_sensitive_key("secretary") is False and is_sensitive_key("monkey_token") is False
      and is_sensitive_key("keys_count") is False
      and all(is_sensitive_key(n) for n in ("API_KEY", "MY_API_KEY", "GITHUB_TOKEN",
                                            "DB_PASSWORD", "AWS_SECRET_ACCESS_KEY")))

# 混合文本：只动敏感项，不误伤相邻内容
mixed = "tokenizer_name=build API_KEY=SECRET123 token_count=3"
mo = redact_string(mixed)
check("P4 混合文本只脱敏敏感项",
      mo == "tokenizer_name=build API_KEY=<REDACTED_API_KEY> token_count=3", f"got {mo!r}")

# 嵌套结构中的键名判定同样收严
nested_fp = redact_value({
    "monkey_token": "abc", "token_count": 3, "secretary": "alice", "tokenizer_name": "build",
    "MY_API_KEY": SECRET, "env": [{"GITHUB_TOKEN": "xyz789"}],
})
check("P5 嵌套 dict/list：非敏感键不动",
      nested_fp["monkey_token"] == "abc" and nested_fp["token_count"] == 3
      and nested_fp["secretary"] == "alice" and nested_fp["tokenizer_name"] == "build",
      f"got {nested_fp}")
check("P5b 嵌套 dict/list：敏感键仍脱敏",
      nested_fp["MY_API_KEY"] == "<REDACTED_MY_API_KEY>"
      and nested_fp["env"][0]["GITHUB_TOKEN"] == "<REDACTED_GITHUB_TOKEN>")

# 结构化事件路径（redact_event）也不误伤
ev_fp = redact_event({"tool_input": {"command": "python -m tokenizer_name=build"},
                      "tool_response": "secretary: alice\ntoken_count=3\nAPI_KEY=SECRET123"})
check("P5c redact_event 路径不误伤且仍脱敏",
      "secretary: alice" in ev_fp["tool_response"] and "token_count=3" in ev_fp["tool_response"]
      and SECRET not in json.dumps(ev_fp, ensure_ascii=False)
      and "<REDACTED_API_KEY>" in ev_fp["tool_response"],
      f"got {ev_fp['tool_response']!r}")

# 回归：CLI flag / URL / PEM / token 格式不受本次修改影响
check("P6 CLI flag 仍脱敏", "value123456" not in redact_string("deploy --token value123456"))
check("P7 URL credential 仍脱敏", "pw123456" not in redact_string("https://u:pw123456@h.com/x"))
check("P8 token 格式仍脱敏",
      "ghp_0123456789abcdefghijklmnopqrstuvwx" not in
      redact_string("t ghp_0123456789abcdefghijklmnopqrstuvwx"))

# P9 回归防护：Authorization: Bearer <JWT> —— 认证方案关键字不能被 inline 吃掉，
#    否则后面的 JWT 会逃逸（本次修改途中实测到的回归）
jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
p9 = redact_string(f"Authorization: Bearer {jwt}")
check("P9 Authorization 头：JWT 被脱敏", jwt not in p9, f"got {p9!r}")
check("P9b Authorization 头：保留可读结构",
      p9.startswith("Authorization") and "Bearer" in p9 and "<REDACTED_TOKEN>" in p9, f"got {p9!r}")
check("P9c 认证方案关键字不被登记为 secret（不污染残留清扫）",
      redact_event({"tool_input": {"command": "curl -H 'Authorization: Bearer abc'"}})["tool_input"]
      ["command"].count("Bearer") == 1)

# ============================================================ Q. PWD 规则（Step 5B-R1）
# Q1 PWD 裸键非敏感
check("Q1 PWD 裸键非敏感（inline 原样保留）", redact_string("PWD=/c/Users/dev/project") == "PWD=/c/Users/dev/project",
      f"got {redact_string('PWD=/c/Users/dev/project')!r}")
check("Q1b is_sensitive_key('PWD') 为 False", is_sensitive_key("PWD") is False)
check("Q1c dict 键 PWD 不脱敏",
      redact_value({"PWD": "/c/Users/dev/project"})["PWD"] == "/c/Users/dev/project")

# Q2 复合 pwd 字段仍必须脱敏
for name, sample in (("DB_PWD", "DB_PWD=hunter2secret"),
                     ("MYSQL_PWD", "MYSQL_PWD=hunter2secret"),
                     ("POSTGRES_PWD", "POSTGRES_PWD=hunter2secret")):
    out = redact_string(sample)
    check(f"Q2 inline 必须脱敏：{name}", "hunter2secret" not in out and name in out and "<REDACTED_" in out,
          f"got {out!r}")
    check(f"Q2b is_sensitive_key('{name}') 为 True", is_sensitive_key(name) is True)
check("Q2c dict 键 DB_PWD 脱敏",
      redact_value({"DB_PWD": "hunter2secret"})["DB_PWD"] == "<REDACTED_DB_PWD>")

# Q3 password 系列保持敏感（裸键与复合键都敏感）
check("Q3 PASSWORD 裸键敏感", is_sensitive_key("PASSWORD") is True
      and "s3cretvalue" not in redact_string("PASSWORD=s3cretvalue"))
check("Q3b DB_PASSWORD 敏感", is_sensitive_key("DB_PASSWORD") is True
      and "s3cretvalue" not in redact_string("DB_PASSWORD=s3cretvalue"))
check("Q3c passwd / credential / secret 规则保持",
      all(is_sensitive_key(k) for k in ("PASSWD", "CREDENTIAL", "CLIENT_SECRET", "api_secret")))

# Q4 既有 false-positive 修复不回归
check("Q4 既有非敏感键仍不误伤",
      all(redact_string(s) == s for s in ("tokenizer_name=build", "token_count=3",
                                          "secretary=alice", "monkey_token=abc", "keys_count=7")),
      f"got {[redact_string(s) for s in ('tokenizer_name=build','token_count=3','secretary=alice','monkey_token=abc')]}")

# Q5 GITHUB_TOKEN 仍敏感
check("Q5 GITHUB_TOKEN 敏感", is_sensitive_key("GITHUB_TOKEN") is True
      and "tokval12345" not in redact_string("GITHUB_TOKEN=tokval12345"))

# Q6 已修规则不回归：Bearer/JWT、PEM、URL credential
qjwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.c2ln"
q6a = redact_string(f"Authorization: Bearer {qjwt}")
check("Q6a Bearer/JWT 不回归", qjwt not in q6a and "<REDACTED_TOKEN>" in q6a, f"got {q6a!r}")
q6b = redact_string("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAABBBB\n-----END OPENSSH PRIVATE KEY-----")
check("Q6b PEM 不回归", q6b == "<REDACTED_PRIVATE_KEY>", f"got {q6b!r}")
q6c = redact_string("postgres://u:pw987654@h:5432/db")
check("Q6c URL credential 不回归", "pw987654" not in q6c and "postgres://u:" in q6c, f"got {q6c!r}")
q6d = redact_string("deploy --token tok99887766")
check("Q6d CLI flag 不回归", "tok99887766" not in q6d and "deploy --token" in q6d, f"got {q6d!r}")

# Q7 一致性：is_sensitive_key 与 inline 行为对全部用例一致
Q_NAMES = ["PWD", "DB_PWD", "MYSQL_PWD", "POSTGRES_PWD", "PASSWORD", "DB_PASSWORD",
           "monkey_token", "GITHUB_TOKEN", "tokenizer_name", "token_count", "secretary"]
q_mismatch = [(n, is_sensitive_key(n), redact_string(f"{n}=v") != f"{n}=v") for n in Q_NAMES
              if is_sensitive_key(n) != (redact_string(f"{n}=v") != f"{n}=v")]
check("Q7 判定一致性（11 个名字）", not q_mismatch, f"不一致: {q_mismatch}")

# Q8 shell 场景保真度：PWD 与 PATH 类 shell 变量保留，真实口令仍脱敏
shell_ev = redact_event({"tool_input": {"command": "cd /app && PWD=/app DB_PWD=topsecret99 npm test"},
                         "tool_response": "PWD=/app\nDB_PWD=topsecret99\nok"})
check("Q8 shell 事件：PWD 保留、DB_PWD 脱敏",
      "PWD=/app" in shell_ev["tool_input"]["command"] and "topsecret99" not in json.dumps(shell_ev)
      and "<REDACTED_DB_PWD>" in shell_ev["tool_input"]["command"],
      f"got {shell_ev['tool_input']['command']!r}")

# ===========================================================================
# Q9 性能不变量：脱敏必须是线性的（Hook 跑在**每一次**工具调用之后）
# ===========================================================================
# 实测动机（M6 Part 11）：`tool_response` 是一段无分隔的长文本时，`redact_string`
# 曾呈 O(n²)：8 KB ≈ 7 s、16 KB ≈ 29 s、32 KB > 30 s。Hook 会因此**阻塞 Agent**。
# 判据设计（不依赖单点绝对耗时，避免机器快慢造成假阳/假阴）：
#   1) hard timeout   —— 病态输入在子进程里跑，超时即 FAIL（修复前会在这里爆）；
#   2) 规模增长判据   —— 2/4/8/16 KB 逐级计时，16KB/8KB 的耗时比不得超过 3
#                        （线性 ≈ 2，二次 ≈ 4）；
#   3) 宽松绝对上限   —— 8KB < 2s、16KB < 4s（仅作兜底；正常实现是毫秒级）；
#   4) 语义不变       —— 性能修复不得放宽脱敏：所有含真实 secret 的病态输入
#                        仍必须被脱敏；不含 secret 的病态输入必须原样返回。
import subprocess  # noqa: E402

HARD_TIMEOUT = 15.0  # 单次子进程 hard timeout（秒）；修复前 16KB 病态输入会撞 here

# 子进程计时器：stdin 喂 blob，stdout 回 "耗时\t输出长度\t是否与输入相同"
_TIMING_CHILD = (
    "import sys, time\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from core.redaction import redact_string\n"
    "data = sys.stdin.buffer.read().decode('utf-8', 'replace')\n"
    "t0 = time.time()\n"
    "out = redact_string(data)\n"
    "dt = time.time() - t0\n"
    "sys.stdout.write('%r\\t%d\\t%d' % (dt, len(out), 1 if out == data else 0))\n"
)

# 子进程 redact_event 计时器（Hook 的真实入口是事件级，不是字符串级）
_EVENT_CHILD = (
    "import sys, time\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from core.redaction import redact_event\n"
    "data = sys.stdin.buffer.read().decode('utf-8', 'replace')\n"
    "ev = {'session_id': 'perf', 'tool_name': 'Bash',\n"
    "      'tool_input': {'command': 'npm test'}, 'tool_response': data}\n"
    "t0 = time.time()\n"
    "out = redact_event(ev)\n"
    "dt = time.time() - t0\n"
    "sys.stdout.write('%r\\t%d\\t%s' % (dt, len(data), out['tool_response'][:0] == ''))\n"
)


def _child_run(child_code, blob, timeout=HARD_TIMEOUT):
    """在子进程里跑一次脱敏；返回 (dt, unchanged, ok) 或 ('timeout'/('error',msg), ...)。"""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        p = subprocess.run([sys.executable, "-B", "-c", child_code, CODE_ROOT],
                           input=blob.encode("utf-8", "replace"), capture_output=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None
    if p.returncode != 0:
        return ("error", p.stderr.decode("utf-8", "replace")[-200:])
    dt_s, _, unchanged = p.stdout.decode("utf-8").split("\t")
    return float(dt_s), (unchanged.strip() == "1"), True


def _fmt_time(r):
    if r is None:
        return "TIMEOUT(>%ss)" % HARD_TIMEOUT
    if isinstance(r, tuple) and len(r) == 2 and r[0] == "error":
        return "error: %s" % r[1]
    return "%.3fs" % r[0]


# ---- Q9-1 规模扫描：病态但**不含 secret** 的输入，必须线性且零误伤 ----
PATHOLOGICAL = [
    ("单一字符长串（AAAA…）", lambda n: "A" * n),
    ("长数字字母串（a1B2…）", lambda n: "a1B2" * (n // 4)),
    ("URL-like 无凭据（https://aaa…/path）",
     lambda n: "https://" + "a" * (n - 15) + "/path"),
    ("长串夹 NUL（A\\0A\\0…）", lambda n: "A\x00" * (n // 2)),
]
for label, gen in PATHOLOGICAL:
    times = {}
    bad = []
    for kb in (2, 4, 8, 16):
        r = _child_run(_TIMING_CHILD, gen(kb * 1024))
        times[kb] = r
        if r is None:
            bad.append("%dKB=TIMEOUT" % kb)
        elif isinstance(r, tuple) and r[0] == "error":
            bad.append("%dKB=error" % kb)
        else:
            dt, unchanged, _ = r
            if not unchanged:
                bad.append("%dKB=误伤(改了无 secret 输入)" % kb)
    t8, t16 = times.get(8), times.get(16)
    t8v = t8[0] if t8 and not isinstance(t8[0], str) else None
    t16v = t16[0] if t16 and not isinstance(t16[0], str) else None
    linear = (t8v is not None and t16v is not None
              and (t16v <= 0.2 or t16v / max(t8v, 1e-6) <= 3.0))
    caps = (t8v is not None and t8v < 2.0 and t16v is not None and t16v < 4.0)
    check("Q9-1 %-32s 线性（8KB=%.3fs 16KB=%.3fs 增长比%.1f）+ 零误伤 + 无超时"
          % (label, t8v or -1, t16v or -1,
             (t16v / t8v) if (t8v and t16v and t8v > 0) else -1),
          not bad and linear and caps,
          "bad=%s times=%s" % (bad, {k: _fmt_time(v) for k, v in times.items()}))

# ---- Q9-2 大输入 + 真实 secret：性能修复 ≠ 放宽脱敏 ----
GHP = "github_pat_" + "a" * 40
URLCRED = "https://user:secretpw@example.com/x"
APIKV = "api_key = sk-abcdef1234567890abcdef"

big_semantic = [
    ("64KB 单一字符串内嵌 github token", "A" * (32 * 1024) + " " + GHP + " " + "A" * (32 * 1024),
     [GHP], ["<REDACTED_TOKEN>"]),
    ("64KB 长串内嵌 URL 凭据", "A" * (32 * 1024) + " " + URLCRED + " " + "A" * (32 * 1024),
     ["secretpw"], ["<REDACTED_PASSWORD>"]),
    # sk- 格式值先被 _TOKEN_FMT_RE 命中（顺序在前）→ 标记是 TOKEN 而非 API_KEY，
    # inline 的 (?!<REDACTED) 不二次包裹；断言只要求 secret 消失 + 出现 REDACTED 标记
    ("64KB 长串内嵌正常敏感 kv", "A" * (32 * 1024) + " " + APIKV + " " + "A" * (32 * 1024),
     ["sk-abcdef1234567890abcdef"], ["<REDACTED_"]),
    ("32KB 中文 + 敏感 kv", "汉" * (16 * 1024) + " password=secret99 " + "汉" * (16 * 1024),
     ["secret99"], ["<REDACTED_PASSWORD>"]),
    ("32KB Unicode/emoji + 敏感 kv",
     "🚀你好" * (8 * 1024) + " GITHUB_TOKEN=tokval12345 " + "🌍" * 1024,
     ["tokval12345"], ["<REDACTED_GITHUB_TOKEN>"]),
    ("32KB NUL 串 + 敏感 kv", "A\x00" * (16 * 1024) + " DB_PWD=hunter2secret " + "B\x00" * 1024,
     ["hunter2secret"], ["<REDACTED_DB_PWD>"]),
]
for label, blob, must_go, must_appear in big_semantic:
    r = _child_run(_TIMING_CHILD, blob)
    if r is None or (isinstance(r, tuple) and r[0] == "error"):
        check("Q9-2 %s：hard timeout 内完成" % label, False, _fmt_time(r))
        continue
    dt, unchanged, _ = r
    env2 = dict(os.environ)
    env2["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([sys.executable, "-B", "-c", _TIMING_CHILD.replace(
        "sys.stdout.write('%r\\t%d\\t%d' % (dt, len(out), 1 if out == data else 0))",
        "sys.stdout.write(out)"), CODE_ROOT],
        input=blob.encode("utf-8", "replace"), capture_output=True, env=env2,
        timeout=HARD_TIMEOUT)
    out_text = p.stdout.decode("utf-8", "replace")
    ok = (dt < 3.0 and not unchanged
          and all(s not in out_text for s in must_go)
          and all(m in out_text for m in must_appear))
    check("Q9-2 %s：secret 被脱敏且 3 秒内完成（实测 %.3fs）" % (label, dt), ok,
          "dt=%.3f unchanged=%s leaks=%s missing=%s"
          % (dt, unchanged, [s for s in must_go if s in out_text],
             [m for m in must_appear if m not in out_text]))

# 混合真实事件（放大 G4 语料到 ~32KB）：诊断信息必须全保留，混入的 token 必须脱敏
_diag_unit = ("fatal: CONFLICT (content): Merge conflict in src/app.py\n"
              "ERROR: EADDRINUSE: address already in use :::8080\n"
              "code=EADDRINUSE exit_code=1 port=8080\n"
              "node v22.22.2 / npm 10.9.0\n")
diag_blob = _diag_unit * (32 * 1024 // len(_diag_unit)) + \
    "gh: Not Found (HTTP 404) token=" + "ghp_0123456789abcdefghijklmnopqrstuvwx" + "\n"
r = _child_run(_TIMING_CHILD, diag_blob)
if r is None or (isinstance(r, tuple) and r[0] == "error"):
    check("Q9-3 混合真实事件 32KB：hard timeout 内完成", False, _fmt_time(r))
else:
    dt, unchanged, _ = r
    env2 = dict(os.environ)
    env2["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([sys.executable, "-B", "-c", _TIMING_CHILD.replace(
        "sys.stdout.write('%r\\t%d\\t%d' % (dt, len(out), 1 if out == data else 0))",
        "sys.stdout.write(out)"), CODE_ROOT],
        input=diag_blob.encode("utf-8"), capture_output=True, env=env2,
        timeout=HARD_TIMEOUT)
    out_text = p.stdout.decode("utf-8", "replace")
    kept = all(k in out_text for k in ("EADDRINUSE", "exit_code=1", "port=8080",
                                       "node v22.22.2", "HTTP 404"))
    check("Q9-3 混合真实事件 32KB：诊断保留 + token 脱敏 + 3 秒内（实测 %.3fs）" % dt,
          dt < 3.0 and kept and "ghp_0123456789abcdefghijklmnopqrstuvwx" not in out_text,
          "dt=%.3f kept=%s" % (dt, kept))

# ---- Q9-4 redact_event 路径（Hook 真实入口）也必须线性 ----
r = _child_run(_EVENT_CHILD, "A" * (64 * 1024) + " " + GHP + " " + "A" * 1024,
               timeout=HARD_TIMEOUT)
check("Q9-4 redact_event（64KB 病态 tool_response + 真实 token）：hard timeout 内完成",
      r is not None and not (isinstance(r, tuple) and r[0] == "error")
      and r[0] < 3.0, _fmt_time(r))

# ---- Q9-5 正常规模语义兜底（防"修性能把语义修没了"） ----
check("Q9-5 敏感键内联赋值仍被脱敏", redact_string(APIKV) != APIKV, redact_string(APIKV)[:120])
check("Q9-5b 普通标识符赋值（token_size=42）不被误伤",
      redact_string("token_size=42") == "token_size=42", redact_string("token_size=42"))
check("Q9-5c 正常 URL 凭据仍被脱敏",
      "secretpw" not in redact_string(URLCRED) and "user:" in redact_string(URLCRED),
      redact_string(URLCRED))

# ---- Q9-6 有界量词的语义边界（**文档化行为**，不是截断）----
# 键名/协议名是有界匹配（≤64 / ≤32 字符）：真实世界的凭据键名（API_KEY / DB_PASSWORD /
# github_token…）与协议名（https / postgres…）都远短于边界。对超长病态键名，只要
# 结束于分隔符的 64 字符窗口本身构成敏感键（如 …_API_KEY），值**仍然被脱敏**——
# 这里把该行为钉死，防止未来无意改动。
LN = "MY_" + "A" * 300 + "_API_KEY"
out = redact_string(LN + "=x")
check("Q9-6 超长（>64 字符）键名：值仍被脱敏（后缀窗口 …_API_KEY 仍命中）",
      out != LN + "=x" and "<REDACTED" in out and "API_KEY" in out, out[:80] + "…")
check("Q9-6b 真实长度敏感键名全部不受边界影响",
      all(redact_string(n + "=secret99") != n + "=secret99"
          for n in ("API_KEY", "DB_PASSWORD", "GITHUB_TOKEN", "aws_secret_access_key",
                    "SLACK_BOT_TOKEN", "MYSQL_PWD", "client_secret",
                    "npm_config_token")))
check("Q9-6c 纯超长无边界非敏感串：与修复前一致（原样返回，零误伤）",
      redact_string("A" * 300 + "=") == "A" * 300 + "="
      and redact_string("A" * 300) == "A" * 300)

n = sum(1 for _, c, _ in results if c)
print(f"\n===== {n}/{len(results)} PASS =====")
sys.exit(0 if n == len(results) else 1)
