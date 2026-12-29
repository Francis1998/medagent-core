#!/usr/bin/env bash
# Replay the creatinine review demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. Needs curl, jq and sqlite3, the
# API started from the repository root (so the default DATABASE_URL writes
# data/audit.db), `python` resolving to the environment medagent is installed in
# (for the MCP step), and no LLM keys or network access. Set MEDAGENT_URL when the
# API is not on localhost:8000. The patient is synthetic. RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   PII_HASH_SALT=demo-only-salt medagent --port 8000 &
#   PII_HASH_SALT=demo-only-salt bash scripts/creatinine_trend_demo.sh \
#     > docs/guides/creatinine_trend_demo_transcript.txt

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
# one synthetic patient's repeated creatinine results (FHIR R4), reviewed as of 2026-12-19
URL=${MEDAGENT_URL:-localhost:8000}/labs/creatinine-trend; B=examples/labs/patient-bundle.json; T='as_of: "2026-12-19T12:00:00-08:00"'
post() { curl -s -X POST "$URL" -H 'Content-Type: application/json' -d @-; }
jq "{bundle: ., $T}" $B | post | jq -r '(.results[] | "\(.time)  \(.value) \(.unit)"), (.skipped[] | "  skipped \(.resource_id): \(.reason)")'
# KDIGO 2012 creatinine criteria: which stage, from which result, and why it is a minimum
SHOW='.kdigo_aki | "\(.status), stage \(.stage), minimum: \(.stage_is_minimum)", (.highest // empty | "  \(.time)  \(.value) \(.unit)", (.rationale[] | "    \(.)")), (.reasons[] | "  - \(.)")'
jq "{bundle: ., $T}" $B | post | jq -r "$SHOW"
# with the usual creatinine supplied and the withdrawn result gone, nothing is open
CLEAN='del(.entry[] | select(.resource.id == "cr-6"))'; BASE='baseline_creatinine: {value: 1.0, unit: "mg/dL"}'
jq "{bundle: ($CLEAN), $T, $BASE}" $B | post | jq -r "$SHOW"
# the first two results do not meet the criteria; without the time of day nobody can tell
TWO='.entry |= map(select(.resource.id | IN("creatinine-demo", "cr-1", "cr-2")))'; DATES='(.entry[].resource.effectiveDateTime | values) |= .[0:10]'
jq "{bundle: ($TWO), $T, $BASE}" $B | post | jq -r "$SHOW"
jq "{bundle: ($TWO | $DATES), $T, $BASE}" $B | post | jq -r "$SHOW"
# without the Patient resource the results cannot be tied to one person: a 422
jq "{bundle: (del(.entry[0])), $T}" $B | post | jq -r .detail
# the same review over MCP: one stateless 2026-07-28 tools/call to python -m medagent.mcp
jq -c '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "review_creatinine_trend", arguments: {bundle: ., as_of: "2026-12-19T12:00:00-08:00"}, _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}}' $B | python -m medagent.mcp 2>/dev/null | jq -r '.result.content[0].text' | sed -E 's/^[^A-Za-z]+RESEARCH/RESEARCH/'
# audit trail of the HTTP calls: counts and hashes, no result, stage or identifier
sqlite3 -header data/audit.db "select result_count, skipped_count, baseline_supplied, substr(patient_id_hash, 1, 12) as patient_hash from creatinine_trend_audit order by id limit 3"
COMMANDS
