"""Agent Adapter 契约（V2 第一阶段 · C1）。

**本文件只定义契约。** 它刻意做到"三无"：

- **无 I/O**：不读写任何文件、不开连接、不起进程（因此连 ``os`` 都不 import）；
- **不依赖 ``core``**：不认识指纹、脱敏、判定、存储中的任何一个；
- **不含任何具体宿主的专有名词**：事件名、回注字段名、配置文件名、宿主名一概不出现。

这样做的理由：宿主差异（事件怎么触发、字段叫什么、结果怎么回注）**全部收敛到适配器里**，
契约本身必须保持通用 —— 否则每加一个宿主就要改一次契约，契约就退化成了又一个"写死"。

三层分工（本文件只描述第 1 层与第 3 层的边界）
────────────────────────────────────────────────────────────────────────
    宿主  ──►  适配器（本契约）  ──►  接线层  ──►  core
            翻译 + 归一化          编排/记录      业务判定（与宿主无关）

- **适配器（本文件）**：把"某家的原始事件"翻译成统一事件，把"统一事件的注入文本"包装成
  某家认识的输出协议。**不判定、不记录、不注入**。
- **接线层**（本阶段尚不存在）：夹紧/脱敏编排、落库、指纹分析、推进链路、开确认单、
  轴 1 注入闸门、去重状态、观测日志。**与宿主无关**，新增宿主时它一行都不动。
- **core**：`analyze` / `redact_event` / `collect_context` / `advance_from_hook` /
  `build_injection` / store。**永远不认识宿主**。

两条不得越界的红线
────────────────────────────────────────────────────────────────────────
1. **"这次是不是失败"由 core 说了算**，适配器不判定。宿主可能提供"仅失败时触发"的事件，
   那只用于决定"这次要不要跑"，不参与任何结论。
2. **缺字段就是缺**：统一事件里拿不到的字段一律为 ``None`` / ``""``，**不猜、不填占位语义**。
"""

import abc
import dataclasses
import typing

# 退出码姿态：宿主链路一律 **fail-open** —— 永远回 0，绝不阻塞 Agent。
# 这与"数据层不可用就不记录但不阻塞"是同一条姿态。
FAILEXIT_EXIT_CODE = 0

# 统一事件里"必须有值"的字段（拿不到时也必须显式给 None/""，不能缺键）
REQUIRED_FIELDS = ("tool_name", "tool_input", "tool_result_text")

# 身份类字段：用于把同一次判定的事件关联起来；**缺失就为 None，绝不编造**
IDENTITY_FIELDS = ("session_id", "turn_id", "tool_use_id")

# 可选字段：能取到就带上，取不到留默认值
OPTIONAL_FIELDS = ("host", "raw", "cwd", "stdin_bytes", "truncated", "clamp_stats")


@dataclasses.dataclass(frozen=True)
class AgentEvent:
    """与宿主无关的统一事件 —— 所有适配器的**共同输出**、接线层的**唯一输入**。

    字段分三组，语义不可混用：

    - **原始证据** ``raw``：脱敏之后的宿主原始事件（落库/审计用）。适配器给的是
      **已脱敏**的对象 —— "分析只吃脱敏后的内容"这条不变量由适配器 + 接线层共同守住。
    - **分析三要素** ``tool_name`` / ``tool_input`` / ``tool_result_text``：
      ``tool_result_text`` 是**归一后的错误文本**（不同宿主给的是不同形态，统一在这里抹平）。
    - **身份与规模** ``session_id`` / ``turn_id`` / ``tool_use_id`` / ``cwd`` /
      ``stdin_bytes`` / ``truncated`` / ``clamp_stats``：只用于关联与规模审计，
      **不参与任何判定**（判定只看 core 的结论）。

    ``frozen``：适配器交出去之后，接线层拿到的事件不允许被就地改写 ——
    避免"翻译结果"在链路中途被悄悄变形。
    """

    # 原始证据（脱敏后）
    raw: typing.Optional[dict] = None
    # 分析三要素
    tool_name: typing.Optional[str] = None
    tool_input: typing.Optional[dict] = None
    tool_result_text: str = ""
    # 身份（缺即 None）
    session_id: typing.Optional[str] = None
    turn_id: typing.Optional[str] = None
    tool_use_id: typing.Optional[str] = None
    # 宿主名（哪个适配器产出的）
    host: str = ""
    # 规模与卫生信息
    cwd: typing.Optional[str] = None
    stdin_bytes: int = 0
    truncated: bool = False
    clamp_stats: typing.Optional[dict] = None


