"""Agent 配置安装器（V2.3）—— 把 doctor 的"只读确认"推进成"**安全**安装"。

它做的四件事
────────────────────────────────────────────────────────────────────────
    install  备份 → 改配置 → 原子写入 → **写后验证**（失败自动回滚）
    uninstall 备份 → 只删属于我们的那一条 → 原子写入 → 验证（失败自动回滚）
    verify   只读确认"当前是不是目标状态"
    rollback 用备份把配置还原

六条不可让步的规则（由 tests/test_installer.py 强制）
────────────────────────────────────────────────────────────────────────
1. **只改我们自己的那一条** —— 判定与增删都由适配器的 `apply_config()` 完成，本模块不认识条目形状；
2. **用户的其它配置原样保留** —— 全程"读整个 JSON → 改一处 → 写回"，不做字段级覆盖；
3. **幂等** —— 已经是目标状态就**一个字节都不写**；
4. **改之前一定备份** —— `<配置>.bak-<时间戳>`，内容与原文件逐字节一致；
5. **写完必验证，失败自动回滚** —— 回滚后配置与改前完全一致；
6. **不碰数据根 / 不启动 Web / 不起子进程 / 不 import core**。

为什么"写完再验证"而不是"写完就报成功"：配置写对了但**指向的解释器或脚本不存在**，
宿主会静默不调用 —— 那就是"看起来装好了、其实没在记录"。所以验证必须查**文件真的在**。
"""

import importlib
import json
import os
import shutil
import sys
import time

CODE_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if CODE_ROOT not in sys.path:          # 支持 `python adapters/installer.py` 直接运行
    sys.path.insert(0, CODE_ROOT)

from adapters import doctor  # noqa: E402
from adapters import registry as _registry  # noqa: E402

RESULT_FIELDS = ("ok", "changed", "actions", "backup", "rolled_back", "reason")

#: 宿主名单的**唯一来源**是 `adapters/registry.py`（M8 起）。installer 只消费它的
#: 三元素视图（名字 / 模块路径 / 属性名），自身不再持有宿主表。
#: installer 依赖 registry（写依赖注册），**反向不依赖** —— 保持"注册层不牵进写工具"。
PROVIDERS = _registry.providers()


def load_adapters(names=None):
    """按名字取适配器实例。``names`` 为空 ⇒ 全部已接入的宿主。

    未知名字**不静默跳过**，而是在结果里给一条明确失败项。
    """
    table = {n: (m, a) for n, m, a in PROVIDERS}
    wanted = list(table) if not names else list(names)
    out = {}
    for n in wanted:
        if n not in table:
            out[n] = None
            continue
        mod, attr = table[n]
        try:
            out[n] = getattr(importlib.import_module(mod), attr)
        except Exception:                                      # noqa: BLE001
            out[n] = None
    return out


def _result(ok, changed=False, actions=None, backup=None, rolled_back=False, reason=""):
    return {"ok": bool(ok), "changed": bool(changed), "actions": list(actions or []),
            "backup": backup, "rolled_back": bool(rolled_back), "reason": reason}


# ── 读 ─────────────────────────────────────────────────────────────────────

def read_config(path):
    """读配置；文件不存在 ⇒ ``{}``；坏 JSON ⇒ 抛 ``ValueError``（**不覆盖**用户文件）。"""
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if not text.strip():
        return {}
    return json.loads(text)


# ── 备份 / 回滚 ─────────────────────────────────────────────────────────────

def backup(path):
    """把配置文件复制成 `<path>.bak-<时间戳>`；文件不存在时返回 ``None``。"""
    if not os.path.isfile(path):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = "%s.bak-%s" % (path, stamp)
    n = 0
    while os.path.exists(dst):                 # 同一秒内多次改动：加序号，绝不覆盖旧备份
        n += 1
        dst = "%s.bak-%s-%d" % (path, stamp, n)
    shutil.copy2(path, dst)
    return dst


def restore(path, backup_path):
    """用备份覆盖回原文件。返回是否成功。"""
    if not (backup_path and os.path.isfile(backup_path)):
        return False
    try:
        shutil.copy2(backup_path, path)
        return True
    except Exception:                                          # noqa: BLE001
        return False


# ── 写（原子）───────────────────────────────────────────────────────────────

def write_config_atomic(path, config):
    """**原子**写配置：先写同目录临时文件，再 `os.replace` 盖上去。

    同目录 ⇒ 同一文件系统 ⇒ `os.replace` 在 Windows 与 POSIX 上都是原子的，
    因此不存在"写了一半的配置文件"。
    """
    folder = os.path.dirname(os.path.abspath(path))
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, ".%s.tmp-%d" % (os.path.basename(path), os.getpid()))
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


# ── 验证（只读）─────────────────────────────────────────────────────────────

