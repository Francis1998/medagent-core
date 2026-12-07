"""Normalise medication-list entries for reconciliation (deterministic, offline).

Each entry (a plain string such as ``"metoprolol tartrate 25 mg PO BID"``, an
object with ``name``/``dose``/``route``/``frequency``/... fields, or a FHIR
medication converted to that object) becomes a :class:`MedEntry`: canonical
ingredient(s), salt, release form and dosage form, strength and dose with unit
conversions (``1 g`` equals ``1000 mg``), route, frequency (``BID`` equals
``twice daily`` and ``q12h``), PRN and status. Anything that cannot be read
unambiguously is left empty and reported in ``issues``; nothing is guessed.
RESEARCH USE ONLY.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from medagent.medrec import vocabulary as vocab

HISTORY = "history"
ORDERS = "orders"

_NUMBER = r"[1-9]\d{0,2}(?:,\d{3})+(?![\d.])|\d+(?:\.\d+)?|\.\d+"
_UNIT_TOKENS = sorted(
    {
        *vocab.MASS_UNITS,
        *vocab.VOLUME_UNITS,
        *vocab.OTHER_UNITS,
        *vocab.COUNT_UNITS,
        "international units",
        "international unit",
    },
    key=len,
    reverse=True,
)
_UNITS = "|".join(re.escape(unit) for unit in _UNIT_TOKENS)
_PER = "|".join(re.escape(unit) for unit in sorted(vocab.PER_UNITS, key=len, reverse=True))
_AMOUNT = re.compile(
    rf"(?<![\w.,])(?P<first>{_NUMBER})"
    rf"(?:\s*(?P<sep>/|-|to)\s*(?P<rest>(?:{_NUMBER})(?:\s*/\s*(?:{_NUMBER}))*))?"
    rf"\s*(?P<unit>{_UNITS})(?![a-z0-9µμ])"
    rf"(?:\s*/\s*(?P<per_value>{_NUMBER})?\s*(?P<per_unit>{_PER})(?![a-z0-9]))?"
)
_DURATION = re.compile(r"\b(?:x|for)\s*\d+\s*(?:days?|weeks?|months?|doses?)\b")
_HOURLY = re.compile(
    r"\b(?:q\s*(?P<a>\d+)(?:\s*-\s*(?P<b>\d+))?\s*(?:h|hr|hrs|hour|hours)"
    r"|every\s+(?P<c>\d+)(?:\s*(?:-|to)\s*(?P<d>\d+))?\s*(?:h|hr|hrs|hour|hours))\b"
)
_DAYS = re.compile(r"\b(?:q\s*(?P<a>\d+)\s*d|every\s+(?P<b>\d+)\s*days?)\b")
_WEEKS = re.compile(r"\b(?:q\s*(?P<a>\d+)\s*(?:w|wk|wks)|every\s+(?P<b>\d+)\s*weeks?)\b")
_TIMES = re.compile(
    r"(?<![\d.,])\b(?P<n>\d+|one|two|three|four|five|six)\s*(?:x|times?)\s*(?:a\s+|per\s+|each\s+)?"
    r"(?P<period>day|daily|week|weekly)\b"
)
_FRACTIONAL_TIMES = re.compile(
    r"\d*[.,]\d+\s*(?:x|times?)(?:\s*(?:a\s+|per\s+|each\s+)?(?:day|daily|week|weekly)\b)?"
)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def _phrase_pattern(phrases: Any) -> re.Pattern[str]:
    ordered = sorted(phrases, key=len, reverse=True)
    words = "|".join(re.escape(phrase).replace(r"\ ", r"\s+") for phrase in ordered)
    return re.compile(rf"(?<![a-z0-9])(?:{words})(?![a-z0-9])")


_FREQUENCY_WORDS = _phrase_pattern([*vocab.FREQUENCY_PHRASES, *vocab.FREQUENCY_LABELS])
_PRN_WORDS = _phrase_pattern(vocab.PRN_PHRASES)
_ROUTE_WORDS = _phrase_pattern(vocab.ROUTES)
_AMBIGUOUS_WORDS = _phrase_pattern(vocab.AMBIGUOUS_ROUTE_OR_FREQUENCY)
_WORD = re.compile(r"[a-z0-9µμ]+|[/+&]")
_MARK = "|"


@dataclass(frozen=True)
class Amount:
    """A quantity in canonical units (mass in mg, volume in mL)."""

    values: tuple[Decimal, ...]
    unit: str
    dimension: str
    per_unit: str | None = None
    per_value: Decimal | None = None
    is_range: bool = False

    @property
    def text(self) -> str:
        """Readable canonical form, e.g. ``1000 mg``, ``25/100 mg`` or ``1 mg/mL``."""
        joiner = "-" if self.is_range else "/"
        values = joiner.join(_fmt(value) for value in self.values)
        text = f"{values} {self.unit}"
        if self.per_unit:
            per = f"{_fmt(self.per_value)} {self.per_unit}" if self.per_value else self.per_unit
            text += f"/{per}"
        return text

    @property
    def key(self) -> tuple[Any, ...]:
        """Comparable identity: equal keys mean equal amounts."""
        return (
            self.dimension,
            self.unit,
            self.values,
            self.per_unit,
            self.per_value,
            self.is_range,
        )

    def as_dict(self) -> dict[str, Any]:
        """JSON form."""
        return {
            "text": self.text,
            "values": [float(value) for value in self.values],
            "unit": self.unit,
            "dimension": self.dimension,
        }


@dataclass(frozen=True)
class Dose:
    """Amount given per administration and how it was derived."""

    amount: Amount
    basis: str


@dataclass(frozen=True)
class Frequency:
    """Administrations per day (exact fractions, min-max) with a label and time of day."""

    label: str
    per_day: tuple[Fraction, Fraction] | None
    timing: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON form."""
        low, high = self.per_day if self.per_day else (None, None)
        return {
            "label": self.label,
            "per_day_min": float(low) if low is not None else None,
            "per_day_max": float(high) if high is not None else None,
            "timing": self.timing,
        }


