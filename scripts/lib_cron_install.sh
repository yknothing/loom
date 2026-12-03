#!/bin/bash
# lib_cron_install.sh — merge ONE managed cron line into the user crontab (R1).
# Source this file; do NOT execute it. Used by install-schedule-guard.sh and
# install-dlq.sh (Subtract Before You Add: one merge implementation, two lines).
#
# Idempotent: any line carrying the tag (or matching the legacy pattern) is
# removed first, then exactly one line is written. Unrelated lines are preserved
# byte-identical (merge, never overwrite). Content is built in a temp file and
# loaded with "crontab <file>" — never interpolated into a command line.
#
# Contract: the caller (sourced) defines these before sourcing:
#   CRON_TAG        unique tag, e.g. managed-loom-dlq
#   CRON_LEGACY_RE  extra ERE identifying stale lines to strip (may be empty)
#   CRON_NAME       human label used in output, e.g. dlq
#   CRON_ENABLED    true|false (false → remove the line instead of installing)
#   CRON_EXPR       schedule expression from config (R1)
#   CRON_COMMAND    full command (single line, no heredoc needed)
#   CRON_FORBIDDEN  optional substring that must never be installed (e.g. --daemon)
#   LOG_DIR          where crontab backups are written
#
# Exposes: cron_install_merge   — install/refresh the line
#           cron_install_check  — exit 0 iff exactly one tagged line is installed

set -euo pipefail
# Prepend the standard bins but keep anything already earlier on PATH (tests put
# a fake `crontab` first; cron itself starts with a minimal PATH).
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

_cron_cur() { crontab -l 2>/dev/null || true; }
_cron_match_re() { if [ -n "$CRON_LEGACY_RE" ]; then printf '%s|%s' "$CRON_TAG" "$CRON_LEGACY_RE"; else printf '%s' "$CRON_TAG"; fi; }

cron_install_check() {
    local cur count
    cur="$(_cron_cur)"
    count="$(printf '%s\n' "$cur" | grep -c -E "$(_cron_match_re)" || true)"
    if [ "$count" -eq 1 ] && printf '%s\n' "$cur" | grep -E "$CRON_TAG" | grep -q -v -- '--daemon'; then
        echo "$CRON_NAME: installed (1 line)"
        printf '%s\n' "$cur" | grep -E "$CRON_TAG"
        exit 0
    fi
    echo "$CRON_NAME: NOT installed correctly (matching lines: $count)"
    exit 1
}

cron_install_merge() {
    local current tmp action
    current="$(_cron_cur)"
    tmp="$(mktemp -t loom-cron)"
    # Expand $tmp now, not when the trap fires (the local is gone by then).
    _CRON_TMP="$tmp"
    trap 'rm -f "$_CRON_TMP"' EXIT
    printf '%s\n' "$current" | grep -v -E "$(_cron_match_re)" > "$tmp" || true

    if [ "$CRON_ENABLED" = "true" ]; then
        printf '%s %s # %s\n' "$CRON_EXPR" "$CRON_COMMAND" "$CRON_TAG" >> "$tmp"
        action="installed"
    else
        action="removed ($CRON_NAME.enabled=false)"
    fi

    # Safety: the file we are about to load must never carry a forbidden flag.
    if [ -n "${CRON_FORBIDDEN:-}" ] && grep -q -- "$CRON_FORBIDDEN" "$tmp"; then
        echo "refusing to install: crontab contains $CRON_FORBIDDEN" >&2
        exit 1
    fi

    # "No change" = the same SET of lines. Not byte equality: each installer strips
    # its own line and appends it at the end, so with two managed lines (schedule-guard,
    # dlq) a byte comparison made every run swap their order and rewrite the whole
    # crontab + backup. cron does not care about line order, so compare sorted sets.
    if [ -z "$current" ] && [ ! -s "$tmp" ]; then
        echo "$CRON_NAME: no change (already $action)"
    elif [ -n "$current" ] && [ "$(printf '%s\n' "$current" | LC_ALL=C sort)" = "$(LC_ALL=C sort "$tmp")" ]; then
        echo "$CRON_NAME: no change (already $action)"
    else
        printf '%s\n' "$current" > "$LOG_DIR/crontab.backup.$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
        crontab "$tmp"
        echo "$CRON_NAME: $action"
    fi
    echo "count=$(crontab -l | grep -c -E "$CRON_TAG" || true)"
}
