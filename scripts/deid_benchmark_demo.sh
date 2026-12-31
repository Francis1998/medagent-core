#!/usr/bin/env bash
# Replay the de-identification benchmark demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. Needs `python` resolving to the
# environment medagent is installed in; no LLM keys or network access. Every note
# is fictional. RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   bash scripts/deid_benchmark_demo.sh > docs/guides/deid_benchmark_demo_transcript.txt

cd "$(dirname "$0")/.." || exit 1

while IFS= read -r command; do
  [[ -z "$command" ]] && continue
  if [[ "$command" == \#* ]]; then
    printf '%s\n' "$command"
    continue
  fi
  printf '$ %s\n' "$command"
  eval "$command" < /dev/null
done <<'COMMANDS'
# 57 fictional notes with 142 identifiers annotated by hand: how many get past the sanitiser?
N=examples/deid/synthetic_notes.jsonl
python -m medagent.evals deid $N | sed '/^Leaks in/,$d'
# where the leaks are: note, category and offsets, never the text
python -m medagent.evals deid $N | grep -A4 '^Leaks in'
# CI gate over the covered categories: exit 1 when recall falls or leaks rise
python -m medagent.evals deid $N --min-recall 0.6 --max-leaks 55 > results/deid.txt; echo "exit $?"
COMMANDS