@dataclass(frozen=True)
class MedEntry:
    """One normalised medication-list entry."""

    entry_id: str
    list_name: str
    source: str
    text: str
    ingredients: tuple[str, ...]
    salt: str | None
    release: str | None
    form: str | None
    strength: Amount | None
    dose: Dose | None
    route: str | None
    frequency: Frequency | None
    prn: bool
    status: str
    issues: tuple[str, ...]
    named: bool = True
    unreadable: tuple[str, ...] = ()

    @property
    def ingredient(self) -> str:
        """Display label of the ingredient set, e.g. ``acetaminophen / oxycodone``."""
        return " / ".join(self.ingredients) if self.ingredients else "[unnamed]"

    @property
    def tokens(self) -> frozenset[str]:
        """Whole-word tokens of every ingredient (used for class and high-alert lookups)."""
        return frozenset(word for name in self.ingredients for word in name.split())

    @property
    def classes(self) -> tuple[str, ...]:
        """Therapeutic classes (repository class data) the ingredients belong to."""
        return tuple(
            name
            for name, (_, _, members) in sorted(vocab.THERAPEUTIC_CLASSES.items())
            if self.tokens & members
        )

    @property
    def high_alert(self) -> bool:
        """True when an ingredient is on the curated ISMP high-alert subset."""
        return bool(self.tokens & vocab.HIGH_ALERT_TOKENS) or bool(
            set(self.ingredients) & vocab.HIGH_ALERT_INGREDIENTS
        )

    def daily_amount(self) -> Amount | None:
        """Dose x administrations per day when both are exact and scheduled."""
        if self.dose is None or self.frequency is None or self.frequency.per_day is None:
            return None
        low, high = self.frequency.per_day
        amount = self.dose.amount
        if self.prn or low != high or amount.is_range or len(amount.values) != 1:
            return None
        if amount.per_unit is not None:
            return None
        total = amount.values[0] * Decimal(low.numerator) / Decimal(low.denominator)
        return Amount((_norm(total),), amount.unit, amount.dimension)

    def as_dict(self) -> dict[str, Any]:
        """JSON form (``ENTRY_SCHEMA``)."""
        return {
            "entry_id": self.entry_id,
            "list": self.list_name,
            "source": self.source,
            "text": self.text,
            "ingredient": self.ingredient,
            "ingredients": list(self.ingredients),
            "formulation": {"salt": self.salt, "release": self.release, "form": self.form},
            "strength": self.strength.as_dict() if self.strength else None,
            "dose": (
                {**self.dose.amount.as_dict(), "basis": self.dose.basis} if self.dose else None
            ),
            "route": self.route,
            "frequency": self.frequency.as_dict() if self.frequency else None,
            "prn": self.prn,
            "status": self.status,
            "classes": list(self.classes),
            "high_alert": self.high_alert,
            "issues": list(self.issues),
            "unreadable": list(self.unreadable),
        }


