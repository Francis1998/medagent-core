"""Deterministic FHIR R4 Preventive Care-Gap & Clinical Guideline Screening Engine.

Evaluates 10 audited, cited evidence-based preventive care and chronic-disease
monitoring rules (USPSTF Grade A/B, ADA Standards of Care, CDC ACIP) directly
from a FHIR R4 ``Bundle`` (``Patient``, ``Condition``, ``Observation``,
``Procedure``, ``Immunization``).

- Offline and deterministic against an explicit ``as_of`` reference date.
- Excludes invalidated FHIR resources (``entered-in-error``, ``cancelled``,
  ``refuted``).
- Emits per-gap FHIR resource provenance (``evidence_resource_ids``),
  next-due dates, guideline citations, missing-data disclosures, HL7 CDS Hooks
  2.0 card conversion (``to_cds_cards``), and the mandatory research-only
  disclaimer.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from medagent.care_gaps.pneumococcal import assess, read_doses
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

# "not_yet_due": a series is incomplete, but the minimum interval to the next dose has not passed.
CareGapStatus = Literal["due", "not_yet_due", "up_to_date", "missing_data", "not_applicable"]
CareGapPriority = Literal["high", "medium", "low"]
CareGapCategory = Literal[
    "cancer_screening",
    "cardiometabolic",
    "infectious_disease",
    "immunization",
    "bone_health",
]

_INVALID_STATUSES = frozenset({"entered-in-error", "cancelled", "not-done"})
_INVALID_VERIFICATION = frozenset({"entered-in-error", "refuted"})


class GuidelineCitation(BaseModel):
    """Published clinical guideline backing a care-gap rule."""

    model_config = ConfigDict(frozen=True)

    authority: str
    grade: str
    title: str
    url: str


class CareGapFinding(BaseModel):
    """Evaluation outcome for one preventive or chronic-care measure."""

    model_config = ConfigDict(frozen=True)

    measure_id: str
    name: str
    category: CareGapCategory
    status: CareGapStatus
    priority: CareGapPriority
    rationale: str
    recommended_action: str | None = None
    last_completed_date: str | None = None
    next_due_date: str | None = None
    evidence_resource_ids: list[str] = Field(default_factory=list)
    citation: GuidelineCitation


class CareGapReport(BaseModel):
    """Complete care-gap evaluation report for one FHIR R4 Bundle."""

    model_config = ConfigDict(frozen=True)

    as_of: str
    patient_age: int | None
    patient_sex: str | None
    total_measures: int
    due_count: int
    not_yet_due_count: int = 0
    up_to_date_count: int
    missing_data_count: int
    not_applicable_count: int
    findings: list[CareGapFinding]
    warnings: list[str] = Field(default_factory=list)
    network_used: bool = False
    disclaimer: str = MANDATORY_DISCLAIMER


def _parse_fhir_date(raw: Any) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = raw.strip()[:10].split("-")
    try:
        year = int(parts[0])
        month = int(parts[1]) if len(parts) >= 2 else 1
        day = int(parts[2]) if len(parts) >= 3 else 1
        return date(year, month, day)
    except (ValueError, IndexError):
        return None


def _age_on(birth_date_raw: Any, as_of: date) -> int | None:
    if not isinstance(birth_date_raw, str) or not birth_date_raw.strip():
        return None
    parts = birth_date_raw.strip()[:10].split("-")
    try:
        year = int(parts[0])
        age = as_of.year - year
        if len(parts) >= 3:
            if (as_of.month, as_of.day) < (int(parts[1]), int(parts[2])):
                age -= 1
        elif len(parts) == 2 and as_of.month < int(parts[1]):
            age -= 1
        return age if 0 <= age <= 150 else None
    except (ValueError, IndexError):
        return None


def _is_invalidated(resource: dict[str, Any]) -> bool:
    status = resource.get("status")
    if isinstance(status, str) and status.strip().lower() in _INVALID_STATUSES:
        return True
    verification = resource.get("verificationStatus")
    if isinstance(verification, dict):
        text = verification.get("text")
        if isinstance(text, str) and text.strip().lower() in _INVALID_VERIFICATION:
            return True
        codings = verification.get("coding")
        if isinstance(codings, list):
            for coding in codings:
                if isinstance(coding, dict):
                    code = coding.get("code")
                    if isinstance(code, str) and code.strip().lower() in _INVALID_VERIFICATION:
                        return True
    return False


def _resource_id(resource: dict[str, Any], fallback_index: int) -> str:
    rid = resource.get("id")
    rtype = str(resource.get("resourceType", "Resource"))
    return f"{rtype}/{rid}" if isinstance(rid, str) and rid.strip() else f"{rtype}#{fallback_index}"


def _concept_tokens(concept: Any) -> tuple[set[str], str]:
    codes: set[str] = set()
    texts: list[str] = []
    if isinstance(concept, dict):
        text = concept.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text.lower())
        codings = concept.get("coding")
        if isinstance(codings, list):
            for coding in codings:
                if isinstance(coding, dict):
                    code = coding.get("code")
                    if isinstance(code, str) and code.strip():
                        codes.add(code.strip().lower())
                    display = coding.get("display")
                    if isinstance(display, str) and display.strip():
                        texts.append(display.lower())
    return codes, " ".join(texts)


def _resource_date(resource: dict[str, Any]) -> date | None:
    for key in (
        "effectiveDateTime",
        "performedDateTime",
        "occurrenceDateTime",
        "issued",
        "recordedDate",
        "onsetDateTime",
    ):
        parsed = _parse_fhir_date(resource.get(key))
        if parsed is not None:
            return parsed
    for period_key in ("effectivePeriod", "performedPeriod"):
        period = resource.get(period_key)
        if isinstance(period, dict):
            parsed = _parse_fhir_date(period.get("end") or period.get("start"))
            if parsed is not None:
                return parsed
    return None


def _matches_any(
    resource: dict[str, Any],
    *,
    concept_field: str,
    codes: frozenset[str],
    keywords: tuple[str, ...],
) -> bool:
    found_codes, text = _concept_tokens(resource.get(concept_field))
    if found_codes & codes:
        return True
    return any(kw in text for kw in keywords)


def _latest_match(
    items: Sequence[tuple[str, dict[str, Any]]],
    *,
    concept_field: str,
    codes: frozenset[str],
    keywords: tuple[str, ...],
    as_of: date,
) -> tuple[str | None, date | None]:
    best_id: str | None = None
    best_date: date | None = None
    for rid, res in items:
        if not _matches_any(res, concept_field=concept_field, codes=codes, keywords=keywords):
            continue
        dt = _resource_date(res)
        if dt is not None and dt > as_of:
            continue
        if best_id is None or (dt is not None and (best_date is None or dt > best_date)):
            best_id = rid
            best_date = dt
    return best_id, best_date


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(month=2, day=28, year=d.year + years)


def _latest_numeric_observation(
    observations: Sequence[tuple[str, dict[str, Any]]],
    *,
    codes: frozenset[str],
    keywords: tuple[str, ...],
    as_of: date,
) -> tuple[str | None, float | None, date | None]:
    best: tuple[str | None, float | None, date | None] = (None, None, None)
    for rid, obs in observations:
        if not _matches_any(obs, concept_field="code", codes=codes, keywords=keywords):
            continue
        vq = obs.get("valueQuantity")
        val = vq.get("value") if isinstance(vq, dict) else None
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        dt = _resource_date(obs)
        if dt is not None and dt > as_of:
            continue
        if best[0] is None or (dt is not None and (best[2] is None or dt > best[2])):
            best = (rid, float(val), dt)
    return best


def _has_condition(
    conditions: Sequence[tuple[str, dict[str, Any]]],
    *,
    codes: frozenset[str],
    keywords: tuple[str, ...],
) -> list[str]:
    matched: list[str] = []
    for rid, cond in conditions:
        clinical = cond.get("clinicalStatus")
        if isinstance(clinical, dict):
            c_codes, _ = _concept_tokens(clinical)
            if c_codes & {"resolved", "inactive", "remission"}:
                continue
        if _matches_any(cond, concept_field="code", codes=codes, keywords=keywords):
            matched.append(rid)
    return matched


def _window_finding(
    *,
    measure_id: str,
    name: str,
    category: CareGapCategory,
    priority: CareGapPriority,
    best_id: str | None,
    best_date: date | None,
    lookback_years: int,
    as_of: date,
    action: str,
    citation: GuidelineCitation,
    extra_evidence: Sequence[str] = (),
) -> CareGapFinding:
    evidence = [*extra_evidence, *([best_id] if best_id is not None else [])]
    if best_id is not None and best_date is not None:
        next_due = _add_years(best_date, lookback_years)
        if next_due > as_of:
            return CareGapFinding(
                measure_id=measure_id,
                name=name,
                category=category,
                status="up_to_date",
                priority=priority,
                rationale=(
                    f"Completed on {best_date.isoformat()} (within {lookback_years}-year interval)."
                ),
                last_completed_date=best_date.isoformat(),
                next_due_date=next_due.isoformat(),
                evidence_resource_ids=evidence,
                citation=citation,
            )
        return CareGapFinding(
            measure_id=measure_id,
            name=name,
            category=category,
            status="due",
            priority=priority,
            rationale=(
                f"Last completed on {best_date.isoformat()}; {lookback_years}-year interval "
                f"elapsed on {next_due.isoformat()}."
            ),
            recommended_action=action,
            last_completed_date=best_date.isoformat(),
            next_due_date=next_due.isoformat(),
            evidence_resource_ids=evidence,
            citation=citation,
        )
    if best_id is not None and best_date is None:
        return CareGapFinding(
            measure_id=measure_id,
            name=name,
            category=category,
            status="missing_data",
            priority=priority,
            rationale="Matching record found without a completion date; cannot verify interval.",
            recommended_action=action,
            evidence_resource_ids=evidence,
            citation=citation,
        )
    return CareGapFinding(
        measure_id=measure_id,
        name=name,
        category=category,
        status="due",
        priority=priority,
        rationale=f"No qualifying screening recorded within the past {lookback_years} year(s).",
        recommended_action=action,
        next_due_date=as_of.isoformat(),
        evidence_resource_ids=list(extra_evidence),
        citation=citation,
    )


def evaluate_care_gaps(
    bundle: dict[str, Any],
    *,
    as_of: date | None = None,
) -> CareGapReport:
    """Evaluate 10 USPSTF / ADA / CDC preventive care-gap measures from a FHIR R4 Bundle."""
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
        raise ValueError("Input must be a FHIR R4 Bundle (resourceType == 'Bundle').")
    entries = bundle.get("entry", [])
    if not isinstance(entries, list):
        raise ValueError("FHIR Bundle 'entry' must be a list.")

    ref_date = as_of or date.today()
    by_type: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    warnings: list[str] = []

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        res = entry.get("resource")
        if not isinstance(res, dict) or _is_invalidated(res):
            continue
        rtype = str(res.get("resourceType", "Unknown"))
        by_type.setdefault(rtype, []).append((_resource_id(res, idx), res))

    patients = by_type.get("Patient", [])
    if not patients:
        warnings.append("No Patient resource found; age/sex-dependent rules return missing_data.")
    patient = patients[0][1] if patients else {}
    age = _age_on(patient.get("birthDate"), ref_date)
    raw_gender = patient.get("gender")
    sex = raw_gender if raw_gender in {"male", "female", "other", "unknown"} else None

    conditions = by_type.get("Condition", [])
    observations = by_type.get("Observation", [])
    procedures = by_type.get("Procedure", [])
    immunizations = by_type.get("Immunization", [])
    obs_and_procs = [*observations, *procedures]

    findings: list[CareGapFinding] = []

    # 1. Colorectal cancer screening (USPSTF Grade A, age 45-75)
    crc_cite = GuidelineCitation(
        authority="USPSTF",
        grade="A",
        title="Screening for Colorectal Cancer (2021)",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/colorectal-cancer-screening",
    )
    if age is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_colorectal_cancer",
                name="Colorectal cancer screening",
                category="cancer_screening",
                status="missing_data",
                priority="high",
                rationale="Patient birthDate is required to evaluate age 45-75 eligibility.",
                citation=crc_cite,
            )
        )
    elif 45 <= age <= 75:
        modalities = (
            (10, frozenset({"73761001", "45378"}), ("colonoscopy",)),
            (5, frozenset({"418714002", "74263"}), ("ct colonography", "flexible sigmoidoscopy")),
            (3, frozenset({"77353-1", "81528"}), ("stool dna", "cologuard", "fit-dna")),
            (
                1,
                frozenset({"58453-2", "29771-3", "82274"}),
                ("fecal immunochemical", "fit test", "fobt"),
            ),
        )
        satisfied: CareGapFinding | None = None
        latest_stale: tuple[str | None, date | None, int] = (None, None, 10)
        for years, codes, kws in modalities:
            rid, dt = _latest_match(
                obs_and_procs, concept_field="code", codes=codes, keywords=kws, as_of=ref_date
            )
            if rid is not None and dt is not None:
                if _add_years(dt, years) > ref_date:
                    satisfied = _window_finding(
                        measure_id="uspstf_colorectal_cancer",
                        name="Colorectal cancer screening",
                        category="cancer_screening",
                        priority="high",
                        best_id=rid,
                        best_date=dt,
                        lookback_years=years,
                        as_of=ref_date,
                        action="Order colonoscopy (10y), stool DNA (3y), or annual FIT.",
                        citation=crc_cite,
                    )
                    break
                if latest_stale[1] is None or dt > latest_stale[1]:
                    latest_stale = (rid, dt, years)
        findings.append(
            satisfied
            or _window_finding(
                measure_id="uspstf_colorectal_cancer",
                name="Colorectal cancer screening",
                category="cancer_screening",
                priority="high",
                best_id=latest_stale[0],
                best_date=latest_stale[1],
                lookback_years=latest_stale[2],
                as_of=ref_date,
                action="Order colonoscopy (10y), stool DNA (3y), CT colonography, or annual FIT.",
                citation=crc_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_colorectal_cancer",
                name="Colorectal cancer screening",
                category="cancer_screening",
                status="not_applicable",
                priority="high",
                rationale=f"Age {age} is outside the routine 45-75 screening window.",
                citation=crc_cite,
            )
        )

    # 2. Breast cancer screening (USPSTF Grade B, female age 40-74, biennial mammography)
    bc_cite = GuidelineCitation(
        authority="USPSTF",
        grade="B",
        title="Screening for Breast Cancer (2024)",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/breast-cancer-screening",
    )
    if age is None or sex is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_breast_cancer",
                name="Breast cancer screening (mammography)",
                category="cancer_screening",
                status="missing_data",
                priority="high",
                rationale="Patient age and sex are required for breast screening eligibility.",
                citation=bc_cite,
            )
        )
    elif sex == "female" and 40 <= age <= 74:
        rid, dt = _latest_match(
            obs_and_procs,
            concept_field="code",
            codes=frozenset({"71651007", "24606-6", "77067"}),
            keywords=("mammogra",),
            as_of=ref_date,
        )
        findings.append(
            _window_finding(
                measure_id="uspstf_breast_cancer",
                name="Breast cancer screening (mammography)",
                category="cancer_screening",
                priority="high",
                best_id=rid,
                best_date=dt,
                lookback_years=2,
                as_of=ref_date,
                action="Schedule biennial screening mammogram.",
                citation=bc_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_breast_cancer",
                name="Breast cancer screening (mammography)",
                category="cancer_screening",
                status="not_applicable",
                priority="high",
                rationale=f"Not applicable for sex={sex}, age={age} (targets females 40-74).",
                citation=bc_cite,
            )
        )

    # 3. Cervical cancer screening (USPSTF Grade A, female age 21-65)
    cc_cite = GuidelineCitation(
        authority="USPSTF",
        grade="A",
        title="Screening for Cervical Cancer",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/cervical-cancer-screening",
    )
    if age is None or sex is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_cervical_cancer",
                name="Cervical cancer screening",
                category="cancer_screening",
                status="missing_data",
                priority="high",
                rationale="Patient age and sex are required for cervical screening eligibility.",
                citation=cc_cite,
            )
        )
    elif sex == "female" and 21 <= age <= 65:
        hpv_id, hpv_dt = _latest_match(
            obs_and_procs,
            concept_field="code",
            codes=frozenset({"21440-3", "77379-6"}),
            keywords=("hrhpv", "hpv dna", "human papillomavirus"),
            as_of=ref_date,
        )
        pap_id, pap_dt = _latest_match(
            obs_and_procs,
            concept_field="code",
            codes=frozenset({"10524-7", "19762-4", "171149006"}),
            keywords=("pap smear", "cervical cytology"),
            as_of=ref_date,
        )
        if (
            age >= 30
            and hpv_id is not None
            and hpv_dt is not None
            and _add_years(hpv_dt, 5) > ref_date
        ):
            findings.append(
                _window_finding(
                    measure_id="uspstf_cervical_cancer",
                    name="Cervical cancer screening",
                    category="cancer_screening",
                    priority="high",
                    best_id=hpv_id,
                    best_date=hpv_dt,
                    lookback_years=5,
                    as_of=ref_date,
                    action="Order cervical cytology (3y) or hrHPV testing (5y for age 30-65).",
                    citation=cc_cite,
                )
            )
        else:
            findings.append(
                _window_finding(
                    measure_id="uspstf_cervical_cancer",
                    name="Cervical cancer screening",
                    category="cancer_screening",
                    priority="high",
                    best_id=pap_id,
                    best_date=pap_dt,
                    lookback_years=3,
                    as_of=ref_date,
                    action="Order cervical cytology (3y) or hrHPV test (5y if age 30-65).",
                    citation=cc_cite,
                )
            )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_cervical_cancer",
                name="Cervical cancer screening",
                category="cancer_screening",
                status="not_applicable",
                priority="high",
                rationale=f"Not applicable for sex={sex}, age={age} (targets females 21-65).",
                citation=cc_cite,
            )
        )

    # 4. Lung cancer screening (USPSTF Grade B, age 50-80, >=20 pack-years)
    lc_cite = GuidelineCitation(
        authority="USPSTF",
        grade="B",
        title="Screening for Lung Cancer (2021)",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/lung-cancer-screening",
    )
    if age is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_lung_cancer",
                name="Lung cancer screening (annual LDCT)",
                category="cancer_screening",
                status="missing_data",
                priority="high",
                rationale="Patient age is required for lung cancer screening eligibility.",
                citation=lc_cite,
            )
        )
    elif 50 <= age <= 80:
        # SNOMED CT 401201003 is pack-years. LOINC 8663-7 is current packs per day, a different
        # quantity: it needs the smoking duration too, so it is not used here.
        py_id, pack_years, _ = _latest_numeric_observation(
            observations,
            codes=frozenset({"401201003"}),
            keywords=("pack-year", "pack year"),
            as_of=ref_date,
        )
        if pack_years is None:
            findings.append(
                CareGapFinding(
                    measure_id="uspstf_lung_cancer",
                    name="Lung cancer screening (annual LDCT)",
                    category="cancer_screening",
                    status="missing_data",
                    priority="medium",
                    rationale="Age 50-80 but no pack-year smoking history Observation recorded.",
                    recommended_action="Document smoking pack-year history for LDCT eligibility.",
                    citation=lc_cite,
                )
            )
        elif pack_years >= 20.0:
            rid, dt = _latest_match(
                obs_and_procs,
                concept_field="code",
                codes=frozenset({"71271", "24627-2"}),
                keywords=("low-dose ct", "ldct", "lung cancer screening ct"),
                as_of=ref_date,
            )
            findings.append(
                _window_finding(
                    measure_id="uspstf_lung_cancer",
                    name="Lung cancer screening (annual LDCT)",
                    category="cancer_screening",
                    priority="high",
                    best_id=rid,
                    best_date=dt,
                    lookback_years=1,
                    as_of=ref_date,
                    action="Order annual low-dose chest CT (LDCT) and offer smoking cessation.",
                    citation=lc_cite,
                    extra_evidence=[py_id] if py_id else (),
                )
            )
        else:
            findings.append(
                CareGapFinding(
                    measure_id="uspstf_lung_cancer",
                    name="Lung cancer screening (annual LDCT)",
                    category="cancer_screening",
                    status="not_applicable",
                    priority="medium",
                    rationale=f"Recorded smoking history ({pack_years:g} pack-years) is below 20.",
                    evidence_resource_ids=[py_id] if py_id else [],
                    citation=lc_cite,
                )
            )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_lung_cancer",
                name="Lung cancer screening (annual LDCT)",
                category="cancer_screening",
                status="not_applicable",
                priority="medium",
                rationale=f"Age {age} is outside the 50-80 LDCT screening window.",
                citation=lc_cite,
            )
        )

    # 5. Diabetes monitoring (ADA) OR Prediabetes/T2DM screening (USPSTF)
    dm_conds = _has_condition(
        conditions,
        codes=frozenset({"44054006", "73211009", "e11", "e11.9", "e10", "e10.9"}),
        keywords=("diabetes",),
    )
    a1c_id, a1c_dt = _latest_match(
        observations,
        concept_field="code",
        codes=frozenset({"4548-4", "17856-6"}),
        keywords=("hba1c", "hemoglobin a1c", "a1c"),
        as_of=ref_date,
    )
    if dm_conds:
        ada_cite = GuidelineCitation(
            authority="ADA",
            grade="A",
            title="Standards of Care in Diabetes — Glycemic Monitoring",
            url="https://diabetesjournals.org/care/standards-of-care",
        )
        findings.append(
            _window_finding(
                measure_id="ada_diabetes_hba1c",
                name="Diabetes glycemic monitoring (HbA1c)",
                category="cardiometabolic",
                priority="high",
                best_id=a1c_id,
                best_date=a1c_dt,
                lookback_years=1,
                as_of=ref_date,
                action="Order HbA1c measurement (at least annually; every 3-6m if uncontrolled).",
                citation=ada_cite,
                extra_evidence=dm_conds,
            )
        )
    else:
        dm_cite = GuidelineCitation(
            authority="USPSTF",
            grade="B",
            title="Screening for Prediabetes and Type 2 Diabetes (2021)",
            url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/screening-for-prediabetes-and-type-2-diabetes",
        )
        bmi_id, bmi_val, _ = _latest_numeric_observation(
            observations,
            codes=frozenset({"39156-5"}),
            keywords=("body mass index", "bmi"),
            as_of=ref_date,
        )
        if age is None:
            findings.append(
                CareGapFinding(
                    measure_id="uspstf_diabetes_screening",
                    name="Prediabetes / Type 2 diabetes screening",
                    category="cardiometabolic",
                    status="missing_data",
                    priority="medium",
                    rationale="Patient age is required for diabetes screening eligibility.",
                    citation=dm_cite,
                )
            )
        elif 35 <= age <= 70:
            if bmi_val is None:
                findings.append(
                    CareGapFinding(
                        measure_id="uspstf_diabetes_screening",
                        name="Prediabetes / Type 2 diabetes screening",
                        category="cardiometabolic",
                        status="missing_data",
                        priority="medium",
                        rationale="Age 35-70 but no BMI Observation recorded to confirm BMI >= 25.",
                        recommended_action="Record BMI; order HbA1c or FPG if BMI >= 25.",
                        citation=dm_cite,
                    )
                )
            elif bmi_val >= 25.0:
                fpg_id, fpg_dt = _latest_match(
                    observations,
                    concept_field="code",
                    codes=frozenset({"1558-6", "4548-4"}),
                    keywords=("fasting glucose", "hba1c", "hemoglobin a1c"),
                    as_of=ref_date,
                )
                findings.append(
                    _window_finding(
                        measure_id="uspstf_diabetes_screening",
                        name="Prediabetes / Type 2 diabetes screening",
                        category="cardiometabolic",
                        priority="medium",
                        best_id=fpg_id or a1c_id,
                        best_date=fpg_dt or a1c_dt,
                        lookback_years=3,
                        as_of=ref_date,
                        action="Order HbA1c or fasting plasma glucose (every 3 years).",
                        citation=dm_cite,
                        extra_evidence=[bmi_id] if bmi_id else (),
                    )
                )
            else:
                findings.append(
                    CareGapFinding(
                        measure_id="uspstf_diabetes_screening",
                        name="Prediabetes / Type 2 diabetes screening",
                        category="cardiometabolic",
                        status="not_applicable",
                        priority="low",
                        rationale=f"BMI {bmi_val:g} kg/m^2 is below the 25 kg/m^2 cutoff.",
                        evidence_resource_ids=[bmi_id] if bmi_id else [],
                        citation=dm_cite,
                    )
                )
        else:
            findings.append(
                CareGapFinding(
                    measure_id="uspstf_diabetes_screening",
                    name="Prediabetes / Type 2 diabetes screening",
                    category="cardiometabolic",
                    status="not_applicable",
                    priority="low",
                    rationale=f"Age {age} is outside the 35-70 routine screening window.",
                    citation=dm_cite,
                )
            )

    # 6. Hypertension blood pressure screening (USPSTF Grade A, age >= 18)
    bp_cite = GuidelineCitation(
        authority="USPSTF",
        grade="A",
        title="Hypertension in Adults: Screening (2021)",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/hypertension-in-adults-screening",
    )
    if age is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_hypertension_bp",
                name="Hypertension blood pressure screening",
                category="cardiometabolic",
                status="missing_data",
                priority="medium",
                rationale="Patient age is required to determine BP screening interval.",
                citation=bp_cite,
            )
        )
    elif age >= 18:
        bp_id, bp_dt = _latest_match(
            observations,
            concept_field="code",
            codes=frozenset({"85354-9", "8480-6", "55284-4"}),
            keywords=("blood pressure", "systolic"),
            as_of=ref_date,
        )
        interval = 1 if age >= 40 else 3
        findings.append(
            _window_finding(
                measure_id="uspstf_hypertension_bp",
                name="Hypertension blood pressure screening",
                category="cardiometabolic",
                priority="medium",
                best_id=bp_id,
                best_date=bp_dt,
                lookback_years=interval,
                as_of=ref_date,
                action="Obtain office blood pressure (confirm via ABPM/HBPM if elevated).",
                citation=bp_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_hypertension_bp",
                name="Hypertension blood pressure screening",
                category="cardiometabolic",
                status="not_applicable",
                priority="low",
                rationale=f"Age {age} is below adult screening threshold (18).",
                citation=bp_cite,
            )
        )

    # 7. Osteoporosis DEXA screening (USPSTF Grade B, female >= 65)
    osteo_cite = GuidelineCitation(
        authority="USPSTF",
        grade="B",
        title="Osteoporosis to Prevent Fractures: Screening",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/osteoporosis-screening",
    )
    if age is None or sex is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_osteoporosis_dexa",
                name="Osteoporosis bone density (DEXA) screening",
                category="bone_health",
                status="missing_data",
                priority="medium",
                rationale="Patient age and sex are required for DEXA screening eligibility.",
                citation=osteo_cite,
            )
        )
    elif sex == "female" and age >= 65:
        dexa_id, dexa_dt = _latest_match(
            obs_and_procs,
            concept_field="code",
            codes=frozenset({"38269-7", "77080", "241686001"}),
            keywords=("dexa", "dxa", "bone mineral density"),
            as_of=ref_date,
        )
        findings.append(
            _window_finding(
                measure_id="uspstf_osteoporosis_dexa",
                name="Osteoporosis bone density (DEXA) screening",
                category="bone_health",
                priority="medium",
                best_id=dexa_id,
                best_date=dexa_dt,
                lookback_years=10,
                as_of=ref_date,
                action="Order central DXA (DEXA) bone mineral density scan.",
                citation=osteo_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_osteoporosis_dexa",
                name="Osteoporosis bone density (DEXA) screening",
                category="bone_health",
                status="not_applicable",
                priority="low",
                rationale=f"Not triggered for sex={sex}, age={age} (targets females >= 65).",
                citation=osteo_cite,
            )
        )

    # 8. Hepatitis C one-time universal screening (USPSTF Grade B, age 18-79)
    hcv_cite = GuidelineCitation(
        authority="USPSTF",
        grade="B",
        title="Hepatitis C Virus Infection in Adolescents and Adults: Screening (2020)",
        url="https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/hepatitis-c-screening",
    )
    if age is None:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_hepatitis_c",
                name="Hepatitis C one-time universal screening",
                category="infectious_disease",
                status="missing_data",
                priority="medium",
                rationale="Patient age is required for Hepatitis C screening eligibility.",
                citation=hcv_cite,
            )
        )
    elif 18 <= age <= 79:
        hcv_id, hcv_dt = _latest_match(
            observations,
            concept_field="code",
            codes=frozenset({"16128-1", "13955-0", "48159-8"}),
            keywords=("hepatitis c", "hcv ab", "anti-hcv"),
            as_of=ref_date,
        )
        findings.append(
            CareGapFinding(
                measure_id="uspstf_hepatitis_c",
                name="Hepatitis C one-time universal screening",
                category="infectious_disease",
                status="up_to_date" if hcv_id else "due",
                priority="medium",
                rationale=(
                    f"Prior HCV test documented ({hcv_dt.isoformat() if hcv_dt else 'undated'})."
                    if hcv_id
                    else "No prior anti-HCV antibody test recorded for adult age 18-79."
                ),
                recommended_action=(
                    None if hcv_id else "Order one-time anti-HCV antibody with reflex RNA."
                ),
                last_completed_date=hcv_dt.isoformat() if hcv_dt else None,
                evidence_resource_ids=[hcv_id] if hcv_id else [],
                citation=hcv_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="uspstf_hepatitis_c",
                name="Hepatitis C one-time universal screening",
                category="infectious_disease",
                status="not_applicable",
                priority="low",
                rationale=f"Age {age} is outside the 18-79 universal HCV screening band.",
                citation=hcv_cite,
            )
        )

    # 9. Annual Influenza immunization (CDC ACIP)
    flu_cite = GuidelineCitation(
        authority="CDC ACIP",
        grade="Routine",
        title="Prevention and Control of Seasonal Influenza with Vaccines",
        url="https://www.cdc.gov/flu/hcp/acip/index.html",
    )
    flu_id, flu_dt = _latest_match(
        immunizations,
        concept_field="vaccineCode",
        codes=frozenset({"141", "150", "158", "197", "205"}),
        keywords=("influenza", "flu vaccine"),
        as_of=ref_date,
    )
    if flu_id is not None and flu_dt is not None and (ref_date - flu_dt) < timedelta(days=365):
        findings.append(
            CareGapFinding(
                measure_id="acip_influenza_annual",
                name="Annual influenza immunization",
                category="immunization",
                status="up_to_date",
                priority="medium",
                rationale=f"Influenza vaccine recorded on {flu_dt.isoformat()} (< 12 months ago).",
                last_completed_date=flu_dt.isoformat(),
                next_due_date=(flu_dt + timedelta(days=365)).isoformat(),
                evidence_resource_ids=[flu_id],
                citation=flu_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="acip_influenza_annual",
                name="Annual influenza immunization",
                category="immunization",
                status="due",
                priority="medium",
                rationale="No seasonal influenza immunization recorded in the past 12 months.",
                recommended_action="Administer current-season influenza vaccine.",
                last_completed_date=flu_dt.isoformat() if flu_dt else None,
                next_due_date=ref_date.isoformat(),
                evidence_resource_ids=[flu_id] if flu_id else [],
                citation=flu_cite,
            )
        )

    # 10. Pneumococcal immunization (CDC ACIP, age >= 50)
    pneumo_cite = GuidelineCitation(
        authority="CDC ACIP",
        grade="Routine",
        title="Adult Pneumococcal Vaccination Recommendations (PCV20/PCV21)",
        url="https://www.cdc.gov/pneumococcal/hcp/vaccine-recommendations/index.html",
    )
    if age is None:
        findings.append(
            CareGapFinding(
                measure_id="acip_pneumococcal",
                name="Adult pneumococcal immunization",
                category="immunization",
                status="missing_data",
                priority="medium",
                rationale="Patient age is required for adult pneumococcal vaccine eligibility.",
                citation=pneumo_cite,
            )
        )
    elif age >= 50:
        doses = read_doses(immunizations, as_of=ref_date)
        pneumo = assess(doses, birth_date=patient.get("birthDate"), as_of=ref_date)
        dated = [dose for dose in doses if dose.latest is not None]
        last_dose = max(dated, key=lambda dose: dose.latest or date.min, default=None)
        findings.append(
            CareGapFinding(
                measure_id="acip_pneumococcal",
                name="Adult pneumococcal immunization",
                category="immunization",
                status=pneumo.status,
                priority="medium",
                rationale=pneumo.rationale,
                recommended_action=pneumo.action,
                last_completed_date=last_dose.recorded_date if last_dose else None,
                next_due_date=pneumo.next_due.isoformat() if pneumo.next_due else None,
                evidence_resource_ids=[dose.reference for dose in doses],
                citation=pneumo_cite,
            )
        )
    else:
        findings.append(
            CareGapFinding(
                measure_id="acip_pneumococcal",
                name="Adult pneumococcal immunization",
                category="immunization",
                status="not_applicable",
                priority="low",
                rationale=f"Age {age} is below routine adult threshold (50) without risk flags.",
                citation=pneumo_cite,
            )
        )

    counts = {
        s: sum(1 for f in findings if f.status == s)
        for s in ("due", "not_yet_due", "up_to_date", "missing_data", "not_applicable")
    }
    return CareGapReport(
        as_of=ref_date.isoformat(),
        patient_age=age,
        patient_sex=sex,
        total_measures=len(findings),
        due_count=counts["due"],
        not_yet_due_count=counts["not_yet_due"],
        up_to_date_count=counts["up_to_date"],
        missing_data_count=counts["missing_data"],
        not_applicable_count=counts["not_applicable"],
        findings=findings,
        warnings=warnings,
    )


def to_cds_cards(report: CareGapReport) -> list[dict[str, Any]]:
    """Convert ``due`` findings into HL7 CDS Hooks 2.0 ``patient-view`` cards."""
    cards: list[dict[str, Any]] = []
    for finding in report.findings:
        if finding.status != "due":
            continue
        indicator = "warning" if finding.priority == "high" else "info"
        detail = finding.rationale
        if finding.recommended_action:
            detail = f"{detail} Action: {finding.recommended_action}"
        cards.append(
            {
                "summary": f"Care gap due: {finding.name}"[:140],
                "indicator": indicator,
                "detail": f"{detail} [{report.disclaimer}]",
                "source": {
                    "label": (
                        f"{finding.citation.authority} ({finding.citation.grade}): "
                        f"{finding.citation.title}"
                    ),
                    "url": finding.citation.url,
                },
            }
        )
    return cards
