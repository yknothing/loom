# lib_config.sh — single source of truth for shell-side config values (R1).
# Source this file; do NOT execute it. Reads the same config/loom.yml as the
# Python side (scripts/ingest/config.py).
#
# Exposes:
#   LOOM_PYTHON            interpreter command (pipeline.python_bin)
#   loom_py ARGS...        run ARGS with the configured interpreter (proxy-safe for uv)
#   loom_python_bin        print the interpreter command (back-compat)
#   loom_cfg KEY [DEFAULT] print a dotted key from loom.yml
#   loom_runner_lock_path  print the authoritative lock path (config: pipeline.lock_file)
#   loom_runner_lock CMD   run scripts/runner_lock.py CMD against that lock
#   loom_runner_alive      true if a Smart Runner is alive (authoritative lock, or live parallel_runner)
#
# Bootstrapping: reading YAML needs python+yaml. uv-based interpreters may need
# network to resolve --with deps, and the host proxy is known to hang uv, so
# every uv call runs with no_proxy='*' and the Tsinghua mirror.

_loom_root() {
    echo "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
}

LOOM_ROOT="${LOOM_ROOT:-$(_loom_root)}"
LOOM_CONFIG="$LOOM_ROOT/config/loom.yml"
_LOOM_READ_KEY="$LOOM_ROOT/scripts/lib_read_config_key.py"
_LOOM_PYTHON_DEFAULT="uv run --with pyyaml --with feedparser python3"

# Proxy-safe env for uv (array so it word-splits correctly)
_LOOM_UV_ENV=(env no_proxy='*' NO_PROXY='*' UV_DEFAULT_INDEX="https://pypi.tuna.tsinghua.edu.cn/simple")

_loom_read_key() {
    # _loom_read_key KEY DEFAULT — read one dotted key via the first python that can
    local reader out
    for reader in /usr/bin/python3 python3; do
        out="$("$reader" "$_LOOM_READ_KEY" "$LOOM_CONFIG" "$1" "$2" 2>/dev/null)" || continue
        if [ -n "$out" ]; then
            echo "$out"
            return 0
        fi
    done
    # No system python has yaml — use uv with the proxy-safe env (network may be needed once)
    out="$("${_LOOM_UV_ENV[@]}" uv run --with pyyaml python3 "$_LOOM_READ_KEY" "$LOOM_CONFIG" "$1" "$2" 2>/dev/null)" || true
    echo "${out:-$2}"
}

LOOM_PYTHON="$( _loom_read_key pipeline.python_bin "$_LOOM_PYTHON_DEFAULT" )"
export LOOM_PYTHON

loom_py() {
    "${_LOOM_UV_ENV[@]}" $LOOM_PYTHON "$@"
}

loom_python_bin() { echo "$LOOM_PYTHON"; }

loom_cfg() {
    # loom_cfg KEY [DEFAULT]
    loom_py "$_LOOM_READ_KEY" "$LOOM_CONFIG" "$@"
}

loom_runner_lock_path() {
    # Single source of truth (R1): env override for tests, else config, else the
    # documented default. Python resolves the same key via ingest.config.runner_lock_path().
    if [ -n "${LOOM_RUNNER_LOCK:-}" ]; then
        echo "$LOOM_RUNNER_LOCK"
    else
        loom_cfg pipeline.lock_file "/tmp/loom-smart-runner.lock"
    fi
}

loom_runner_lock() {
    # loom_runner_lock check|acquire|release|status — exit codes follow runner_lock.py.
    # acquire/release pass this shell's PID: the helper process that talks to the
    # lock is short-lived, so ownership must belong to the script that survives
    # (otherwise release from a later helper sees a "foreign" owner and skips).
    case "${1:-status}" in
        acquire|release) loom_py "$LOOM_ROOT/scripts/runner_lock.py" "$1" "$$" ;;
        *)               loom_py "$LOOM_ROOT/scripts/runner_lock.py" "$@" ;;
    esac
}

loom_runner_alive() {
    # True if a Smart Runner is alive. The authoritative lock decides (same
    # policy as pipeline_runner: dead PID older than pipeline.watchdog_minutes
    # is stale); the host-wide parallel_runner scan stays as the fallback for
    # runners started without the lock. Never runs python when the lock is absent.
    local lock rc
    lock="$(loom_runner_lock_path)"
    if [ -f "$lock" ]; then
        loom_runner_lock check >/dev/null 2>&1
        rc=$?
        [ "$rc" -ne 0 ] && return 0
    fi
    pgrep -f 'scripts[.]ingest[.]parallel_runner' >/dev/null 2>&1
}
