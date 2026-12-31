#!/usr/bin/env bash
# Replay the calibration demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. `python` must resolve to the
# environment medagent is installed in; no LLM keys or network access. Every case
# is synthetic and PHI-free. RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   bash scripts/calibration_demo.sh > docs/guides/calibration_demo_transcript.txt
#   uv run --with pillow python scripts/render_transcript_gif.py \
#     --input docs/guides/calibration_demo_transcript.txt --output assets/calibration_demo.gif \
#     --title "medagent-core: python -m medagent.evals calibration" --cols 100 --rows 36 \
#     --line-ms 200 --fixed-palette

cd "$(dirname "$0")/.." || exit 1
# The demo shows the default escalation threshold, whatever the local .env says.
export AGENT_CONFIDENCE_THRESHOLD=0.6

while IFS= read -r command; do
  [[ -z "$command" ]] && continue
  if [[ "$command" == \#* ]]; then
    printf '%s\n' "$command"
    continue
  fi
  printf '$ %s\n' "$command"
  eval "$command" < /dev/null 2>&1
done <<'COMMANDS'
# 40 synthetic cases: what the tool ranked first, how sure it was, and the reference diagnosis
python -m medagent.evals calibration examples/calibration/predictions.jsonl > results/calibration.txt
# when it says 80 to 100%, is it right that often?
sed -n '/^measure/,/^Maximum/p' results/calibration.txt
# what does the escalation threshold let through?
sed -n '/^Selective/,/^As recorded/p' results/calibration.txt
# CI gate: exit 1 when more than 30% of the answered cases are wrong
python -m medagent.evals calibration examples/calibration/predictions.jsonl --max-selective-risk 0.3 > /dev/null; echo "exit $?"
COMMANDS
