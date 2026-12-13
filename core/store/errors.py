"""Store 层错误。Web 层把它映射为 HTTP 响应。"""


class StoreError(Exception):
    """带语义状态码的数据层错误（校验失败 / 冲突 / 未找到等）。"""

    def __init__(self, status, message, extra=None):
        super().__init__(message)
        self.status = status          # 语义化的 HTTP 状态（400/404/409/503）
        self.message = message
        self.extra = extra or {}


class SchemaVersionError(StoreError):
    """`schema_meta.schema_version` 不可用（M7 Step 3）。

    **与"数据库损坏"严格区分**：库文件本身可能是好的，只是版本号这一行坏了、或来自更新的
    程序。CLI / confirm 单独捕获它并原样报出 —— 否则会被通用 `except Exception` 兜成
    "数据层不可用"，把排障方向带偏（V0.1.1 的 P1-1 是同一类教训）。

    `kind`：
      `future`   版本号 > 本程序支持的 `SCHEMA_VERSION` ⇒ **拒绝打开**
      `corrupt`  版本号不是整数 ⇒ **拒绝打开**

    数据根由调用方在报错时补（与 CLI 既有的"（数据根：…）"行一致，不塞进这里）。
    """

    def __init__(self, kind, declared, supported):
        self.kind = kind
        self.declared = declared
        self.supported = supported
        if kind == "future":
            message = ("数据库 schema 版本为 v%s，**来自更新的版本**，而本程序只支持到 v%d。"
                       "请升级程序，或确认数据根选对了。" % (declared, supported))
        else:
            message = ("数据库 schema_version 不是整数（读到了 %r）—— 版本号这一行坏了，"
                       "库内容未必有问题。请先备份 resolution.db 再处理。" % (declared,))
        super().__init__(409, message,
                         {"kind": kind, "declared": declared, "supported": supported})