def verify(adapter, expect="install"):
    """只读确认"当前是不是**目标状态**"。返回 ``(ok, 人话原因, 事实字典)``。

    :param expect: ``"install"``（目标：有我们那条且指向有效）或 ``"uninstall"``
        （目标：**没有**我们那条）。★ 两者都必须支持，否则卸载会被自己的验证
        判成失败而白白回滚。
    """
    p = doctor.probe(adapter)
    problems = []
    if p["error"]:
        problems.append(p["reason"])
    elif expect == "uninstall":
        if not p["config_exists"]:
            problems.append("配置文件不存在（%s）" % p["config_path"])
        elif p["entry_found"]:
            problems.append("配置里还留着 Resolution 的 hook 条目")
    else:
        if not p["config_exists"]:
            problems.append("配置文件不存在（%s）" % p["config_path"])
        elif not p["entry_found"]:
            problems.append("配置里没有 Resolution 的 hook 条目")
        else:
            if not p["script_path"]:
                problems.append("条目里读不出 hook 脚本路径")
            elif not p["script_exists"]:
                problems.append("条目指向的 hook.py 不存在（%s）" % p["script_path"])
            if p["own_script"] and p["script_path"] and not doctor._same_path(p["script_path"], p["own_script"]):
                problems.append("条目指向的不是当前这份安装（%s）" % p["script_path"])
            if p["interpreter"] and not p["interpreter_exists"]:
                problems.append("条目里的解释器不存在（%s）" % p["interpreter"])
    reason = ("配置已就位并在记录" if not problems
              else "配置里已无 Resolution 条目" if expect == "uninstall" and not problems
              else "；".join(problems))
    return (not problems), reason, p


# ── 安装 / 卸载 ─────────────────────────────────────────────────────────────

def apply(adapter, mode, interpreter=None, dry_run=False):
    """``install`` / ``uninstall`` 的共同骨架：备份 → 改 → 原子写 → 验证 → 失败回滚。

    :param mode: ``"install"`` 或 ``"uninstall"``。
    :param dry_run: 只算不写（返回将要发生的动作）。
    """
    if mode not in ("install", "uninstall"):
        return _result(False, reason="未知动作：%s" % mode)
    p = doctor.probe(adapter)
    path = p["config_path"]
    if not path:
        return _result(False, reason="适配器没有给出配置文件位置（不支持自动安装）")
    try:
        current = read_config(path)
    except Exception as e:                                     # noqa: BLE001
        return _result(False, reason="配置文件读不出来，已放弃（%s：%s）"
                                 % (type(e).__name__, path))
    try:
        target, actions = adapter.apply_config(current, mode)
    except NotImplementedError:
        return _result(False, reason="该适配器不支持自动安装")
    except Exception as e:                                     # noqa: BLE001
        return _result(False, reason="生成目标配置失败（%s）" % type(e).__name__)

    if target == current:                       # 幂等：已经是目标状态，一个字节都不写
        return _result(True, changed=False, actions=actions,
                       reason="无需改动（%s）" % "；".join(actions))
    if dry_run:
        return _result(True, changed=False, actions=actions,
                       reason="演练：" + "；".join(actions))

    bk = backup(path)
    try:
        write_config_atomic(path, target)
    except Exception as e:                                     # noqa: BLE001
        restore(path, bk)
        return _result(False, backup=bk, rolled_back=bk is not None,
                       reason="写入失败已还原（%s）" % type(e).__name__)

    ok, why, _facts = verify(adapter, expect=mode)
    if not ok:                                             # 写完不合格 ⇒ 自动回滚
        rolled = restore(path, bk)
        return _result(False, backup=bk, rolled_back=rolled,
                       reason="写入后验证不通过，已回滚：%s" % why)
    return _result(True, changed=True, actions=actions, backup=bk,
                   reason="已%s并验证通过（备份：%s）"
                          % ("安装" if mode == "install" else "卸载",
                             os.path.basename(bk) if bk else "无（原无配置）"))


def install(adapter, interpreter=None, dry_run=False):
    """安全安装：只写属于我们的那一条，写后验证，失败自动回滚。"""
    return apply(adapter, "install", interpreter=interpreter, dry_run=dry_run)


def uninstall(adapter, dry_run=False):
    """安全卸载：只删属于我们的那一条，其余原样保留。"""
    return apply(adapter, "uninstall", dry_run=dry_run)


