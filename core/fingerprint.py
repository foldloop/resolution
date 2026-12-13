#!/usr/bin/env python3
"""
Resolution 第四阶段 —— 失败指纹解析器（V1，纯确定性规则，无 ML / 无向量 / 无 LLM）。

设计原则（来自第四阶段任务书）：
  1. 只用稳定证据：FullyQualifiedErrorId、Exception 类型、CategoryInfo、Exit code、稳定错误码
  2. 自然语言文本只做辅助，绝不作为指纹主键（Windows 本地化文案不可靠）
  3. 严格分层：evidence（原始证据，宿主提供）与 inference（Resolution 推断）绝不清混
  4. 简单 / 稳定 / 可解释 / 可重复

输出结构：
  {
    "evidence":   { 原始证据字段，逐字来自 tool_response / tool_input },
    "inference":  { is_failure, failure_type, key_entity, fingerprint, confidence, rule }
  }
"""

import json
import os
import re

# ---------------------------------------------------------------------------
# 规则表加载(外置于 signatures/rules.json)
# 缺失时立即报错——静默回退到空规则表会让全部检测失效,必须显式暴露。
# ---------------------------------------------------------------------------

_RULES_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "signatures", "rules.json"
)

with open(_RULES_PATH, encoding="utf-8") as _f:
    RULES = json.load(_f)

# ---------------------------------------------------------------------------
# 信号提取（全部来自原始文本，正则可解释）
# ---------------------------------------------------------------------------

RE_FQID = re.compile(r"\+\s*FullyQualifiedErrorId\s*:\s*([^\r\n]+)")
RE_EXCEPTION = re.compile(r"\b([A-Z][A-Za-z]+Exception)\b")
RE_CATEGORY = re.compile(r"\+\s*CategoryInfo\s*:\s*([^:\r\n]+):\s*\(([^)]*)\)")
RE_EXIT_CODE = re.compile(r"Exit code:\s*(\d+)")
RE_NPM_ERR = re.compile(r"npm ERR!\s*code\s+(\S+)")
RE_GIT_ERR = re.compile(r"error:\s*([^\r\n]+)")


def extract_evidence(tool_name, tool_input, tool_response):
    """第一层：从原始数据中提取信号。所有字段都标注来源，不做解释。"""
    text = tool_response or ""
    cmd = ""
    if isinstance(tool_input, dict):
        cmd = tool_input.get("command", "") or ""

    ev = {
        "tool_name": tool_name,
        "command": cmd,
        "fqid": None,            # + FullyQualifiedErrorId : X
        "exception": None,       # XxxException
        "category": None,        # + CategoryInfo : X : (target) [operation]
        "category_target": None, # CategoryInfo 括号里的目标实体
        "exit_code": None,       # "Exit code: N"（apply_patch 文本内嵌）
        "npm_code": None,        # npm ERR! code X
        "git_error": None,       # git "error: ..."
    }

    m = RE_FQID.search(text)
    if m:
        ev["fqid"] = m.group(1).strip()

    m = RE_EXCEPTION.search(text)
    if m:
        ev["exception"] = m.group(1)

    m = RE_CATEGORY.search(text)
    if m:
        ev["category"] = m.group(1).strip()
        ev["category_target"] = m.group(2).strip()

    m = RE_EXIT_CODE.search(text)
    if m:
        ev["exit_code"] = m.group(1)

    m = RE_NPM_ERR.search(text)
    if m:
        ev["npm_code"] = m.group(1)

    m = RE_GIT_ERR.search(text)
    if m:
        ev["git_error"] = m.group(1).strip()

    return ev


# ---------------------------------------------------------------------------
# 失败判定与分类（规则数据外置于 signatures/rules.json；代码只负责加载与匹配）
# 下两行保留旧名字，供既有引用兼容。
# ---------------------------------------------------------------------------

EXCEPTION_TYPE_MAP = RULES["exception_map"]

FQID_TYPE_MAP = RULES["fqid_map"]


def _norm_path(p):
    """路径规范化：统一斜杠、去尾部空白、小写。保持相对形式（不含盘符）。"""
    p = (p or "").strip().strip("'\"")
    p = p.replace("\\", "/")
    m = re.match(r"^[A-Za-z]:(/.+)$", p)
    if m:
        p = m.group(1)          # 去盘符 → 相对化
    return p.lower()


def _norm_cmd(name):
    return (name or "").strip().lower()


def _split_target(target):
    """CategoryInfo 括号内格式为 '(实体:类型)'，去掉尾部类型后缀。
    注意不能用 split(':')[0]——盘符冒号会切断路径。"""
    t = (target or "").strip()
    m = re.match(r"^(.*):(\w+)$", t, re.S)
    return m.group(1) if m else t


