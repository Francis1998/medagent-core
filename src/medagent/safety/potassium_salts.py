"""Tell a potassium supplement from a drug that is merely sold as its potassium salt.

"Losartan potassium" is losartan. FDA labels state 0.216 mEq of potassium in a 100 mg
tablet (set id 021cd76a-b093-4704-8410-5e7d01e20a54), 0.63 mEq in an amoxicillin and
clavulanate potassium tablet (00cf4429-e37c-4490-b22d-3cd796124296) and 1.43 mEq in a
500 mg penicillin V potassium tablet (3111ca84-6f8e-45ea-91a1-9cb99c63607e). Rules that
look for the word "potassium" must not count such a salt as a potassium supplement.
"""

from __future__ import annotations

import re
from typing import Final

# Oral drugs with a potassium salt form. Penicillin G potassium is left out on purpose:
# it brings 1.68 mEq of potassium per million units and is infused in many millions.
# A drug that is missing here stays flagged, which is the safer error.
_DRUGS: Final[tuple[str, ...]] = (
    "losartan",
    "azilsartan medoxomil",
    "azilsartan",
    "clavulanate",
    "penicillin v",
    "phenoxymethylpenicillin",
    "diclofenac",
    "raltegravir",
    "warfarin",
)
_GAP: Final[str] = r"[\s_-]+"
_DRUG: Final[str] = "|".join(drug.replace(" ", _GAP) for drug in _DRUGS)
# "losartan potassium chloride" is two drugs without a separator, not a salt of losartan.
_SUPPLEMENT: Final[str] = (
    rf"{_GAP}(?:chloride|citrate|gluconate|bicarbonate|phosphate|acetate|supplement)"
)
_SALT: Final[re.Pattern[str]] = re.compile(
    rf"(?<![a-z0-9])(?:"
    rf"(?P<drug>{_DRUG}){_GAP}potassium(?![a-z0-9])(?!{_SUPPLEMENT})"
    rf"|potassium{_GAP}(?P<reversed>clavulanate)(?![a-z0-9]))",
    re.IGNORECASE,
)


def without_potassium_salts(name: str) -> str:
    """Return a medication name with "potassium" removed where it only names the salt.

    A potassium supplement in the same name is kept.
    """
    return _SALT.sub(lambda match: match["drug"] or match["reversed"], name)