def rollback(adapter, backup_path=None):
    """用备份把配置还原。``backup_path`` 省略时取该配置目录下**最新**的备份。"""
    p = doctor.probe(adapter)
    path = p["config_path"]
    if not path:
        return _result(False, reason="适配器没有给出配置文件位置")
    if not backup_path:
        folder = os.path.dirname(os.path.abspath(path))
        base = os.path.basename(path)
        cands = sorted(f for f in (os.listdir(folder) if os.path.isdir(folder) else [])
                       if f.startswith(base + ".bak-"))
        if not cands:
            return _result(False, reason="找不到可用的备份")
        backup_path = os.path.join(folder, cands[-1])
    done = restore(path, backup_path)
    return _result(done, changed=done, backup=backup_path,
                   reason=("已还原到 %s" % os.path.basename(backup_path)) if done
                          else "还原失败（备份不可用）")


def install_many(names=None, interpreter=None, dry_run=False):
    """**多选**安装：逐个宿主独立事务（各自备份 → 写 → 验证 → 失败只回滚自己）。

    某一个失败**不影响**其它已经成功的（每个宿主一份独立配置与独立备份）。
    """
    return _many("install", names, dry_run=dry_run, interpreter=interpreter)


def uninstall_many(names=None, dry_run=False):
    """**多选**卸载：逐个宿主独立事务，语义同上。"""
    return _many("uninstall", names, dry_run=dry_run)


def verify_many(names=None):
    """**多选**验证：只读，逐个宿主给结论（不写任何东西）。"""
    out = {}
    for name, ad in load_adapters(names).items():
        if ad is None:
            out[name] = _result(False, reason="未知的宿主：%s" % name)
            continue
        expect = "install"
        ok, why, _p = verify(ad, expect=expect)
        out[name] = _result(ok, reason=why)
    return _summary(out)


def _many(mode, names=None, dry_run=False, interpreter=None):
    out = {}
    for name, ad in load_adapters(names).items():
        if ad is None:
            out[name] = _result(False, reason="未知的宿主：%s" % name)
            continue
        if mode == "install":
            out[name] = install(ad, interpreter=interpreter, dry_run=dry_run)
        else:
            out[name] = uninstall(ad, dry_run=dry_run)
    return _summary(out)


def _summary(results):
    ok = [n for n, r in results.items() if r.get("ok")]
    return {"results": results, "ok": len(ok) == len(results),
            "succeeded": ok, "failed": [n for n in results if n not in ok],
            "backups": {n: r.get("backup") for n, r in results.items() if r.get("backup")}}


# 宿主接线集中在这里（本模块**只在这一处**知道有哪个宿主，与 doctor 的 provider 表同一姿势）。
PROVIDER = ("adapters.codex.adapter", "ADAPTER")


def plan_many(names=None, mode="install"):
    """**只读**预览：每个宿主"将被改成什么样"，一个字节都不写。

    这是给普通用户看的"安装前我会动你的什么"：配置文件路径、我们那条是新增/更新/删除、
    别人的条目几条会原样保留、会不会需要备份、是否本来就是目标状态（幂等）。
    """
    out = {}
    for name, ad in load_adapters(names).items():
        if ad is None:
            out[name] = {"ok": False, "reason": "未知的宿主：%s" % name}
            continue
        p = doctor.probe(ad)
        item = {"ok": True, "config_path": p["config_path"],
                "config_exists": p["config_exists"], "state": None,
                "will_change": False, "actions": [], "keep": 0, "needs_backup": False}
        try:
            cur = read_config(p["config_path"]) if p["config_path"] else {}
        except Exception as e:                                  # noqa: BLE001
            item.update({"ok": False, "reason": "配置读不出来（%s）" % type(e).__name__})
            out[name] = item
            continue
        try:
            target, actions = ad.apply_config(cur, mode)
        except NotImplementedError:
            item.update({"ok": False, "reason": "该宿主不支持自动安装"})
            out[name] = item
            continue
        except Exception as e:                                  # noqa: BLE001
            item.update({"ok": False, "reason": "生成目标配置失败（%s）" % type(e).__name__})
            out[name] = item
            continue
        item["actions"] = actions
        item["will_change"] = (target != cur)
        item["needs_backup"] = bool(item["will_change"] and p["config_exists"])
        item["keep"] = _count_foreign(target, ad)
        out[name] = item
    return out


def _count_foreign(config, adapter):
    """目标配置里**不属于我们**的条目数（这些会被原样保留）。"""
    n = 0
    hooks = (config or {}).get("hooks") or {}
    for groups in hooks.values():
        for g in groups or []:
            for it in (g or {}).get("hooks") or []:
                if not adapter.is_ours(it):
                    n += 1
    return n


def _prompt(text, default=""):
    try:
        raw = input(text).strip()
    except Exception:                                           # noqa: BLE001  (无 stdin)
        return default
    return raw or default


