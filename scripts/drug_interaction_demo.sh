#!/usr/bin/env bash
# Replay the HTTP drug interaction demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. Needs curl, jq and sqlite3, and the
# API started from the repository root (so the default DATABASE_URL writes
# data/audit.db). No LLM keys are needed; /analyze then escalates for want of
# hypotheses as well. Set MEDAGENT_URL when the API is not on localhost:8000.
# RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   PII_HASH_SALT=demo-only-salt medagent --port 8000 &
#   bash scripts/drug_interaction_demo.sh > docs/guides/drug_interaction_demo_transcript.txt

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
# three medications: one pair matches an offline rule, two pairs match none
API=${MEDAGENT_URL:-localhost:8000}; H='Content-Type: application/json'
MEDS='[{"name": "warfarin 5 mg"}, {"name": "aspirin 81 mg"}, {"name": "loratadine"}]'
check() { curl -s -w '\nHTTP %{http_code}\n' -X POST "$API/drug-interactions" -H "$H" -d "{\"medications\": $1}"; }
check "$MEDS" | sed '$d' | jq -r '.warnings[] | "\(.severity)  \(.drug_a) + \(.drug_b)", "  \(.clinical_consequence)", "  sources: \(.sources | join(", ")), validated: \(.validated)", (.rule_findings[] | "  rule: \(.check_id)")'
check "$MEDS" | sed '$d' | jq -c '.unchecked_pairs[]'
# no rule matches: an error, never "0 interactions"
check '[{"name": "amoxicillin"}, {"name": "loratadine"}]'
# /analyze reports the same warning, escalates, and writes both to the audit record
jq -n --argjson m "$MEDS" '{query: "What is the differential diagnosis?", patient_context: {patient_id_hash: "demo", chief_complaint: "Black stools for two days", medications: $m}}' | curl -s -X POST "$API/analyze" -H "$H" -d @- | jq -r '.result | .state_reached, (.uncertainty_flags[] | "  - \(.)")'
sleep 1; sqlite3 data/audit.db "select state_reached, json_extract(interactions_json, '\$[0].drug_a'), json_extract(interactions_json, '\$[0].severity') from audit_log order by id desc limit 1"
COMMANDS
