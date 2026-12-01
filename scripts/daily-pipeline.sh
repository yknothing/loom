#!/usr/bin/env bash
# daily-pipeline.sh — Cognitive Flywheel daily content pipeline
# Runs: rss-fetch → llm-ingest → daily-digest
# Designed to be called by OpenClaw cron at 8:00 AM

set -euo pipefail
export TZ=Asia/Singapore   # display timezone; DB state uses UTC via timezone.py

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# Config helper: LOOM_PYTHON (pipeline.python_bin) + loom_py + loom_cfg (R1)
. "$SCRIPT_DIR/lib_config.sh"


DATA_ROOT="$(loom_cfg data.data_dir)/.."

echo "🧠 Cognitive Flywheel — Daily Pipeline"
echo "========================================="
echo "Start: $(date '+%Y-%m-%d %H:%M:%S')"
echo ""

# Step 1: Fetch new RSS articles
echo "📥 Step 1/3: Fetching RSS feeds..."
loom_py "$SCRIPT_DIR/rss-fetch.py" --timeout 20 2>&1
echo ""

# Step 2: Ingest unprocessed articles into wiki
echo "⚙️  Step 2/3: Ingesting new articles..."
loom_py "$SCRIPT_DIR/llm-ingest.py" --all-unprocessed 2>&1
echo ""

# Step 3: Generate weekly digest
echo "📊 Step 3/3: Generating digest..."
loom_py "$SCRIPT_DIR/daily-digest.py" 2>&1
echo ""

# Step 4: Lint check
echo "🔍 Running wiki lint..."
loom_py "$SCRIPT_DIR/wiki-lint.py" 2>&1 || true
echo ""

echo "========================================="
echo "Done: $(date '+%Y-%m-%d %H:%M:%S')"
