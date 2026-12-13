#!/usr/bin/env python3
"""
core/fingerprint.py 的回归测试。

数据分两类，报告中必须区分：
  [真实回放] tests/fixtures/real_failures.jsonl —— 第四阶段真实捕获并固化的样本
  [合成单测] 基于真实样本结构构造的变体，仅验证解析器规则健壮性
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)

from core.fingerprint import analyze  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures", "real_failures.jsonl")

results = []


def check(name, cond, detail=""):
    results.append((name, cond, detail))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


print("== [真实回放] 固化的第四阶段真实失败样本 ==")
fixtures = [json.loads(l) for l in open(FIXTURES, encoding="utf-8") if l.strip()]
analyzed = []
for i, f in enumerate(fixtures, 1):
    r = analyze(f["tool_name"], f["tool_input"], f["tool_response"])
    inf = r["inference"]
    analyzed.append(inf)
    print(f"  #{i}: type={inf['failure_type']} fp={inf['fingerprint']} rule={inf['rule']}")

check("R1 全部真实样本都被判定为失败", all(i["is_failure"] for i in analyzed))

cmd_fps = [i["fingerprint"] for i in analyzed if i["failure_type"] == "COMMAND_NOT_FOUND"]
path_fps = [i["fingerprint"] for i in analyzed if i["failure_type"] == "PATH_NOT_FOUND"]
check("R2 COMMAND 类样本存在", len(cmd_fps) >= 3, f"{len(cmd_fps)} 条")
check("R3 PATH 类样本存在", len(path_fps) >= 3, f"{len(path_fps)} 条")
# 按实体分组验证：同一命令/同一文件的重复失败，组内指纹必须一致；组间必须不同
from collections import defaultdict  # noqa: E402

cmd_groups = defaultdict(set)
path_groups = defaultdict(set)
for f, inf in zip(fixtures, analyzed):
    if inf["failure_type"] == "COMMAND_NOT_FOUND":
        cmd_groups[f["tool_input"]["command"].strip().lower()].add(inf["fingerprint"])
    elif inf["failure_type"] == "PATH_NOT_FOUND":
        # 实体取指纹竖线后段（路径含截断与乱码，直接用指纹实体）
        path_groups[inf["fingerprint"].split("|", 1)[1]].add(inf["fingerprint"])

check("R4 同命令重复失败 → 组内指纹一致", all(len(v) == 1 for v in cmd_groups.values()), str({k: len(v) for k, v in cmd_groups.items()}))
check("R4b 不同命令 → 指纹互不相同", len(set().union(*cmd_groups.values())) == len(cmd_groups))
check("R5 同文件重复失败 → 组内指纹一致", all(len(v) == 1 for v in path_groups.values()), str({k[:40]: len(v) for k, v in path_groups.items()}))
check("R6 COMMAND 与 PATH 类型互斥", not (set(cmd_fps) & set(path_fps)))

print()
print("== [合成单测] 解析器规则健壮性（非真实事件）==")


def mk_resp(cmd, lang="zh"):
    if lang == "zh":
        body = f"{cmd} : 无法将“{cmd}”项识别为 cmdlet、函数、脚本文件或可运行程序的名称。"
    else:
        body = f"{cmd} : The term '{cmd}' is not recognized as the name of a cmdlet, function, script file, or operable program."
    return (
        f"{body}\r\n"
        f"    + CategoryInfo          : ObjectNotFound: ({cmd}:String) [], CommandNotFoundException\r\n"
        f"    + FullyQualifiedErrorId : CommandNotFoundException\r\n"
    )


ALPHA = "this-command-does-not-exist-alpha"
BETA = "this-command-does-not-exist-beta"

a1 = analyze("Bash", {"command": ALPHA}, mk_resp(ALPHA, "zh"))
a2 = analyze("Bash", {"command": ALPHA}, mk_resp(ALPHA, "zh"))
check("T1 完全相同输入输出 → 指纹一致", a1["inference"]["fingerprint"] == a2["inference"]["fingerprint"])

b1 = analyze("Bash", {"command": BETA}, mk_resp(BETA, "zh"))
check(
    "T2 同类不同命令 → 类型相同、指纹不同",
    b1["inference"]["failure_type"] == a1["inference"]["failure_type"]
    and b1["inference"]["fingerprint"] != a1["inference"]["fingerprint"],
)

c1 = analyze("Bash", {"command": ALPHA}, mk_resp(ALPHA, "en"))
check(
    "T3 中文 vs 英文文案（FQID 相同）→ 指纹一致（本地化免疫）",
    c1["inference"]["fingerprint"] == a1["inference"]["fingerprint"],
)

T4 = (
    "Get-Content : 找不到路径“C:\\some\\missing.txt”，因为该路径不存在。\r\n"
    "    + CategoryInfo          : ObjectNotFound: (C:\\some\\missing.txt:String) [Get-Content]\r\n"
    "    + FullyQualifiedErrorId : PathNotFound,Microsoft.PowerShell.Commands.GetContentCommand\r\n"
)
d1 = analyze("Bash", {"command": "Get-Content C:\\some\\missing.txt"}, T4)
check(
    "T4 路径不存在 vs 命令不存在 → 类型与指纹均不同",
    d1["inference"]["failure_type"] not in (None, "COMMAND_NOT_FOUND"),
    str(d1["inference"]["fingerprint"]),
)
d2 = analyze("Bash", {"command": "Get-Content C:\\SOME\\MISSING.TXT"}, T4.replace("C:\\some\\missing.txt", "C:\\SOME\\MISSING.TXT"))
check("T4b 路径大小写变化 → 指纹一致", d2["inference"]["fingerprint"] == d1["inference"]["fingerprint"])

e1 = analyze("Bash", {"command": "echo OK"}, "RESOLUTION_PROBE_OK\r\n")
check("T5 成功输出 → is_failure=False", e1["inference"]["is_failure"] is False)

f1 = analyze("Bash", {"command": "do-x"}, "something went wrong, please try again\r\n")
check("T6 无稳定信号模糊失败 → is_failure=False（盲区如实暴露）", f1["inference"]["is_failure"] is False)

g1 = analyze("apply_patch", {"command": "*** Begin Patch"}, "Exit code: 1\nWall time: 2.0s\nOutput:\nError: patch failed\r\n")
check("T7 apply_patch exit!=0 → 判失败", g1["inference"]["is_failure"] is True)

print()
print("== [Step1 新增] V0.1 八类别补齐规则(标识均来自 V0.1 方案实测核对)==")


def run(text, tool="Bash", ti=None):
    return analyze(tool, ti or {"command": "(test)"}, text)


# N1 ModuleNotFoundError(含实体提取)
n1 = run("Traceback (most recent call last):\r\nModuleNotFoundError: No module named 'requests'\r\n")
check(
    "N1 ModuleNotFoundError → PYTHON_DEP,实体=模块名",
    n1["inference"]["failure_type"] == "PYTHON_DEP" and n1["inference"]["key_entity"] == "requests",
    str(n1["inference"]["fingerprint"]),
)

# N2 ImportError(无实体 → 类别级指纹)
n2 = run("ImportError: cannot import name 'x' from 'pkg'\r\n")
check(
    "N2 ImportError → PYTHON_DEP|*",
    n2["inference"]["failure_type"] == "PYTHON_DEP" and n2["inference"]["fingerprint"] == "PYTHON_DEP|*",
    str(n2["inference"]["fingerprint"]),
)

# N3 Cannot find module / MODULE_NOT_FOUND(双形态)
n3 = run("Error: Cannot find module 'express'\r\n")
check(
    "N3 Cannot find module → NODE_DEP,实体=模块名",
    n3["inference"]["failure_type"] == "NODE_DEP" and n3["inference"]["key_entity"] == "express",
    str(n3["inference"]["fingerprint"]),
)
n3b = run("Error: MODULE_NOT_FOUND\r\nCannot find module 'left-pad'\r\nRequire stack:\r\n- internal\r\n")
check(
    "N3b MODULE_NOT_FOUND 错误码形态 → 同样命中 NODE_DEP",
    n3b["inference"]["failure_type"] == "NODE_DEP" and n3b["inference"]["key_entity"] == "left-pad",
    str(n3b["inference"]["fingerprint"]),
)

# N4 ERESOLVE(npm 稳定错误码)
n4 = run("npm ERR! code ERESOLVE\r\nnpm ERR! ERESOLVE unable to resolve dependency tree\r\n")
check(
    "N4 npm ERESOLVE → VERSION_CONFLICT",
    n4["inference"]["failure_type"] == "VERSION_CONFLICT"
    and n4["inference"]["fingerprint"] == "VERSION_CONFLICT|eresolve",
    str(n4["inference"]["fingerprint"]),
)

# N5 ResolutionImpossible(pip)
n5 = run("pip._vendor.resolvelib.resolvers.ResolutionImpossible\r\n")
check(
    "N5 ResolutionImpossible → VERSION_CONFLICT|*",
    n5["inference"]["failure_type"] == "VERSION_CONFLICT"
    and n5["inference"]["fingerprint"] == "VERSION_CONFLICT|*",
    str(n5["inference"]["fingerprint"]),
)

# N6 git fatal:
n6 = run("fatal: not a git repository (or any of the parent directories)\r\n")
check(
    "N6 git fatal: → GIT_ERROR(缓解盲区)",
    n6["inference"]["failure_type"] == "GIT_ERROR",
    str(n6["inference"]["fingerprint"])[:60],
)

# N7 CONFLICT
n7 = run("CONFLICT (content): Merge conflict in README.md\r\n")
check(
    "N7 CONFLICT ( → GIT_CONFLICT|*(多文件冲突不取文件实体)",
    n7["inference"]["failure_type"] == "GIT_CONFLICT"
    and n7["inference"]["fingerprint"] == "GIT_CONFLICT|*",
    str(n7["inference"]["fingerprint"]),
)

# N8 EADDRINUSE
n8 = run("Error: listen EADDRINUSE: address already in use 0.0.0.0:3000\r\n")
check(
    "N8 EADDRINUSE → PORT_IN_USE",
    n8["inference"]["failure_type"] == "PORT_IN_USE",
    str(n8["inference"]["fingerprint"]),
)

# S1 成功输出不被新规则误判
s1 = run("All modules loaded successfully.\r\nServer listening on port 3000\r\n")
check("S1 成功输出(含 module/port 字样)→ is_failure=False", s1["inference"]["is_failure"] is False)

# S2 新规则之间无指纹碰撞(不同问题必须不同指纹)
new_fps = {
    "N1": n1["inference"]["fingerprint"],
    "N3": n3["inference"]["fingerprint"],
    "N4": n4["inference"]["fingerprint"],
    "N5": n5["inference"]["fingerprint"],
    "N7": n7["inference"]["fingerprint"],
    "N8": n8["inference"]["fingerprint"],
}
check("S2 不同错误类型指纹互不相同", len(set(new_fps.values())) == len(new_fps), str(set(new_fps.values())))

# S3 旧 COMMAND/PATH/permission 判定不回归(与黄金基线同源断言)
old_cmd = run(
    "gamma : 无法将“gamma”项识别为 cmdlet。\r\n"
    "    + CategoryInfo          : ObjectNotFound: (gamma:String) [], CommandNotFoundException\r\n"
    "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"
)
check(
    "S3 COMMAND_NOT_FOUND 判定不回归",
    old_cmd["inference"]["failure_type"] == "COMMAND_NOT_FOUND"
    and old_cmd["inference"]["fingerprint"] == "COMMAND_NOT_FOUND|gamma",
    str(old_cmd["inference"]["fingerprint"]),
)

# N9~N16 新增确定性规则回归
n9 = run("Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'zod' imported from /app/index.mjs\r\n")
check("N9 ERR_MODULE_NOT_FOUND → NODE_DEP|zod",
      n9["inference"]["failure_type"] == "NODE_DEP" and n9["inference"]["key_entity"] == "zod",
      str(n9["inference"]["fingerprint"]))

n10 = run("src/index.ts(1,22): error TS2307: Cannot find module 'dayjs' or its corresponding type declarations.\r\n")
check("N10 TypeScript TS2307 → NODE_DEP|dayjs",
      n10["inference"]["failure_type"] == "NODE_DEP" and n10["inference"]["key_entity"] == "dayjs",
      str(n10["inference"]["fingerprint"]))

n11 = run("FileNotFoundError: [Errno 2] No such file or directory: 'config.yaml'\r\n")
check("N11 FileNotFoundError [Errno 2] → FILE_NOT_FOUND",
      n11["inference"]["failure_type"] == "FILE_NOT_FOUND" and n11["inference"]["key_entity"] == "config.yaml",
      str(n11["inference"]["fingerprint"]))

n12 = run("PermissionError: [Errno 13] Permission denied: '/etc/shadow'\r\n")
check("N12 PermissionError [Errno 13] → PERMISSION_DENIED",
      n12["inference"]["failure_type"] == "PERMISSION_DENIED",
      str(n12["inference"]["fingerprint"]))

n13 = run("OSError: [WinError 10048] Only one usage of each socket address is normally permitted\r\n")
check("N13 WinError 10048 → PORT_IN_USE",
      n13["inference"]["failure_type"] == "PORT_IN_USE",
      str(n13["inference"]["fingerprint"]))

n14 = run("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB\r\n")
check("N14 CUDA OOM → PARAMETER_ERROR",
      n14["inference"]["failure_type"] == "PARAMETER_ERROR",
      str(n14["inference"]["fingerprint"]))

n15 = run("Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\r\n")
check("N15 Docker daemon unreachable → PARAMETER_ERROR",
      n15["inference"]["failure_type"] == "PARAMETER_ERROR",
      str(n15["inference"]["fingerprint"]))

n16 = run("error: failed to select a version for the requirement `serde = \"^2.0\"`\r\n")
check("N16 Cargo 版本冲突 → VERSION_CONFLICT|serde",
      n16["inference"]["failure_type"] == "VERSION_CONFLICT" and n16["inference"]["key_entity"] == "serde",
      str(n16["inference"]["fingerprint"]))

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n合计: {n_pass}/{len(results)} 通过")
sys.exit(0 if n_pass == len(results) else 1)
