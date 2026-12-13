"""Experience 数据校验（从 serve.py 的 validate_experience 迁入 Store 层，语义不变）。

规则（Step 2/3 冻结的语义，仅换家不换规则）：
  - 必需字段：id/category/title/common_causes/checks/hints/source/created_at
  - 不接受任何额外字段（match / failure_type 等）
  - category 必须是 8 个 canonical category 之一
  - local 层面 source 必须为 'local'
  - 三个列表字段必须是非空字符串列表

repair_policy 的**跨层类型契约**（本模块是唯一裁决处）：
  - 接口层（仓储读写、serve、5D 看到的）恒为 **dict | None**；
  - DB 列（TEXT）恒为 **JSON 文本 | NULL**；
  - 校验层接受 dict / JSON 字符串 / None 三种输入并一律归一为 dict | None
    （字符串形态兼容 5A 之前写入的既有库与交换文件，无需数据迁移）；
  - **不做 mode 白名单**：策略是否合法由 5D 的 `_project_policy` 裁决
    （非法 → `POLICY_INVALID` → 最保守），store 不越权替它判断。
"""

import json

CANONICAL_CATEGORIES = [
    "command_not_found",
    "path_not_found",
    "dependency",
    "version_conflict",
    "env_config",
    "permission",
    "git_state",
    "port_occupied",
]

REQUIRED_EXP_FIELDS = ["id", "category", "title", "common_causes", "checks", "hints", "source", "created_at"]
# repair_policy 是 schema 的合法字段（Step 5A）；updated_at 由系统管理，不在用户可提交字段内
ALLOWED_EXP_FIELDS = set(REQUIRED_EXP_FIELDS) | {"repair_policy"}
EDITABLE_EXP_FIELDS = {"title", "category", "common_causes", "checks", "hints"}
IMMUTABLE_EXP_FIELDS = {"id", "source", "created_at"}


def _norm_str_list(value, field, errors, desc):
    if not isinstance(value, list):
        errors.append(f"{desc}: {field} 必须是字符串数组")
        return []
    out = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            errors.append(f"{desc}: {field} 含非字符串或空项")
            continue
        out.append(v.strip())
    return out


# ---------------------------------------------------------------------------
# repair_policy 类型契约：接口层 dict|None ←→ DB 列 JSON 文本|NULL
# ---------------------------------------------------------------------------

def coerce_repair_policy(value, errors, desc):
    """校验并归一 repair_policy。返回 **dict | None**（永不返回字符串）。

      None       → None            未声明策略（5D：与 builtin 同权）
      dict       → dict            规范形态
      JSON 字符串 → dict            兼容既有库 / 交换文件里的文本形态
      其它       → 记错误，返回 None（调用方据 errors 拒绝，不会静默放行）
    """
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            errors.append(f"{desc}: repair_policy 字符串不是合法 JSON")
            return None
        if isinstance(parsed, dict):
            return parsed
        errors.append(f"{desc}: repair_policy 字符串必须是 JSON object")
        return None
    errors.append(f"{desc}: repair_policy 必须是 JSON object / JSON 字符串 / null")
    return None


def policy_to_column(policy):
    """接口层 `dict | None` → DB 列（TEXT）形态：JSON 文本 | NULL。"""
    if policy is None or isinstance(policy, str):
        return policy            # 已是文本 / NULL：原样写（不改写调用方数据）
    return json.dumps(policy, ensure_ascii=False)


def policy_from_column(raw):
    """DB 列（TEXT）形态 → 接口层 `dict | None`。

    容错策略：非 JSON 或非 object 的遗留值**原样返回**（保持字符串），
    **绝不静默变 None** —— 那会把 5D 的 `POLICY_INVALID`（最保守）静默升级为
    "未声明策略"（→ 可注入），方向不安全。
    """
    if raw is None or isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return raw
        return parsed if isinstance(parsed, dict) else raw
    return raw


def validate_experience(obj, desc="记录"):
    """校验单条 experience。返回 (normalized_dict, errors_list)。"""
    errors = []
    if not isinstance(obj, dict):
        return None, [f"{desc}: 不是 JSON object"]

    extra = sorted(set(obj.keys()) - ALLOWED_EXP_FIELDS)
    if extra:
        errors.append(f"{desc}: 含不允许的字段 {extra}（不接受 match / failure_type 等额外匹配字段）")
    missing = [f for f in REQUIRED_EXP_FIELDS if f not in obj]
    if missing:
        errors.append(f"{desc}: 缺少必需字段 {missing}")

    norm = {}
    for f in ("id", "category", "title", "source", "created_at"):
        v = obj.get(f)
        if not isinstance(v, str) or not v.strip():
            if f not in missing:
                errors.append(f"{desc}: {f} 必须是非空字符串")
            continue
        norm[f] = v.strip()

    if "category" in norm and norm["category"] not in CANONICAL_CATEGORIES:
        errors.append(f"{desc}: category 非法 {norm['category']!r}，必须是 {CANONICAL_CATEGORIES} 之一")
    if "source" in norm and norm["source"] != "local":
        errors.append(f"{desc}: source 必须为 'local'（得到 {norm['source']!r}）；builtin 经验不可导入为 local")

    for f in ("common_causes", "checks", "hints"):
        if f in obj:
            norm[f] = _norm_str_list(obj.get(f), f, errors, desc)
            if not norm[f]:
                errors.append(f"{desc}: {f} 不能为空")

    if "repair_policy" in obj:
        norm["repair_policy"] = coerce_repair_policy(obj["repair_policy"], errors, desc)
    return norm, errors
