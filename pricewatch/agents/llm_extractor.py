"""LLM extractor: the fallback for stores we have no adapter for.

Given raw HTML and its URL, ask a model for the structured offer. The pipeline is split so the
eval harness can cache and classify errors itself:

    build_messages()  -> (system, user, metadata)       what to send
    parse_response()  -> dict                           raw model text -> JSON object (or MalformedOutput)
    observation_from_response() -> Observation          validated, normalised result
    extract_with_llm()                                  all of the above plus the provider call
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from bs4 import BeautifulSoup

from ..models import Observation
from ..providers import Provider, complete_with_retry
from .normalizer import detect_currency, parse_money

SYSTEM = """You extract the offer from one e-commerce product page. Answer with ONE JSON object and nothing else \
(no prose, no markdown):
{"name": string|null, "price_cents": integer|null, "currency": "ISO-4217 code"|null,
 "availability": "in_stock"|"out_of_stock"|"unknown", "pack_size": integer, "compare_at_cents": integer|null}

Rules:
- price_cents is what the customer pays NOW for the item exactly as sold, in minor units: multiply by 100 for two-decimal \
currencies (1.234,56 -> 123456); zero-decimal currencies such as JPY are used as is. Read the number according to the \
page's own formatting (1.234,56 / 1,234.56 / 2 926,00 / 1,23,456 are all valid; in "99,398" the comma is a thousands separator).
- If the item is sold as a pack ("Pack of 3", "3-pack", "6 stk", "3 x"), price_cents is the price of the WHOLE pack and \
pack_size is the number of units. If the page shows both a per-unit price ("each", "per unit", "per stk") and a pack price, \
use the pack price. pack_size is 1 for single items.
- NEVER use as the price: a struck-through / "was" / "M.R.P." / "list" / "Førpris" price (that is compare_at_cents), \
a per-unit or per-kg price, an instalment or EMI per month, shipping, a deposit, or a price for a different variant than the one shown.
- If the page shows a price both with and without sales tax / VAT / "mva" / GST, use the tax-INCLUSIVE price. If it shows only one, use that one.
- A coupon / promo-code price ("₹29,454 effective after coupon") is not the price: use the listed price. A "From X" or "X – Y" listing means the starting price X.
- If several prices could be the current price, prefer the one labelled "Deal", "Sale", "Now", "Pris", "Price" or the largest type in the main buy box. If there is no price at all on the page, price_cents is null. Never invent a number.
- currency: the ISO code of the price. Use the symbol, an explicit code, the page language and the domain: "kr" is NOK on \
Norwegian pages (lang nb/no, mva, Varenr), SEK on Swedish (moms), DKK on Danish; ₹ is INR; "$" is USD unless the page says \
CAD/AUD/etc.
- availability: "out_of_stock" for sold out / utsolgt / currently unavailable / ausverkauft / agotado / épuisé, i.e. it cannot be ordered. "in_stock" when it can be ordered now (på lager, in stock, only N left, ships in..., and also special-order or back-order items you can still order with a delivery estimate). If a price is shown and nothing on the page says the item is unavailable, answer "in_stock". Use "unknown" only when the page has no offer at all.
- A "STRUCTURED DATA" section may precede the page text; it is machine-readable markup from the same page and usually reliable, \
but still obey the rules above."""

_PRICE_HINT = re.compile(r"(?i)(\d[\d\s.,]*\d|\d)\s*(?:€|\$|£|₹|kr\b|[A-Z]{3}\b)|(?:€|\$|£|₹|kr\b|[A-Z]{3}\b)\s*\d|price|pris|mrp|stock|lager|pack|sold|utsolgt|available")
_META_PRICE = re.compile(r"(?i)price|currency|availability")
# "kr" is ambiguous; the page language breaks the tie when we have to guess a currency ourselves.
_KRONE_BY_LANG = {"nb": "NOK", "no": "NOK", "nn": "NOK", "sv": "SEK", "da": "DKK"}


class MalformedOutput(ValueError):
    """The model's reply was not a JSON object."""


# --------------------------------------------------------------------------- prompt side
def structured_hints(soup: BeautifulSoup, limit: int = 3000) -> str:
    """JSON-LD blocks and price/availability meta tags: cheap, high-precision signals."""
    parts: list[str] = []
    for tag in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        txt = (tag.string or tag.get_text() or "").strip()
        if txt and re.search(r'"(?:offers?|price|priceCurrency|availability)"', txt):
            parts.append(re.sub(r"\s+", " ", txt)[:1500])
    for m in soup.find_all("meta"):
        key = m.get("property") or m.get("name") or m.get("itemprop") or ""
        if _META_PRICE.search(key) and m.get("content"):
            parts.append(f"{key} = {m['content']}")
    for el in soup.find_all(attrs={"itemprop": re.compile(r"^(price|priceCurrency|availability)$")}):
        val = el.get("content") or el.get_text(strip=True)
        if val:
            parts.append(f"itemprop {el['itemprop']} = {val}")
    return "\n".join(parts)[:limit]


