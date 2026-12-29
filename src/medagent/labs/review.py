"""Review one patient's repeated creatinine results from a FHIR R4 Bundle (RESEARCH USE ONLY).

:func:`review_creatinine_trend_request` is the single implementation behind the MCP tool
``review_creatinine_trend`` and ``POST /labs/creatinine-trend``. The bundle goes through
the same path as the calculators (one patient, scope enforcement, hashed patient id,
de-identified output copies). Logs carry counts only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import localcontext
from typing import Any

from medagent.calculators.base import decimal_context
from medagent.calculators.fhir_inputs import (
    Evidence,
    FhirCalculatorInputError,
    PatientRecord,
    _decimal,
    _parse_request,
    _plain,
    _Request,
    read_patient_record,
)
from medagent.calculators.fhir_mapping import LOINC
from medagent.extraction.fhir_parser import _extract_patient_id
from medagent.json_numbers import is_exact
from medagent.labs.kdigo import AkiReview, Baseline, review_aki
from medagent.labs.schema import CREATININE_TREND_INPUT_SCHEMA, DEFAULT_LOOKBACK_DAYS
from medagent.labs.series import (
    MAXIMUM_MG_DL,
    MINIMUM_MG_DL,
    UMOL_PER_MG_DL,
    Point,
    Series,
    build_series,
    comparable,
    count_reasons,
    plausible,
)
from medagent.logging_config import get_logger
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.trials.facts import completed_years

logger = get_logger(__name__)

# Enough digits that sums and products of recorded values are never rounded.
_PRECISION = 120
_SHOWN_IN_SUMMARY = 8
_MAX_RANGE_VISITS = 200_000

LIMITATIONS = (
    "This describes which published criteria the recorded numbers meet. It is not a diagnosis, "
    "and results that do not meet the criteria are not evidence that the patient is well.",
    "Only the KDIGO 2012 creatinine criteria are applied: urine output, dialysis and the "
    "under-18 eGFR criterion are not assessed, and newborns need other definitions.",
    "Only the recorded results are compared: a rise and fall between two samples is not seen.",
    "Creatinine also moves with fluids, muscle mass, some drugs and a change of laboratory or "
    "method.",
)


@dataclass(frozen=True)
class CreatinineTrendReview:
    """The reviewed creatinine results of one patient."""

    request: _Request
    record: PatientRecord
    lookback_days: int
    series: Series
    aki: AkiReview

    def structured(self) -> dict[str, Any]:
        """The JSON result (``CREATININE_TREND_OUTPUT_SCHEMA``)."""
        with localcontext(decimal_context(_PRECISION)):
            return {
                "as_of": self.request.as_of.isoformat(),
                "as_of_source": self.request.as_of_source,
                "patient_id_hash": self.record.patient_id_hash,
                "patient_ref_hash": self.request.patient_ref_hash,
                "inputs_hash": self.request.inputs_hash,
                "options": {
                    "lookback_days": self.lookback_days,
                    "baseline_creatinine_supplied": self.aki.supplied is not None,
                },
                "kdigo_aki": self.aki.structured(),
                "results": [self._evidence(point).structured() for point in self.series.near],
                "skipped": [item.evidence.structured() for item in self.series.near_skipped],
                "skipped_by_reason": count_reasons(self.series.near_skipped),
                "counts": {
                    "results": len(self.series.near),
                    "skipped": len(self.series.near_skipped),
                    "outside_period": self.series.outside_period,
                },
                "data_notes": self._data_notes(),
                "limitations": list(LIMITATIONS),
                "network_used": False,
                "disclaimer": MANDATORY_DISCLAIMER,
            }

    def _evidence(self, point: Point) -> Evidence:
        source = point.source
        time, age = self.record.when(point.moment)
        before = self.record.as_of - point.at > timedelta(days=self.lookback_days)
        return Evidence(
            resource_type="Observation",
            resource_id=source.resource_id,
            system=LOINC,
            code=source.code,
            display=source.display,
            time=time,
            age_hours=age,
            status=source.status,
            value=_plain(point.recorded),
            unit=source.unit_label,
            converted_value=float(point.value / UMOL_PER_MG_DL),
            converted_unit="mg/dL",
            detail="before the reviewed period: only compared with" if before else None,
        )

    def _data_notes(self) -> list[str]:
        birth, today = self.record.birth, self.request.as_of.date()
        if birth is not None and completed_years(birth.latest, today) < 18:
            return [
                "the patient is or may be under 18: KDIGO's eGFR criterion for stage 3 is not "
                "assessed"
            ]
        return []

    def summary(self) -> str:
        """Human-readable text block for MCP clients; ends with the disclaimer."""
        points, skipped = self.series.near, self.series.near_skipped
        lines = [
            f"medagent review_creatinine_trend: {len(points)} usable creatinine result(s) and "
            f"{len(skipped)} skipped in the {self.lookback_days} days before "
            f"{self.request.as_of.isoformat()} and the 7 days before that, for patient "
            f"{self.record.patient_id_hash[:12]}… (hashed)."
        ]
        with localcontext(decimal_context(_PRECISION)):
            shown = points[-_SHOWN_IN_SUMMARY:]
            if len(points) > len(shown):
                lines.append(f"  {len(points) - len(shown)} earlier result(s) not shown here")
            for point in shown:
                time = self.record.when(point.moment)[0] or "a withheld date"
                lines.append(f"  {time}  {_plain(point.recorded)} {point.source.unit_label}")
            if skipped:
                reasons = count_reasons(skipped).items()
                lines.append(
                    "  skipped: " + ", ".join(f"{count} {name}" for name, count in reasons)
                )
            lines.append(self.aki.summary())
        lines += [f"Note: {note}" for note in self._data_notes()]
        lines.append(
            "Verify every result against the chart; not a substitute for clinical judgement."
        )
        lines.append(MANDATORY_DISCLAIMER)
        return "\n".join(lines)

    def audit_event(self, review_id: str) -> dict[str, Any]:
        """The de-identified audit row: hashes and counts, no result, status or stage."""
        return {
            "review_id": review_id,
            "inputs_hash": self.request.inputs_hash,
            "patient_id_hash": self.record.patient_id_hash,
            "patient_ref_hash": self.request.patient_ref_hash,
            "as_of": self.request.as_of.date().isoformat(),
            "lookback_days": self.lookback_days,
            "result_count": len(self.series.near),
            "skipped_count": len(self.series.near_skipped),
            "baseline_supplied": self.aki.supplied is not None,
        }


def _supplied_baseline(arguments: Mapping[str, Any], path: str) -> Baseline | None:
    raw = arguments.get("baseline_creatinine")
    if raw is None:
        return None
    value = _decimal(raw["value"])
    converted = None if value is None else comparable(value, raw["unit"])
    if value is None or converted is None or not plausible(converted[0]):
        raise FhirCalculatorInputError(
            "invalid_arguments",
            f"Invalid arguments: {path}.baseline_creatinine must be between {MINIMUM_MG_DL} "
            f"and {MAXIMUM_MG_DL} mg/dL.",
        )
    if not is_exact(raw["value"], value):
        raise FhirCalculatorInputError(
            "invalid_arguments",
            f"Invalid arguments: {path}.baseline_creatinine.value has more digits than can be "
            "read exactly.",
        )
    return Baseline(converted[0], value, raw["unit"], converted[1])


def _range_visits(resource: Mapping[str, Any]) -> int:
    components = resource.get("component")
    visits = 0
    for element in [resource, *(components if isinstance(components, list) else [])]:
        if isinstance(element, dict) and isinstance(code := element.get("code"), dict):
            codings, ranges = code.get("coding"), element.get("referenceRange")
            if isinstance(codings, list) and isinstance(ranges, list):
                visits += len(codings) * len(ranges)
    return visits


def _is_identified(patient: Mapping[str, Any]) -> bool:
    """Does the shared reader find an id or identifier to hash, and not its ``unknown``?"""
    try:
        return _extract_patient_id(dict(patient)).strip() not in ("", "None", "unknown")
    except (AttributeError, TypeError):
        return False


def _check_bundle(bundle: Mapping[str, Any]) -> None:
    """Refuse bundles whose results cannot be tied to one patient or to a current version.

    Also bounds what the shared reader does before results are counted: it visits every
    reference range once per coding.
    """
    entries = bundle.get("entry", [])
    if sum(_range_visits(entry.get("resource", {})) for entry in entries) > _MAX_RANGE_VISITS:
        raise FhirCalculatorInputError(
            "too_many_results",
            "FHIR data rejected: Observations repeat too many codings and reference ranges.",
        )
    if bundle.get("type") == "history" or any(
        isinstance(request := entry.get("request"), dict) and request.get("method") == "DELETE"
        for entry in entries
    ):
        raise FhirCalculatorInputError(
            "unsupported_bundle",
            "FHIR data rejected: history Bundles and deletions are not supported; send the "
            "current version of each resource.",
        )
    if not any(
        entry.get("resource", {}).get("resourceType") == "Patient"
        and _is_identified(entry["resource"])
        for entry in entries
    ):
        raise FhirCalculatorInputError(
            "patient_required",
            "FHIR data rejected: the Bundle must hold the Patient resource, with an id or "
            "identifier, that the results refer to.",
        )


def review_creatinine_trend_request(
    arguments: Mapping[str, Any],
    *,
    path: str = "arguments",
    clock: Callable[[], datetime] | None = None,
) -> CreatinineTrendReview:
    """Review repeated creatinine results from a request.

    Args:
        arguments: ``CREATININE_TREND_INPUT_SCHEMA`` arguments (MCP arguments or HTTP body).
        path: Prefix for validation messages (``arguments`` or ``body``).
        clock: Returns the current time when ``as_of`` is omitted (tests inject it).

    Raises:
        FhirCalculatorInputError: Invalid arguments or FHIR data; messages never
            contain caller-supplied values.
    """
    request = _parse_request(arguments, CREATININE_TREND_INPUT_SCHEMA, path, clock)
    lookback_days = int(arguments.get("lookback_days", DEFAULT_LOOKBACK_DAYS))
    bundle = arguments["bundle"]
    with localcontext(decimal_context(_PRECISION)):
        baseline = _supplied_baseline(arguments, path)
        _check_bundle(bundle)
        record = read_patient_record(bundle, request.as_of)
        lookback = timedelta(days=lookback_days)
        series = build_series(bundle, record, lookback)
        aki = review_aki(series, record, lookback, baseline)
    logger.info(
        "creatinine_trend_reviewed", results=len(series.near), skipped=len(series.near_skipped)
    )
    return CreatinineTrendReview(request, record, lookback_days, series, aki)


def review_creatinine_trend(
    bundle: Mapping[str, Any],
    *,
    as_of: datetime | str | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    baseline_creatinine: Mapping[str, Any] | None = None,
    patient_ref: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> CreatinineTrendReview:
    """Review repeated creatinine results in one patient's FHIR R4 Bundle.

    Args:
        bundle: FHIR R4 Bundle with one Patient and that patient's resources. Decode JSON
            text with ``parse_float=medagent.json_numbers.RecordedFloat`` to have numbers
            with more digits than a float keeps rejected instead of rounded.
        as_of: Evaluation time (aware datetime or RFC 3339 text); default now (UTC).
        lookback_days: How far before ``as_of`` results are reviewed.
        baseline_creatinine: ``{"value": ..., "unit": "mg/dL" | "umol/L"}`` when known.
        patient_ref: Optional caller reference, hashed for audit linkage only.
        clock: Current-time source used when ``as_of`` is omitted.

    Raises:
        FhirCalculatorInputError: Invalid arguments or FHIR data.
    """
    arguments: dict[str, Any] = {"bundle": dict(bundle), "lookback_days": lookback_days}
    if as_of is not None:
        arguments["as_of"] = as_of.isoformat() if isinstance(as_of, datetime) else as_of
    if baseline_creatinine is not None:
        arguments["baseline_creatinine"] = dict(baseline_creatinine)
    if patient_ref is not None:
        arguments["patient_ref"] = patient_ref
    return review_creatinine_trend_request(arguments, clock=clock)
