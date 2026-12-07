"""Unit tests for medication-entry normalisation (units, frequencies, routes, formulation)."""

from __future__ import annotations

from typing import Any

import pytest

from medagent.medrec.normalise import MedEntry, normalise_entry


def entry(item: str | dict[str, Any], list_name: str = "history") -> MedEntry:
    return normalise_entry(item, entry_id="H1", list_name=list_name, clean=lambda text: text)


def dose_text(item: str | dict[str, Any]) -> str | None:
    parsed = entry(item).dose
    return parsed.amount.text if parsed else None


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("metformin 1 g PO BID", "metformin 1000 mg PO BID"),
        ("levothyroxine 0.1 mg daily", "levothyroxine 100 mcg daily"),
        ("levothyroxine 100 µg daily", "levothyroxine 100 ug daily"),
        ({"name": "metformin 500 mg tablet", "dose": "2 tablets"}, "metformin 1000 mg"),
        ({"name": "amoxicillin 250 mg/5 mL", "dose": "10 mL"}, "amoxicillin 500 mg"),
        ("metformin 1,000 mg", "metformin 1000 mg"),
        ("Percocet 5/325 mg 1 tab", "oxycodone 5 mg / acetaminophen 325 mg 1 tablet"),
    ],
)
def test_equivalent_doses_normalise_to_the_same_amount(
    first: str | dict[str, Any], second: str | dict[str, Any]
) -> None:
    assert entry(first).dose is not None
    assert entry(first).dose.amount.key == entry(second).dose.amount.key  # type: ignore[union-attr]


def test_dose_basis_records_how_the_amount_was_derived() -> None:
    assert entry({"name": "metformin 500 mg", "dose": "2 tablets"}).dose.basis == (  # type: ignore[union-attr]
        "count x strength"
    )
    assert entry("metformin 500 mg").dose.basis == "strength"  # type: ignore[union-attr]
    assert entry({"name": "metformin", "dose": "1 g"}).dose.basis == "stated"  # type: ignore[union-attr]
    assert dose_text({"name": "amoxicillin 250 mg/5 mL", "dose": "10 mL"}) == "500 mg"


@pytest.mark.parametrize(
    ("text", "per_day", "timing"),
    [
        ("BID", 2, None),
        ("b.i.d.", 2, None),
        ("twice daily", 2, None),
        ("twice a day", 2, None),
        ("q12h", 2, None),
        ("every 12 hours", 2, None),
        ("TID", 3, None),
        ("q8h", 3, None),
        ("three times a day", 3, None),
        ("QID", 4, None),
        ("q6h", 4, None),
        ("daily", 1, None),
        ("once daily", 1, None),
        ("q24h", 1, None),
        ("QHS", 1, "bedtime"),
        ("at bedtime", 1, "bedtime"),
        ("nightly", 1, "bedtime"),
        ("qAM", 1, "morning"),
        ("2x daily", 2, None),
    ],
)
def test_frequency_abbreviations_and_words(text: str, per_day: int, timing: str | None) -> None:
    frequency = entry({"name": "metoprolol", "frequency": text}).frequency
    assert frequency is not None and frequency.per_day is not None
    assert frequency.per_day == (per_day, per_day)
    assert frequency.timing == timing


def test_weekly_every_other_day_and_ranges_are_exact_fractions() -> None:
    weekly = entry("methotrexate 15 mg weekly").frequency
    other_day = entry("furosemide 20 mg qod").frequency
    ranged = entry("oxycodone 5 mg q4-6h prn").frequency
    assert weekly is not None and weekly.per_day is not None
    assert other_day is not None and other_day.per_day is not None
    assert ranged is not None and ranged.per_day is not None
    assert float(weekly.per_day[0]) == pytest.approx(1 / 7)
    assert float(other_day.per_day[0]) == 0.5
    assert ranged.per_day == (4, 6)