def _norm(value: Decimal) -> Decimal:
    """Drop trailing zeros without switching to exponent notation."""
    normalised = value.normalize()
    return normalised.quantize(Decimal(1)) if normalised == normalised.to_integral() else normalised


def _fmt(value: Decimal | None) -> str:
    return "" if value is None else format(_norm(value), "f")


def _decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


@dataclass(frozen=True)
class _RawAmount:
    values: tuple[Decimal, ...]
    sep: str | None
    unit_token: str
    per_value: Decimal | None
    per_unit: str | None


_GLYPHS = {"½": Fraction(1, 2), "¼": Fraction(1, 4), "¾": Fraction(3, 4)}
_FREQUENCY_HYPHENS = re.compile(
    r"\b(once|twice|times|every|other|\w+)-(?=(?:times?|daily|weekly|monthly|day|week|month|"
    r"hours?|other|every|a-day)\b)"
    r"|\b(once|twice|times|every|other)-(?=[a-z])"
)


def _decimal_text(value: Fraction) -> str | None:
    """Exact decimal text of ``value``, or None when it does not terminate (1/3)."""
    decimal = Decimal(value.numerator) / Decimal(value.denominator)
    return format(decimal.normalize(), "f") if Fraction(decimal) == value else None


def _mixed_number(match: re.Match[str]) -> str:
    whole, numerator, denominator = (int(match.group(i)) for i in (1, 2, 3))
    if not 0 < numerator < denominator:
        return match.group(0)
    text = _decimal_text(whole + Fraction(numerator, denominator))
    return f" {text} " if text else match.group(0)


def _prepare(text: str) -> str:
    """Lowercase; read mixed numbers and fraction glyphs; join hyphenated combination names."""
    text = re.sub(
        r"(\d*)\s*([½¼¾])",
        lambda m: f" {_decimal_text(int(m.group(1) or 0) + _GLYPHS[m.group(2)])} ",
        text,
    )
    text = text.lower().replace("\u2044", "/")
    # "1 1/2 tablets" is one and a half tablets, not a separate 1 and 1/2.
    text = re.sub(r"(?<![\d.,/])(\d+)\s+(\d+)/(\d+)(?![\d/])", _mixed_number, text)
    # "twice-daily" is a frequency, not a combination of "twice" and "daily".
    text = _FREQUENCY_HYPHENS.sub(lambda m: (m.group(1) or m.group(2)) + " ", text)
    # De-identification placeholders ("[REDACTED-PATIENT]") and possessives are not names.
    text = re.sub(r"['’]s\b", " ", re.sub(r"\[redacted-[a-z-]+\]", " ", text))
    text = re.sub(r"\bco-(?=[a-z])", "co", text)
    text = re.sub(r"(?<=[a-z]{5})-(?=[a-z]{5})", " / ", text)
    text = re.sub(r"\b(12|24)\s*-?\s*(?:hr|hour)s?\b", r" \1hr ", text)
    text = re.sub(r"(?<=[a-z])\.(?=[a-z]\b)", " ", text)  # p.o. / b.i.d. / q.d.
    return re.sub(r"(?<=[a-z])\.", " ", text)