class AgentAdapter(abc.ABC):
    """宿主适配器契约。

    一个适配器只回答三个问题（**抽象方法，必须实现**）：

    1. ``parse`` —— 宿主给我的那段原始载荷是什么形状？（宿主 I/O 与 JSON 解析在这一层）
    2. ``normalize`` —— 把**脱敏后**的原始事件翻译成统一事件（字段名/结果形态在这一层抹平）
    3. ``wrap_injection`` —— 我要把这段注入文本写成什么输出，才能被宿主认出来？

    其余五个方法**已声明但本阶段不实现**（安装器阶段再填）：
    ``event_map`` / ``describe`` 提供可用默认值，``install`` / ``uninstall`` / ``verify``
    显式抛 ``NotImplementedError`` —— 宁可明确说不支持，也不假装能做。
    """

    #: 适配器标识（注册表键、事件里的 host 值）。必须是小写 ASCII 标识符。
    name: str = ""
    #: 给人看的名字（安装器列表里显示）。
    display_name: str = ""

    # ── 必须实现（本阶段）──────────────────────────────────────────────────
    @abc.abstractmethod
    def parse(self, stdin_str: str, stdin_info: typing.Optional[dict] = None) -> dict:
        """把宿主投递的原始载荷解析成事件对象（**只做形状解析，不做业务**）。

        :param stdin_str: 宿主投递的原始文本。
        :param stdin_info: 读取信息（原始字节数、是否被截断等）；宿主未提供时可为 ``None``。
        :returns: 事件对象（``dict``）。解析失败时返回 ``{}`` 并自行留痕，**不抛异常**。
        """

    @abc.abstractmethod
    def normalize(self, safe_obj: typing.Optional[dict]) -> AgentEvent:
        """把**脱敏后**的原始事件翻译成统一事件。

        必须在这一步把宿主特有的结果形态归一成 ``tool_result_text``（字符串），
        并把身份字段映射到 ``session_id`` / ``turn_id`` / ``tool_use_id``（取不到就 ``None``）。
        """

    @abc.abstractmethod
    def wrap_injection(self, text: typing.Optional[str]) -> typing.Optional[str]:
        """把注入文本包装成宿主认识的输出协议。

        :returns: 应写到标准输出的字符串；``text`` 为空时返回 ``None``（本次不注入）。
        """

    # ── 已声明、本阶段不实现（安装器阶段）─────────────────────────────────
    def event_map(self) -> dict:
        """声明该宿主的事件接线：``{"on_tool_result": str|None, "on_tool_failure": str|None}``。

        ``on_tool_failure`` 为 ``None`` 表示**该宿主没有独立的失败事件**，此时接线层
        回落统一通道 —— 失败与否仍由 core 判定，宿主只决定"这次要不要跑"。
        """
        return {"on_tool_result": None, "on_tool_failure": None}

    def describe(self) -> dict:
        """能力声明（供只读探测器使用）。默认"未声明任何能力"。"""
        return {"host": self.name or "", "display_name": self.display_name or "",
                "config_path": None, "supported": False,
                "note": "本阶段只定义契约，未实现探测"}

    def locate_hook(self) -> dict:
        """**只读**定位本宿主上属于 Resolution 的那条 hook 配置。

        宿主专属的知识（配置文件在哪、配置长什么样、哪条命令是我们的）**只允许出现在适配器里**；
        doctor 只消费本方法的返回值。

        :returns: ``{"config_path", "config_exists", "entry_found", "script_path",
                     "interpreter", "reason"}``。默认实现返回"未声明/不支持"。
        """
        return {"config_path": None, "config_exists": False, "entry_found": False,
                "script_path": None, "interpreter": None,
                "reason": "该适配器未声明 hook 定位能力"}

    # ---- 已声明、供安装器使用（仍非抽象：不支持的宿主天然降级）-----------
    def build_entry(self, interpreter=None):
        """返回"属于我们的那一条 hook 配置"（**本宿主形状**）。

        安装器只负责备份/写入/验证/回滚，**不知道条目长什么样** —— 那是本方法的事。
        """
        raise NotImplementedError("该适配器不支持自动安装")

    def apply_config(self, config, mode):
        """按 ``mode`` 把配置改成目标状态。

        :returns: ``(新配置, 人类可读动作列表)``。**必须只动属于我们的条目**，
                  其余原样保留；已是目标状态时返回**等值**配置（安装器据此判定幂等）。
        """
        raise NotImplementedError("该适配器不支持自动安装")

    def install(self) -> None:
        raise NotImplementedError("安装器阶段再实现")

    def uninstall(self) -> None:
        raise NotImplementedError("安装器阶段再实现")

    def verify(self) -> None:
        raise NotImplementedError("安装器阶段再实现")


# ── 注册表（本阶段最小结构：登记 / 取回 / 列名，初始为空）────────────────────
_REGISTRY: typing.Dict[str, AgentAdapter] = {}


def register(adapter: AgentAdapter) -> None:
    """登记一个适配器。

    **拒绝重复登记**（不覆盖已登记的实例）—— 覆盖会让"到底装的是哪个实现"变得不可查。
    """
    name = getattr(adapter, "name", "") or ""
    if name in _REGISTRY:
        raise ValueError("适配器已登记，拒绝覆盖: %s" % name)
    _REGISTRY[name] = adapter


def get(name: str) -> AgentAdapter:
    """按名字取回适配器；**未登记时抛 ``LookupError``**（不返回 ``None``，避免漏判）。"""
    try:
        return _REGISTRY[name]
    except KeyError:
        raise LookupError("未登记的适配器: %s" % name) from None


def known() -> typing.Tuple[str, ...]:
    """已登记的适配器名字（元组，顺序即登记顺序）。"""
    return tuple(_REGISTRY)
