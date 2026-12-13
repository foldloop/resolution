#!/usr/bin/env python3
"""M7 前端阶段测试：经验的一生（只读视图）。

范围：**只改 `serve.py` 的 `PAGE_HTML`**（纯前端）。
  * 数据全部来自**既有**的 `/api/experiences`（`experience_groups` 已经把每条的
    `trust.profile` + `matched_count` + `learned_from` 一并给出）；
  * **不新增任何路由 / API**、不改判定与统计口径、不新增库字段；
  * **不出现 `match_id`** —— 守住 M7-P2-1 立的边界（归因键只存在于 hook.log，
    不进 Web/API 层）。因此视图里的"被命中次数"用的是**既有口径** `matched_count`。

本文件钉住两件事：
  1. **页面结构**：新 tab 的按钮 / section / 切换分支 / 渲染函数齐备，且既有 4 个 tab 与
     既有路由**一个不少**（前端只许追加）。
  2. **JS ↔ API 字段契约**：把视图 JS 里实际读取的 `e.<字段>` **自动抽出来**，
     逐个在真实 `/api/experiences` 的 item 上验证存在 —— 前端与后端一旦漂移立刻红。

────────────────────────────────────────────────────────────────────────
契约（共 11 条）
────────────────────────────────────────────────────────────────────────
C1 `GET /` 200 + `text/html`，页面含 `data-tab="lifecycle"` 与 `<section id="tab-lifecycle">`。
C2 nav 按钮与 section **一一对应**（5 个 tab，每个 `data-tab=X` 都有 `id="tab-X"`）。
C3 tab 切换逻辑覆盖 `lifecycle`（点击时才拉数据，与既有 tab 同一套写法）。
C4 视图 JS 函数齐备：loadLifecycle / renderLifecycle / lcCard / lcSteps / lcPolicy / lcVerdict / lcMatch。
C5 **JS↔API 字段契约**：视图读取的每个 `e.<字段>` 都存在于 `/api/experiences` 的 item 中（≥18 个）。
C6 视图**只**依赖 `/api/experiences`（`loadLifecycle` 体内只出现这一个 api 调用，且为 GET）。
C7 排序口径：用 `updated_at || created_at` 倒序（两者都是秒级同形串 ⇒ 可直接比较，M7-P2-2 的收益）。
C8 空态与判读齐备：3 个空态文案（从未刷新 / 未被引用过 / 没有 VERIFIED 记录）+ 4 种判读标签
   （从未被命中 / 只被注入过 / 有成功结局 / 有失败结局）——缺环给人话，不渲染 `null`。
C9 策略直读：`lcPolicy` 覆盖 4 种状态（未声明 / auto_fix_candidate / inject / mode 非法），
   全部由既有 `repair_policy` 字段直接读出，**不发明任何分数**。
C10 **三处拼接 id 的按钮必须走 `data-*` 属性**：`PAGE_HTML` 的 JS 字符串字面量用双引号
   定界，写成 `onclick="editLocal('` 会让那个 `"` **提前终结字符串** ⇒ 整段 `<script>` 解析
   失败 ⇒ 所有 tab 切换与 `load*()` 全部不执行（页面只剩静态骨架，**且不报任何可见错误**）；
   改 `&quot;` 是假转义（属性值变成字符串表达式，**静默失效**）；给 `onclick` 里做 JS 级
   转义又会踩上"Python 把 `\\` 吃掉"的坑。最终形态：**值只经 `esc()` 写进 `data-*`，
   由脚本末尾那一个委托监听取值调用** —— 属性里不再出现 JS 字面量，这一类问题结构性消失。
C11 脚本里**不得**残留三种历史写法（`"…onclick="fn(` 裸引号夹裸引号 / `onclick=&quot;` /
   `onclick="…${` 内嵌插值）。

   ★ 说明：本仓库**不依赖任何 JS 引擎**，所以"脚本到底能不能解析"的权威判据是
   `node --check`（产品化验收里对**渲染出的** `<script>` 实跑过：坏版本 rc=1、修好后 rc=0）
   与无头浏览器实测（坏版本 4/5 个 tab `is_visible()==False`、点击无反应；修好后 5/5 可见、
   新建/编辑/保存/删除/清理全部生效）。本文件只钉住**结构形状**，防的是"改回旧写法"。
   （另注：实测**引号总数奇偶**在坏版本与好版本下都是偶数 ⇒ 不能当判据，故不采用。）

────────────────────────────────────────────────────────────────────────
护栏（共 7 条）
────────────────────────────────────────────────────────────────────────
H1 既有 4 个 tab（dashboard/repairs/experiences/failures）与其渲染函数仍在。
H2 既有只读路由全部仍 200，且 `do_GET` 里的 `/api/*` 路由集合与基线**逐条一致**（零新增 API）。
H3 写操作仍需管理头（无 `X-Resolution-Admin` 的 POST → 403）。
H4 `PAGE_HTML` 与 `serve.py` 源码**都不含 `match_id`**（守 P2-1 边界）。
H5 `/api/experiences` 响应形状不变（顶层恰为 `counts` + `groups`；groups 恰为 learned/local/builtin）。
H6 页面仍是**零依赖单页**：无 `<script src=`、无 `http://`/`https://`（不引框架/CDN）。
H7 页面骨架完整：`<html` / `</html>` / `</script>` 闭合，引导调用 `loadOverview()` 仍在。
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


def call(base, method, path, body=None, headers=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    for k, v in hdrs.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)


#: 基线：`do_GET` 里的 `/api/*` 路由集合（新增任何一条都应使 C8 变红）
BASE_ROUTES = {
    "/api/overview", "/api/dashboard", "/api/repairs", "/api/repairs/",
    "/api/experiences", "/api/experiences/builtin", "/api/experiences/local",
    "/api/experiences/export", "/api/failures", "/api/agents",   # V2.5 新增
}
#: 既有 4 个 tab 与其渲染函数（前端只许追加，不许删改）
BASE_TABS = ["dashboard", "repairs", "experiences", "failures"]
BASE_LOADERS = ["loadOverview", "loadRepairs", "loadExperiences", "loadFailures"]

HTML = serve.PAGE_HTML
SRC = open(SERVE_PY, encoding="utf-8").read()

# ---------------------------------------------------------------------------
# 起服务（**临时数据根**，真实数据根只被读、绝不写入）
# ---------------------------------------------------------------------------
TMP = tempfile.mkdtemp(prefix="rslv-lc-")
for sub in ("data/experiences", "data/failures", "runtime"):
    os.makedirs(os.path.join(TMP, sub), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()

SRV = serve.make_server(0, TMP)
TH = threading.Thread(target=SRV.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
TH.start()
BASE = "http://127.0.0.1:%d" % SRV.server_address[1]

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

_st_page, _html, _hdrs = call(BASE, "GET", "/")
check("C1 GET / 200 + text/html，且含 lifecycle 的按钮与 section",
      _st_page == 200 and "text/html" in _hdrs.get("Content-Type", "")
      and 'data-tab="lifecycle"' in _html and '<section id="tab-lifecycle">' in _html,
      "status=%s ctype=%r" % (_st_page, _hdrs.get("Content-Type")))

_btn_tabs = re.findall(r'<button data-tab="([a-z]+)"', HTML)
_sec_tabs = re.findall(r'<section id="tab-([a-z]+)"', HTML)
check("C2 nav 按钮与 section 一一对应（6 个 tab：原 5 + V2.5 的 agents）",
      _btn_tabs == _sec_tabs and len(_btn_tabs) == 6
      and set(BASE_TABS) <= set(_btn_tabs) and "lifecycle" in _btn_tabs,
      "buttons=%r sections=%r" % (_btn_tabs, _sec_tabs))

check("C3 tab 切换逻辑覆盖 lifecycle",
      'if (b.dataset.tab === "lifecycle") { loadLifecycle(); }' in HTML,
      "未找到切换分支")

_NEED_FNS = ["loadLifecycle", "renderLifecycle", "lcCard", "lcSteps", "lcPolicy", "lcVerdict", "lcMatch"]
_script = HTML.split("<script>", 1)[1].split("</script>", 1)[0]
_missing_fn = [f for f in _NEED_FNS if ("function " + f) not in _script]
check("C4 视图 JS 函数齐备（7 个，且都在 <script> 内）", not _missing_fn,
      "缺=%r" % (_missing_fn,))

# ---- C5：JS ↔ API 字段契约（自动抽取视图实际读取的 e.<字段>）
# ★ 安全抽取：视图块不存在时（= 改动前的 HEAD）退化为空串，本组断言照常**红**，不会崩。
# ★ 右界要收到"下一段"起点：V2.5 的 Agent 管理代码插在生命周期代码与 loadOverview() 之间，
#   不设界会把别的 tab 的 api() 调用算进来，误判"生命周期视图依赖了别的接口"。
_lc_block = (_script.split("M7 前端阶段：经验的一生")[1].split("loadOverview();")[0]
             if "M7 前端阶段：经验的一生" in _script else "")
if "const AG_STATES" in _lc_block:
    _lc_block = _lc_block.split("const AG_STATES")[0]
_read_fields = sorted(set(re.findall(r"\be\.([A-Za-z_][A-Za-z0-9_]*)", _lc_block)))
_st_exp, _body_exp, _ = call(BASE, "GET", "/api/experiences")
try:
    _items = [e for g in (json.loads(_body_exp).get("groups") or {}).values() for e in g]
except Exception:                                                # noqa: BLE001
    _items = []
_item_keys = set(_items[0]) if _items else set()
_missing_fields = [f for f in _read_fields if f not in _item_keys]
check("C5 JS↔API 字段契约：视图读取的每个字段都存在于 /api/experiences 的 item 中",
      _st_exp == 200 and len(_items) >= 8 and len(_read_fields) >= 18 and not _missing_fields,
      "读了 %d 个字段=%r；缺=%r；item 键数=%d"
      % (len(_read_fields), _read_fields, _missing_fields, len(_item_keys)))

_api_calls = re.findall(r'api\("([A-Z]+)",\s*"([^"]+)"', _lc_block)
check("C6 视图只依赖 /api/experiences（单次 GET，无其它接口）",
      _api_calls == [("GET", "/api/experiences")], "调用=%r" % (_api_calls,))

check("C7 排序口径：updated_at || created_at 倒序（秒级同形 ⇒ 可直接比较）",
      "String(a.updated_at || a.created_at || \"\")" in _lc_block
      and "String(b.updated_at || b.created_at || \"\")" in _lc_block
      and "return ka < kb ? 1 : -1;" in _lc_block,
      "未找到排序键")

_EMPTY_WORDS = ["从未刷新（与创建同刻）", "未被引用过", "没有 VERIFIED 记录"]
_VERDICTS = ["从未被命中", "只被注入过", "有成功结局", "有失败结局"]
check("C8 空态与判读齐备（3 个空态文案 + 4 种判读标签）",
      all(w in HTML for w in _EMPTY_WORDS) and all(v in HTML for v in _VERDICTS),
      "缺空态=%r 缺判读=%r" % ([w for w in _EMPTY_WORDS if w not in HTML],
                               [v for v in _VERDICTS if v not in HTML]))

_POLICY_WORDS = ["未声明策略", "auto_fix_candidate", "inject（只注入提示，永不生成计划）", "mode 非法"]
check("C9 策略直读：lcPolicy 覆盖 4 种状态（未声明 / 可修复 / 仅注入 / 非法）",
      "function lcPolicy" in _script and all(w in _lc_block for w in _POLICY_WORDS),
      "缺=%r" % ([w for w in _POLICY_WORDS if w not in _lc_block],))

# ---- C10/C11：页面 <script> 的**可解析性 / 可执行性**（本次验收抓到的阻断缺陷，见文件头注释）
_DATA_BTNS = ['data-edit="${esc(e.id)}"', 'data-del="${esc(e.id)}"',
              'data-clear="${esc(f.fingerprint)}"']
check("C10 三处带值按钮走 data-* 属性（值只经 esc()，属性里不出现 JS 字面量）",
      all(d in _script for d in _DATA_BTNS),
      "缺=%r" % ([d for d in _DATA_BTNS if d not in _script],))

_FATAL = ['"<p><button onclick="editLocal(', '"<p><button onclick="delLocal(',
          '"</td><td><button onclick="clearOne(', 'onclick=&quot;',
          'onclick="editLocal(\'${', 'onclick="delLocal(\'${', 'onclick="clearOne(\'${']
check("C11 脚本里不残留三种历史写法（裸引号夹裸引号 / &quot; 假转义 / onclick 内嵌插值）",
      not any(f in _script for f in _FATAL),
      "命中=%r" % ([f[:34] for f in _FATAL if f in _script],))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_missing_loader = [f for f in BASE_LOADERS if ("function " + f) not in _script]
check("H1 既有 4 个 tab 与其渲染函数仍在",
      all(t in _btn_tabs for t in BASE_TABS) and not _missing_loader,
      "缺 tab=%r 缺函数=%r" % ([t for t in BASE_TABS if t not in _btn_tabs], _missing_loader))

_OK_PATHS = ["/", "/api/overview", "/api/dashboard", "/api/repairs", "/api/experiences",
             "/api/experiences/builtin", "/api/experiences/local", "/api/failures"]
_bad = []
for p in _OK_PATHS:
    st, _b, _h = call(BASE, "GET", p)
    if st != 200:
        _bad.append((p, st))
_src_get = SRC.split("def do_GET", 1)[1].split("def do_POST", 1)[0]
_routes = set(re.findall(r'"(/api/[A-Za-z0-9_/<>\-]*)"', _src_get))
check("H2 既有只读路由全部仍 200，且 do_GET 的 /api/* 路由集合与基线逐条一致（零新增 API）",
      not _bad and _routes == BASE_ROUTES,
      "异常=%r 多出=%r 缺少=%r"
      % (_bad, sorted(_routes - BASE_ROUTES), sorted(BASE_ROUTES - _routes)))

_st_w, _body_w, _ = call(BASE, "POST", "/api/experiences/local", body={"category": "dependency"})
check("H3 写操作仍需管理头（无头 POST → 403）", _st_w == 403, "status=%s" % _st_w)

check("H4 PAGE_HTML 与 serve.py 源码都不含 match_id（守 P2-1 边界）",
      "match_id" not in HTML and "match_id" not in SRC,
      "HTML 命中=%d 源码命中=%d" % (HTML.count("match_id"), SRC.count("match_id")))

_g_top = set(json.loads(_body_exp))
_g_keys = set((json.loads(_body_exp).get("groups") or {}).keys())
check("H5 /api/experiences 响应形状不变（顶层 counts+groups；groups=learned/local/builtin）",
      _g_top == {"counts", "groups"} and _g_keys == {"learned", "local", "builtin"},
      "top=%r groups=%r" % (sorted(_g_top), sorted(_g_keys)))

check("H6 页面仍是零依赖单页（无 <script src= / 无 http(s)://）",
      "<script src=" not in HTML and "http://" not in HTML and "https://" not in HTML,
      "script_src=%r http=%r https=%r"
      % ("<script src=" in HTML, "http://" in HTML, "https://" in HTML))

check("H7 页面骨架完整（html/script 闭合 + 引导 loadOverview 仍在）",
      "<html" in HTML and "</html>" in HTML and "</script>" in HTML
      and "\nloadOverview();\n</script>" in HTML,
      "闭合或引导缺失")

SRV.shutdown()
SRV.server_close()

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9", "C10", "C11"}
GUARDS = {"H1", "H2", "H3", "H4", "H5", "H6", "H7"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
