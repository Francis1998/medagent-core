"""Vocabulary for medication-list normalisation: units, routes, forms, aliases and classes.

Ingredient matching reuses the repository's drug-name normalisation (lowercase
alphanumeric whole tokens, never loose substrings), its brand/synonym alias maps
and its therapeutic-class data (``DuplicateTherapyChecker`` and the ARB panel of
``AceiArbDuplicationChecker``). The extra tables below are small, curated and
documented in ``docs/guides/MEDICATION_RECONCILIATION_GUIDE.md``; anything they
do not recognise is compared as written and reported, never guessed.
RESEARCH USE ONLY.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

from medagent.models import Severity
from medagent.safety.acei_arb_duplication_checker import _ARB_AGENTS
from medagent.safety.black_box_warning_checker import _BOXED_WARNING_ALIASES
from medagent.safety.duplicate_therapy import _THERAPEUTIC_CLASSES
from medagent.safety.inr_ttr_checker import _VKA_ALIASES
from medagent.safety.pediatric_renal_checker import _AGENT_ALIASES

# Units: token -> (dimension, canonical unit, factor to the canonical unit).
MASS_UNITS: Final[dict[str, Decimal]] = {
    "kg": Decimal("1000000"),
    "g": Decimal("1000"),
    "gm": Decimal("1000"),
    "gram": Decimal("1000"),
    "grams": Decimal("1000"),
    "mg": Decimal("1"),
    "milligram": Decimal("1"),
    "milligrams": Decimal("1"),
    "mcg": Decimal("0.001"),
    "µg": Decimal("0.001"),
    "μg": Decimal("0.001"),
    "ug": Decimal("0.001"),
    "microgram": Decimal("0.001"),
    "micrograms": Decimal("0.001"),
    "ng": Decimal("0.000001"),
}
VOLUME_UNITS: Final[dict[str, Decimal]] = {
    "l": Decimal("1000"),
    "liter": Decimal("1000"),
    "litre": Decimal("1000"),
    "ml": Decimal("1"),
    "milliliter": Decimal("1"),
    "millilitre": Decimal("1"),
    "milliliters": Decimal("1"),
    "millilitres": Decimal("1"),
    "cc": Decimal("1"),
}
OTHER_UNITS: Final[dict[str, tuple[str, str]]] = {
    "unit": ("unit", "unit"),
    "units": ("unit", "unit"),
    "u": ("unit", "unit"),
    "iu": ("unit", "unit"),
    "meq": ("meq", "mEq"),
    "mmol": ("mmol", "mmol"),
    "%": ("percent", "%"),
}
# Countable dose units -> canonical singular. A count is converted to an amount
# only with a stated strength (e.g. 2 tablets x 500 mg = 1000 mg).
COUNT_UNITS: Final[dict[str, str]] = {
    "tablet": "tablet",
    "tablets": "tablet",
    "tab": "tablet",
    "tabs": "tablet",
    "capsule": "capsule",
    "capsules": "capsule",
    "cap": "capsule",
    "caps": "capsule",
    "puff": "puff",
    "puffs": "puff",
    "inhalation": "puff",
    "inhalations": "puff",
    "actuation": "puff",
    "actuations": "puff",
    "spray": "spray",
    "sprays": "spray",
    "drop": "drop",
    "drops": "drop",
    "gtt": "drop",
    "gtts": "drop",
    "patch": "patch",
    "patches": "patch",
    "suppository": "suppository",
    "suppositories": "suppository",
    "sachet": "sachet",
    "sachets": "sachet",
    "lozenge": "lozenge",
    "lozenges": "lozenge",
    "application": "application",
    "applications": "application",
}
# Denominators accepted after "/" in a strength (concentrations and rates).
PER_UNITS: Final[dict[str, str]] = {
    "ml": "mL",
    "l": "L",
    "h": "h",
    "hr": "h",
    "hour": "h",
    "24h": "24 h",
    "24hr": "24 h",
    "kg": "kg",
    "dose": "dose",
    "actuation": "actuation",
    "actuat": "actuation",
    "puff": "actuation",
    "spray": "spray",
    "tablet": "tablet",
    "g": "g",
}

# Routes: phrase -> canonical route. "OD" is deliberately absent: it means
# "right eye" or "once daily" depending on the writer (ISMP error-prone list).
ROUTES: Final[dict[str, str]] = {
    "po": "oral",
    "p o": "oral",
    "oral": "oral",
    "orally": "oral",
    "by mouth": "oral",
    "per os": "oral",
    "sl": "sublingual",
    "sublingual": "sublingual",
    "buccal": "buccal",
    "iv": "intravenous",
    "intravenous": "intravenous",
    "intravenously": "intravenous",
    "ivpb": "intravenous",
    "ivp": "intravenous",
    "im": "intramuscular",
    "intramuscular": "intramuscular",
    "sc": "subcutaneous",
    "sq": "subcutaneous",
    "subq": "subcutaneous",
    "subcut": "subcutaneous",
    "subcutaneous": "subcutaneous",
    "subcutaneously": "subcutaneous",
    "topical": "topical",
    "topically": "topical",
    "transdermal": "transdermal",
    "td": "transdermal",
    "inh": "inhalation",
    "inhaled": "inhalation",
    "inhalation": "inhalation",
    "nebulized": "inhalation",
    "nebulised": "inhalation",
    "neb": "inhalation",
    "nasal": "nasal",
    "intranasal": "nasal",
    "ophthalmic": "ophthalmic",
    "otic": "otic",
    "pr": "rectal",
    "rectal": "rectal",
    "rectally": "rectal",
    "per rectum": "rectal",
    "vaginal": "vaginal",
    "vaginally": "vaginal",
    "pv": "vaginal",
    "ng": "enteral tube",
    "peg": "enteral tube",
    "per tube": "enteral tube",
    "via tube": "enteral tube",
    "enteral": "enteral tube",
}
AMBIGUOUS_ROUTE_OR_FREQUENCY: Final[frozenset[str]] = frozenset({"od"})

# Dosage forms: token -> canonical form.
FORMS: Final[dict[str, str]] = {
    "tablet": "tablet",
    "tablets": "tablet",
    "tab": "tablet",
    "tabs": "tablet",
    "caplet": "tablet",
    "odt": "orally disintegrating tablet",
    "capsule": "capsule",
    "capsules": "capsule",
    "cap": "capsule",
    "caps": "capsule",
    "solution": "liquid",
    "suspension": "liquid",
    "syrup": "liquid",
    "elixir": "liquid",
    "liquid": "liquid",
    "injection": "injection",
    "injectable": "injection",
    "inj": "injection",
    "infusion": "injection",
    "vial": "injection",
    "pen": "injection",
    "patch": "patch",
    "cream": "topical",
    "ointment": "topical",
    "gel": "topical",
    "lotion": "topical",
    "inhaler": "inhaler",
    "mdi": "inhaler",
    "dpi": "inhaler",
    "nebule": "nebuliser solution",
    "suppository": "suppository",
    "powder": "powder",
    "granules": "powder",
    "lozenge": "lozenge",
    "film": "film",
    "spray": "spray",
    "drops": "drops",
}
# Release modifiers: token -> canonical release.
RELEASE: Final[dict[str, str]] = {
    "er": "extended",
    "xr": "extended",
    "xl": "extended",
    "sr": "extended",
    "cr": "extended",
    "la": "extended",
    "cd": "extended",
    "mr": "extended",
    "xt": "extended",
    "extended": "extended",
    "sustained": "extended",
    "controlled": "extended",
    "prolonged": "extended",
    "modified": "extended",
    "24hr": "extended",
    "12hr": "extended",
    "dr": "delayed",
    "ec": "delayed",
    "delayed": "delayed",
    "enteric": "delayed",
    "ir": "immediate",
    "immediate": "immediate",
}
RELEASE_FILLER: Final[frozenset[str]] = frozenset({"release", "coated", "acting"})

# Salts and esters: reported as part of the formulation, stripped from the
# ingredient only when another ingredient word remains ("potassium chloride"
# keeps both words, "metoprolol succinate" becomes metoprolol + succinate).
SALTS: Final[frozenset[str]] = frozenset(
    {
        "acetate",
        "axetil",
        "besylate",
        "bitartrate",
        "bromide",
        "calcium",
        "carbonate",
        "chloride",
        "citrate",
        "cypionate",
        "decanoate",
        "dihydrate",
        "dipropionate",
        "disodium",
        "enanthate",
        "ethylsuccinate",
        "fumarate",
        "furoate",
        "gluconate",
        "hbr",
        "hcl",
        "hyclate",
        "hydrobromide",
        "hydrochloride",
        "lactate",
        "magnesium",
        "maleate",
        "medoxomil",
        "mesylate",
        "monohydrate",
        "oxide",
        "pamoate",
        "phosphate",
        "potassium",
        "propionate",
        "sodium",
        "stearate",
        "succinate",
        "sulfate",
        "sulphate",
        "tartrate",
        "trihydrate",
        "valerate",
        "xinafoate",
    }
)

# Frequencies: phrase -> (administrations per day, canonical label, time of day).
# Per-day values are exact fractions written as (numerator, denominator).
FREQUENCY_PHRASES: Final[dict[str, tuple[tuple[int, int], str, str | None]]] = {
    "once daily": ((1, 1), "once daily", None),
    "once a day": ((1, 1), "once daily", None),
    "once per day": ((1, 1), "once daily", None),
    "one time daily": ((1, 1), "once daily", None),
    "1 time daily": ((1, 1), "once daily", None),
    "daily": ((1, 1), "once daily", None),
    "every day": ((1, 1), "once daily", None),
    "each day": ((1, 1), "once daily", None),
    "qd": ((1, 1), "once daily", None),
    "q d": ((1, 1), "once daily", None),
    "qday": ((1, 1), "once daily", None),
    "q24h": ((1, 1), "once daily", None),
    "qam": ((1, 1), "once daily", "morning"),
    "q am": ((1, 1), "once daily", "morning"),
    "every morning": ((1, 1), "once daily", "morning"),
    "in the morning": ((1, 1), "once daily", "morning"),
    "qpm": ((1, 1), "once daily", "evening"),
    "q pm": ((1, 1), "once daily", "evening"),
    "every evening": ((1, 1), "once daily", "evening"),
    "in the evening": ((1, 1), "once daily", "evening"),
    "qhs": ((1, 1), "once daily", "bedtime"),
    "q hs": ((1, 1), "once daily", "bedtime"),
    "hs": ((1, 1), "once daily", "bedtime"),
    "at bedtime": ((1, 1), "once daily", "bedtime"),
    "bedtime": ((1, 1), "once daily", "bedtime"),
    "nightly": ((1, 1), "once daily", "bedtime"),
    "every night": ((1, 1), "once daily", "bedtime"),
    "at night": ((1, 1), "once daily", "bedtime"),
    "bid": ((2, 1), "twice daily", None),
    "b i d": ((2, 1), "twice daily", None),
    "twice daily": ((2, 1), "twice daily", None),
    "twice a day": ((2, 1), "twice daily", None),
    "twice per day": ((2, 1), "twice daily", None),
    "two times daily": ((2, 1), "twice daily", None),
    "two times a day": ((2, 1), "twice daily", None),
    "tid": ((3, 1), "3 times daily", None),
    "t i d": ((3, 1), "3 times daily", None),
    "three times daily": ((3, 1), "3 times daily", None),
    "three times a day": ((3, 1), "3 times daily", None),
    "qid": ((4, 1), "4 times daily", None),
    "q i d": ((4, 1), "4 times daily", None),
    "four times daily": ((4, 1), "4 times daily", None),
    "four times a day": ((4, 1), "4 times daily", None),
    "five times daily": ((5, 1), "5 times daily", None),
    "qod": ((1, 2), "every other day", None),
    "every other day": ((1, 2), "every other day", None),
    "alternate days": ((1, 2), "every other day", None),
    "q48h": ((1, 2), "every other day", None),
    "weekly": ((1, 7), "once weekly", None),
    "once weekly": ((1, 7), "once weekly", None),
    "once a week": ((1, 7), "once weekly", None),
    "every week": ((1, 7), "once weekly", None),
    "qweek": ((1, 7), "once weekly", None),
    "qwk": ((1, 7), "once weekly", None),
    "q7d": ((1, 7), "once weekly", None),
    "twice weekly": ((2, 7), "twice weekly", None),
    "twice a week": ((2, 7), "twice weekly", None),
    "biw": ((2, 7), "twice weekly", None),
    "three times weekly": ((3, 7), "3 times weekly", None),
    "three times a week": ((3, 7), "3 times weekly", None),
    "tiw": ((3, 7), "3 times weekly", None),
    "every 2 weeks": ((1, 14), "every 2 weeks", None),
    "every other week": ((1, 14), "every 2 weeks", None),
    "q2w": ((1, 14), "every 2 weeks", None),
    "every 4 weeks": ((1, 28), "every 4 weeks", None),
    "q4w": ((1, 28), "every 4 weeks", None),
}
# Frequencies without an exact per-day rate: compared by label only.
FREQUENCY_LABELS: Final[dict[str, str]] = {
    "monthly": "monthly",
    "once monthly": "monthly",
    "once a month": "monthly",
    "every month": "monthly",
    "once": "once",
    "one time": "once",
    "x1": "once",
    "stat": "once",
    "now": "once",
    "continuous": "continuous",
    "continuously": "continuous",
    "with meals": "with meals",
    "before meals": "before meals",
    "after meals": "after meals",
    "ac": "before meals",
    "pc": "after meals",
}
PRN_PHRASES: Final[tuple[str, ...]] = (
    "prn",
    "p r n",
    "as needed",
    "as necessary",
    "when needed",
    "if needed",
    "as required",
)

# Words that start a sig or join it, never part of an ingredient name.
FILLER_WORDS: Final[frozenset[str]] = frozenset(
    {
        "take",
        "takes",
        "give",
        "apply",
        "inject",
        "inhale",
        "instill",
        "insert",
        "use",
        "of",
        "the",
        "a",
        "an",
        "by",
        "via",
        "per",
        "each",
        "every",
        "times",
        "time",
        "dose",
        "doses",
        "for",
        "to",
        "with",
        "at",
        "in",
        "on",
        "mouth",
        "oral",
        "release",
        "redacted",
        "h",
        "hr",
        "hrs",
        "hour",
        "hours",
        "day",
        "days",
        "week",
        "weeks",
        "month",
        "months",
        "kg",
    }
)
# Names that do not identify a product: matched as written and reported.
VAGUE_WORDS: Final[frozenset[str]] = frozenset(
    {
        "pill",
        "pills",
        "medicine",
        "medicines",
        "medication",
        "medications",
        "meds",
        "drug",
        "drugs",
        "vitamin",
        "vitamins",
        "multivitamin",
        "supplement",
        "supplements",
        "herbal",
        "otc",
        "unknown",
        "thinner",
        "water",
        "sleeping",
        "pressure",
        "sugar",
    }
)

# Brand names and synonyms -> canonical ingredient(s), one tuple item per ingredient
# ("insulin glargine" is one ingredient, Augmentin is two). The repository's own alias
# maps are merged in first; entries here only add names they do not cover.
_CURATED_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "paracetamol": ("acetaminophen",),
    "apap": ("acetaminophen",),
    "tylenol": ("acetaminophen",),
    "panadol": ("acetaminophen",),
    "asa": ("aspirin",),
    "advil": ("ibuprofen",),
    "motrin": ("ibuprofen",),
    "aleve": ("naproxen",),
    "naprosyn": ("naproxen",),
    "toradol": ("ketorolac",),
    "celebrex": ("celecoxib",),
    "lipitor": ("atorvastatin",),
    "zocor": ("simvastatin",),
    "crestor": ("rosuvastatin",),
    "pravachol": ("pravastatin",),
    "norvasc": ("amlodipine",),
    "lasix": ("furosemide",),
    "frusemide": ("furosemide",),
    "zestril": ("lisinopril",),
    "prinivil": ("lisinopril",),
    "vasotec": ("enalapril",),
    "altace": ("ramipril",),
    "cozaar": ("losartan",),
    "diovan": ("valsartan",),
    "benicar": ("olmesartan",),
    "lopressor": ("metoprolol",),
    "toprol": ("metoprolol",),
    "coreg": ("carvedilol",),
    "lanoxin": ("digoxin",),
    "cordarone": ("amiodarone",),
    "pacerone": ("amiodarone",),
    "eliquis": ("apixaban",),
    "xarelto": ("rivaroxaban",),
    "pradaxa": ("dabigatran",),
    "savaysa": ("edoxaban",),
    "lovenox": ("enoxaparin",),
    "plavix": ("clopidogrel",),
    "synthroid": ("levothyroxine",),
    "levoxyl": ("levothyroxine",),
    "eltroxin": ("levothyroxine",),
    "thyroxine": ("levothyroxine",),
    "zoloft": ("sertraline",),
    "prozac": ("fluoxetine",),
    "paxil": ("paroxetine",),
    "celexa": ("citalopram",),
    "lexapro": ("escitalopram",),
    "ativan": ("lorazepam",),
    "xanax": ("alprazolam",),
    "valium": ("diazepam",),
    "klonopin": ("clonazepam",),
    "ambien": ("zolpidem",),
    "seroquel": ("quetiapine",),
    "neurontin": ("gabapentin",),
    "lyrica": ("pregabalin",),
    "keppra": ("levetiracetam",),
    "dilantin": ("phenytoin",),
    "tegretol": ("carbamazepine",),
    "prilosec": ("omeprazole",),
    "nexium": ("esomeprazole",),
    "protonix": ("pantoprazole",),
    "prevacid": ("lansoprazole",),
    "flomax": ("tamsulosin",),
    "januvia": ("sitagliptin",),
    "jardiance": ("empagliflozin",),
    "farxiga": ("dapagliflozin",),
    "lantus": ("insulin glargine",),
    "basaglar": ("insulin glargine",),
    "toujeo": ("insulin glargine",),
    "humalog": ("insulin lispro",),
    "novolog": ("insulin aspart",),
    "levemir": ("insulin detemir",),
    "tresiba": ("insulin degludec",),
    "zyloprim": ("allopurinol",),
    "deltasone": ("prednisone",),
    "oxycontin": ("oxycodone",),
    "roxicodone": ("oxycodone",),
    "dilaudid": ("hydromorphone",),
    "ultram": ("tramadol",),
    "zofran": ("ondansetron",),
    "hctz": ("hydrochlorothiazide",),
    "ntg": ("nitroglycerin",),
    "kcl": ("potassium chloride",),
    "augmentin": ("amoxicillin", "clavulanate"),
    "bactrim": ("sulfamethoxazole", "trimethoprim"),
    "septra": ("sulfamethoxazole", "trimethoprim"),
    "cotrimoxazole": ("sulfamethoxazole", "trimethoprim"),
    "percocet": ("oxycodone", "acetaminophen"),
    "norco": ("hydrocodone", "acetaminophen"),
    "vicodin": ("hydrocodone", "acetaminophen"),
    "sinemet": ("carbidopa", "levodopa"),
    "entresto": ("sacubitril", "valsartan"),
}
# Tokens kept together as one ingredient when they appear in sequence.
MULTIWORD_INGREDIENTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("insulin", "glargine"),
        ("insulin", "lispro"),
        ("insulin", "aspart"),
        ("insulin", "detemir"),
        ("insulin", "degludec"),
        ("insulin", "regular"),
        ("insulin", "nph"),
        ("insulin", "isophane"),
        ("potassium", "chloride"),
        ("calcium", "carbonate"),
        ("magnesium", "oxide"),
        ("sodium", "bicarbonate"),
        ("ferrous", "sulfate"),
        ("folic", "acid"),
        ("valproic", "acid"),
    }
)
# Brands that state a salt and release form, so "Toprol XL" equals
# "metoprolol succinate ER".
BRAND_FORMULATIONS: Final[dict[str, tuple[str | None, str | None]]] = {
    "toprol": ("succinate", "extended"),
    "lopressor": ("tartrate", None),
}


def _alias_map() -> dict[str, tuple[str, ...]]:
    aliases: dict[str, tuple[str, ...]] = {}
    for source in (_BOXED_WARNING_ALIASES, _VKA_ALIASES, _AGENT_ALIASES):
        for alias, ingredient in source.items():
            aliases[alias] = (ingredient,)
    for alias, ingredients in _CURATED_ALIASES.items():
        aliases.setdefault(alias, ingredients)
    return aliases


ALIASES: Final[dict[str, tuple[str, ...]]] = _alias_map()


def _class_map() -> dict[str, tuple[str, Severity, frozenset[str]]]:
    classes = {name: (name, severity, members) for name, severity, members in _THERAPEUTIC_CLASSES}
    classes["angiotensin_receptor_blockers"] = (
        "angiotensin_receptor_blockers",
        Severity.MODERATE,
        frozenset(_ARB_AGENTS),
    )
    return classes


# Therapeutic classes used for same-class duplication and substitution.
THERAPEUTIC_CLASSES: Final[dict[str, tuple[str, Severity, frozenset[str]]]] = _class_map()

# A small subset of ISMP high-alert medications (antithrombotics, insulin, opioids,
# sulfonylureas, oral methotrexate, digoxin, amiodarone, concentrated potassium):
# discrepancies that involve them get a higher severity hint.
HIGH_ALERT_TOKENS: Final[frozenset[str]] = frozenset(
    {
        *THERAPEUTIC_CLASSES["anticoagulants"][2],
        *THERAPEUTIC_CLASSES["opioids"][2],
        "insulin",
        "methadone",
        "buprenorphine",
        "tapentadol",
        "meperidine",
        "glipizide",
        "glyburide",
        "glimepiride",
        "methotrexate",
        "digoxin",
        "amiodarone",
    }
)
HIGH_ALERT_INGREDIENTS: Final[frozenset[str]] = frozenset({"potassium chloride"})
