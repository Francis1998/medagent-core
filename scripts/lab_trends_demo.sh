#!/usr/bin/env bash
# Replay the lab trend review demo and print a transcript.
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
#   PII_HASH_SALT=demo-only-salt bash scripts/lab_trends_demo.sh \
#     > docs/guides/lab_trends_demo_transcript.txt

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
# one synthetic patient's repeated labs (FHIR R4), reviewed as of 2026-12-19: one series per analyte
URL=${MEDAGENT_URL:-localhost:8000}/labs/trends; B=examples/labs/patient-bundle.json; T='as_of: "2026-12-19T12:00:00-08:00"'
post() { curl -s -X POST "$URL" -H 'Content-Type: application/json' -d @-; }
jq "{bundle: ., $T}" $B | post | jq -r '.series[] | select(.result_count > 0) | "\(.analyte) \(.sparkline)  \([.results[] | "\(.value) \(.unit)"] | join(" -> "))", "   last change \(.latest_change.text // "none")  RCV: \(.latest_change.rcv.status // "-")", (.skipped[] | "   skipped \(.resource_id): \(.reason)")'
# KDIGO 2012 creatinine criteria: which stage, from which result, against which baseline
jq "{bundle: ., $T}" $B | post | jq -r '.kdigo_aki | "\(.status), stage \(.stage) (minimum: \(.stage_is_minimum))", (.highest | "  \(.time)  \(.value) \(.unit)", (.rationale[] | "    \(.)")), "  not assessed: \(.not_assessed[0:2] | join(", "))"'
# the first three creatinines meet stage 1; without the time of day they cannot prove 48 hours
FIRST='del(.entry[] | select(.resource.id | IN("cr-4", "cr-4-copy", "cr-5", "cr-6")))'; DATES='(.entry[].resource.effectiveDateTime | values) |= .[0:10]'
jq "{bundle: ($FIRST), $T}" $B | post | jq -r '.kdigo_aki | "\(.status), stage \(.stage)"'
jq "{bundle: ($FIRST | $DATES), $T}" $B | post | jq -r '.kdigo_aki | .status, (.reasons[] | "  - \(.)")'
# an unknown analyte is a 422 that never repeats what was sent
jq "{bundle: ., $T, analytes: [\"troponin\"]}" $B | post | jq -r .detail
# the same review over MCP: one stateless 2026-07-28 tools/call to python -m medagent.mcp
jq -c '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "review_lab_trends", arguments: {bundle: ., as_of: "2026-12-19T12:00:00-08:00", analytes: ["creatinine"]}, _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}}' $B | python -m medagent.mcp 2>/dev/null | jq -r '.result.content[0].text' | sed -E 's/^[^A-Za-z]+RESEARCH/RESEARCH/'
# audit trail of the HTTP calls: counts and hashes, no result, stage or identifier
sqlite3 -header data/audit.db "select analyte_count, series_count, result_count, skipped_count, substr(patient_id_hash, 1, 12) as patient_hash from lab_trends_audit order by id desc limit 1"
COMMANDS
