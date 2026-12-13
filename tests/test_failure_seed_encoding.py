#!/usr/bin/env python3
"""§十三 #10：种子失败样本 evidence 乱码 —— 失败测试。

范围：只改种子数据 data/failures/failures.jsonl 里那一条的 evidence 文本。
      不碰业务逻辑 / schema / pipeline / wiring / decision / trust / serve / cli。

────────────────────────────────────────────────────────────────────────
为什么这是缺陷
────────────────────────────────────────────────────────────────────────
第 1 条样本的 evidence 是历史写入时编码二次损坏：
原始 PowerShell 中文报错被按 GBK 解码后又存回 UTF-8，于是每个中文字符
碎成 U+FFFD（替换字符）与 CJK 零散残码（实测 U+07B7 / U+02B6 / U+03AA /
U+0171 / U+0433 / U+05B7 —— 全是 GBK 字节被当UTF-8 解码的碎片）。
而 ASCII 骨架完好（`... : ... cmdlet ... :2 ... : 1` / CategoryInfo /
ObjectNotFound / CommandNotFoundException），内容可复原、无需臆造。

后果：这条证据会在 Failures 页面直接显示，是§十三 里唯一"用户肉眼可见"的缺陷。

────────────────────────────────────────────────────────────────────────
契约 C1-C7
────────────────────────────────────────────────────────────────────────
C1 任何 evidence 都不得含 U+FFFD；且须是正常可读中文（防"删掉中文绕过"）。
C2 保留原 ASCII 结构骨架：命令名 / ` cmdlet` / `:2` / ` 1` / CategoryInfo /
   ObjectNotFound / CommandNotFoundException / Fully 全部仍在。
   ⇒ 不能把证据"简化成一句话"来绕过 C1。
C3 除 evidence 外 8 个字段逐值不变。
C4 fingerprint 仍含 COMMAND_NOT_FOUND|this-command-does-not-exist-gamma。
C5 仍是 1 行、仍是合法 JSONL（逐行可 json.loads）。
C6 字段集合与顺序不变（不新增/删除/重排）。
C7 core/store/seed.py 不因本修复而改动。

────────────────────────────────────────────────────────────────────────
护栏 H1-H4
────────────────────────────────────────────────────────────────────────
H1 seed 暴露 preflight_legacy 校验入口（init 会调它）。
H2 failures 仓储模块可导入。
H3 消费方字段 tool_name / failure_type / count / first_seen / last_seen 可读。
H4 业务层源码（core/ adapters/ cli.py serve.py repairs_view.py）
   **不含**修复用的中文常量、且**不含**任何 U+FFFD
   ⇒ 把"修复只许落在数据、不许写进代码"钉成护栏。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

SEED = os.path.join(ROOT, "data", "failures", "failures.jsonl")
EXPECTED_CN = "无法将"          # 实现时写入 evidence 的那句正常中文开头


def check(results, name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (("  | " + detail) if detail else ""))


def main():
    results = []
    raw = open(SEED, "rb").read()
    lines = [l for l in raw.decode("utf-8").splitlines() if l.strip()]

    parsed, ok_jsonl = [], True
    for i, l in enumerate(lines, 1):
        try:
            parsed.append(json.loads(l))
        except Exception as e:
            ok_jsonl = False
            check(results, "C5.%d 行可 json.loads" % i, False, repr(e))
    check(results, "C5 整个文件是合法 JSONL", ok_jsonl)
    check(results, "C5 行数为 1", len(lines) == 1, "实际 %d" % len(lines))
    if not parsed:
        print("\n===== 0/%d PASS =====" % len(results))
        sys.exit(1)

    rec = parsed[0]
    ev = rec.get("evidence", "")

    # C1
    n_bad = sum(1 for c in ev if c == "�")
    check(results, "C1 evidence 不含 U+FFFD 替换字符", n_bad == 0,
          "发现 %d 个" % n_bad if n_bad else "")
    check(results, "C1 evidence 含正常中文", EXPECTED_CN in ev,
          "缺少 %r" % EXPECTED_CN if EXPECTED_CN not in ev else "")

    # C2
    for token in ("this-command-does-not-exist-gamma", " cmdlet", ":2", " 1",
                  "CategoryInfo", "ObjectNotFound", "CommandNotFoundException",
                  "Fully"):
        check(results, "C2 骨架保留 %r" % token, token in ev)

    # C3
    for k, v in {
        "fingerprint": "COMMAND_NOT_FOUND|this-command-does-not-exist-gamma",
        "failure_type": "COMMAND_NOT_FOUND",
        "tool_name": "Bash",
        "signals": ["CommandNotFoundException"],
        "first_seen": "2026-09-21T22:37:47",
        "last_seen": "2026-09-21T22:37:47",
        "count": 1,
        "environment": "windows",
    }.items():
        check(results, "C3 字段 %s 未变" % k, rec.get(k) == v, "实际 %r" % (rec.get(k),))

    # C6
    check(results, "C6 字段集合与顺序不变",
          list(rec.keys()) == ["fingerprint", "failure_type", "tool_name", "signals",
                               "evidence", "first_seen", "last_seen", "count",
                               "environment"], str(list(rec.keys())))
    # C4
    check(results, "C4 fingerprint 仍含命令名",
          "this-command-does-not-exist-gamma" in rec.get("fingerprint", ""))
    # C7
    check(results, "C7 core/store/seed.py 存在",
          os.path.exists(os.path.join(ROOT, "core", "store", "seed.py")))

    # H4：修复只许落在数据
    scan = [os.path.join(ROOT, r) for r in ("cli.py", "serve.py", "repairs_view.py")]
    for sub in ("core", "adapters"):
        for dp, dn, fns in os.walk(os.path.join(ROOT, sub)):
            dn[:] = [d for d in dn if d != "__pycache__"]
            scan += [os.path.join(dp, f) for f in fns if f.endswith(".py")]

    leak = [os.path.relpath(p, ROOT) for p in scan
            if EXPECTED_CN in open(p, encoding="utf-8", errors="replace").read()]
    check(results, "H4 业务层源码不含修复用中文常量", not leak,
          "泄漏于 %s" % leak if leak else "")

    bad_files = [os.path.relpath(p, ROOT) for p in scan
                 if "�" in open(p, encoding="utf-8", errors="replace").read()]
    check(results, "H4b 业务层源码不含 U+FFFD", not bad_files,
          "命中 %s" % bad_files if bad_files else "")

    # H1 / H2
    from core.store import seed as seed_mod
    check(results, "H1 seed 暴露 preflight_legacy 校验入口",
          hasattr(seed_mod, "preflight_legacy"))
    from core.store.repositories import failures as fail_repo_mod
    check(results, "H2 failures 仓储模块可导入", fail_repo_mod is not None)

    # H3
    for k in ("tool_name", "failure_type", "count", "first_seen", "last_seen"):
        check(results, "H3 消费方字段 %s 可读" % k, k in rec)

    n_pass = sum(1 for _, ok, _ in results if ok)
    failed = [n for n, ok, _ in results if not ok]
    if failed:
        print("\n未通过：%s" % "、".join(failed))
    print(f"\n===== {n_pass}/{len(results)} PASS =====")
    sys.exit(0 if n_pass == len(results) else 1)


if __name__ == "__main__":
    main()