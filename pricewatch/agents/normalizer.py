"""Normalizer agent: turns whatever a page printed into (minor units, ISO currency).

Storefronts print money in a dozen ways. Everything downstream (history, alerts, the
dashboard) assumes `price_cents` is an int in the store's currency. This is the only place
that should know about currency symbols and locale formatting.
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

SYMBOLS = {
    "$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "Rs": "INR", "kr": "SEK", "¥": "JPY", "CHF": "CHF",
}
CODES = {"USD", "EUR", "GBP", "INR", "SEK", "NOK", "DKK", "JPY", "CHF", "CAD", "AUD"}
# "kr" is shared by the Scandinavian currencies; a caller-supplied default disambiguates it.
KRONE = {"SEK", "NOK", "DKK"}

# Characters that can group digits inside one printed number: regular, no-break, narrow
# no-break and thin spaces, plus the Swiss apostrophe.
_GROUP_CHARS = "    '"
_NUMBER = re.compile(
    rf"\d+(?:[{_GROUP_CHARS}]\d{{3}}(?!\d))*"   # integer part, optionally space/apostrophe grouped
    r"(?:[.,]\d+)*"                              # any dot/comma separated groups
)


def detect_currency(text: str, default: Optional[str] = None) -> Optional[str]:
    t = text.strip()
    for code in CODES:
        if re.search(rf"\b{code}\b", t):
            return code
    for sym, code in sorted(SYMBOLS.items(), key=lambda kv: -len(kv[0])):
        if sym in t:
            if code == "SEK" and default in KRONE:
                return default
            return code
    return default


def _to_decimal(token: str) -> Decimal:
    """Resolve a printed number such as '1.393,62', '1,299.00', '2 926,00' or '1,23,456' to a Decimal.

    The decimal separator is inferred from the shape of the number, not from a locale flag:
    - both '.' and ',' present: the one that appears last is the decimal separator;
    - one kind repeated ('1,23,456', '1.234.567'): thousands separator;
    - one kind once: exactly three digits after it means thousands ('99,398', '1.299'),
      anything else means decimals ('720,92', '5.5'). Money is printed with at most two
      decimals, so three digits after a lone separator is never a fraction.
    """
    for ch in _GROUP_CHARS:
        token = token.replace(ch, "")
    seps = [c for c in token if c in ".,"]
    if not seps:
        return Decimal(token)
    if len(set(seps)) == 2:
        dec: Optional[str] = seps[-1]
    elif len(seps) > 1:
        dec = None
    else:
        before, after = token.split(seps[0])
        dec = None if len(after) == 3 and before != "0" else seps[0]
    if dec is None:
        return Decimal(re.sub(r"[.,]", "", token))
    whole, _, frac = token.rpartition(dec)
    return Decimal(re.sub(r"[.,]", "", whole) + "." + frac)


def parse_money(text: str, default_currency: Optional[str] = None) -> tuple[Optional[int], Optional[str]]:
    """Parse a printed price like "$1,299.00" or "1.299,00 €" into (129900, "USD").

    Returns (None, currency) when no number is present. Only the first number in `text` is used,
    so callers should pass the text of a single price element.
    """
    if text is None:
        return None, default_currency
    currency = detect_currency(text, default_currency)
    m = _NUMBER.search(text)
    if not m:
        return None, currency
    amount = _to_decimal(m.group(0))
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP)), currency


def unit_price(price_cents: Optional[int], pack_size: int) -> Optional[int]:
    if price_cents is None or pack_size <= 1:
        return None
    return int(round(price_cents / pack_size))