def _find_amounts(text: str) -> tuple[list[_RawAmount], str]:
    """Return every amount in ``text`` and the text with each one replaced by a marker."""
    found: list[_RawAmount] = []
    pieces: list[str] = []
    last = 0
    for match in _AMOUNT.finditer(text):
        first = _decimal(match["first"])
        rest = [_decimal(part) for part in re.split(r"\s*/\s*", match["rest"] or "") if part]
        per_value = _decimal(match["per_value"]) if match["per_value"] else None
        if first is None or None in rest or (match["per_value"] and per_value is None):
            continue
        values = (first, *(value for value in rest if value is not None))
        per_unit = vocab.PER_UNITS.get(re.sub(r"\s+", "", match["per_unit"] or "")) or None
        found.append(_RawAmount(values, match["sep"], match["unit"], per_value, per_unit))
        pieces += [text[last : match.start()], f" {_MARK} "]
        last = match.end()
    pieces.append(text[last:])
    return found, "".join(pieces)


def _unit_info(token: str) -> tuple[str, str, Decimal]:
    """Return (dimension, canonical unit, conversion factor) for a unit token."""
    token = re.sub(r"\s+", " ", token)
    if token in vocab.MASS_UNITS:
        return "mass", "mg", vocab.MASS_UNITS[token]
    if token in vocab.VOLUME_UNITS:
        return "volume", "mL", vocab.VOLUME_UNITS[token]
    if token.startswith("international unit"):
        return "unit", "unit", Decimal(1)
    if token in vocab.OTHER_UNITS:
        dimension, unit = vocab.OTHER_UNITS[token]
        return dimension, unit, Decimal(1)
    return "count", vocab.COUNT_UNITS[token], Decimal(1)


def _by_ingredient(ordered: tuple[str, ...], values: tuple[Decimal, ...]) -> tuple[Decimal, ...]:
    """Re-order combination values (written order) to the sorted ingredient order."""
    return tuple(value for _, value in sorted(zip(ordered, values, strict=True)))


def _to_amount(raw: _RawAmount, ordered: tuple[str, ...]) -> tuple[Amount | None, str | None]:
    """Convert a raw amount to canonical units, or explain why it cannot be read.

    ``ordered`` lists the ingredients in the order they were written, so a
    combination strength keeps each value with its ingredient (5/325 mg of
    oxycodone/acetaminophen differs from 325/5 mg).
    """
    dimension, unit, factor = _unit_info(raw.unit_token)
    values = raw.values
    is_range = False
    combination = len(ordered) > 1 and len(set(ordered)) == len(ordered)
    if len(values) > 1:
        if dimension == "count" and raw.sep == "/" and len(values) == 2:
            if values[1] == 0:
                return None, "a fraction with a zero denominator cannot be read"
            values = (values[0] / values[1],)
        elif combination and len(values) == len(ordered):
            values = _by_ingredient(ordered, values)
        elif raw.sep in ("-", "to") and len(values) == 2:
            is_range = True
        else:
            return None, "several amounts for one ingredient cannot be read as one strength"
    per_unit = raw.per_unit
    per_value = raw.per_value
    if per_value is not None and per_value == 0:
        return None, "a concentration with a zero denominator cannot be read"
    if per_unit in ("mL", "L"):
        # Concentrations are compared per millilitre: 250 mg/5 mL equals 50 mg/mL.
        divisor = (per_value or Decimal(1)) * (Decimal(1000) if per_unit == "L" else Decimal(1))
        scaled = tuple(_norm(value * factor / divisor) for value in values)
        return Amount(scaled, unit, dimension, "mL", None, is_range), None
    scaled = tuple(_norm(value * factor) for value in values)
    return Amount(scaled, unit, dimension, per_unit, per_value, is_range), None


def _remove(pattern: re.Pattern[str], text: str) -> tuple[list[re.Match[str]], str]:
    matches = list(pattern.finditer(text))
    return matches, pattern.sub(f" {_MARK} ", text)


def _per_day(count: int, days: int) -> tuple[Fraction, Fraction]:
    value = Fraction(count, days)
    return value, value


