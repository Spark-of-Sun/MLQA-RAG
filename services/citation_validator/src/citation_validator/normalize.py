"""V5 critical-token normalizer (blueprint 11.6, R-47.5, Property 25).

A critical token is a number, a date, an amount, a dosage or measure with its unit, or a statute or section
reference. Each is reduced to a canonical form so that equivalent spellings compare equal:

  thousands separators   1,250  1 250 (no-break or thin space)  1250                -> 1250
  decimals               1.50  1.5                                                  -> 1.5
  units                  500 mg  500mg  0.5 g  500 milligrams                        -> 500 mg (mass in mg)
                         5 mL  0.005 l                                               -> 5 ml (volume in ml)
                         5%  5 percent  5 per cent                                   -> 5 %
                         $1,250  USD 1,250  1,250 dollars                            -> 1250 usd
  dates                  5 March 2024  March 5, 2024  Mar. 5th, 2024  2024-03-05     -> 2024-03-05
                         03/05/2024 (ambiguous day/month: both readings kept)        -> 2024-03-05 | 2024-05-03
                         March 2024                                                  -> 2024-03
  references             § 2.3(b)  Section 2.3(b)  s. 2.3(b)  clause 2.3(b)          -> ref 2.3(b)

A sentence passes V5 when every critical token in it is present in the cited text (the cited chunks plus their
section labels). A unit-bearing value also matches the same bare value in the cited text (tables often carry the
unit in a column header), but never the same value with a different unit: "500 g" does not match "500 mg".
Number words ("thirty") are not normalized; a sentence that writes them carries no numeric token.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ],
        start=1,
    )
    for m in names
}
_MONTH = r"(?P<{name}>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(?P<{name}>[0-3]?\d)(?:st|nd|rd|th)?"
_YEAR = r"(?P<{name}>(?:1[89]|2\d)\d\d)"

_DATE_PATTERNS = [
    re.compile(r"\b" + _YEAR.format(name="y") + r"-(?P<m>[01]?\d)-(?P<d>[0-3]?\d)\b"),
    re.compile(
        r"\b"
        + _DAY.format(name="d")
        + r"\s+(?:of\s+)?"
        + _MONTH.format(name="mon")
        + r",?\s+"
        + _YEAR.format(name="y")
        + r"\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b"
        + _MONTH.format(name="mon")
        + r"\s+"
        + _DAY.format(name="d")
        + r",?\s+"
        + _YEAR.format(name="y")
        + r"\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?P<a>[0-3]?\d)[/.](?P<b>[0-3]?\d)[/.]" + _YEAR.format(name="y") + r"\b"),
    re.compile(
        r"\b" + _MONTH.format(name="mon") + r",?\s+" + _YEAR.format(name="y") + r"\b", re.IGNORECASE
    ),
]

_REF = re.compile(
    r"(?:§+|\bsections?\b|\bsecs?\.|\bclauses?\b|\barticles?\b|\bart\.|\bparagraphs?\b|\bpara\.|\brules?\b)"
    r"\s*(?P<ref>\d+(?:\.\d+)*[a-z]?(?:\([a-z0-9]+\))*)",
    re.IGNORECASE,
)
_SEP = "[,\u00a0\u202f\u2009]"  # comma, no-break space, narrow no-break space, thin space
_NUM = rf"\d{{1,3}}(?:{_SEP}\d{{3}})+(?:\.\d+)?(?!\d)|\d+(?:\.\d+)+|\d+"
_ANY_NUM = re.compile(rf"(?<![\w.])(?:{_NUM})")
_CURRENCY_PREFIX = {
    "$": "usd",
    "us$": "usd",
    "usd": "usd",
    "€": "eur",
    "eur": "eur",
    "£": "gbp",
    "gbp": "gbp",
}
_CURRENCY_WORD = {"dollars": "usd", "dollar": "usd", "euros": "eur", "euro": "eur", "pounds": "gbp"}
# unit -> (canonical unit, factor to the canonical unit)
_UNITS: dict[str, tuple[str, Decimal]] = {
    "kg": ("mg", Decimal(1_000_000)),
    "kilograms": ("mg", Decimal(1_000_000)),
    "g": ("mg", Decimal(1000)),
    "gram": ("mg", Decimal(1000)),
    "grams": ("mg", Decimal(1000)),
    "mg": ("mg", Decimal(1)),
    "milligram": ("mg", Decimal(1)),
    "milligrams": ("mg", Decimal(1)),
    "mcg": ("mg", Decimal("0.001")),
    "µg": ("mg", Decimal("0.001")),
    "μg": ("mg", Decimal("0.001")),
    "ug": ("mg", Decimal("0.001")),
    "microgram": ("mg", Decimal("0.001")),
    "micrograms": ("mg", Decimal("0.001")),
    "ng": ("mg", Decimal("0.000001")),
    "l": ("ml", Decimal(1000)),
    "litre": ("ml", Decimal(1000)),
    "liter": ("ml", Decimal(1000)),
    "litres": ("ml", Decimal(1000)),
    "liters": ("ml", Decimal(1000)),
    "dl": ("ml", Decimal(100)),
    "ml": ("ml", Decimal(1)),
    "millilitre": ("ml", Decimal(1)),
    "milliliter": ("ml", Decimal(1)),
    "millilitres": ("ml", Decimal(1)),
    "milliliters": ("ml", Decimal(1)),
    "µl": ("ml", Decimal("0.001")),
    "μl": ("ml", Decimal("0.001")),
    "%": ("%", Decimal(1)),
    "percent": ("%", Decimal(1)),
    "per cent": ("%", Decimal(1)),
    "iu": ("iu", Decimal(1)),
    "units": ("iu", Decimal(1)),
    "mmhg": ("mmhg", Decimal(1)),
    "mmol/l": ("mmol/l", Decimal(1)),
    "mg/dl": ("mg/dl", Decimal(1)),
    "mg/ml": ("mg/ml", Decimal(1)),
    "mg/kg": ("mg/kg", Decimal(1)),
}
_UNIT_RE = "|".join(re.escape(u) for u in sorted(_UNITS, key=len, reverse=True))
_CUR_PREFIX_RE = "|".join(re.escape(c) for c in sorted(_CURRENCY_PREFIX, key=len, reverse=True))
_CUR_WORD_RE = "|".join(sorted(_CURRENCY_WORD, key=len, reverse=True))
_QUANTITY = re.compile(
    rf"(?:(?P<cur>{_CUR_PREFIX_RE})\s?)?(?<![\w.])(?P<num>{_NUM})"
    rf"(?:\s?(?P<unit>{_UNIT_RE})(?![\w/])|\s(?P<curword>{_CUR_WORD_RE})\b)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Token:
    kind: str  # "num", "date", "ref"
    value: str
    unit: str = ""
    shown: str = ""  # as written, for the failure reason

    @property
    def key(self) -> tuple[str, str, str]:
        return self.kind, self.value, self.unit


def _canonical_number(raw: str) -> str:
    value = re.sub(_SEP, "", raw)
    if value.count(".") > 1:
        return value  # a section-style number such as 4.1.2
    try:
        d = Decimal(value)
    except InvalidOperation:
        return value
    return _fmt(d)


def _fmt(d: Decimal) -> str:
    text = format(d.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _valid_date(y: int, m: int, d: int) -> bool:
    return 1 <= m <= 12 and 1 <= d <= 31


def _dates(text: str) -> tuple[list[Token], list[tuple[int, int]]]:
    tokens: list[Token] = []
    taken: list[tuple[int, int]] = []
    for i, pattern in enumerate(_DATE_PATTERNS):
        for m in pattern.finditer(text):
            if any(s < m.end() and m.start() < e for s, e in taken):
                continue
            g = m.groupdict()
            y = int(g["y"])
            if i == 3:  # numeric a/b/yyyy: day-first and month-first readings
                a, b = int(g["a"]), int(g["b"])
                readings = sorted({(y, a, b), (y, b, a)})
                values = [
                    f"{yy:04d}-{mm:02d}-{dd:02d}"
                    for yy, mm, dd in readings
                    if _valid_date(yy, mm, dd)
                ]
            elif i == 4:
                values = [f"{y:04d}-{_MONTHS[g['mon'].lower()]:02d}"]
            else:
                month = int(g["m"]) if g.get("m") else _MONTHS[g["mon"].lower()]
                day = int(g["d"])
                values = [f"{y:04d}-{month:02d}-{day:02d}"] if _valid_date(y, month, day) else []
            if not values:
                continue
            taken.append((m.start(), m.end()))
            tokens.append(Token("date", "|".join(values), shown=m.group(0)))
    return tokens, taken


def critical_tokens(text: str) -> list[Token]:
    """Critical tokens of `text` in order of appearance (dates, then references, then quantities)."""
    text = text.replace("\u2212", "-")
    tokens, taken = _dates(text)
    for m in _REF.finditer(text):
        if any(s < m.end() and m.start() < e for s, e in taken):
            continue
        taken.append((m.start("ref"), m.end("ref")))
        tokens.append(Token("ref", m.group("ref").lower(), shown=m.group(0)))
    for m in _QUANTITY.finditer(text):
        if any(s < m.end("num") and m.start("num") < e for s, e in taken):
            continue
        value = _canonical_number(m.group("num"))
        unit = ""
        if m.group("cur"):
            unit = _CURRENCY_PREFIX[m.group("cur").lower()]
        elif m.group("curword"):
            unit = _CURRENCY_WORD[m.group("curword").lower()]
        elif m.group("unit"):
            canonical, factor = _UNITS[m.group("unit").lower()]
            unit = canonical
            if factor != 1 and value.count(".") <= 1:
                value = _fmt(Decimal(value) * factor)
        tokens.append(Token("num", value, unit, shown=m.group(0).strip()))
    return tokens


def _date_matches(a: Token, refs: list[Token]) -> bool:
    """Same date under some reading; a month-year in the sentence also matches a full date in that month."""
    mine = a.value.split("|")
    theirs = [v for r in refs if r.kind == "date" for v in r.value.split("|")]
    return any(t == m or t.startswith(m + "-") for m in mine for t in theirs)


def _mentions(value: str, text: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(value)}(?!\w)", text) is not None


def missing_tokens(sentence: str, reference: str) -> list[str]:
    """Critical tokens of `sentence` absent from `reference`, as written in the sentence (empty: V5 passes)."""
    ref_tokens = critical_tokens(reference)
    keys = {t.key for t in ref_tokens}
    bare = {t.value for t in ref_tokens if t.kind == "num" and not t.unit}
    refs = {t.value for t in ref_tokens if t.kind == "ref"}
    # Every number as written anywhere in the reference, including inside dates, references and before a unit
    # conversion, so a bare "2024" or "0.5" in the sentence still finds its source.
    nums = {_canonical_number(n) for n in _ANY_NUM.findall(reference)} | {
        t.value for t in ref_tokens if t.kind == "num"
    }
    lowered = reference.lower()
    missing: list[str] = []
    for t in critical_tokens(sentence):
        if t.kind == "date":
            ok = _date_matches(t, ref_tokens)
        elif t.kind == "ref":
            # A reference also matches the same number in a heading or section label of the cited text.
            ok = t.value in refs or t.value in nums or _mentions(t.value, lowered)
        elif t.unit:
            ok = t.key in keys or t.value in bare
        else:
            ok = t.value in nums
        if not ok and t.shown not in missing:
            missing.append(t.shown)
    return missing
