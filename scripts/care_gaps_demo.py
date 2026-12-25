"""Run a live FHIR R4 Preventive Care-Gap demo and render ``assets/care_gaps_demo.gif``."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from render_transcript_gif import render_transcript  # noqa: E402

from medagent.api.main import app  # noqa: E402


def run_demo() -> list[str]:
    """Call POST /care-gaps/evaluate on a synthetic FHIR R4 Bundle and return transcript lines."""
    bundle = {
        "resourceType": "Bundle",
        "entry": [
            {
                "resource": {
                    "resourceType": "Patient",
                    "id": "pat-66f",
                    "birthDate": "1960-05-10",
                    "gender": "female",
                }
            },
            {
                "resource": {
                    "resourceType": "Condition",
                    "id": "cond-dm",
                    "clinicalStatus": {"coding": [{"code": "active"}]},
                    "code": {"coding": [{"code": "44054006", "display": "Type 2 diabetes"}]},
                }
            },
            {
                "resource": {
                    "resourceType": "Procedure",
                    "id": "proc-colo",
                    "status": "completed",
                    "code": {"coding": [{"code": "73761001", "display": "Colonoscopy"}]},
                    "performedDateTime": "2022-03-14",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-bp",
                    "status": "final",
                    "code": {"coding": [{"code": "85354-9", "display": "Blood pressure"}]},
                    "effectiveDateTime": "2026-06-01",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-packyears",
                    "status": "final",
                    "code": {"coding": [{"code": "401201003", "display": "Pack-years"}]},
                    "valueQuantity": {"value": 30, "unit": "pack-years"},
                    "effectiveDateTime": "2026-01-10",
                }
            },
            {
                "resource": {
                    "resourceType": "Immunization",
                    "id": "imm-flu",
                    "status": "completed",
                    "vaccineCode": {"coding": [{"code": "141", "display": "Influenza"}]},
                    "occurrenceDateTime": "2026-10-15",
                }
            },
        ],
    }
    client = TestClient(app)
    resp = client.post(
        "/care-gaps/evaluate",
        json={"fhir_bundle": bundle, "as_of": "2026-12-13", "include_cds_cards": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    rep = data["report"]
    lines = [
        "$ curl -s -X POST localhost:8000/care-gaps/evaluate -d @patient_66f_bundle.json | jq",
        (
            f"HTTP 200 | as_of={rep['as_of']} | patient={rep['patient_age']}y {rep['patient_sex']} "
            f"| due={rep['due_count']} up_to_date={rep['up_to_date_count']} "
            f"n/a={rep['not_applicable_count']}"
        ),
        "$ # Per-measure findings with FHIR resource provenance & guideline citations:",
    ]
    for f in rep["findings"]:
        ev = ",".join(f["evidence_resource_ids"]) or "none"
        lines.append(
            f"  [{f['status'].upper():14s}] {f['measure_id']:26s} "
            f"({f['citation']['authority']} {f['citation']['grade']}) | ev={ev}"
        )
    lines.append(f"$ # Generated {len(data['cds_cards'])} HL7 CDS Hooks 2.0 patient-view cards:")
    for card in data["cds_cards"][:3]:
        lines.append(
            f"  [{card['indicator'].upper():7s}] {card['summary']} — {card['source']['label'][:42]}"
        )
    return lines


def main() -> int:
    transcript = run_demo()
    for line in transcript:
        print(line)
    out = ROOT / "assets" / "care_gaps_demo.gif"
    render_transcript(
        transcript,
        out,
        title="medagent-core: FHIR R4 Preventive Care-Gap & USPSTF Screening Engine",
        cols=96,
        rows=22,
        font_size=13,
        type_steps=4,
        block_output=True,
        fixed_palette=True,
    )
    print(f"Saved {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
