"""Review one patient's repeated lab results from a FHIR R4 Bundle (RESEARCH USE ONLY).

:func:`review_lab_trends_request` is the single implementation behind the MCP tool
``review_lab_trends`` and ``POST /labs/trends``. The bundle goes through the same
path as the calculators (one patient, scope enforcement, hashed patient id,
de-identified output copies). Logs carry counts only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

from medagent.calculators.base import decimal_context
from medagent.calculators.fhir_inputs import (
    FhirCalculatorInputError,
    PatientRecord,
    _decimal,
    _parse_request,
    _Reader,
    _Request,
    read_patient_record,
)
from medagent.labs.catalogue import ANALYTES, ANALYTES_BY_ID, Analyte
from medagent.labs.change import review_change, sparkline, value_list
from medagent.labs.kdigo import BASELINE_SUPPLIED, AkiReview, Baseline, review_aki
from medagent.labs.schema import (
    DEFAULT_LOOKBACK_DAYS,
    LAB_TRENDS_INPUT_SCHEMA,
    MAX_RESULTS_PER_ANALYTE,
)
from medagent.labs.series import (
    Series,
    build_series,
    comparable,
    count_reasons,
    point_evidence,
    reported,
)
from medagent.logging_config import get_logger
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.trials.facts import completed_years

logger = get_logger(__name__)

# Enough digits that products and squares of recorded values are never rounded.
_PRECISION = 120

LIMITATIONS = (
    "This describes which published criteria the recorded numbers meet. It is not a diagnosis, "
    "and results that meet no criterion are not evidence that the patient is well.",
    "Creatinine staging uses the KDIGO 2012 creatinine criteria only: urine output, dialysis and "
    "the under-18 eGFR criterion are not assessed, and newborns need other definitions.",
    "A creatinine that was already raised before the first result, or that only falls, can be "
    "missed unless a baseline is supplied.",
    "Reference change values describe healthy adults in a steady state. Illness, treatment, "
    "fluids, sample handling and a change of laboratory or method also move results, and "
    "comparing many pairs of results makes chance findings likely.",
    "Reference ranges, units printed only as text and results outside the listed LOINC codes are "
    "not interpreted.",
)


@dataclass(frozen=True)
class LabTrendReview:
    """The reviewed series of one patient."""

    request: _Request
    record: PatientRecord
    lookback_days: int
    series: tuple[Series, ...]
    analytical_cv: Mapping[str, Decimal]
    baseline_supplied: bool
    aki: AkiReview | None
    other_loinc_readings: int
    observations_without_loinc: int
    data_notes: tuple[str, ...]

    @property
    def result_count(self) -> int:
        return sum(len(series.points) for series in self.series)

    @property
    def skipped_count(self) -> int:
        return sum(len(series.skipped) for series in self.series)

    def structured(self) -> dict[str, Any]:
        """The JSON result (``LAB_TRENDS_OUTPUT_SCHEMA``)."""
        with localcontext(decimal_context(_PRECISION)):
            return {
                "as_of": self.request.as_of.isoformat(),
                "as_of_source": self.request.as_of_source,
                "patient_id_hash": self.record.patient_id_hash,
                "patient_ref_hash": self.request.patient_ref_hash,
                "inputs_hash": self.request.inputs_hash,
                "options": {
                    "lookback_days": self.lookback_days,
                    "analytes": [series.analyte.id for series in self.series],
                    "baseline_creatinine_supplied": self.baseline_supplied,
                    "analytical_cv_supplied": sorted(self.analytical_cv),
                },
                "series": [self._series(series) for series in self.series],
                "kdigo_aki": None if self.aki is None else self.aki.structured(),
                "counts": {
                    "results": self.result_count,
                    "skipped": self.skipped_count,
                    "other_loinc_readings": self.other_loinc_readings,
                    "observations_without_loinc": self.observations_without_loinc,
                },
                "data_notes": list(self.data_notes),
                "limitations": list(LIMITATIONS),
                "network_used": False,
                "disclaimer": MANDATORY_DISCLAIMER,
            }

    def _series(self, series: Series) -> dict[str, Any]:
        analyte = series.analyte
        return {
            "analyte": analyte.id,
            "label": analyte.label,
            "loinc_codes": [code.code for code in analyte.codes],
            "unit": analyte.unit,
            "result_count": len(series.points),
            "results": [item.structured() for item in point_evidence(series, self.record)],
            "sparkline": sparkline(series),
            **review_change(series, self.record, self.analytical_cv),
            "skipped_count": len(series.skipped),
            "skipped_by_reason": dict(count_reasons(series.skipped)),
            "skipped": [item.evidence.structured() for item in series.skipped],
        }

    def summary(self) -> str:
        """Human-readable text block for MCP clients; ends with the disclaimer."""
        with localcontext(decimal_context(_PRECISION)):
            lines = [
                f"medagent review_lab_trends: {self.result_count} result(s) in the "
                f"{self.lookback_days} days before {self.request.as_of.isoformat()} for patient "
                f"{self.record.patient_id_hash[:12]}… (hashed); {self.skipped_count} skipped."
            ]
            for series in self.series:
                lines += self._summary_lines(series)
            if self.aki is not None:
                lines.append(self.aki.summary())
            lines += [f"Note: {note}" for note in self.data_notes]
        lines.append(
            "Verify every result against the chart; not a substitute for clinical judgement."
        )
        lines.append(MANDATORY_DISCLAIMER)
        return "\n".join(lines)

    def _summary_lines(self, series: Series) -> list[str]:
        if not series.points and not series.skipped:
            return []
        lines = []
        if series.points:
            lines.append(f"  {series.analyte.id} {sparkline(series)} {value_list(series)}")
            change = review_change(series, self.record, self.analytical_cv)["latest_change"]
            if change is not None:
                rcv = change.get("rcv")
                verdict = {"exceeds_rcv": "exceeds", "within_rcv": "within"}.get(
                    rcv["status"] if rcv else ""
                )
                note = f"; {verdict} the reference change value" if verdict else ""
                lines.append(f"    last change: {change['text']}{note}")
        if series.skipped:
            reasons = ", ".join(
                f"{count} {reason}" for reason, count in count_reasons(series.skipped).items()
            )
            lines.append(f"    {series.analyte.id} skipped: {reasons}")
        return lines

    def audit_event(self, review_id: str) -> dict[str, Any]:
        """The de-identified audit row: hashes and counts, no result, status or stage."""
        return {
            "review_id": review_id,
            "inputs_hash": self.request.inputs_hash,
            "patient_id_hash": self.record.patient_id_hash,
            "patient_ref_hash": self.request.patient_ref_hash,
            "as_of": self.request.as_of.date().isoformat(),
            "lookback_days": self.lookback_days,
            "analyte_count": len(self.series),
            "series_count": sum(bool(series.points) for series in self.series),
            "result_count": self.result_count,
            "skipped_count": self.skipped_count,
            "baseline_supplied": self.baseline_supplied,
        }


def _supplied_baseline(arguments: Mapping[str, Any], path: str) -> Baseline | None:
    raw = arguments.get("baseline_creatinine")
    if raw is None:
        return None
    analyte = ANALYTES_BY_ID["creatinine"]
    value = _decimal(raw["value"])
    converted = None if value is None else comparable(analyte, value, raw["unit"])
    if value is None or converted is None:
        shown = None
    else:
        shown = reported(analyte, converted[0])
    if (
        value is None
        or converted is None
        or shown is None
        or not analyte.minimum <= shown <= analyte.maximum
    ):
        raise FhirCalculatorInputError(
            "invalid_arguments",
            f"Invalid arguments: {path}.baseline_creatinine must be between {analyte.minimum} "
            f"and {analyte.maximum} mg/dL.",
        )
    return Baseline(BASELINE_SUPPLIED, converted[0], value, raw["unit"])


def _supplied_cv(arguments: Mapping[str, Any], path: str) -> dict[str, Decimal]:
    supplied = {}
    for name, raw in (arguments.get("analytical_cv_percent") or {}).items():
        value = _decimal(raw)
        if value is None:
            raise FhirCalculatorInputError(
                "invalid_arguments",
                f"Invalid arguments: {path}.analytical_cv_percent.{name} must be a finite number.",
            )
        supplied[name] = value
    return supplied


def _selected(arguments: Mapping[str, Any]) -> tuple[Analyte, ...]:
    wanted = arguments.get("analytes")
    return ANALYTES if wanted is None else tuple(a for a in ANALYTES if a.id in set(wanted))


def _check_size(all_series: Sequence[Series]) -> None:
    """Comparisons are pairwise, so the results of one analyte are bounded."""
    outside = {"outside_window", "after_as_of"}
    for series in all_series:
        in_period = len(series.points) + sum(
            item.evidence.reason not in outside for item in series.skipped
        )
        if in_period > MAX_RESULTS_PER_ANALYTE:
            raise FhirCalculatorInputError(
                "too_many_results",
                f"More than {MAX_RESULTS_PER_ANALYTE} results of one analyte are in the reviewed "
                "period; use a smaller lookback_days.",
            )


def _without_loinc(bundle: Mapping[str, Any]) -> int:
    """Observations that carry no LOINC code at all, so no analyte can be recognised."""
    count = 0
    for entry in bundle.get("entry", []):
        resource = entry.get("resource", {})
        if resource.get("resourceType") != "Observation":
            continue
        components = resource.get("component")
        concepts = [resource.get("code")] + [
            item.get("code")
            for item in (components if isinstance(components, list) else [])
            if isinstance(item, dict)
        ]
        count += not any(_Reader.loinc_codes(concept) for concept in concepts)
    return count


def review_lab_trends_request(
    arguments: Mapping[str, Any],
    *,
    path: str = "arguments",
    clock: Callable[[], datetime] | None = None,
) -> LabTrendReview:
    """Review repeated lab results from a request.

    Args:
        arguments: ``LAB_TRENDS_INPUT_SCHEMA`` arguments (MCP arguments or HTTP body).
        path: Prefix for validation messages (``arguments`` or ``body``).
        clock: Returns the current time when ``as_of`` is omitted (tests inject it).

    Raises:
        FhirCalculatorInputError: Invalid arguments or FHIR data; messages never
            contain caller-supplied values.
    """
    request = _parse_request(arguments, LAB_TRENDS_INPUT_SCHEMA, path, clock)
    lookback_days = int(arguments.get("lookback_days", DEFAULT_LOOKBACK_DAYS))
    with localcontext(decimal_context(_PRECISION)):
        baseline = _supplied_baseline(arguments, path)
        analytical_cv = _supplied_cv(arguments, path)
        record = read_patient_record(arguments["bundle"], request.as_of)
        lookback = timedelta(days=lookback_days)
        all_series = tuple(
            build_series(analyte, record, lookback) for analyte in _selected(arguments)
        )
        _check_size(all_series)
        creatinine = next((s for s in all_series if s.analyte.id == "creatinine"), None)
        aki = None if creatinine is None else review_aki(creatinine, record, baseline)
    known = {code.code for analyte in ANALYTES for code in analyte.codes}
    without_loinc = _without_loinc(arguments["bundle"])
    review = LabTrendReview(
        request=request,
        record=record,
        lookback_days=lookback_days,
        series=all_series,
        analytical_cv=analytical_cv,
        baseline_supplied=baseline is not None,
        aki=aki,
        other_loinc_readings=sum(
            len(readings) for code, readings in record.observations.items() if code not in known
        ),
        observations_without_loinc=without_loinc,
        data_notes=_data_notes(record, request.as_of, without_loinc),
    )
    logger.info(
        "lab_trends_reviewed",
        analytes=len(all_series),
        results=review.result_count,
        skipped=review.skipped_count,
    )
    return review


def _data_notes(record: PatientRecord, as_of: datetime, without_loinc: int) -> tuple[str, ...]:
    notes = []
    if record.paginated:
        notes.append(
            "the bundle is paginated (link next/previous): results on other pages are not seen"
        )
    if without_loinc:
        notes.append(
            f"{without_loinc} Observation(s) have no LOINC code and were not reviewed; a "
            "creatinine among them would be missed"
        )
    if record.birth is not None and completed_years(record.birth.earliest, as_of.date()) < 18:
        notes.append(
            "the patient is under 18: KDIGO's eGFR criterion for stage 3 is not assessed, and "
            "the variation figures come from adults"
        )
    return tuple(notes)


def review_lab_trends(
    bundle: Mapping[str, Any],
    *,
    as_of: datetime | str | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    analytes: Sequence[str] | None = None,
    baseline_creatinine: Mapping[str, Any] | None = None,
    analytical_cv_percent: Mapping[str, float] | None = None,
    patient_ref: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> LabTrendReview:
    """Review repeated lab results in one patient's FHIR R4 Bundle.

    Args:
        bundle: FHIR R4 Bundle with one patient's resources.
        as_of: Evaluation time (aware datetime or RFC 3339 text); default now (UTC).
        lookback_days: How far before ``as_of`` results are reviewed.
        analytes: Analyte ids (see :data:`medagent.labs.catalogue.ANALYTES`); default all.
        baseline_creatinine: ``{"value": ..., "unit": "mg/dL" | "umol/L"}`` when known.
        analytical_cv_percent: Your laboratory's analytical CV per analyte id.
        patient_ref: Optional caller reference, hashed for audit linkage only.
        clock: Current-time source used when ``as_of`` is omitted.

    Raises:
        FhirCalculatorInputError: Invalid arguments or FHIR data.
    """
    arguments: dict[str, Any] = {"bundle": dict(bundle), "lookback_days": lookback_days}
    if as_of is not None:
        arguments["as_of"] = as_of.isoformat() if isinstance(as_of, datetime) else as_of
    if analytes is not None:
        arguments["analytes"] = list(analytes)
    if baseline_creatinine is not None:
        arguments["baseline_creatinine"] = dict(baseline_creatinine)
    if analytical_cv_percent is not None:
        arguments["analytical_cv_percent"] = dict(analytical_cv_percent)
    if patient_ref is not None:
        arguments["patient_ref"] = patient_ref
    return review_lab_trends_request(arguments, clock=clock)
