#!/usr/bin/env bash
# Live smoke test: one engine, all three roles on Haiku, in a temporary git repo under /tmp.
# Usage: scripts/smoke.sh claude-code|opencode
# Costs a handful of Haiku calls. It never deletes anything; clean up with the commands it prints.
set -u
engine="${1:?usage: scripts/smoke.sh claude-code|opencode}"
case "$engine" in
  claude-code) model="claude-haiku-4-5-20251001" ;;
  opencode) model="anthropic/claude-haiku-4-5-20251001" ;;
  *) echo "engine must be claude-code or opencode" >&2; exit 2 ;;
esac
here="$(cd "$(dirname "$0")/.." && pwd)"
bridge="${AGENT_BRIDGE_SMOKE_BIN:-$here/.venv/bin/agent-bridge}"
python="${AGENT_BRIDGE_SMOKE_PYTHON:-$here/.venv/bin/python}"

if pgrep -fl "tools/bridge.py" >/dev/null; then
  echo "SKIPPED: a tools/bridge.py process is running:"; pgrep -fl "tools/bridge.py"; exit 3
fi

repo="$(mktemp -d "${TMPDIR:-/tmp}/agent-bridge-smoke-$engine.XXXXXX")" || exit 2
# Keep the external state away from both the repo and the builder's writable temp folders.
state_parent="$HOME/.local/state"
mkdir -p "$state_parent" || exit 2
state="$(mktemp -d "$state_parent/agent-bridge-smoke.XXXXXX")" || exit 2
show_paths() { printf '\nrepo=%s\nXDG_STATE_HOME=%s\n' "$repo" "$state"; }
trap show_paths EXIT
git -C "$repo" init -q || exit 2
git -C "$repo" config user.name "Smoke Test" || exit 2
git -C "$repo" config user.email "smoke@example.invalid" || exit 2
export XDG_STATE_HOME="$state"
run() { env -u ANTHROPIC_API_KEY "$bridge" "$@" --repo "$repo" </dev/null; }

check_step() {
  local want_code="$1" want_phase="$2" code phase status
  shift 2
  if run "$@"; then code=0; else code=$?; fi
  if [ "$code" -ne "$want_code" ]; then
    printf '%s: expected exit %s, got %s\n' "$1" "$want_code" "$code" >&2
    exit 1
  fi
  status="$(run status --json)" || exit 1
  phase="$("$python" -I -c 'import json, sys; print(json.load(sys.stdin)["phase"])' <<<"$status")" || exit 1
  case "|$want_phase|" in
    *"|$phase|"*) ;;
    *) printf '%s: expected phase %s, got %s\n' "$1" "$want_phase" "$phase" >&2; exit 1 ;;
  esac
}

idea="A Python module wordcount.py with one function count_words(text: str) -> int that counts whitespace-separated words, and a pytest file test_wordcount.py with three tests. Nothing else: no packaging, no CLI."
echo "== repo: $repo"
echo "== XDG_STATE_HOME: $state"
echo "== 1. new (stops at the planner's questions without a terminal)"
check_step 3 INTERVIEW new "$idea" --planner "$engine:$model" --supervisor "$engine:$model" --builder "$engine:$model"
echo "== 2. say: use your recommendations (the planner drafts the contract)"
check_step 3 PLAN_REVIEW say "use your recommendations"
echo "== 3. approve and run two exchanges"
check_step 0 'SUPERVISOR_TURN|COMPLETE' approve --loop 2
echo "== 4. status"
run status || exit 1
echo "== 5. sessions created (delete only these, by exact id, after checking them)"
if [ -f "$repo/.bridge/sessions.json" ]; then cat "$repo/.bridge/sessions.json"; fi
