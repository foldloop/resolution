"""黄金基线:记录当前 fingerprint 行为,重构后必须逐字段一致。

用法:python tests/_golden.py record   → 生成 tests/fixtures/golden-fingerprints.json
      python tests/_golden.py verify   → 对比当前行为与基线,不一致则 exit 1

样本构成:
  A. tests/fixtures/real_failures.jsonl 的 6 条真实样本
  B. 若干不含新增规则标识的合成样本(覆盖各判定分支)
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)

from core.fingerprint import analyze  # noqa: E402

GOLDEN = os.path.join(HERE, "fixtures", "golden-fingerprints.json")


def samples():
    # A. 真实样本
    for line in open(os.path.join(HERE, "fixtures", "real_failures.jsonl"), encoding="utf-8"):
        if line.strip():
            yield json.loads(line)

    # B. 合成样本(覆盖各判定分支;刻意不含新规则标识)
    synth = [
        ("B1 同输入一致性检查", "Bash", {"command": "this-command-does-not-exist-alpha"},
         "this-command-does-not-exist-alpha : 无法将“this-command-does-not-exist-alpha”项识别为 cmdlet。\r\n"
         "    + CategoryInfo          : ObjectNotFound: (this-command-does-not-exist-alpha:String) [], CommandNotFoundException\r\n"
         "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
        ("B2 成功输出", "Bash", {"command": "echo OK"}, "RESOLUTION_PROBE_OK\r\n"),
        ("B3 无信号模糊失败", "Bash", {"command": "do-x"}, "something went wrong\r\n"),
        ("B4 apply_patch 非零退出", "apply_patch", {"command": "*** Begin Patch"},
         "Exit code: 1\nWall time: 2.0s\nOutput:\nError: patch failed\r\n"),
        ("B5 npm 普通错误码", "Bash", {"command": "npm install"},
         "npm ERR! code ENOENT\r\nnpm ERR! syscall lstat\r\n"),
        ("B6 git error 前缀", "Bash", {"command": "git pull"},
         "error: Your local changes to the following files would be overwritten by merge:\r\n"),
        ("B7 权限拒绝", "Bash", {"command": "Remove-Item x"},
         "Remove-Item : 拒绝访问路径。\r\n"
         "    + CategoryInfo          : PermissionDenied: (x:String) [Remove-Item], UnauthorizedAccessException\r\n"
         "    + FullyQualifiedErrorId : ItemNotFoundUnauthorizedAccess,Microsoft.PowerShell.Commands.RemoveItemCommand\r\n"),
        ("B8 参数绑定错误", "Bash", {"command": "Get-ChildItem -NotARealParam"},
         "Get-ChildItem : 找不到与参数名称“NotARealParam”匹配的参数。\r\n"
         "    + CategoryInfo          : InvalidArgument: (:) [Get-ChildItem], ParameterBindingException\r\n"
         "    + FullyQualifiedErrorId : NamedParameterNotFound,Microsoft.PowerShell.Commands.GetChildItemCommand\r\n"),
    ]
    for name, tn, ti, tr in synth:
        yield {"sample": name, "tool_name": tn, "tool_input": ti, "tool_response": tr}


def snapshot():
    out = []
    for s in samples():
        r = analyze(s.get("tool_name"), s.get("tool_input"), s.get("tool_response"))
        out.append(
            {
                "sample": s.get("sample", f"real:{(s.get('tool_input') or {}).get('command', '')[:50]}"),
                "is_failure": r["inference"]["is_failure"],
                "failure_type": r["inference"]["failure_type"],
                "key_entity": r["inference"]["key_entity"],
                "fingerprint": r["inference"]["fingerprint"],
                "rule": r["inference"]["rule"],
                "confidence": r["inference"]["confidence"],
            }
        )
    return out


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "verify"
    snap = snapshot()
    if mode == "record":
        with open(GOLDEN, "w", encoding="utf-8", newline="\n") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2)
        print(f"已记录基线 {len(snap)} 条 -> {GOLDEN}")
        for s in snap:
            print(f"  {s['sample'][:42]:44s} {str(s['failure_type']):20s} {str(s['fingerprint'])[:60]}")
        return 0

    golden = json.load(open(GOLDEN, encoding="utf-8"))
    diffs = []
    for g, n in zip(golden, snap):
        for k in ("is_failure", "failure_type", "key_entity", "fingerprint", "rule", "confidence"):
            if g[k] != n[k]:
                diffs.append(f"{g['sample']}: {k}: {g[k]!r} -> {n[k]!r}")
    if diffs:
        print("❌ 行为发生变化:")
        for d in diffs:
            print("  ", d)
        return 1
    print(f"✅ 黄金基线一致: {len(snap)} 条样本全部逐字段相同(行为未变)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
