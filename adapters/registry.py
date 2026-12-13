"""统一 Agent 注册层（M8）—— 让 Resolution **不再依赖单一 Agent**。

新增一个宿主 = **加一个适配器目录 + 在本表的 `REGISTRY` 里加一行**；
`core/`、`pipeline`、`decision`、`trust`、`schema`、网页一律**一行不改**。

它解决什么问题
────────────────────────────────────────────────────────────────────────
此前"装了哪些宿主"这件事**写在 doctor 里**（一张硬编码的 `PROVIDERS` 元组），
installer 与网页各自消费它 —— 每加一个宿主，就要改 doctor 的表、
并且网页与 installer 的假设（"恰好两个"）也会跟着变。

本层把这份名单**收敛到一处**，并给出一张**跨宿主同一套说法**的统一门面：

    REGISTRY ──► discover() ──► {name: UnifiedAdapter}

    UnifiedAdapter（统一门面，五方法）
        detect()    宿主在不在、能不能自动接入（只读）
        status()    统一四态 + 人话 reason（只读；含"未支持"）
        install()   走既有 installer（备份 → 原子写 → 验证 → 失败回滚）
        uninstall() 同上，只删我们那条
        verify()    只读确认当前是不是目标状态

三条不可越界的边界
────────────────────────────────────────────────────────────────────────
1. **不新增写盘逻辑**：安装/卸载/验证**一律委托** `adapters.installer`（它已经是唯一
   经过发行安全测试的写路径）。本层只做"把适配器找出来、把五方法统一到一张脸上"。
2. **不动契约**：`adapters/base.py` 的抽象方法面**保持不变**；既有适配器**不需要**
   实现 `install/uninstall/verify`（那三个方法仍由 installer 的通用逻辑驱动）。
   统一门面是"包装"，不是"逼着每个适配器各写一遍安装代码"。
3. **不认识 core**：本层**不 import `core/`**，也不认识任何宿主的协议/字段名 ——
   那些知识只属于各自的适配器。

跨平台
────────────────────────────────────────────────────────────────────────
本层**不出现任何平台专属路径**：宿主配置在哪由适配器的 `locate_hook()` 回答，
数据根由数据层回答。因此同一份注册层在 Windows / Linux / macOS 上都成立。
"""

import importlib

#: 宿主目录的**唯一来源**。
#:
#: 每项 = ``(名字, 适配器模块路径, 取实例的属性名, 是否声明了可自动接入的安装面)``。
#: ``名字`` 必须是小写 ASCII（它是注册表键，也是事件里的 ``host`` 值）。
#: ``是否可自动接入`` 只是"提示"—— 真正能不能自动接入由适配器自己声明（``describe()``）；
#: 设 ``False`` 的宿主会被如实报成"未支持"，**绝不假装能装**。
REGISTRY = (
    ("codex", "adapters.codex.adapter", "ADAPTER", True),
    ("claude_code", "adapters.claude_code.adapter", "ADAPTER", True),
    # WorkBuddy：用户级配置入口可用（实测），失败与成功走同一事件 ⇒ 单通道。
    # （协议细节属于适配器，本层不写。）
    ("workbuddy", "adapters.workbuddy.adapter", "ADAPTER", True),
    ("antigravity", "adapters.antigravity.adapter", "ADAPTER", True),
)


def _entries():
    """把 ``REGISTRY`` 归一成 ``(name, module_path, attr, auto)`` 四元组序列。"""
    out = []
    for item in REGISTRY:
        name, mod, attr = item[0], item[1], item[2]
        auto = bool(item[3]) if len(item) > 3 else False
        out.append((name, mod, attr, auto))
    return out


def providers():
    """``doctor`` / ``installer`` 消费的**三元素视图**：``(名字, 模块路径, 属性名)``。

    保留这个视图是为了让既有的"provider 表"姿势继续成立（doctor 的只读诊断、
    installer 的 provider 接线都按三元组工作），同时把"名单的唯一来源"挪到本层。
    """
    return tuple((n, m, a) for n, m, a, _auto in _entries())


def load(name):
    """按名字装载适配器实例；装载失败返回 ``None``（**不抛**，交由调用方如实报告）。"""
    for n, mod, attr, _auto in _entries():
        if n != name:
            continue
        try:
            return getattr(importlib.import_module(mod), attr)
        except Exception:                                    # noqa: BLE001
            return None
    return None


def auto_capable(name):
    """该宿主是否被**声明**为可自动接入（提示位；最终以适配器自述为准）。"""
    for n, _m, _a, auto in _entries():
        if n == name:
            return auto
    return False


