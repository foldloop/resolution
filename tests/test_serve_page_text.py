#!/usr/bin/env python3
"""产品化收尾 P2 + P4 测试：页面文本的**可读性**与 `esc()` 的**引号转义**。

P2（裸 Markdown 星号）
────────────────────────────────────────────────────────────────────────
`PAGE_HTML` 是 HTML，不认 Markdown。运维文案里写成 `**只读**` 的地方会**原样显示星号**
（实测可见于 修复 / 生命周期 / 概览 三页共 5 处）。改为 `<b>` 才是渲染成粗体。
★ 只查**渲染区**：`<script>` 里的 `//` 注释与 Python 源码注释里的 `**` 是给开发者看的，
不是用户可见文本，**不得**因此改动。

P4（`esc()` 不转义引号）
────────────────────────────────────────────────────────────────────────
`esc()` 原本只转义 `& < >`，不转义 `"` `'`。风险分两层，必须分开处理：
  ① **HTML 上下文**（文本节点、"…" 或 '…' 定界的属性值）：`&quot;` / `&#39;` **足以**防护
     —— HTML 解析器先按**源码字符**切分属性边界、再做实体解码，所以解出来的引号
     不会重新终结属性。→ 修 `esc()` 本身。
  ② **属性里的 JS 字符串字面量**（`onclick="fn('值')"`）：这里需要的是 **JS 级**转义，
     `&quot;` 帮不上忙。★ 实测教训：一度想加个 `jsq()` 做 JS 级转义，结果在 Python 源码里
     写反斜杠 `\\` 被 Python 吃掉 ⇒ 渲染出的 JS 语法错误 ⇒ **整页又失效**。
     → 最终改为 **`data-*` 属性 + 一个委托监听**：值只经过 `esc()`（HTML 上下文），
     属性里**不再出现 JS 字面量**，这一类问题从结构上消失。

────────────────────────────────────────────────────────────────────────
契约（共 6 条）
────────────────────────────────────────────────────────────────────────
C1 渲染区（`<script>` 之外）**不出现裸 `**`**。
C2 那 5 处文案改成 `<b>` 后**仍在**（防"为过检把文案删掉"）。
C3 `esc()` 的转义集**必须覆盖** `&` `<` `>` `"` `'` 五个字符。
C4 三处"带值按钮"改用 `data-edit` / `data-del` / `data-clear`（值经 `esc()` 转义）。
C5 脚本里**不再有** `onclick` 属性内嵌插值（`onclick="…${`），也不再需要`jsq()` 那套 JS 级转义。
C6 委托监听把 `data-*` 的值交给 `editLocal` / `delLocal` / `clearOne`。

────────────────────────────────────────────────────────────────────────
护栏（共 4 条）
────────────────────────────────────────────────────────────────────────
H1 页面仍 5 个 tab；`GET /` 200；`/api/experiences` 200。
H2 功能没被改坏：`expHtml` 仍产出 编辑/删除 按钮且带 id；`loadFailures` 仍产出 清理 按钮。
H3 `serve.py` 的非页面部分零改动：`do_GET` 的 `/api/*` 路由集合与基线一致；不含 `match_id`。
H4 `esc()` 仍定义在脚本内且仍被大量使用（没有被整体换掉）。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
SERVE_PY = os.path.join(CODE_ROOT, "serve.py")
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import serve  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


BASE_ROUTES = {"/api/overview", "/api/dashboard", "/api/repairs", "/api/repairs/",
               "/api/experiences", "/api/experiences/builtin", "/api/experiences/local",
               "/api/experiences/export", "/api/failures", "/api/agents"}

HTML = serve.PAGE_HTML
SRC = open(SERVE_PY, encoding="utf-8").read()
_head, _rest = HTML.split("<script>", 1)
_script, _tail = _rest.split("</script>", 1)
RENDER = _head + _tail                      # 用户可见区域（不含脚本）
# ★ 抽取边界不能用 `;`：HTML 实体自带分号（`&amp;`）⇒ 会截断在字符串中间。
#   用定义收尾的 `; }` 做右界，且**不越过**定义（否则附近注释里的 `&#39;` 会造出假绿）。
def _decl_span(script, name):
    if ("const " + name + " =") not in script:
        return ""
    return script.split("const " + name + " =", 1)[1].split("; }", 1)[0]


_esc_span = _decl_span(_script, "esc")

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

_stars = [ln.strip() for ln in RENDER.splitlines() if "**" in ln]
check("C1 渲染区不出现裸 **（Markdown 星号）", not _stars,
      "命中 %d 处：%r" % (len(_stars), [s[:56] for s in _stars[:5]]))

_BOLD = ["<b>只读展示</b>", "<b>只读</b>", "<b>不新增统计口径、不发明任何分数</b>",
         "<b>来源</b>", "<b>未生效</b>"]
# ★ 这 5 处里有 2 处（来源 / 未生效）在**脚本**里——它们是 JS 运行时拼进 innerHTML 的，
#   所以按**整份 PAGE_HTML** 查（C1 才需要把脚本排除掉，因为脚本里的 `//` 注释带 `**`）。
_miss_b = [b for b in _BOLD if b not in HTML]
check("C2 五处文案改成 <b> 后仍在（没被删）", not _miss_b, "缺=%r" % (_miss_b,))

_NEED = ["&amp;", "&lt;", "&gt;", "&quot;", "&#39;"]
_miss_esc = [n for n in _NEED if n not in _esc_span]
check("C3 esc() 覆盖 & < > \" ' 五个字符", not _miss_esc,
      "缺=%r；esc 定义=%r" % (_miss_esc, _esc_span.strip()[:120]))

_DATA_SITES = ['data-edit="${esc(e.id)}"', 'data-del="${esc(e.id)}"',
               'data-clear="${esc(f.fingerprint)}"']
_miss_data = [d for d in _DATA_SITES if d not in _script]
check("C4 三处带值按钮改用 data-* 属性（值经 esc() 转义，不拼进 JS 字面量）",
      not _miss_data, "缺=%r" % (_miss_data,))

_attr_interp = re.findall(r'onclick="[^"]*\$\{', _script)
check("C5 脚本里不再有 onclick 属性内嵌插值，也不再需要 jsq() 那套 JS 级转义",
      not _attr_interp and "const jsq =" not in _script,
      "内嵌插值=%r jsq=%s" % (_attr_interp[:3], "const jsq =" in _script))

_DELEG = 'document.addEventListener("click"'
_del_body = _script.split(_DELEG, 1)[1].split("});", 1)[0] if _DELEG in _script else ""
_miss_call = [f for f in ("editLocal(", "delLocal(", "clearOne(") if f not in _del_body]
check("C6 委托监听把 data-* 的值交给 editLocal / delLocal / clearOne", not _miss_call,
      "缺=%r；监听体=%r" % (_miss_call, _del_body.strip()[:110]))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

TMP = tempfile.mkdtemp(prefix="rslv-page-")
for sub in ("data/experiences", "data/failures", "runtime"):
    os.makedirs(os.path.join(TMP, sub), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()

SRV = serve.make_server(0, TMP)
TH = threading.Thread(target=SRV.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
TH.start()
BASE = "http://127.0.0.1:%d" % SRV.server_address[1]


def get(path):
    try:
        with urllib.request.urlopen(BASE + path, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


_st_root, _html = get("/")
_st_exp, _body_exp = get("/api/experiences")
check("H1 页面仍 5 个 tab；GET / 200；/api/experiences 200",
      _st_root == 200 and _st_exp == 200
      and _html.count('<button data-tab=') == 6 and "<html" in _html,
      "root=%s exp=%s tabs=%d" % (_st_root, _st_exp, _html.count('<button data-tab=')))

_has_edit = 'data-edit="' in _script and "editLocal(" in _del_body
check("H2 功能未改坏（经验卡仍产出 编辑/删除 按钮；failures 仍有 清理 按钮）",
      _has_edit and 'data-del="' in _script and 'data-clear="' in _script
      and "delLocal(" in _del_body and "clearOne(" in _del_body
      and ">编辑</button>" in _script and ">删除</button>" in _script
      and ">清理</button>" in _script,
      "edit=%s" % _has_edit)

_src_get = SRC.split("def do_GET", 1)[1].split("def do_POST", 1)[0]
_routes = set(re.findall(r'"(/api/[A-Za-z0-9_/<>\-]*)"', _src_get))
check("H3 非页面部分零改动（路由集合不变；不含 match_id）",
      _routes == BASE_ROUTES and "match_id" not in SRC,
      "多出=%r 缺少=%r" % (sorted(_routes - BASE_ROUTES), sorted(BASE_ROUTES - _routes)))

check("H4 esc 仍定义在脚本内且仍被大量使用（没有被整体换掉）",
      "const esc =" in _script and _script.count("esc(") >= 40,
      "esc定义=%s 用量=%d" % ("const esc =" in _script, _script.count("esc(")))

SRV.shutdown()
SRV.server_close()

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6"}
GUARDS = {"H1", "H2", "H3", "H4"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