def parse_frequency(text: str) -> tuple[Frequency | None, bool, list[str], str]:
    """Parse frequency and PRN from prepared text.

    Returns:
        (frequency or None, prn, issues, text with the matched phrases removed).
    """
    issues: list[str] = []
    prn_matches, text = _remove(_PRN_WORDS, text)
    _, text = _remove(_DURATION, text)
    fractional, text = _remove(_FRACTIONAL_TIMES, text)
    if fractional:
        issues.append("a fractional number of doses per day or week cannot be read")
    candidates: list[Frequency] = []
    matches, text = _remove(_HOURLY, text)
    for match in matches:
        first = int(match["a"] or match["c"])
        second = int(match["b"] or match["d"] or first)
        low, high = sorted((first, second))
        if low == 0:
            issues.append("an interval of 0 hours cannot be read")
            continue
        label = f"every {low} hours" if low == high else f"every {low}-{high} hours"
        candidates.append(Frequency(label, (Fraction(24, high), Fraction(24, low))))
    matches, text = _remove(_DAYS, text)
    for match in matches:
        days = int(match["a"] or match["b"])
        if days == 0:
            issues.append("an interval of 0 days cannot be read")
            continue
        label = {1: "once daily", 2: "every other day"}.get(days, f"every {days} days")
        candidates.append(Frequency(label, _per_day(1, days)))
    matches, text = _remove(_WEEKS, text)
    for match in matches:
        weeks = int(match["a"] or match["b"])
        if weeks == 0:
            issues.append("an interval of 0 weeks cannot be read")
            continue
        label = "once weekly" if weeks == 1 else f"every {weeks} weeks"
        candidates.append(Frequency(label, _per_day(1, 7 * weeks)))
    matches, text = _remove(_TIMES, text)
    for match in matches:
        count = _NUMBER_WORDS.get(match["n"]) or int(match["n"])
        weekly = match["period"].startswith("week")
        if count == 0:
            issues.append("a frequency of 0 times cannot be read")
            continue
        label = f"{count} times {'weekly' if weekly else 'daily'}"
        candidates.append(Frequency(label, _per_day(count, 7 if weekly else 1)))
    timings: list[str] = []
    matches, text = _remove(_FREQUENCY_WORDS, text)
    for match in matches:
        phrase = re.sub(r"\s+", " ", match.group(0))
        if phrase in vocab.FREQUENCY_PHRASES:
            (numerator, denominator), label, timing = vocab.FREQUENCY_PHRASES[phrase]
            candidates.append(Frequency(label, _per_day(numerator, denominator), timing))
        elif vocab.FREQUENCY_LABELS[phrase] in {"with meals", "before meals", "after meals"}:
            timings.append(vocab.FREQUENCY_LABELS[phrase])
        else:
            candidates.append(Frequency(vocab.FREQUENCY_LABELS[phrase], None))
    if _AMBIGUOUS_WORDS.search(text):
        issues.append(
            "'OD' is ambiguous (once daily or right eye) and was not used; write the "
            "frequency or route in full"
        )
        _, text = _remove(_AMBIGUOUS_WORDS, text)
    frequency = _merge_frequencies(candidates, timings, issues)
    return frequency, bool(prn_matches), issues, text


def _merge_frequencies(
    candidates: list[Frequency], meal_timings: list[str], issues: list[str]
) -> Frequency | None:
    if not candidates:
        if meal_timings:
            return Frequency(meal_timings[0], None, meal_timings[0])
        return None
    rates = {candidate.per_day for candidate in candidates}
    labels = {candidate.label for candidate in candidates if candidate.per_day is None}
    if len(rates) > 1 or len(labels) > 1:
        issues.append("conflicting frequencies were given; the frequency was not used")
        return None
    times_of_day = {c.timing for c in candidates if c.timing}
    if len(times_of_day) > 1:
        issues.append(
            "several times of day were given; the frequency was not used (write it, e.g. BID)"
        )
        return None
    meals = sorted(set(meal_timings))
    if len(meals) > 1:
        issues.append("conflicting meal timings were given; the meal timing was not used")
    timing = next(iter(times_of_day), None) or (meals[0] if len(meals) == 1 else None)
    base = next((c for c in candidates if c.timing is None), candidates[0])
    return Frequency(base.label, base.per_day, timing)


def parse_route(text: str) -> tuple[str | None, list[str], str]:
    """Parse the route from prepared text; conflicting routes are reported, not chosen."""
    matches, text = _remove(_ROUTE_WORDS, text)
    routes = sorted({vocab.ROUTES[re.sub(r"\s+", " ", match.group(0))] for match in matches})
    if len(routes) > 1:
        return None, ["conflicting routes were given; the route was not used"], text
    return (routes[0] if routes else None), [], text