def clean_html(html: str, limit: int = 12000) -> str:
    """Visible text with scripts/styles removed. Over the limit we keep the top of the page (title,
    buy box) in full, then only the later lines that look price- or stock-related, so a long page
    cannot push the price out of the window."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in soup.get_text("\n").splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    if len(text) <= limit:
        return text
    head_len = limit * 2 // 3
    head = text[:head_len]
    budget = limit - head_len
    kept: list[str] = []
    for ln in text[head_len:].splitlines():
        if _PRICE_HINT.search(ln) and budget > 0:
            kept.append(ln[:300])
            budget -= len(ln[:300]) + 1
    return head + "\n[...]\n" + "\n".join(kept)


def build_messages(store: str, url: str, html: str) -> tuple[str, str, dict]:
    soup = BeautifulSoup(html, "html.parser")
    lang = (soup.html.get("lang") if soup.html else None) or "unknown"
    title = soup.title.get_text(strip=True) if soup.title else ""
    hints = structured_hints(soup)
    user = f"URL: {url}\nPage language: {lang}\nTitle: {title}\n"
    if hints:
        user += f"\nSTRUCTURED DATA:\n{hints}\n"
    user += f"\nPAGE TEXT:\n{clean_html(html)}"
    return SYSTEM, user, {"source_url": url, "store": store}


# --------------------------------------------------------------------------- reply side
def parse_response(raw: str) -> dict:
    """Pull the JSON object out of a model reply, tolerating code fences and surrounding prose."""
    if not isinstance(raw, str) or not raw.strip():
        raise MalformedOutput("empty reply")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise MalformedOutput(f"no JSON object in reply: {raw[:80]!r}") from None
        try:
            data = json.loads(text[start:end + 1])
        except ValueError as e:
            raise MalformedOutput(f"invalid JSON: {e}") from None
    if not isinstance(data, dict):
        raise MalformedOutput(f"expected a JSON object, got {type(data).__name__}")
    return data


def _cents(v: Any) -> tuple[Optional[int], Optional[str]]:
    """Coerce a model-supplied money amount in minor units; (value, problem)."""
    if v is None or v == "":
        return None, None
    if isinstance(v, bool):
        return None, f"bad amount {v!r}"
    if isinstance(v, (int, float)):
        return (int(round(v)), None) if v >= 0 and v == v else (None, f"bad amount {v!r}")
    if isinstance(v, str) and re.fullmatch(r"\s*\d+(\.0+)?\s*", v):
        return int(float(v)), None
    return None, f"bad amount {v!r}"


def observation_from_response(data: dict, store: str, url: str, page_text: str = "") -> Observation:
    """Validate and normalise a parsed reply. Field-level problems degrade that field to
    null/unknown and are recorded in `notes`; they do not discard the other fields."""
    notes: list[str] = []
    price, problem = _cents(data.get("price_cents"))
    if problem:
        notes.append(f"price_cents: {problem}")
    compare, problem = _cents(data.get("compare_at_cents"))
    if problem:
        notes.append(f"compare_at_cents: {problem}")
    if price is not None and price == 0:
        price = None
        notes.append("price_cents was 0")

    cur = data.get("currency")
    cur = cur.strip().upper() if isinstance(cur, str) else ""
    if not re.fullmatch(r"[A-Z]{3}", cur):
        lang = re.search(r"Page language: ([A-Za-z]+)", page_text)
        guess = detect_currency(page_text, _KRONE_BY_LANG.get(lang.group(1).lower()) if lang else None) if page_text else None
        if cur:
            notes.append(f"invalid currency {cur!r}")
        cur = guess or ""
        if guess:
            notes.append(f"currency inferred from page: {guess}")

    avail = data.get("availability")
    avail = avail if avail in ("in_stock", "out_of_stock", "unknown") else "unknown"

    pack = data.get("pack_size")
    try:
        pack = int(pack)
        if pack < 1:
            raise ValueError
    except (TypeError, ValueError):
        pack = 1
        if data.get("pack_size") not in (None, 1):
            notes.append(f"bad pack_size {data.get('pack_size')!r}")

    name = data.get("name")
    return Observation(
        store=store, product_id=url.rstrip("/").split("/")[-1], url=url,
        name=name.strip() if isinstance(name, str) else "",
        price_cents=price, currency=cur, compare_at_cents=compare, availability=avail,
        pack_size=pack, source="llm", notes=notes,
    )


def extract_with_llm(provider: Provider, store: str, url: str, html: str, timeout: float = 30.0) -> Observation:
    system, user, meta = build_messages(store, url, html)
    raw = complete_with_retry(provider, system, user, meta, timeout)
    return observation_from_response(parse_response(raw), store, url, user)
