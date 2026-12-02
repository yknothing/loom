#!/bin/bash
# launch-pipeline-detached.sh — double-fork + setsid launcher for the pipeline.
#
# The pipeline must survive the death of its invoking shell (OpenClaw exec
# cells reap process groups ~30s after completion — 2026-12-01 incident:
# a nohup'd run was SIGTERM'd 31s in). Double-fork + setsid + new session
# means no ancestor can reach it. The pipeline runs FOREGROUND inside the
# detached session (pid file still written, so --kill/--status keep working);
# do NOT pass --daemon here — the wrapper is the daemonization.
#
# Usage: launch-pipeline-detached.sh [pipeline_runner args...]
#        e.g. launch-pipeline-detached.sh --skip-digest
# R1: interpreter + proxy-safe env come from lib_config.sh / config.

set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"

LOG="${LOOM_LAUNCH_LOG:-/tmp/loom-detached.log}"
export PIPELINE_SCRIPT="$SCRIPT_DIR/pipeline_runner.py"
export PIPELINE_ARGS="$*"
export PIPELINE_PYTHON="$LOOM_PYTHON"

python3 - <<'PYEOF'
import os, shlex, subprocess, sys
script = os.environ["PIPELINE_SCRIPT"]
args = shlex.split(os.environ.get("PIPELINE_ARGS", ""))
pycmd = shlex.split(os.environ.get("PIPELINE_PYTHON", "uv run --with pyyaml --with feedparser python3"))
if os.fork() > 0:
    sys.exit(0)
os.setsid()
if os.fork() > 0:
    sys.exit(0)
env = dict(os.environ)
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
    env.pop(k, None)
env["no_proxy"] = env["NO_PROXY"] = "*"
env["UV_DEFAULT_INDEX"] = "https://pypi.tuna.tsinghua.edu.cn/simple"
log = open(os.environ.get("LOOM_LAUNCH_LOG", "/tmp/loom-detached.log"), "a", buffering=1)
subprocess.Popen(pycmd + [script] + args,
                 cwd=os.environ.get("LOOM_ROOT", "/Users/th/GitHub/loom"),
                 stdout=log, stderr=log, env=env, start_new_session=True)
print("launched pid-group", flush=True)
PYEOF

sleep 6
if pgrep -f "pipeline_runner.py" >/dev/null 2>&1; then
    echo "daemon alive (log: $LOG)"
else
    echo "WARNING: pipeline not detected within 6s (check $LOG)"
    exit 1
fi