_SEPARATORS = frozenset({"/", "+", "&", "and", "with"})
_UNIT_WORDS = frozenset({*vocab.MASS_UNITS, *vocab.VOLUME_UNITS, *vocab.OTHER_UNITS})
_VAGUE = vocab.VAGUE_WORDS | {"blood", "heart", "home", "my"}


@dataclass(frozen=True)
class _Name:
    ingredients: tuple[str, ...]
    salt: str | None
    release: str | None
    form: str | None
    issues: tuple[str, ...]
    ordered: tuple[str, ...] = ()
    unitless: bool = False


def _merge_multiword(words: list[str]) -> list[str]:
    merged: list[str] = []
    index = 0
    while index < len(words):
        pair = tuple(words[index : index + 2])
        if len(pair) == 2 and pair in vocab.MULTIWORD_INGREDIENTS:
            merged.append(" ".join(pair))
            index += 2
        else:
            merged.append(words[index])
            index += 1
    return merged


def _component(words: list[str]) -> tuple[list[str], list[str], tuple[str | None, str | None]]:
    """Resolve one component of a name: (ingredients, salts, implied salt/release)."""
    words = _merge_multiword(words)
    for word in words:
        if word in vocab.ALIASES:
            return list(vocab.ALIASES[word]), [], vocab.BRAND_FORMULATIONS.get(word, (None, None))
    salts = [word for word in words if word in vocab.SALTS]
    base = [word for word in words if word not in vocab.SALTS]
    if not base:
        return [" ".join(words)], [], (None, None)
    return [" ".join(base)], salts, (None, None)


def parse_name(text: str) -> _Name:
    """Read ingredient(s), salt, release and dosage form from prepared, marker-split text.

    The ingredient is the first run of name words; amounts, routes, frequencies,
    PRN phrases, dosage forms, unit words and filler words end it. ``/``, ``+``,
    ``&``, ``and`` and ``with`` inside the run separate combination ingredients.
    """
    run: list[str] = []
    forms: list[str] = []
    releases: list[str] = []
    started = stopped = unitless = after_amount = False
    for token in re.findall(r"[a-z0-9µμ]+|[/+&|]", text):
        if after_amount:
            # "drug A 325 mg / drug B 5 mg": a separator after an amount continues the run.
            after_amount = False
            if token in _SEPARATORS:
                run.append("/")
                continue
            stopped = True
        if token in vocab.FORMS:
            forms.append(vocab.FORMS[token])
            stopped = stopped or started
            continue
        if token in vocab.RELEASE:
            releases.append(vocab.RELEASE[token])
            continue
        if token in vocab.RELEASE_FILLER or stopped:
            continue
        if token in _SEPARATORS:
            if started:
                run.append("/")
            continue
        if token == _MARK and started:
            after_amount = True
            continue
        if token == _MARK or token in vocab.FILLER_WORDS or token in _UNIT_WORDS:
            stopped = started
            continue
        if token.isdigit():
            unitless = True
            stopped = started
            continue
        run.append(token)
        started = True
    issues: list[str] = []
    if unitless:
        issues.append("a number without a unit was ignored; write strengths and doses with units")
    ingredients: list[str] = []
    salts: list[str] = []
    implied_salt = implied_release = None
    for chunk in " ".join(run).split("/"):
        words = chunk.split()
        if not words:
            continue
        names, chunk_salts, (brand_salt, brand_release) = _component(words)
        ingredients += names
        salts += chunk_salts
        implied_salt = implied_salt or brand_salt
        implied_release = implied_release or brand_release
    salt_names = sorted(set(salts)) or ([implied_salt] if implied_salt else [])
    release_names = sorted(set(releases)) or ([implied_release] if implied_release else [])
    form_names = sorted(set(forms))
    if len(form_names) > 1 and "liquid" in form_names:
        form_names.remove("liquid")  # "injectable solution" is an injection
    if len(release_names) > 1:
        issues.append("conflicting release forms were given; the release form was not used")
    if len(form_names) > 1:
        issues.append("conflicting dosage forms were given; the dosage form was not used")
    unique = tuple(sorted(set(ingredients)))
    if not unique:
        issues.append("no medication name could be read")
    elif all(word in _VAGUE for name in unique for word in name.split()):
        issues.append("the name does not identify a specific product; confirm the exact medication")
    return _Name(
        unique,
        " ".join(salt_names) or None,
        release_names[0] if len(release_names) == 1 else None,
        form_names[0] if len(form_names) == 1 else None,
        tuple(issues),
        tuple(ingredients),
        unitless,
    )