def interactive(action="install", assume_yes=False):
    """给普通用户的一键流程：列名单 → 多选 → **先看将改什么** → 确认 → 装 → 自动 verify。"""
    import sys
    from adapters import doctor
    rep = doctor.run_all()
    names = list(rep["agents"])
    sys.stdout.write("检测到的 Agent 宿主：\n")
    for i, n in enumerate(names, 1):
        r = rep["agents"][n]
        sys.stdout.write("  %d) %-12s %-8s %s\n" % (i, n, r.get("state") or "?",
                                                    r.get("display_name") or ""))
    if assume_yes:
        picked = names
        sys.stdout.write("（--yes：全部选中）\n")
    else:
        raw = _prompt("要操作哪些？输入序号（逗号分隔，如 1,2；回车=全部）：", ",".join(
            str(i) for i in range(1, len(names) + 1)))
        picked = []
        for tok in raw.replace("，", ",").split(","):
            tok = tok.strip()
            if tok.isdigit() and 1 <= int(tok) <= len(names):
                picked.append(names[int(tok) - 1])
        picked = picked or names
    sys.stdout.write("\n将要执行：%s\n" % action)
    plan = plan_many(picked, "install" if action == "install" else "uninstall")
    for n, it in plan.items():
        if not it.get("ok"):
            sys.stdout.write("  %-12s 跳过（%s）\n" % (n, it.get("reason")))
            continue
        verb = "无需改动（已是目标状态）" if not it["will_change"] else "将修改此文件"
        sys.stdout.write("  %-12s %s\n      文件：%s（%s）\n      动作：%s\n"
                         % (n, verb, it["config_path"],
                            "已存在" if it["config_exists"] else "将新建",
                            "；".join(it["actions"]) or "无"))
        sys.stdout.write("      别人的配置条目：%d 条会原样保留%s\n"
                         % (it["keep"], "；写前会自动备份" if it["needs_backup"] else ""))
    if not assume_yes:
        if _prompt("\n确认继续？(y/N)：", "n").lower() not in ("y", "yes"):
            sys.stdout.write("已取消，什么都没改。\n")
            return 1
    rep2 = (install_many(picked) if action == "install" else uninstall_many(picked))
    sys.stdout.write("\n执行结果：\n")
    for n, r in rep2["results"].items():
        sys.stdout.write("  [%s] %-12s %s\n" % ("OK " if r["ok"] else "-- ", n, r["reason"]))
    ver = verify_many(picked)
    sys.stdout.write("\n装完自检：\n")
    for n, r in ver["results"].items():
        sys.stdout.write("  [%s] %-12s %s\n" % ("OK " if r["ok"] else "-- ", n, r["reason"]))
    return 0 if (rep2["ok"] and ver["ok"]) else 1


def main(argv=None):
    """命令行入口。

    ``python adapters/installer.py <install|uninstall|verify|plan|rollback> [--host a,b] [--dry-run] [--yes]``

    不带 ``--host`` 且带 ``--yes``/交互时走**一键流程**（列名单 → 多选 → 预览 → 确认 → 装 → 自检）。
    """
    import sys
    args = [a for a in (argv if argv is not None else sys.argv[1:])]
    action = next((a for a in args if not a.startswith("-")), "verify")
    dry = "--dry-run" in args
    yes = "--yes" in args
    names = None
    if "--host" in args:
        i = args.index("--host")
        names = [x.strip() for x in args[i + 1].split(",") if x.strip()] if i + 1 < len(args) else []
        args = args[:i]
    if action == "plan":
        mode = "install" if "--uninstall" in args else "install"
        for n, it in plan_many(names, mode).items():
            sys.stdout.write("%-12s %s\n" % (n, it.get("reason")
                                             or ("将修改" if it["will_change"] else "无需改动")))
        return 0
    if action == "verify":
        rep = verify_many(names)
        for n, r in rep["results"].items():
            sys.stdout.write("[%s] %-12s %s\n" % ("OK " if r["ok"] else "-- ", n, r["reason"]))
        return 0 if rep["ok"] else 1
    if action in ("install", "uninstall") and names is None and not dry:
        return interactive(action, assume_yes=yes)
    fn = {"install": install_many, "uninstall": uninstall_many}.get(action)
    if fn is None:
        if action == "rollback" and names and len(names) == 1:
            ad = load_adapters(names).get(names[0])
            if ad is None:
                sys.stdout.write("未知的宿主：%s\n" % names[0])
                return 1
            r = rollback(ad)
            sys.stdout.write("%s\n" % r["reason"])
            return 0 if r["ok"] else 1
        sys.stdout.write("未知动作：%s（可用：install / uninstall / verify / plan"
                         "；rollback 请配 --host <单个>）\n" % action)
        return 3
    rep = fn(names, dry_run=dry)
    for n, r in rep["results"].items():
        sys.stdout.write("[%s] %-12s %s\n" % ("OK " if r["ok"] else "-- ", n, r["reason"]))
        for a in r["actions"]:
            sys.stdout.write("        · %s\n" % a)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