@pytest.mark.parametrize(
    "item",
    [
        "acetaminophen 500 mg q6h PRN pain",
        "acetaminophen 500 mg every 6 hours as needed",
        {"name": "acetaminophen 500 mg", "frequency": "q6h prn"},
        {"name": "acetaminophen 500 mg", "frequency": "q6h", "prn": True},
    ],
)
def test_prn_is_read_from_text_or_field(item: str | dict[str, Any]) -> None:
    parsed = entry(item)
    assert parsed.prn is True
    assert parsed.frequency is not None and parsed.frequency.label == "every 6 hours"


@pytest.mark.parametrize(
    ("text", "route"),
    [
        ("PO", "oral"),
        ("p.o.", "oral"),
        ("by mouth", "oral"),
        ("IV", "intravenous"),
        ("subq", "subcutaneous"),
        ("SC", "subcutaneous"),
        ("SL", "sublingual"),
        ("inhaled", "inhalation"),
        ("PR", "rectal"),
    ],
)
def test_route_synonyms(text: str, route: str) -> None:
    assert entry({"name": "drugname", "route": text}).route == route


def test_ingredient_aliases_salts_and_formulation() -> None:
    toprol = entry("Toprol XL 50 mg")
    tartrate = entry("metoprolol tartrate 25 mg tablet")
    assert toprol.ingredients == tartrate.ingredients == ("metoprolol",)
    assert (toprol.salt, toprol.release) == ("succinate", "extended")
    assert (tartrate.salt, tartrate.release, tartrate.form) == ("tartrate", None, "tablet")
    assert entry("Coumadin 5 mg").ingredients == ("warfarin",)
    assert entry("paracetamol 1 g").ingredients == ("acetaminophen",)
    assert entry("Lantus 20 units qhs").ingredients == ("insulin glargine",)
    assert entry("potassium chloride 20 mEq").ingredients == ("potassium chloride",)
    assert entry("levothyroxine sodium 88 mcg").ingredients == ("levothyroxine",)


def test_combination_products_split_into_ingredients() -> None:
    expected = ("acetaminophen", "oxycodone")
    assert entry("Percocet 5/325 mg").ingredients == expected
    assert entry("oxycodone-acetaminophen 5-325 mg").ingredients == expected
    assert entry("Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet").ingredients == (
        expected
    )
    assert entry("co-trimoxazole 960 mg").ingredients == ("sulfamethoxazole", "trimethoprim")
    assert entry("acetaminophen with codeine").ingredients == ("acetaminophen", "codeine")


def test_rxnorm_style_names_are_read() -> None:
    parsed = entry("24 HR Metoprolol succinate 50 MG Extended Release Oral Tablet")
    assert parsed.ingredients == ("metoprolol",)
    assert (parsed.salt, parsed.release, parsed.form, parsed.route) == (
        "succinate",
        "extended",
        "tablet",
        "oral",
    )
    assert parsed.strength is not None and parsed.strength.text == "50 mg"


def test_ambiguous_and_unreadable_parts_are_reported_not_guessed() -> None:
    od = entry("warfarin 5 mg OD")
    assert od.frequency is None and od.route is None
    assert any("ambiguous" in issue for issue in od.issues)

    conflicting = entry("metformin 500 mg BID daily")
    assert conflicting.frequency is None
    assert any("conflicting frequencies" in issue for issue in conflicting.issues)

    unitless = entry("metoprolol 25")
    assert unitless.dose is None
    assert any("without a unit" in issue for issue in unitless.issues)

    unknown = entry({"name": "metoprolol", "frequency": "whenever"})
    assert unknown.frequency is None
    assert "the frequency field was not recognised" in unknown.issues

    vague = entry("water pill")
    assert any("specific product" in issue for issue in vague.issues)

    nameless = entry("25 mg")
    assert nameless.named is False and nameless.ingredients == ()