_STATUSES = frozenset({"active", "on-hold", "draft"})


def _amounts(text: str, clean: Callable[[str], str]) -> list[_RawAmount]:
    found, _ = _find_amounts(_prepare(clean(text)))
    return found


def _resolve_dose(dose: Amount | None, strength: Amount | None) -> Dose | None:
    """Combine a stated dose with the strength (count x strength, volume x concentration)."""
    if dose is None:
        if strength is None or strength.per_unit is not None or strength.is_range:
            return None
        return Dose(strength, "strength")
    if strength is None or dose.is_range or strength.is_range or len(dose.values) != 1:
        return Dose(dose, "stated")
    factor = dose.values[0]
    if dose.dimension == "count" and strength.per_unit is None and strength.dimension != "count":
        values = tuple(_norm(value * factor) for value in strength.values)
        return Dose(Amount(values, strength.unit, strength.dimension), "count x strength")
    if dose.dimension == "volume" and strength.per_unit == "mL":
        values = tuple(_norm(value * factor) for value in strength.values)
        return Dose(Amount(values, strength.unit, strength.dimension), "volume x concentration")
    return Dose(dose, "stated")


def _display(item: Mapping[str, Any], clean: Callable[[str], str]) -> str:
    parts = [clean(str(item["name"]))]
    for key in ("strength", "dose", "form", "route", "frequency"):
        if isinstance(item.get(key), str) and item[key].strip():
            parts.append(f"{key} {clean(item[key])}")
    if item.get("prn") is True:
        parts.append("PRN")
    if item.get("status") not in (None, "active"):
        parts.append(f"status {item['status']}")
    return "; ".join(part for part in parts if part)