def classify(ev, text=""):
    """第二层：Resolution 推断。返回 (is_failure, failure_type, key_entity, rule, confidence)。
    text 为原始 tool_response,供 text_rules 模式匹配使用。"""
    fqid = ev.get("fqid") or ""
    fqid_head = fqid.split(",")[0].strip()
    exc = ev.get("exception")
    target = ev.get("category_target") or ""
    category = ev.get("category") or ""

    def _entity_for(ftype):
        # COMMAND_NOT_FOUND 的实体取命令名；其余取路径/目标
        entity = _split_target(target)
        if ftype == "COMMAND_NOT_FOUND":
            return _norm_cmd(entity)
        if ftype in ("ITEM_NOT_FOUND", "PATH_NOT_FOUND", "FILE_NOT_FOUND"):
            return _norm_path(entity)
        return _norm_cmd(entity)

    # —— 优先级 1：Exception 类型 ——
    if exc and exc in EXCEPTION_TYPE_MAP:
        ftype = EXCEPTION_TYPE_MAP[exc]
        return True, ftype, _entity_for(ftype), f"exception:{exc}", 0.9

    # —— 优先级 2：FQID 首段（不本地化） ——
    if fqid_head in FQID_TYPE_MAP:
        ftype = FQID_TYPE_MAP[fqid_head]
        return True, ftype, _entity_for(ftype), f"fqid:{fqid_head}", 0.85

    # —— 优先级 3：CategoryInfo 类别（PowerShell 标准类别，不本地化） ——
    if category:
        if category.startswith("ObjectNotFound"):
            # 用 FQID 上下文区分"命令不存在"与"路径不存在"
            if "CommandNotFound" in fqid:
                return True, "COMMAND_NOT_FOUND", _entity_for("COMMAND_NOT_FOUND"), "category:ObjectNotFound+fqid", 0.75
            if fqid:
                return True, "ITEM_NOT_FOUND", _entity_for("ITEM_NOT_FOUND"), "category:ObjectNotFound+fqid", 0.7
            return True, "OBJECT_NOT_FOUND", _norm_cmd(target.split(":")[0]), "category:ObjectNotFound", 0.5
        if category.startswith("PermissionDenied"):
            return True, "PERMISSION_DENIED", _norm_path(target.split(":")[0]), "category:PermissionDenied", 0.7
        if category.startswith("InvalidArgument"):
            return True, "INVALID_ARGUMENT", "", "category:InvalidArgument", 0.6

    # —— npm 错误码（ERESOLVE 等映射为更具体的类别） ——
    if ev.get("npm_code"):
        code = ev["npm_code"]
        ftype = RULES["npm_code_map"].get(code) or RULES["npm_code_map"].get("*", "NPM_ERROR")
        return True, ftype, code.lower(), "npm_code", 0.85

    # —— 文本稳定模式（text_rules；置于泛化分支之前，更专的模式优先） ——
    for tr in RULES["text_rules"]:
        pats = tr["pattern"] if isinstance(tr["pattern"], list) else [tr["pattern"]]
        if any(re.search(p, text) for p in pats):
            entity = None
            if tr.get("entity_regex"):
                me = re.search(tr["entity_regex"], text)
                if me:
                    entity = me.group(1).strip().lower()
            return (
                True,
                tr["failure_type"],
                entity,
                f"text:{tr['id']}",
                tr.get("confidence", 0.7),
            )

    if ev.get("git_error"):
        g = re.sub(r"[`'\"]", "", ev["git_error"]).strip().lower()
        g = re.sub(r"\s+", " ", g)
        return True, "GIT_ERROR", g[:80], "git_error", 0.8

    if ev.get("exit_code") is not None and ev["exit_code"] != "0":
        return True, "PATCH_EXIT", f"exit={ev['exit_code']}", "exit_code", 0.6

    # —— 没有任何稳定标识：识别盲区，如实标注 ——
    return False, None, None, "no_stable_signal", 0.0


def fingerprint_of(failure_type, key_entity):
    """V1 指纹：failure_type + 规范化实体。可解释、可重复。不含自然语言文案。"""
    if not failure_type:
        return None
    if key_entity:
        return f"{failure_type}|{key_entity}"
    return f"{failure_type}|*"


def analyze(tool_name, tool_input, tool_response):
    """总入口：返回 {evidence, inference}。"""
    ev = extract_evidence(tool_name, tool_input, tool_response)
    is_fail, ftype, entity, rule, conf = classify(ev, text=tool_response or "")
    fp = fingerprint_of(ftype, entity)
    return {
        "evidence": ev,
        "inference": {
            "is_failure": is_fail,
            "failure_type": ftype,
            "key_entity": entity,
            "fingerprint": fp,
            "rule": rule,
            "confidence": conf,
        },
    }
