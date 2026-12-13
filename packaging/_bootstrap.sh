#!/bin/sh
# ---------------------------------------------------------------------------
#  Resolution 共用引导（Linux / macOS 都 source 这一个文件）
#
#  它只做三件事：定位代码根 → 找一个可用的 Python → 把活儿转给
#  packaging/resolution_env.py。**所有实际逻辑都在那个 Python 文件里**，
#  所以四个平台不会各写一套实现。
#
#  为什么用 /bin/sh 而不是 bash：macOS 与各 Linux 发行版都自带 /bin/sh，
#  少一个依赖。脚本里没有用任何 bash 专有语法。
# ---------------------------------------------------------------------------

# 在给定目录下寻找项目根（packaging/<platform>/ → 上两级）
rslv_root() {
    CDPATH= cd -- "$1/../.." 2>/dev/null && pwd
}

# 打印找不到 Python 时的人话指引
rslv_no_python() {
    echo ""
    echo "  [错误] 找不到 Python 3。Resolution 需要 Python 3.10 或更高版本。"
    echo ""
    echo "    macOS        : brew install python3    （或到 python.org 下载）"
    echo "    Ubuntu/Debian: sudo apt update && sudo apt install python3 python3-venv"
    echo "    Fedora/RHEL  : sudo dnf install python3"
    echo "    Arch         : sudo pacman -S python"
    echo ""
    echo "  装好后重新运行本脚本即可。"
    echo ""
}

# rslv_run <动作> <本脚本所在目录> [透传参数...]
rslv_run() {
    _action="$1"; shift
    _selfdir="$1"; shift

    _root=$(rslv_root "$_selfdir")
    if [ -z "$_root" ] || [ ! -f "$_root/packaging/resolution_env.py" ]; then
        echo "[错误] 定位不到项目根（期望在 $_selfdir/../.. ）" >&2
        exit 2
    fi
    cd "$_root" || exit 2

    _py=""
    for _c in python3 python; do
        if command -v "$_c" >/dev/null 2>&1; then
            _py=$(command -v "$_c")
            break
        fi
    done
    [ -n "$_py" ] || { rslv_no_python; exit 2; }

    exec "$_py" "packaging/resolution_env.py" "$_action" "$@"
}

# rslv_run_root <动作> <本脚本所在目录> [透传参数...]
#   给**仓库根目录**下的 install.sh / start.sh / uninstall.sh 用：
#   根目录就是项目根，因此不需要向上两级。
rslv_run_root() {
    _action="$1"; shift
    _selfdir="$1"; shift

    _root="$_selfdir"
    if [ -z "$_root" ] || [ ! -f "$_root/packaging/resolution_env.py" ]; then
        echo "[错误] 定位不到项目根（期望 $_selfdir/packaging/resolution_env.py 存在）" >&2
        exit 2
    fi
    cd "$_root" || exit 2

    _py=""
    for _c in python3 python; do
        if command -v "$_c" >/dev/null 2>&1; then
            _py=$(command -v "$_c")
            break
        fi
    done
    [ -n "$_py" ] || { rslv_no_python; exit 2; }

    exec "$_py" "packaging/resolution_env.py" "$_action" "$@"
}
