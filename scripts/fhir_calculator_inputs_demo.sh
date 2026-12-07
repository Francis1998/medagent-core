#!/usr/bin/env bash
# Replay the calculators-from-FHIR demo and print a transcript.
#
# Each command below is printed with a "$ " prefix and then executed verbatim, so
# the output is exactly what medagent returned. Needs curl and jq, the API
# running, `python` resolving to the environment medagent is installed in (for
# the MCP step), and no LLM keys or network access. Set MEDAGENT_URL when the API
# is not on localhost:8000. The patient bundle is synthetic. RESEARCH USE ONLY.
#
# Usage (from the repository root):
#   PII_HASH_SALT=demo-only-salt medagent --port 8000 &
#   PII_HASH_SALT=demo-only-salt \
#     bash scripts/fhir_calculator_inputs_demo.sh > docs/guides/fhir_calculator_inputs_demo_transcript.txt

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
# one synthetic patient's FHIR R4 bundle: which calculators can run as-is, and what the others need
URL=${MEDAGENT_URL:-localhost:8000}/calculators; H='Content-Type: application/json'; B=$(cat examples/calculators/patient-bundle.json); T='"as_of": "2026-12-06T09:00:00Z"'
curl -s -X POST $URL/from-fhir -H "$H" -d "{\"bundle\": $B, $T}" | jq -r '.calculators[] | select(.id | IN("ckd_epi_2021", "curb_65", "meld_na", "cha2ds2_vasc", "news2")) | "\(.id): \(.status)" + (if .missing != [] then "  missing: " + (.missing | join(", ")) else "" end) + (if .needs_clinician_input != [] then "  clinician: " + (.needs_clinician_input | join(", ")) else "" end)'
# CKD-EPI 2021 filled from FHIR: provenance per input; SI creatinine converted; the newer preliminary result is not used
curl -s -X POST $URL/ckd_epi_2021/from-fhir -H "$H" -d "{\"bundle\": $B, $T}" | jq -r '(.inputs[] | "\(.name) = \(.value) \(.unit // "") <- \(.evidence[0].resource_type) \(.evidence[0].code // "") \(.evidence[0].time // "") \(.evidence[0].value // "") \(.evidence[0].unit // "")", (.excluded[] | "   excluded \(.resource_id): \(.reason)"), (.note // empty | "   note: \(.)")), "eGFR \(.result.details.egfr_rounded) mL/min/1.73 m2 -> \(.result.interpretation.label)"'
# CURB-65: confusion is clinician judgement and is never inferred, so the result is incomplete (no score)
curl -s -X POST $URL/curb_65/from-fhir -H "$H" -d "{\"bundle\": $B, $T}" | jq -c '{status, result, needs_clinician_input, urea: .inputs.urea.value, bun: .inputs.urea.evidence[0].value}'
# the clinician supplies it as an override, which is labelled; now the score is computed
curl -s -X POST $URL/curb_65/from-fhir -H "$H" -d "{\"bundle\": $B, $T, \"overrides\": {\"confusion\": false}}" | jq -r '"\(.status): CURB-65 \(.result.score) -> \(.result.interpretation.label); overrides: \(.overrides | join(", "))", (.result.components[] | "  \(.points)  \(.rule)")'
# CHA2DS2-VASc from Conditions: an absent diagnosis is false only when the caller asserts the problem list is complete
curl -s -X POST $URL/cha2ds2_vasc/from-fhir -H "$H" -d "{\"bundle\": $B, $T, \"problem_list_complete\": true}" | jq -r '(.inputs[] | "\(.name) = \(.value)  (\(.source)\(if .evidence[0].code then " " + .evidence[0].code else "" end))"), "score \(.result.score) -> \(.result.interpretation.label)"'
# the same mapping over MCP: one stateless 2026-07-28 tools/call of calculate_from_fhir (NEWS2)
jq -nc --argjson b "$B" '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "calculate_from_fhir", arguments: {calculator_id: "news2", bundle: $b, as_of: "2026-12-06T09:00:00Z", overrides: {supplemental_oxygen: false, consciousness: "alert"}}, _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}}' | python -m medagent.mcp 2>/dev/null | jq -r '.result.content[0].text' | sed -E 's/^[^A-Za-z]+RESEARCH/RESEARCH/'
COMMANDS
