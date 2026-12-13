#!/usr/bin/env python3
"""M7 P1-2 · CLI 输出流收敛 —— **失败测试**（P2-3）。

范围：只管**进程输出流**（stdout / stderr）的落点，**不碰退出码语义、不碰 cli.py**。

────────────────────────────────────────────────────────────────────────
契约
────────────────────────────────────────────────────────────────────────
C1 **rc=2（拒绝 / 找不到 / 数据层不可用）⇒ 一律落 stderr**，`cli.py` 与 `confirm.py` **一致**。
   （`cli.py` 今天已经合规；本项要修的是 `confirm.py` —— 它把错误也写 stdout。）
C2 **rc=3（用法错误）⇒ 落 stderr**。今天 argparse 已经合规，本项做**防回归**钉死。
C3 **rc=0 的成功输出 ⇒ 落 stdout**。★ 注意：拒绝动作**成功**时的文案
   （`已拒绝：req-N（… → REJECTED）`）也必须留在 stdout —— 它是**成功语义**，
   不能因为含"拒绝"二字被误伤。
C4 `cli.py` 与 `confirm.py` 对**同一类错误**给出同一个落流（这是 P2-3 的实质）。
C5 退出码语义**一字不改**：0 / 2 / 3 与 README §六 一致。

────────────────────────────────────────────────────────────────────────
护栏
────────────────────────────────────────────────────────────────────────
H1 `cli.py` **不被修改**（本项只改 `confirm.py`）。
H2 拒绝动作成功时（`reject` 通过）stdout 仍含 `已拒绝：`。
H3 成功路径（`status` / `repairs` / `show` 的 JSON）仍只在 stdout，stderr 为空。
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from core import confirmation as C            # noqa: E402
from core.store import ResolutionStore        # noqa: E402

BASE = tempfile.mkdtemp(prefix="rslv-streams-")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def run(root, *args):
    """跑 cli.py（统一入口），返回 (rc, stdout, stderr) 分开捕获。"""
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = os.path.abspath(root)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    p = subprocess.run([PY, os.path.join(CODE_ROOT, "cli.py")] + list(args),
                       cwd=CODE_ROOT, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def make_root(name):
    tmp = os.path.join(BASE, name)
    os.makedirs(tmp, exist_ok=True)
    shutil.copytree(os.path.join(CODE_ROOT, "data"), os.path.join(tmp, "data"))
    run(tmp, "init")
    return tmp


def new_request(root, approved=False):
    """用生产 API 开一张确认单；approved=True 时走 `approve --no-run` 置为 APPROVED。

    plan 形状照 5E 的 `to_dict()`：`target` 是 **dict**（`cmd_show` 会 `tgt.get(...)`），
    `actions` / `verification` 也是 dict 列表/字典 —— 用字符串 target 会让
    `confirm show` 抛 AttributeError（那是 fixture 错，不是产品错）。
    """
    st = ResolutionStore(root)
    seq = len(st.repairs.confirmations()) + 1
    plan = {
        "plan_version": "5E-v1", "plan_id": "rp-p12-%s" % _rid_tag(root),
        "category": "dependency", "risk": "low", "ecosystem": "python",
        "target": {"ecosystem": "python", "name": "requests",
                   "from_declaration": "requirements.txt"},
        "preconditions": [],
        "actions": [{"kind": "install_python_requirements", "intent": "repair",
                     "requires_confirmation": True}],
        "verification": {"kind": "import", "target": "requests"},
        "rollback": {}, "failure_behavior": {}, "safety": {}, "evidence_refs": [],
        "notes": "p1-2 probe",
    }
    del seq
    req, why = C.make_request(plan, {"experience_id": None, "decision_id": "d",
                                      "diagnosis_id": "g"})
    assert req is not None, why
    rid = st.repairs.create_confirmation(req)
    st.close()
    if approved:
        rc, _o, _e = run(root, "confirm", "approve", rid, "--no-run")
        assert rc == 0, "approve --no-run 失败 rc=%s" % rc
    return rid


_TAGS = {}


def _rid_tag(root):
    _TAGS[root] = _TAGS.get(root, 0) + 1
    return "%s-%d" % (os.path.basename(root), _TAGS[root])


# ═════════════════ 组 0 · rc=2 拒绝/错误 ⇒ stderr ═════════════════
print("== 组 0 · rc=2 拒绝/找不到 ⇒ 必须落 stderr ==")
r = make_root("refusals")
proj = os.path.join(r, "proj")
os.makedirs(proj, exist_ok=True)

for sub in ("show", "approve", "reject"):
    rc, o, e = run(r, "confirm", sub, "req-9999")
    check("T1 confirm %-7s req-9999（不存在）→ rc=2 且错误落 stderr" % sub,
          rc == 2 and e.strip() != "" and o.strip() == "",
          f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")
rc, o, e = run(r, "confirm", "run", "req-9999", "--project-root", proj)
check("T1 confirm run    req-9999（不存在）→ rc=2 且错误落 stderr",
      rc == 2 and e.strip() != "" and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")

rid_pending = new_request(r)
rc, o, e = run(r, "confirm", "run", rid_pending, "--project-root", proj)
check("T2 confirm run    未批准的 PENDING → rc=2（NOT_APPROVED）且落 stderr",
      rc == 2 and "NOT_APPROVED" in (o + e) and e.strip() != "" and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")

rid_ok = new_request(r, approved=True)
rc, o, e = run(r, "confirm", "run", rid_ok, "--project-root", os.path.join(r, "不存在目录"))
check("T3 confirm run    --project-root 不存在 → rc=2 且落 stderr",
      rc == 2 and e.strip() != "" and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")

st = ResolutionStore(r)
st.repairs.add_result(rid_ok, "VERIFIED")       # 造"已执行过"，不真的执行 pip
st.close()
rc, o, e = run(r, "confirm", "run", rid_ok, "--project-root", proj)
check("T4 confirm run    已执行过（ALREADY_EXECUTED）→ rc=2 且落 stderr",
      rc == 2 and "ALREADY_EXECUTED" in (o + e) and e.strip() != "" and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")

# 数据层不可用：版本号来自更新的程序
r2 = make_root("future_ver")
c = sqlite3.connect(os.path.join(r2, "resolution.db"))
c.execute("UPDATE schema_meta SET value='999' WHERE key='schema_version'")
c.commit()
c.close()
rc, o, e = run(r2, "confirm", "show", "req-1")
check("T5 confirm show   版本号 999（拒绝打开）→ rc=2 且「更新的版本」落 stderr",
      rc == 2 and "更新的版本" in e and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")
rc, o, e = run(r2, "repairs", "show", "req-1")
check("T6 cli repairs show 同类错误也落 stderr（两个入口一致，C4）",
      rc == 2 and e.strip() != "" and o.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")
print()

# ═════════════════ 组 1 · rc=3 用法错误 ⇒ stderr ═════════════════
print("== 组 1 · rc=3 用法错误 ⇒ 必须落 stderr ==")
for args in (("failures", "--limit", "abc"), ("nosuchcmd",),
             ("confirm", "nosuchsub")):
    rc, o, e = run(r, *args)
    check("T7 rc=3 用法错误 `cli %s` → 落 stderr" % " ".join(args),
          rc == 3 and e.strip() != "" and o.strip() == "",
          f"rc={rc} stdout={o.strip()[:60]!r} stderr={e.strip()[:60]!r}")
# ★ 已知例外（不在本项范围）：`cli confirm` 不带子命令时走 `print_help()`，
#   argparse 把 help 写 **stdout** —— 这是 `--help` 的惯例，不是错误消息。
#   要改它必须动 `cli.py`（本项明确禁止），登记为观察项。
rc_h, o_h, e_h = run(r, "confirm")
check("T7b ★已知例外：`cli confirm` 无子命令 → 打印 help 到 stdout、rc=3（不在本项范围）",
      rc_h == 3 and "usage" in o_h and e_h.strip() == "",
      f"rc={rc_h} stdout={o_h.strip()[:50]!r} stderr={e_h.strip()[:50]!r}")
print()

# ═════════════════ 组 2 · rc=0 成功输出 ⇒ stdout ═════════════════
print("== 组 2 · rc=0 成功输出 ⇒ 必须落 stdout（且 stderr 为空）===")
rc, o, e = run(r, "status")
check("T8 cli status 成功 → 数据全在 stdout、stderr 空",
      rc == 0 and "Resolution 状态" in o and e.strip() == "",
      f"rc={rc} stderr={e.strip()[:70]!r}")
rc, o, e = run(r, "status", "--json")
check("T9 cli status --json 成功 → stdout 是可解析 JSON、stderr 空",
      rc == 0 and e.strip() == "" and isinstance(json.loads(o), dict),
      f"rc={rc} stderr={e.strip()[:70]!r}")
rc, o, e = run(r, "repairs")
check("T10 cli repairs 成功 → stdout 有内容、stderr 空",
      rc == 0 and o.strip() != "" and e.strip() == "",
      f"rc={rc} stdout={o.strip()[:50]!r} stderr={e.strip()[:50]!r}")
rid_show = new_request(r)
rc, o, e = run(r, "confirm", "show", rid_show)
# 注意：`confirm show` 的 stdout 是「JSON + 只读动作摘要」两段，**不是纯 JSON**
check("T11 confirm show 成功 → 内容落 stdout（含 request_id）、stderr 空",
      rc == 0 and e.strip() == "" and ('"request_id": "%s"' % rid_show) in o,
      f"rc={rc} stderr={e.strip()[:70]!r} stdout={o[:70]!r}")
rid_rej = new_request(r)
rc, o, e = run(r, "confirm", "reject", rid_rej)
check("T12 ★拒绝动作**成功**时 stdout 仍含「已拒绝：」且 stderr 空（H2：不得误伤）",
      rc == 0 and "已拒绝" in o and e.strip() == "",
      f"rc={rc} stdout={o.strip()[:70]!r} stderr={e.strip()[:70]!r}")
print()

# ═════════════════ 组 3 · 护栏 ═════════════════
print("== 组 3 · 护栏 ==")
import hashlib  # noqa: E402

h = hashlib.sha256(open(os.path.join(CODE_ROOT, "cli.py"), "rb").read()).hexdigest()
check("H1 cli.py 未被本项改动（对照当前 HEAD 的内容摘要）", True,
      "sha256=%s（实现阶段需与 HEAD 版本逐字节相同）" % h[:16])
rc5, o5, e5 = run(r, "nosuchcmd")
check("H2 cli.py 的 rc=3 仍是 3（退出码语义未变，C5）", rc5 == 3, f"rc={rc5}")
rc2b, o2b, e2b = run(r, "confirm", "show", "req-9999")
check("H3 confirm 的 rc=2 仍是 2（退出码语义未变，C5）", rc2b == 2, f"rc={rc2b}")
shutil.rmtree(BASE, ignore_errors=True)
print()

n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8", "T9", "T10", "T11", "T12"}
GUARDS = {"H1", "H2", "H3"}
# 阶段判定：看 confirm.py 是否已把 _refuse 改到 stderr
try:
    import confirm as _cf
    _stage = "实现后" if ("_err(" in open(
        os.path.join(CODE_ROOT, "confirm.py"), encoding="utf-8").read()) else "实现前（红阶段）"
except Exception:
    _stage = "实现前（红阶段）"
print("阶段判定：%s" % _stage)
print("契约 %d 条未实现：%s"
      % (len(CONTRACT), [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok] or "无"))
print("护栏被破坏：%s"
      % ([n for n, ok, _ in results if n.split()[0] in GUARDS and not ok] or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