def normalise_entry(
    item: str | Mapping[str, Any],
    *,
    entry_id: str,
    list_name: str,
    clean: Callable[[str], str],
    source: str = "json",
) -> MedEntry:
    """Normalise one medication entry.

    Args:
        item: A string (name with optional strength, route and frequency) or an
            object with ``name`` and optional ``dose``, ``strength``, ``route``,
            ``frequency``, ``form``, ``prn`` and ``status``.
        entry_id: Server-assigned id (``H1``, ``O2``, ...).
        list_name: ``history`` or ``orders``.
        clean: De-identification applied to every caller string before it is read.
        source: ``json``, ``MedicationStatement`` or ``MedicationRequest``.

    Returns:
        The normalised entry; unreadable parts are ``None`` and explained in ``issues``.
    """
    fields: Mapping[str, Any] = {"name": item} if isinstance(item, str) else item
    issues: list[str] = [str(issue) for issue in fields.get("issues", [])]
    # Attributes that were given but cannot be read (as opposed to not stated at all).
    unreadable: set[str] = {str(attribute) for attribute in fields.get("unreadable", [])}
    from_name: set[str] = set()
    text = _prepare(clean(str(fields.get("name") or "")))
    raw_amounts, text = _find_amounts(text)
    frequency, prn, found, text = parse_frequency(text)
    issues += found
    if found:
        from_name.add("frequency")
        if any("'OD'" in issue for issue in found):
            from_name.add("route")
    route, found, text = parse_route(text)
    issues += found
    if found:
        from_name.add("route")
    name = parse_name(text)
    issues += name.issues
    count = len(name.ingredients)
    problems: list[str] = []

    def convert(raw: _RawAmount) -> Amount | None:
        amount, problem = _to_amount(raw, name.ordered)
        if problem:
            problems.append(problem)
        return amount

    name_amounts = [amount for raw in raw_amounts if (amount := convert(raw)) is not None]
    strengths = [a for a in name_amounts if a.dimension not in ("count", "volume") or a.per_unit]
    doses = [a for a in name_amounts if a not in strengths]
    ordered = name.ordered
    if count > 1 and len(strengths) == len(ordered) == count and _same_units(strengths):
        # One strength after each ingredient ("A 325 mg / B 5 mg"): one combination strength.
        values = _by_ingredient(ordered, tuple(amount.values[0] for amount in strengths))
        strengths = [Amount(values, strengths[0].unit, strengths[0].dimension)]
    strength = _single("strength", strengths, issues)
    dose = _single("dose", doses, issues)
    if problems or len(strengths) > 1 or len(doses) > 1:
        from_name.add("dose")
    if name.unitless and not name_amounts:
        from_name.add("dose")
    issues += problems

    dose_given = False
    for key in ("strength", "dose"):
        value = fields.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        dose_given = True
        problems.clear()
        found_amounts = [
            amount for raw in _amounts(value, clean) if (amount := convert(raw)) is not None
        ]
        issues += problems
        if len(found_amounts) != 1:
            issues.append(f"the {key} field could not be read as one amount with a unit")
            unreadable.add("dose")
            continue
        if key == "strength":
            strength = found_amounts[0]
        else:
            dose = found_amounts[0]
    if not dose_given and "dose" in from_name:
        unreadable.add("dose")
    route_text = fields.get("route")
    if isinstance(route_text, str) and route_text.strip():
        parsed, found, _ = parse_route(_prepare(clean(route_text)))
        issues += found
        if parsed is None:
            unreadable.add("route")
            if not found:
                issues.append("the route field was not recognised")
        elif route is not None and parsed != route:
            issues.append("the route field differs from the route in the name; the field was used")
        route = parsed
    elif "route" in from_name:
        unreadable.add("route")
    frequency_text = fields.get("frequency")
    if isinstance(frequency_text, str) and frequency_text.strip():
        parsed_frequency, field_prn, found, _ = parse_frequency(_prepare(clean(frequency_text)))
        issues += found
        if found or (parsed_frequency is None and not field_prn):
            unreadable.add("frequency")
            if not found:
                issues.append("the frequency field was not recognised")
        frequency = parsed_frequency or (frequency if field_prn and not found else None)
        prn = prn or field_prn
    elif "frequency" in from_name:
        unreadable.add("frequency")
    form = name.form
    form_text = fields.get("form")
    if isinstance(form_text, str) and form_text.strip():
        forms = {
            vocab.FORMS[w] for w in re.findall(r"[a-z]+", form_text.lower()) if w in vocab.FORMS
        }
        if len(forms) == 1:
            form = forms.pop()
        else:
            issues.append("the form field was not recognised")
    explicit_prn = fields.get("prn")
    if isinstance(explicit_prn, bool):
        if explicit_prn != prn and prn:
            issues.append("prn is false but the text says as needed; PRN was kept")
        prn = prn or explicit_prn
    status = str(fields.get("status") or "active")
    return MedEntry(
        entry_id=entry_id,
        list_name=list_name,
        source=source,
        text=_display(fields, clean) if not isinstance(item, str) else clean(item),
        ingredients=name.ingredients,
        salt=name.salt,
        release=name.release,
        form=form,
        strength=strength,
        dose=None if "dose" in unreadable else _resolve_dose(dose, strength),
        route=None if "route" in unreadable else route,
        frequency=None if "frequency" in unreadable else frequency,
        prn=prn,
        status=status if status in _STATUSES else "active",
        issues=tuple(dict.fromkeys(issues)),
        named=bool(fields.get("named", True)) and bool(name.ingredients),
        unreadable=tuple(sorted(unreadable)),
    )


def _single(kind: str, amounts: list[Amount], issues: list[str]) -> Amount | None:
    if len(amounts) > 1:
        issues.append(f"several {kind} amounts were given in the name; none was used")
        return None
    return amounts[0] if amounts else None


def _same_units(amounts: list[Amount]) -> bool:
    """True when single-valued amounts share one unit and none is a concentration or range."""
    return all(
        len(a.values) == 1 and not a.per_unit and not a.is_range and a.unit == amounts[0].unit
        for a in amounts
    )