def test_dose_field_overrides_the_name_and_bad_fields_are_reported() -> None:
    parsed = entry({"name": "metformin 500 mg tablet", "dose": "about two"})
    # A dose that was given but cannot be read stays unknown (never one unit of the strength).
    assert parsed.dose is None and "dose" in parsed.unreadable
    assert "the dose field could not be read as one amount with a unit" in parsed.issues
    assert entry({"name": "x", "route": "intergalactic"}).issues == (
        "the route field was not recognised",
    )


def test_status_and_display_text() -> None:
    held = entry({"name": "metformin 1 g", "frequency": "BID", "status": "on-hold"}, "orders")
    assert held.status == "on-hold"
    assert held.text == "metformin 1 g; frequency BID; status on-hold"
    assert entry("lisinopril 10 mg").status == "active"


def test_strings_are_cleaned_before_they_are_read() -> None:
    parsed = normalise_entry(
        "metoprolol 25 mg BID",
        entry_id="H1",
        list_name="history",
        clean=lambda text: text.replace("metoprolol", "atenolol"),
    )
    assert parsed.ingredients == ("atenolol",)
    assert parsed.text == "atenolol 25 mg BID"


@pytest.mark.parametrize("text", ["1.5 times daily", "0.5 times a day"])
def test_decimal_counts_are_not_read_as_whole_frequencies(text: str) -> None:
    parsed = entry({"name": "metformin 500 mg", "frequency": text})
    assert parsed.frequency is None
    assert "a fractional number of doses per day or week cannot be read" in parsed.issues
    assert entry(f"metformin 500 mg {text}").frequency is None


def test_decimal_comma_amounts_are_reported_not_misread() -> None:
    parsed = entry("bisoprolol 2,5 mg daily")
    assert parsed.dose is None and parsed.strength is None
    assert any("without a unit" in issue for issue in parsed.issues)
    assert dose_text("metformin 1,000 mg") == "1000 mg"


# --- Copilot review findings on PR #361 -------------------------------------------------


def test_leading_zero_decimal_comma_is_not_read_as_thousands() -> None:
    parsed = entry("digoxin 0,125 mg daily")
    assert parsed.dose is None and parsed.strength is None
    assert any("without a unit" in issue for issue in parsed.issues)


@pytest.mark.parametrize("dose", ["1½ tablets", "1 1/2 tablets", "1.5 tablets"])
def test_mixed_number_doses_are_combined(dose: str) -> None:
    assert dose_text({"name": "metformin 500 mg tablet", "dose": dose}) == "750 mg"


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("twice-daily", "twice daily"),
        ("three-times-daily", "3 times daily"),
        ("twice-weekly", "twice weekly"),
    ],
)
def test_hyphenated_frequencies_are_not_split_like_combination_names(text: str, label: str) -> None:
    frequency = entry(f"metformin 500 mg {text}").frequency
    assert frequency is not None and frequency.label == label


def test_combination_strengths_stay_paired_with_their_ingredients() -> None:
    written = entry("oxycodone-acetaminophen 5/325 mg").strength
    swapped = entry("oxycodone-acetaminophen 325/5 mg").strength
    brand = entry("Percocet 5/325 mg").strength
    rxnorm = entry("Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet").strength
    assert written is not None and swapped is not None and brand is not None and rxnorm is not None
    assert written.key == brand.key == rxnorm.key
    assert written.key != swapped.key
    assert (
        written.text == "325/5 mg"
    )  # in the order of the ingredient label (acetaminophen / oxycodone)


def test_distinct_times_of_day_do_not_collapse_into_once_daily() -> None:
    parsed = entry("metoprolol 25 mg in the morning and at night")
    assert parsed.frequency is None and "frequency" in parsed.unreadable


def test_oxycontin_keeps_its_extended_release_formulation() -> None:
    parsed = entry("OxyContin 20 mg BID")
    assert parsed.ingredients == ("oxycodone",) and parsed.release == "extended"
