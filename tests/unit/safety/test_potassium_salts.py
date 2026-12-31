"""A drug sold as its potassium salt is not a potassium supplement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from medagent.api.main import app
from medagent.mcp.tools import TOOLS_BY_NAME
from medagent.models import Medication
from medagent.safety.digoxin_toxicity_checker import DigoxinToxicityChecker
from medagent.safety.potassium_salts import without_potassium_salts

ORDER_SIGN = Path(__file__).parents[3] / "examples" / "cds_hooks" / "order-sign.json"
POTASSIUM_RULES = {"spironolactone_potassium", "acei_potassium"}

SALTS = [
    "losartan potassium",
    "Losartan Potassium 50 MG Oral Tablet",
    "losartan potassium and hydrochlorothiazide",
    "losartan-potassium",
    "azilsartan medoxomil potassium",
    "amoxicillin and clavulanate potassium",
    "amoxicillin / potassium clavulanate",
    "penicillin V potassium 500 mg",
    "diclofenac potassium",
    "raltegravir potassium",
]
SUPPLEMENTS = [
    "potassium chloride 20 mEq",
    "potassium",
    "potassium citrate",
    "Klor-Con M20",
    "KCl",
    "losartan potassium, potassium chloride",
    "losartan potassium chloride",
    "losartan, potassium",
    "penicillin G potassium",
]


def _mcp_rules(tool: str, name: str, partner: str) -> set[str]:
    findings = TOOLS_BY_NAME[tool].handler({"medications": [partner, name]}).structured["findings"]
    return {finding["check_id"] for finding in findings} & POTASSIUM_RULES


@pytest.mark.parametrize("tool", ["check_drug_interactions", "screen_medications"])
@pytest.mark.parametrize("partner", ["spironolactone", "lisinopril"])
@pytest.mark.parametrize("name", SALTS)
def test_mcp_tools_do_not_take_a_salt_for_a_supplement(tool: str, partner: str, name: str) -> None:
    assert _mcp_rules(tool, name, partner) == set()


@pytest.mark.parametrize("partner", ["spironolactone", "lisinopril"])
@pytest.mark.parametrize("name", SUPPLEMENTS)
def test_mcp_tools_still_report_every_supplement(partner: str, name: str) -> None:
    assert len(_mcp_rules("check_drug_interactions", name, partner)) == 1


async def _cds_cards(drafted: str) -> str:
    """Sign an order for ``drafted`` for a patient who takes spironolactone."""
    request: dict[str, Any] = json.loads(ORDER_SIGN.read_text(encoding="utf-8"))
    draft = request["context"]["draftOrders"]["entry"][0]["resource"]
    active = json.loads(json.dumps(draft))
    draft["medicationCodeableConcept"] = {"text": drafted}
    active |= {"id": "active-1", "status": "active"}
    active["medicationCodeableConcept"] = {"text": "spironolactone 25 mg"}
    request["prefetch"] = {
        "patient": request["prefetch"]["patient"],
        "activeMedications": {
            "resourceType": "Bundle",
            "type": "searchset",
            "entry": [{"resource": active}],
        },
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        response = await client.post("/cds-services/medagent-medication-safety", json=request)
    assert response.status_code == 200
    return response.text


@pytest.mark.asyncio()
async def test_cds_hooks_does_not_take_a_salt_for_a_supplement() -> None:
    assert "spironolactone_potassium" in await _cds_cards("potassium chloride 20 mEq")
    assert "spironolactone_potassium" not in await _cds_cards("losartan potassium 50 mg")


def test_a_salt_does_not_count_as_potassium_replacement_for_digoxin() -> None:
    names = ("digoxin", "furosemide", "losartan potassium")

    findings = DigoxinToxicityChecker().check([Medication(name=name) for name in names])

    assert len(findings) == 1


def test_the_rest_of_the_name_is_kept() -> None:
    name = "Losartan Potassium 50 mg / potassium chloride 8 mEq"

    assert without_potassium_salts(name) == "Losartan 50 mg / potassium chloride 8 mEq"


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("name", "reported"), [("losartan potassium", False), ("potassium chloride", True)]
)
async def test_http_check_does_not_take_a_salt_for_a_supplement(name: str, reported: bool) -> None:
    medications = [{"name": name}, {"name": "spironolactone"}]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        response = await client.post("/drug-interactions", json={"medications": medications})

    assert response.status_code == 200
    assert ("spironolactone_potassium" in response.text) is reported