class UnifiedAdapter:
    """统一门面：把任意宿主适配器包成同一套五方法。

    **只读方法**（``detect`` / ``status`` / ``verify``）永远可用；
    **写方法**（``install`` / ``uninstall``）在宿主不支持自动接入时**如实失败**，
    绝不静默假装成功。
    """

    def __init__(self, name, adapter, auto=True):
        self.name = name
        self._adapter = adapter
        self._auto = bool(auto)

    # ── 内省 ─────────────────────────────────────────────────────────────
    @property
    def adapter(self):
        """底层适配器实例（``None`` 表示这个宿主当前装载不出来）。"""
        return self._adapter

    @property
    def available(self):
        """适配器是否成功装载（装载不出来 = 宿主实现缺失或损坏）。"""
        return self._adapter is not None

    # ── 只读：detect ─────────────────────────────────────────────────────
    def detect(self):
        """**只读**回答"宿主在不在、能不能自动接入"。绝不写任何文件。

        :returns: ``{"present", "config_path", "auto_supported", "supported", "reason"}``
        """
        if self._adapter is None:
            return {"present": False, "config_path": None, "auto_supported": False,
                    "supported": False,
                    "reason": "找不到该宿主的适配器实现（模块未能装载）"}
        try:
            desc = self._adapter.describe() or {}
        except Exception as e:                               # noqa: BLE001
            return {"present": False, "config_path": None, "auto_supported": False,
                    "supported": False,
                    "reason": "读取适配器声明时出错（%s）" % type(e).__name__}
        try:
            loc = self._adapter.locate_hook() or {}
        except Exception:                                    # noqa: BLE001
            loc = {}
        present = bool(loc.get("config_exists"))
        supported = bool(desc.get("supported"))
        return {"present": present,
                "config_path": loc.get("config_path") or desc.get("config_path"),
                "auto_supported": bool(self._auto and supported),
                "supported": supported,
                "reason": loc.get("reason") or desc.get("note") or ""}

    # ── 只读：status（四态 + 未支持）─────────────────────────────────────
    def status(self):
        """**只读**统一状态。四态取 ``doctor`` 的同一套词，另加"未支持"。

        :returns: ``{"state", "healthy", "reason"}``
        """
        from adapters import doctor
        if self._adapter is None:
            return {"state": "未支持", "healthy": False,
                    "reason": "找不到该宿主的适配器实现（模块未能装载）"}
        res = doctor.check_agent(self._adapter)
        state = res.get("state")
        # 宿主声明了"不可自动接入"时，把"未配置/异常"如实地归为"未支持"——
        # 否则用户会以为"跑一次 install 就好了"，而其实是本就没有安装面。
        if not self._auto and state != doctor.STATE_READY:
            state = "未支持"
        return {"state": state, "healthy": bool(res.get("healthy")),
                "reason": res.get("reason") or "",
                "raw": res}

    # ── 只读：verify ─────────────────────────────────────────────────────
    def verify(self, expect="install"):
        """**只读**确认"当前是不是目标状态"。委托既有 installer 的只读验证。"""
        from adapters import installer
        if self._adapter is None:
            return {"ok": False, "reason": "找不到该宿主的适配器实现"}
        ok, why, _p = installer.verify(self._adapter, expect=expect)
        return {"ok": bool(ok), "reason": why}

    # ── 写：install / uninstall（委托既有 installer）─────────────────────
    def install(self, interpreter=None, dry_run=False):
        """接入该宿主。**委托** `installer.apply`（备份 → 原子写 → 验证 → 失败回滚）。"""
        return self._write("install", interpreter=interpreter, dry_run=dry_run)

    def uninstall(self, dry_run=False):
        """关闭该宿主。**委托** `installer.apply`，只删属于我们的那一条。"""
        return self._write("uninstall", dry_run=dry_run)

    def _write(self, mode, interpreter=None, dry_run=False):
        from adapters import installer
        if self._adapter is None:
            return {"ok": False, "changed": False, "actions": [], "backup": None,
                    "rolled_back": False,
                    "reason": "找不到该宿主的适配器实现（模块未能装载）"}
        if not self._auto:
            return {"ok": False, "changed": False, "actions": [], "backup": None,
                    "rolled_back": False,
                    "reason": "该宿主尚未声明可自动接入（只能手工配置）"}
        return installer.apply(self._adapter, mode, interpreter=interpreter, dry_run=dry_run)


def discover(names=None):
    """按注册表装载全部（或指定）宿主，返回 ``{名字: UnifiedAdapter}``。

    **不静默跳过**：名单里有的宿主一定会出现在结果里 —— 装载失败也会得到一个
    可被 `status()` 如实报"未支持"的门面，而不是凭空消失。
    """
    wanted = [n for n, _m, _a, _auto in _entries()] if not names else list(names)
    table = {n: (m, a, auto) for n, m, a, auto in _entries()}
    out = {}
    for n in wanted:
        if n not in table:
            out[n] = UnifiedAdapter(n, None, auto=False)
            continue
        mod, attr, auto = table[n]
        try:
            adapter = getattr(importlib.import_module(mod), attr)
        except Exception:                                    # noqa: BLE001
            adapter = None
        out[n] = UnifiedAdapter(n, adapter, auto=auto)
    return out


def get(name):
    """按名字取回**单个**统一门面；未知名字抛 ``LookupError``（不返回 None 让人漏判）。"""
    if name not in {n for n, _m, _a, _auto in _entries()}:
        raise LookupError("未登记的宿主: %s" % name)
    return discover([name])[name]


def known():
    """已登记的宿主名字（元组，顺序即登记顺序）。"""
    return tuple(n for n, _m, _a, _auto in _entries())
