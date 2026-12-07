#!/usr/bin/env bash
# Replay the medication reconciliation demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. Needs curl and jq, the API
# running, `python` resolving to the environment medagent is installed in (for
# the MCP step), and no LLM keys or network access. Set MEDAGENT_URL when the API
# is not on localhost:8000. Every medication list is synthetic. RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   PII_HASH_SALT=demo-only-salt medagent --port 8000 &
#   bash scripts/medication_reconciliation_demo.sh > docs/guides/medication_reconciliation_demo_transcript.txt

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
# home medication list vs admission orders: every discrepancy is classified and starts unresolved
URL=${MEDAGENT_URL:-localhost:8000}/medication-reconciliation; H='Content-Type: application/json'; LISTS=examples/medrec/admission-lists.json
R=$(curl -s -X POST $URL -H "$H" -d @$LISTS); jq -r '"status \(.status): \(.discrepancy_count) discrepancies, \(.unresolved_count) awaiting a decision", (.discrepancies[] | "  [\(.severity_hint)] \(.type) \(.entries | join("+")): \(.ingredient)")' <<< "$R"
# metoprolol tartrate 25 mg BID -> Toprol XL 50 mg daily: three changes, same daily amount
jq -r '.discrepancies[] | select(.entries == ["H1", "O1"]) | "- " + .explanation' <<< "$R"
# equivalences are not discrepancies: 1 g = 1000 mg, BID = twice daily, PO = by mouth
curl -s -X POST $URL -H "$H" -d '{"history": ["metformin 1 g PO BID"], "orders": ["metformin 1000 mg by mouth twice daily"]}' | jq -c '{status, discrepancy_count, matched}'
# the proposed list (orders + undecided omissions) runs through the existing safety screen
jq -r '"proposed: " + (.proposed_list | map(.ingredient) | join(", ")), (.safety_screen.findings[] | "  [\(.severity)] \(.check_id): \(.medications | join(", "))")' <<< "$R"
# decisions go back by id: intentional needs a reason, unintentional an action (resume/adjust/stop)
jq -c --argjson r "$R" '. + {decisions: [$r.discrepancies[1:][] | {discrepancy_id: .id, decision: "intentional", reason: "reviewed with the patient"}]}' $LISTS | curl -s -X POST $URL -H "$H" -d @- | jq -c '{status, counts_by_status}'
jq -c --argjson r "$R" '. + {decisions: [$r.discrepancies[] | {discrepancy_id: .id, decision: "intentional", reason: "reviewed with the patient"}]}' $LISTS | curl -s -X POST $URL -H "$H" -d @- | jq -c '{status, counts_by_status}'
# nothing is auto-resolved: an intentional decision without a documented reason is a 422
jq -c --argjson r "$R" '. + {decisions: [{discrepancy_id: $r.discrepancies[0].id, decision: "intentional"}]}' $LISTS | curl -s -w '  HTTP %{http_code}\n' -X POST $URL -H "$H" -d @-
# FHIR R4 over MCP: MedicationStatement = history, MedicationRequest = orders (status, intent, doNotPerform honoured)
jq -c '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "reconcile_medications", arguments: ., _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}}' examples/medrec/admission-bundle.json | python -m medagent.mcp 2>/dev/null | jq -r '.result.structuredContent | (.notes[] | "  note: " + .), "status \(.status): \(.counts_by_type | to_entries | map(select(.value > 0) | "\(.key) \(.value)") | join(", "))"'
COMMANDS
