#!/usr/bin/env python3
"""Step 5C 测试：纯函数诊断层（core/diagnosis.py）。

覆盖：
  - 确定性（同输入同输出、内容寻址 diagnosis_id）
  - 无 I/O（禁用 open/subprocess、无 stdout/stderr）
  - observed / candidates / missing 三层分离（候选绝不出现在观察里）
  - 4 个第一批类别（dependency / command_not_found / path_not_found / port_occupied）
  - 其余 4 类不硬猜（insufficient_evidence / unsupported）
  - experience 有/无、history 有/无（只作支持性事实，不改变候选与置信度）
  - 不修改输入对象
  - 无动作字段（禁止 Decision / Auto-Fix 类输出）
"""

import builtins
import copy
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import (  # noqa: E402
    AMBIGUOUS, DIAGNOSED, HIGH, INSUFFICIENT, LOW, MEDIUM, UNSUPPORTED,
    IMPLEMENTED_CATEGORIES, diagnose,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def inf_of(tool_name, tool_input, tool_response):
    return analyze(tool_name, tool_input, tool_response)


def _digest(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# 语料（真实形态：PowerShell FQID / Python / Node / npm / git / 端口）
# ---------------------------------------------------------------------------

PS_CMD_NOT_FOUND = (
    "foo : The term 'foo' is not recognized as the name of a cmdlet, function, script file, "
    "or operable program.\n"
    "At line:1 char:1\n+ foo --version\n"
    "+ CategoryInfo          : ObjectNotFound: (foo:String) [], CommandNotFoundException\n"
    "+ FullyQualifiedErrorId : CommandNotFoundException\n"
)

PS_PATH_NOT_FOUND = (
    "Get-Content : Cannot find path 'C:\\nope\\x.txt' because it does not exist.\n"
    "+ CategoryInfo          : ObjectNotFound: (C:\\nope\\x.txt:String) [Get-Content], "
    "ItemNotFoundException\n"
    "+ FullyQualifiedErrorId : PathNotFound,C:\\nope\\x.txt\n"
)

PY_DEP = "Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n    import requests\nModuleNotFoundError: No module named 'requests'\n"
PY_DEP_IMPORT = "Traceback (most recent call last):\n  File \"app.py\", line 3, in <module>\n    from . import broken\nImportError: cannot import name 'broken'\n"
NODE_DEP = "node:internal/modules/cjs/loader:1078\n  throw err;\nError: Cannot find module 'express'\n"
NPM_ERESOLVE = "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve dependency tree\n"
NPM_E404 = "npm ERR! code E404\nnpm ERR! 404 Not Found - GET https://registry.npmjs.org/not-a-pkg\n"
PORT_IN_USE = "Error: listen EADDRINUSE: address already in use :::3000\n    at Server.setupListenHandle\n"
GIT_CONFLICT_TXT = "Auto-merging a.txt\nCONFLICT (content): Merge conflict in a.txt\n"
GIT_ERROR_TXT = "error: Your local changes to the following files would be overwritten by merge:\n\ta.txt\n"
PS_PERMISSION = (
    "Get-Content : Access to the path 'C:\\Windows\\x.txt' is denied.\n"
    "+ CategoryInfo          : PermissionDenied: (C:\\Windows\\x.txt:String) [Get-Content], "
    "UnauthorizedAccessException\n"
    "+ FullyQualifiedErrorId : UnauthorizedAccess\n"
)
PS_PARAM = (
    "Get-ChildItem : Cannot bind parameter 'Path'.\n"
    "+ CategoryInfo          : InvalidArgument: (:) [Get-ChildItem], ParameterBindingException\n"
    "+ FullyQualifiedErrorId : ParameterBindingValidation\n"
)

INF_PY = inf_of("Bash", {"command": "python app.py"}, PY_DEP)
INF_PY_IMPORT = inf_of("Bash", {"command": "python app.py"}, PY_DEP_IMPORT)
INF_NODE = inf_of("Bash", {"command": "node index.js"}, NODE_DEP)
INF_NPM = inf_of("Bash", {"command": "npm install"}, NPM_ERESOLVE)
INF_NPM_PLAIN = inf_of("Bash", {"command": "npm install not-a-pkg"}, NPM_E404)
INF_CMD = inf_of("Bash", {"command": "foo --version"}, PS_CMD_NOT_FOUND)
INF_PATH = inf_of("Bash", {"command": "cat C:\\nope\\x.txt"}, PS_PATH_NOT_FOUND)
INF_PORT = inf_of("Bash", {"command": "npm run dev"}, PORT_IN_USE)
INF_GIT_CONFLICT = inf_of("Bash", {"command": "git merge dev"}, GIT_CONFLICT_TXT)
INF_GIT_ERROR = inf_of("Bash", {"command": "git checkout ."}, GIT_ERROR_TXT)
INF_PERM = inf_of("Bash", {"command": "cat C:\\Windows\\x.txt"}, PS_PERMISSION)
INF_PARAM = inf_of("Bash", {"command": "ls -Path"}, PS_PARAM)
INF_OK = inf_of("Bash", {"command": "echo hi"}, "hi\n")

EXP = {"id": "builtin-python-dep", "category": "dependency", "source": "builtin",
       "title": "Python/Node 依赖缺失", "common_causes": ["c"], "checks": ["k"], "hints": ["h"]}
HIST = {"fingerprint": "PYTHON_DEP|requests", "failure_type": "PYTHON_DEP", "count": 3,
        "first_seen": "2026-09-01T00:00:00", "last_seen": "2026-09-02T00:00:00",
        "evidence": "old evidence", "signals": ["ModuleNotFoundError"], "environment": "windows"}
CTX = {"project_root": "C:\\proj", "git_root": "C:\\proj", "cwd": "C:\\proj",
       "shell": "bash.exe", "python_version": "3.13.12", "node_version": "v22.22.2",
       "npm_version": "10.9.4", "virtual_env_set": False, "conda_prefix_set": False,
       "os": "Windows", "platform_release": "10", "collected_at": "2026-09-25T19:00:00"}

# ---------------------------------------------------------------------------
# D1 确定性
# ---------------------------------------------------------------------------
check("D1a 语料指纹符合预期（analyze 前置条件）",
      INF_PY["inference"]["fingerprint"] == "PYTHON_DEP|requests"
      and INF_CMD["inference"]["failure_type"] == "COMMAND_NOT_FOUND"
      # 注意：PATH/ITEM/FILE_NOT_FOUND 三种都归 path_not_found 类别（异常类优先，故此处为 ITEM）
      and INF_PATH["inference"]["failure_type"] in ("PATH_NOT_FOUND", "ITEM_NOT_FOUND", "FILE_NOT_FOUND")
      and INF_PORT["inference"]["failure_type"] == "PORT_IN_USE"
      and INF_NPM["inference"]["failure_type"] == "VERSION_CONFLICT"
      and INF_NPM_PLAIN["inference"]["failure_type"] == "NPM_ERROR",
      f"py={INF_PY['inference']['fingerprint']} cmd={INF_CMD['inference']['fingerprint']} "
      f"path={INF_PATH['inference']['fingerprint']} port={INF_PORT['inference']['fingerprint']} "
      f"npm={INF_NPM['inference']['fingerprint']} npm2={INF_NPM_PLAIN['inference']['fingerprint']}")

r1 = diagnose(INF_PY, context=CTX, experience=EXP, history=HIST)
r2 = diagnose(copy.deepcopy(INF_PY), context=copy.deepcopy(CTX),
              experience=copy.deepcopy(EXP), history=copy.deepcopy(HIST))
check("D1b 同输入同输出（含 diagnosis_id）", r1 == r2 and r1.to_dict() == r2.to_dict())
check("D1c diagnosis_id 内容寻址且格式确定",
      r1.diagnosis_id.startswith("dx-") and len(r1.diagnosis_id) == 15
      and r1.diagnosis_id == diagnose(INF_PY, context=CTX, experience=EXP,
                                      history=HIST).diagnosis_id)
r_diff = diagnose(INF_NODE, context=CTX)
check("D1d 不同输入 → 不同 diagnosis_id", r_diff.diagnosis_id != r1.diagnosis_id)

# ---------------------------------------------------------------------------
# D2 无 I/O
# ---------------------------------------------------------------------------
def _boom(*a, **k):
    raise AssertionError("diagnose 不允许任何 I/O")


buf_out, buf_err = io.StringIO(), io.StringIO()
with mock.patch.object(builtins, "open", _boom), \
        mock.patch.object(subprocess, "run", _boom), \
        mock.patch.object(subprocess, "Popen", _boom), \
        mock.patch.object(os, "system", _boom), \
        redirect_stdout(buf_out), redirect_stderr(buf_err):
    r_noio = diagnose(INF_PY, context=CTX, experience=EXP, history=HIST)
check("D2a 禁用 open/subprocess 后仍可诊断（无文件与进程 I/O）",
      r_noio.status == DIAGNOSED and r_noio.candidates and r_noio == r1)
check("D2b 不产生 stdout / stderr", buf_out.getvalue() == "" and buf_err.getvalue() == "")

# ---------------------------------------------------------------------------
# D3 三层分离（observed / candidates / missing）
# ---------------------------------------------------------------------------
d3 = r1.to_dict()
origins = {o["origin"] for o in d3["observed"]}
obs_values = {o["value"] for o in d3["observed"]}
causes = {c["cause"] for c in d3["candidates"]}
check("D3a observed 只来自 evidence/inference/context",
      origins <= {"evidence", "inference", "context"} and "context" in origins,
      f"origins={origins}")
check("D3b 候选原因绝不出现在 observed 中（推断 ≠ 事实）",
      bool(causes) and not (causes & obs_values)
      and not any(c in json.dumps(d3["observed"], ensure_ascii=False) for c in causes))
check("D3c observed 逐条带 field/value/origin",
      all(set(o) == {"field", "value", "origin"} for o in d3["observed"]))
check("D3d candidates 有 cause 且 basis 非空（每条候选都有观察支撑）",
      d3["candidates"] and all(c["cause"] and c["basis"] for c in d3["candidates"]))
check("D3e missing_evidence 非空且为人类可读事实",
      d3["missing_evidence"] and all(isinstance(m, str) and len(m) > 8
                                     for m in d3["missing_evidence"]))
check("D3f 无 failure 时，observed 不含任何候选性表述",
      not (causes & {o["value"] for o in diagnose(INF_OK).to_dict()["observed"]}))

# ---------------------------------------------------------------------------
# D4 四个第一批类别的诊断
# ---------------------------------------------------------------------------
c_py = diagnose(INF_PY, context=CTX)
check("D4a PYTHON_DEP|requests → dependency / diagnosed / high",
      c_py.category == "dependency" and c_py.status == DIAGNOSED and c_py.confidence == HIGH
      and c_py.rule_id == "dependency.python-missing-module"
      and any("module=requests" in b for c in c_py.candidates for b in c.basis),
      f"{c_py.status}/{c_py.confidence}/{c_py.rule_id}")
check("D4b 依赖经验/上下文：venv 未激活成为独立候选（basis 指向 context 事实）",
      any("虚拟环境" in c.cause for c in c_py.candidates)
      and any("virtual_env_set=False" in b for c in c_py.candidates for b in c.basis))

c_py_import = diagnose(INF_PY_IMPORT, context=CTX)
check("D4c 泛化 ImportError（无模块名）→ ambiguous / low（证据不足区分）",
      c_py_import.category == "dependency" and c_py_import.status == AMBIGUOUS
      and c_py_import.confidence == LOW and c_py_import.candidates,
      f"{c_py_import.status}/{c_py_import.confidence}")

c_node = diagnose(INF_NODE, context=CTX)
check("D4d NODE_DEP → dependency / diagnosed / high",
      c_node.category == "dependency" and c_node.status == DIAGNOSED
      and c_node.confidence == HIGH and c_node.rule_id == "dependency.node-missing-module"
      and any("module=express" in b for c in c_node.candidates for b in c.basis),
      f"{c_node.rule_id}/{c_node.confidence}")

c_npm = diagnose(INF_NPM_PLAIN, context=CTX)
check("D4e NPM_ERROR（非 ERESOLVE 码）→ dependency / diagnosed（npm 规则）",
      c_npm.category == "dependency" and c_npm.status == DIAGNOSED
      and c_npm.rule_id == "dependency.npm-install-error"
      and any(b.startswith("npm_code=") for c in c_npm.candidates for b in c.basis),
      f"{c_npm.status}/{c_npm.rule_id}/{c_npm.category}")

c_cmd = diagnose(INF_CMD, context=CTX)
check("D4f COMMAND_NOT_FOUND → command_not_found / diagnosed / high",
      c_cmd.category == "command_not_found" and c_cmd.status == DIAGNOSED
      and c_cmd.confidence == HIGH and c_cmd.rule_id == "command_not_found.command-missing"
      and len(c_cmd.candidates) == 3,
      f"{c_cmd.status}/{c_cmd.confidence}/{c_cmd.rule_id}")
check("D4g 命令名进入观察（CATEGORYINFO 目标）",
      any(o["field"] == "key_entity" and o["value"] == "foo" for o in c_cmd.observed))

c_path = diagnose(INF_PATH, context=CTX)
check("D4h PATH/ITEM/FILE_NOT_FOUND → path_not_found / diagnosed / high",
      c_path.category == "path_not_found" and c_path.status == DIAGNOSED
      and c_path.confidence == HIGH and c_path.rule_id == "path_not_found.path-missing"
      and any("/nope/x.txt" in b for c in c_path.candidates for b in c.basis),
      f"{c_path.status}/{c_path.confidence}/{c_path.rule_id}")

c_port_real = diagnose(INF_PORT, context=CTX)
check("D4i PORT_IN_USE（实体未知）→ port_occupied / ambiguous / low",
      c_port_real.category == "port_occupied" and c_port_real.status == AMBIGUOUS
      and c_port_real.confidence == LOW and len(c_port_real.candidates) == 3
      and c_port_real.fingerprint == "PORT_IN_USE|*",
      f"{c_port_real.status}/{c_port_real.confidence}/{c_port_real.fingerprint}")

INF_PORT_KNOWN = {"evidence": {"tool_name": "Bash", "command": "npm run dev"},
                  "inference": {"is_failure": True, "failure_type": "PORT_IN_USE",
                                "key_entity": "3000", "fingerprint": "PORT_IN_USE|3000",
                                "rule": "text:port-in-use", "confidence": 0.85}}
c_port_hi = diagnose(INF_PORT_KNOWN, context=CTX)
check("D4j PORT_IN_USE|3000（端口已知）→ diagnosed / high",
      c_port_hi.status == DIAGNOSED and c_port_hi.confidence == HIGH
      and any("port=3000" in b for c in c_port_hi.candidates for b in c.basis),
      f"{c_port_hi.status}/{c_port_hi.confidence}")

# ---------------------------------------------------------------------------
# D5 其余 4 类不硬猜 + 信息不足 + 不支持
# ---------------------------------------------------------------------------
c_perm = diagnose(INF_PERM)
check("D5a PERMISSION_DENIED（有异常类）→ insufficient_evidence / 无候选",
      c_perm.category == "permission" and c_perm.status == INSUFFICIENT
      and c_perm.confidence == LOW and c_perm.candidates == ()
      and c_perm.rule_id == "unimplemented.structural-evidence",
      f"{c_perm.status}/{c_perm.rule_id}")

c_param = diagnose(INF_PARAM)
check("D5b PARAMETER_ERROR(env_config) → insufficient_evidence（类别已知、规则未实现）",
      c_param.category == "env_config" and c_param.status == INSUFFICIENT
      and c_param.candidates == ())

c_npm_ver = diagnose(INF_NPM)
check("D5c VERSION_CONFLICT（npm_code ERESOLVE）→ insufficient_evidence",
      c_npm_ver.category == "version_conflict" and c_npm_ver.status == INSUFFICIENT
      and c_npm_ver.candidates == ())

c_git_err = diagnose(INF_GIT_ERROR)
check("D5d GIT_ERROR（git_error 结构化字段）→ insufficient_evidence",
      c_git_err.category == "git_state" and c_git_err.status == INSUFFICIENT
      and c_git_err.candidates == ())

c_git_conf = diagnose(INF_GIT_CONFLICT)
check("D5e GIT_CONFLICT（仅文本模式命中）→ unsupported",
      c_git_conf.category == "git_state" and c_git_conf.status == UNSUPPORTED
      and c_git_conf.candidates == () and c_git_conf.rule_id == "unimplemented.text-only",
      f"{c_git_conf.status}/{c_git_conf.rule_id}")

INF_CMD_NO_NAME = {"evidence": {}, "inference": {
    "is_failure": True, "failure_type": "COMMAND_NOT_FOUND", "key_entity": None,
    "fingerprint": "COMMAND_NOT_FOUND|*", "rule": "fqid:CommandNotFound", "confidence": 0.85}}
c_inc = diagnose(INF_CMD_NO_NAME)
check("D5f COMMAND_NOT_FOUND 但命令名与命令串均缺失 → insufficient_evidence / 无候选",
      c_inc.status == INSUFFICIENT and c_inc.candidates == ()
      and any("命令名" in m for m in c_inc.missing_evidence),
      f"{c_inc.status}")

INF_PATH_NO_TARGET = {"evidence": {}, "inference": {
    "is_failure": True, "failure_type": "PATH_NOT_FOUND", "key_entity": None,
    "fingerprint": "PATH_NOT_FOUND|*", "rule": "category:ObjectNotFound", "confidence": 0.7}}
c_inc2 = diagnose(INF_PATH_NO_TARGET)
check("D5g PATH_NOT_FOUND 但目标路径与命令串均缺失 → insufficient_evidence / 无候选",
      c_inc2.status == INSUFFICIENT and c_inc2.candidates == ())

INF_UNKNOWN = {"evidence": {"tool_name": "Bash"},
               "inference": {"is_failure": True, "failure_type": "TOTALLY_UNKNOWN_TYPE",
                             "key_entity": "x", "fingerprint": "TOTALLY_UNKNOWN_TYPE|x",
                             "rule": "text:whatever", "confidence": 0.6}}
c_unk = diagnose(INF_UNKNOWN)
check("D5h 未知 failure_type → unsupported / category=None",
      c_unk.status == UNSUPPORTED and c_unk.category is None
      and c_unk.rule_id == "unsupported.unknown-failure-type")

c_ok = diagnose(INF_OK)
check("D5i 非失败事件 → unsupported（不产生任何候选）",
      c_ok.status == UNSUPPORTED and c_ok.candidates == ()
      and c_ok.rule_id == "unsupported.not-a-failure")

# ---------------------------------------------------------------------------
# D6 experience 有 / 无（只作支持性事实，不改变候选与置信度）
# ---------------------------------------------------------------------------
with_exp_hist = diagnose(INF_PY, context=CTX, experience=EXP, history=HIST)  # == r1
without = diagnose(INF_PY, context=CTX)
check("D6a 无 experience → experience_id=None，支持证据中无 experience 项",
      without.experience_id is None
      and not any(s.startswith("experience:") for s in without.supporting_evidence))
check("D6b 有 experience → id 与支持证据均体现",
      with_exp_hist.experience_id == "builtin-python-dep"
      and any("builtin-python-dep" in s for s in with_exp_hist.supporting_evidence))
check("D6c experience 不影响候选/置信度/状态/规则",
      without.candidates == with_exp_hist.candidates
      and without.confidence == with_exp_hist.confidence
      and without.status == with_exp_hist.status
      and without.rule_id == with_exp_hist.rule_id)
c_bad_exp = diagnose(INF_PY, experience=["not", "a", "dict"])
check("D6d 非法 experience 类型 → 视为无，不崩溃", c_bad_exp.experience_id is None)

# ---------------------------------------------------------------------------
# D7 history 有 / 无
# ---------------------------------------------------------------------------
check("D7a 无 history → history_count=0，支持证据中无 history 项",
      without.history_count == 0
      and not any(s.startswith("history:") for s in without.supporting_evidence))
check("D7b 有 history → count 与支持证据均体现",
      with_exp_hist.history_count == 3
      and any("此前出现 3 次" in s for s in with_exp_hist.supporting_evidence))
check("D7c history 不改变候选/置信度/状态",
      without.candidates == with_exp_hist.candidates
      and without.confidence == with_exp_hist.confidence
      and without.status == with_exp_hist.status)
c_hist1 = diagnose(INF_PY, history={"count": 1})
check("D7d history_count=1（存在 1 条历史记录）→ 支持证据标注'此前出现 1 次'",
      c_hist1.history_count == 1
      and any("此前出现 1 次" in s for s in c_hist1.supporting_evidence))
c_hist0 = diagnose(INF_PY, history={"count": 0})
check("D7f history_count=0（该指纹尚无历史记录）→ 支持证据标注首次出现",
      c_hist0.history_count == 0
      and any("首次出现" in s for s in c_hist0.supporting_evidence))
c_bad_hist = diagnose(INF_PY, history="not-a-dict")
check("D7e 非法 history 类型 → 视为无，不崩溃", c_bad_hist.history_count == 0)

# ---------------------------------------------------------------------------
# D8 不修改输入对象
# ---------------------------------------------------------------------------
inf_s, ctx_s, exp_s, hist_s = (copy.deepcopy(INF_PY), copy.deepcopy(CTX),
                               copy.deepcopy(EXP), copy.deepcopy(HIST))
diagnose(INF_PY, context=CTX, experience=EXP, history=HIST)
check("D8 输入对象未被修改（无副作用）",
      _digest(INF_PY) == _digest(inf_s) and _digest(CTX) == _digest(ctx_s)
      and _digest(EXP) == _digest(exp_s) and _digest(HIST) == _digest(hist_s))

# ---------------------------------------------------------------------------
# D9 结果结构与"无动作"
# ---------------------------------------------------------------------------
EXPECT_KEYS = {"diagnosis_id", "fingerprint", "failure_type", "category", "status",
               "confidence", "observed", "candidates", "supporting_evidence",
               "missing_evidence", "experience_id", "history_count", "rule_id"}
check("D9a to_dict 字段集合与规范一致", set(d3) == EXPECT_KEYS, f"got {sorted(d3)}")
FORBIDDEN_KEYS = {"decision", "action", "actions", "fix", "autofix", "plan", "executor",
                  "verifier", "command", "command_to_run", "permissionDecision",
                  "updatedInput", "hookSpecificOutput", "permission_decision"}
check("D9b 无 Decision/Auto-Fix/Executor 类字段", not (set(d3) & FORBIDDEN_KEYS))
FORBIDDEN_TEXT = ("pip install", "npm install ", "apt install", "sudo ", "chmod ",
                  "请执行", "建议执行", "你应该安装", "直接运行")
check("D9c 所有输出文本不含处方性指令",
      not any(t in json.dumps(d3, ensure_ascii=False) for t in FORBIDDEN_TEXT))
STATUSES = {DIAGNOSED, AMBIGUOUS, INSUFFICIENT, UNSUPPORTED}
CONFS = {HIGH, MEDIUM, LOW}
check("D9d status / confidence 取值封闭",
      all(diagnose(x).status in STATUSES and diagnose(x).confidence in CONFS
          for x in (INF_PY, INF_NODE, INF_CMD, INF_PATH, INF_PORT, INF_NPM,
                    INF_PERM, INF_GIT_CONFLICT, INF_OK, INF_UNKNOWN)))
check("D9e category 只会是本阶段 8 类之一（不新增类别）",
      all((diagnose(x).category or "command_not_found")
          in set(IMPLEMENTED_CATEGORIES) | {"version_conflict", "env_config",
                                            "permission", "git_state"}
          for x in (INF_PY, INF_NODE, INF_NPM, INF_PERM, INF_GIT_CONFLICT)))

# ---------------------------------------------------------------------------
# D10 context 降级与容错
# ---------------------------------------------------------------------------
check("D10a context=None / {} 均可诊断",
      diagnose(INF_PY).status == DIAGNOSED and diagnose(INF_PY, context={}).status == DIAGNOSED)
check("D10b context 字段全 None → 不产生 context 观察项，也不崩溃",
      not any(o["origin"] == "context"
              for o in diagnose(INF_PY, context={"cwd": None, "git_root": None,
                                                 "virtual_env_set": None}).observed))
check("D10c context 布尔 False 被当作有效事实（非缺失）",
      any(o["field"] == "virtual_env_set" and o["value"] == "False"
          for o in c_py.observed))
check("D10d 非法入参不会崩溃（None / str / 空 dict）",
      all(diagnose(x).status == UNSUPPORTED for x in (None, "str", 42))
      and diagnose({}).status == UNSUPPORTED)
check("D10e 入参类型错误（context/experience/history 非 dict）不崩溃",
      diagnose(INF_PY, context="x", experience="y", history=[1, 2]).status == DIAGNOSED)

# ---------------------------------------------------------------------------
# Step 5C-R1：diagnosis_id 只标识"诊断本身"（不含 experience / history 上下文）
# ---------------------------------------------------------------------------
base_none = diagnose(INF_PY, context=CTX)
base_h1 = diagnose(INF_PY, context=CTX, history={"count": 1})
base_h100 = diagnose(INF_PY, context=CTX, history={"count": 100})
check("R1-A1 history=None / count=1 / count=100 → diagnosis_id 完全相同",
      base_none.diagnosis_id == base_h1.diagnosis_id == base_h100.diagnosis_id,
      f"{base_none.diagnosis_id} / {base_h1.diagnosis_id} / {base_h100.diagnosis_id}")
check("R1-A2 三者 history_count 字段各自不同（结果本身确实不同，只是 id 相同）",
      (base_none.history_count, base_h1.history_count, base_h100.history_count) == (0, 1, 100))

exp_yes = diagnose(INF_PY, context=CTX, experience=EXP)
check("R1-B1 experience=None / builtin experience → diagnosis_id 完全相同",
      base_none.diagnosis_id == exp_yes.diagnosis_id)
check("R1-B2 experience_id 字段仍完整保留在结果中",
      base_none.experience_id is None and exp_yes.experience_id == "builtin-python-dep")

combos = [diagnose(INF_PY, context=CTX, experience=e, history=h)
          for e in (None, EXP) for h in (None, {"count": 1}, {"count": 100})]
check("R1-C1 候选 / status / confidence / rule_id / observed / missing 完全不受 history/experience 影响",
      len({json.dumps([d.status, d.confidence, [c.to_dict() for c in d.candidates], d.rule_id,
                       list(d.observed), list(d.missing_evidence)],
                      ensure_ascii=False, sort_keys=True)
           for d in combos}) == 1)
check("R1-C2 六种组合的 diagnosis_id 全部相同", len({d.diagnosis_id for d in combos}) == 1)
check("R1-C3 experience/history 仍作为 supporting_evidence 展示（只是不参与 id）",
      any(s.startswith("experience:") for s in combos[-1].supporting_evidence)
      and any(s.startswith("history:") for s in combos[-1].supporting_evidence))
check("R1-C4 六种组合 to_dict 的差异仅在 experience_id / history_count / supporting_evidence",
      len({json.dumps({k: v for k, v in d.to_dict().items()
                       if k not in ("diagnosis_id", "experience_id", "history_count",
                                    "supporting_evidence")},
                      ensure_ascii=False, sort_keys=True)
           for d in combos}) == 1)

INF_PY_FLASK = inf_of("Bash", {"command": "python app.py"}, PY_DEP.replace("requests", "flask"))
d_flask = diagnose(INF_PY_FLASK, context=CTX)
check("R1-D1 真正改变诊断输入（requests → flask）→ 不同 diagnosis_id",
      INF_PY_FLASK["inference"]["fingerprint"] == "PYTHON_DEP|flask"
      and d_flask.diagnosis_id != base_none.diagnosis_id,
      f"{d_flask.fingerprint} / {d_flask.diagnosis_id}")
check("R1-D2 候选 basis 随实体改变（id 变化源自诊断内容本身）",
      d_flask.candidates != base_none.candidates
      and any("module=flask" in b for c in d_flask.candidates for b in c.basis))
d_ctx = diagnose(INF_PY, context={"cwd": "C:\\other\\dir"})
check("R1-D3 context 变化 → 观察事实变化 → id 变化（context 属诊断输入）",
      d_ctx.diagnosis_id != base_none.diagnosis_id
      and any(o["value"] == "C:\\other\\dir" for o in d_ctx.observed))

# ---------------------------------------------------------------------------
n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
