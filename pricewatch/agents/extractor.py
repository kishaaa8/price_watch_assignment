"""Extractor agent: one adapter per storefront turns a fetched page into an Observation.

Adapters receive the raw HTML (already fetched by the Client) and the URL. They must not do
their own networking except through the Client they are given, so throttling and cookies
stay in one place.

Adapters are registered by name; `stores.yaml` maps each store to an adapter.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from ..http import Client, parse_retry_after
from ..models import Observation
from .normalizer import parse_money, unit_price

ADAPTERS: dict[str, Callable[[Client, str, str, str], Observation]] = {}


def adapter(name: str):
    def deco(fn):
        ADAPTERS[name] = fn
        return fn
    return deco


def _pid_from_url(url: str) -> str:
    return urlparse(url).path.rstrip("/").split("/")[-1]


# --------------------------------------------------------------------------- level 1
@adapter("corner")
def extract_corner(client: Client, store: str, url: str, html: str) -> Observation:
    soup = BeautifulSoup(html, "html.parser")
    ld = soup.find("script", type="application/ld+json")
    data = json.loads(ld.string) if ld and ld.string else {}
    offer = data.get("offers", {})
    price_cents, currency = parse_money(str(offer.get("price", "")), offer.get("priceCurrency"))
    was = soup.find("s")
    compare, _ = parse_money(was.get_text(), currency) if was else (None, None)
    return Observation(
        store=store, product_id=data.get("sku") or _pid_from_url(url), url=url,
        name=data.get("name") or soup.h1.get_text(strip=True),
        price_cents=price_cents, currency=currency or "USD", compare_at_cents=compare,
        availability="in_stock" if "InStock" in str(offer.get("availability", "")) else "out_of_stock",
    )


# --------------------------------------------------------------------------- level 2
@adapter("maple")
def extract_maple(client: Client, store: str, url: str, html: str) -> Observation:
    soup = BeautifulSoup(html, "html.parser")
    notes: list[str] = []
    title = soup.select_one(".product__title")
    name = title.get_text(strip=True) if title else ""

    # The price block holds up to two `.price` spans: `--compare` (the struck-through "was"
    # price, sometimes absent) and `--sale` (the price actually charged). Select by role, never
    # by position: the compare span comes first in the markup.
    price_el = soup.select_one(".price--sale")
    if price_el is None:  # fall back to any price span that is not the struck-through one
        price_el = next((p for p in soup.select(".price .price") if "price--compare" not in p.get("class", [])), None)
    price_cents, currency = (None, None)
    if price_el is not None:
        price_cents, currency = parse_money(price_el.get_text(" ", strip=True), "EUR")

    # The page also lists every variant as "<title> — <price>" with the shown one `selected`.
    # It should agree with the price block; if it doesn't, trust the selected variant.
    selected = soup.select_one("select[name=variant] option[selected]")
    if selected is not None:
        sel_cents, _ = parse_money(selected.get_text().rpartition("—")[2], currency or "EUR")
        if sel_cents is not None and sel_cents != price_cents:
            notes.append(f"price block {price_cents} disagrees with selected variant {sel_cents}")
            price_cents = sel_cents

    compare_el = soup.select_one(".price--compare")
    compare, _ = parse_money(compare_el.get_text(" ", strip=True), currency) if compare_el else (None, None)

    # Availability is stated in the muted line under the price ("Sold out · prices shown in EUR").
    status_el = soup.select_one("p.muted")
    status = status_el.get_text(" ", strip=True).lower() if status_el else ""
    avail = "out_of_stock" if "sold out" in status else "in_stock" if "in stock" in status else "unknown"
    if price_cents is None:
        notes.append("no price found")
    return Observation(
        store=store, product_id=_pid_from_url(url), url=url, name=name,
        price_cents=price_cents, currency=currency or "EUR", compare_at_cents=compare, availability=avail,
        notes=notes,
    )


# --------------------------------------------------------------------------- level 3
# Zon's class names AND the tags used to draw a price change between deployments, so nothing here uses
# them. A price is recognised by its parts: a symbol, a whole number, an optional "." element, and a
# two-digit fraction, as the children of one element:
#     <el><span>$</span><span>1,539</span><sup>59</sup></el>
#     <el><span>$</span><span>1,539</span><span>.</span><span>59</span></el>
_PACK_LABEL = re.compile(r"pack\s+of\s+(\d+)", re.I)


def _money_runs(soup: BeautifulSoup):
    """Yield (container, symbol, whole, fraction, text_before, text_after) for every price drawn in pieces.

    The pieces may be wrapped in their own element or sit loose beside a label ("Pack of 4: " $ 324 . 65),
    so we look for a run of consecutive child tags anywhere inside each element.
    """
    for el in soup.find_all(True):
        nodes = list(el.children)
        tags = [(i, n) for i, n in enumerate(nodes) if isinstance(n, Tag)]
        for j in range(len(tags)):
            symbol = tags[j][1].get_text(strip=True)
            if not re.fullmatch(r"[^\d\s.,]{1,3}", symbol):  # a currency symbol: short, no digits
                continue
            for width in (3, 4):  # symbol+whole+fraction, or symbol+whole+separator+fraction
                seg = tags[j:j + width]
                if len(seg) < width:
                    continue
                texts = [t.get_text(strip=True) for _, t in seg]
                if not re.fullmatch(r"\d[\d.,\s]*", texts[1]):
                    continue
                if width == 3 and re.fullmatch(r"\d{2}", texts[2]):
                    frac = texts[2]
                elif width == 4 and texts[2] in (".", ",") and re.fullmatch(r"\d{2}", texts[3]):
                    frac = texts[3]
                else:
                    continue
                first, last = seg[0][0], seg[-1][0]
                text = lambda ns: " ".join(n.get_text() if isinstance(n, Tag) else str(n) for n in ns)
                yield el, symbol, texts[1], frac, text(nodes[:first]), text(nodes[last + 1:])
                break


def _zon_money(soup: BeautifulSoup) -> list[dict]:
    """Every price-shaped element on the page, with the context needed to tell them apart."""
    found = []
    for el, symbol, whole, frac, prev, nxt in _money_runs(soup):
        cents, currency = parse_money(f"{symbol}{whole}.{frac}")
        if cents is None:
            continue
        # `prev` / `nxt` are the text around the price: "Pack of 12: " / "/ count" / "from Some Seller".
        # The "Other sellers" block (a section with its own heading, listing "from <seller>") is not the price.
        other = any(a.find(["h2", "h3", "h4"], recursive=False) for a in [el, *el.parents] if a.name not in ("body", "html", "[document]"))             or re.match(r"\s*from\b", nxt, re.I)
        pack = _PACK_LABEL.search(prev)
        found.append({"cents": cents, "currency": currency, "other": bool(other),
                      "unit": bool(re.match(r"\s*/", nxt)), "pack_n": int(pack.group(1)) if pack else None})
    return found


@adapter("zon")
def extract_zon(client: Client, store: str, url: str, html: str, _depth: int = 0) -> Observation:
    pid = _pid_from_url(url)
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    h1 = soup.find("h1")
    title = h1.get_text(strip=True) if h1 else ""
    name = re.sub(r"\s*\(Pack of \d+\)", "", title)

    def result(price=None, pack=1, unit=None, compare=None, avail="unknown", notes=None, currency="USD"):
        return Observation(store=store, product_id=pid, url=url, name=name, price_cents=price, currency=currency,
                           compare_at_cents=compare, availability=avail, pack_size=pack,
                           unit_price_cents=unit if unit is not None else unit_price(price, pack), notes=notes or [])

    if "Are you a human" in html:
        return result(notes=["robot check page"])

    prices = [m for m in _zon_money(soup) if not m["other"]]
    avail = ("out_of_stock" if re.search(r"currently unavailable|out of stock|sold out", text, re.I)
             else "in_stock" if re.search(r"in stock|only \d+ left", text, re.I) else "unknown")

    if not prices:
        variants = [a["href"] for a in soup.select('a[href^="?variant="], a[href*="?variant="]')]
        if variants and _depth == 0:
            # "Select a colour to see price": choose the first listed variant, which is the one the
            # index card quotes. The variant page has the same shape as a plain product page.
            vurl = urljoin(url, variants[0])
            o = extract_zon(client, store, vurl, client.get(vurl, headers={"Referer": url}).text, _depth=1)
            o.url, o.product_id = url, pid
            o.notes.append(f"price is for the first variant ({variants[0]})")
            return o
        if "see price in cart" in text.lower() and _depth == 0:
            # Zon hides prices from sessions it has flagged as automated. Start a fresh browser
            # profile (cookies and asset cache cleared; loading the page's assets happens in Client)
            # and ask once more.
            client.reset_session()
            again = client.get(url, headers={"Referer": url.rsplit("/dp/", 1)[0] + "/"}).text
            o = extract_zon(client, store, url, again, _depth=1)
            o.notes.append("recovered from a hidden-price (bot-check) response")
            return o
        why = "bot check: prices hidden" if "see price in cart" in text.lower() else "no price shown"
        return result(avail="out_of_stock" if avail == "out_of_stock" else avail, notes=[why])

    pack_price = next((m for m in prices if m["pack_n"]), None)
    plain = next((m for m in prices if not m["unit"] and not m["pack_n"]), None)
    unit_el = next((m for m in prices if m["unit"]), None)
    chosen = pack_price or plain
    if chosen is None:  # only a per-unit price was shown: scale it by the pack size from the title
        m = _PACK_LABEL.search(title)
        n = int(m.group(1)) if m else 1
        chosen = {"cents": unit_el["cents"] * n, "currency": unit_el["currency"], "pack_n": n}
    m = _PACK_LABEL.search(title)
    pack = chosen.get("pack_n") or (int(m.group(1)) if m else 1)
    was = soup.find(["s", "del"])
    compare = parse_money(was.get_text(), "USD")[0] if was else None
    return result(price=chosen["cents"], pack=pack, unit=unit_el["cents"] if unit_el else None, compare=compare,
                  avail=avail if avail != "unknown" else "in_stock", currency=chosen["currency"] or "USD")


# --------------------------------------------------------------------------- levels 4-5
def _window_state(html: str) -> Optional[dict]:
    """The JSON object a page assigns to `window.__STATE__`, which its own script renders into the DOM.

    The visible text is a placeholder ("Loading…", "—"); the data a browser ends up showing is here.
    """
    m = re.search(r"window\.__STATE__\s*=\s*", html)
    if not m:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html[m.end():])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


_STOCK = {"IN_STOCK": "in_stock", "OUT_OF_STOCK": "out_of_stock"}


@adapter("shield")
def extract_shield(client: Client, store: str, url: str, html: str) -> Observation:
    # The "checking your browser" interstitial is solved inside Client, so `html` is the real page.
    # The price is not in the text (it is rendered by script); it is in the embedded state.
    pid = _pid_from_url(url)
    state = _window_state(html) or {}
    product = state.get("product") or {}
    offer = product.get("offer") or {}
    title = product.get("title") or ""
    if not offer:
        why = "interstitial not passed" if "data-s=" in html else "no embedded price state"
        return Observation(store=store, product_id=pid, url=url, name=title, price_cents=None, currency="GBP", notes=[why])
    price = offer.get("amount")
    m = re.search(r"pack of (\d+)", title, re.I)
    pack = int(m.group(1)) if m else 1
    return Observation(
        store=store, product_id=product.get("id") or pid, url=url, name=re.sub(r"\s*\(Pack of \d+\)", "", title),
        price_cents=int(price) if isinstance(price, (int, float)) else None, currency=offer.get("currency") or "GBP",
        compare_at_cents=int(offer["was"]) if isinstance(offer.get("was"), (int, float)) else None,
        availability=_STOCK.get(str(offer.get("stock")).upper(), "unknown"), pack_size=pack,
        unit_price_cents=unit_price(int(price), pack) if isinstance(price, (int, float)) else None,
        notes=[] if isinstance(price, (int, float)) else ["no price in offer"],
    )


# Flux is a single-page app: the HTML has no price. The page's own script (bundle.js) signs a request
# and asks a GraphQL API. We read the recipe from the served script rather than hard-coding it, then
# make the same call.
_flux_lock = threading.Lock()


def parse_flux_bundle(js: str) -> dict:
    """Pull the request recipe out of the app script: secret, separator, hash, header names, endpoint, query."""
    secret = ""
    for m in re.finditer(r"(\w+)\s*=\s*\[((?:\s*\"[^\"]*\"\s*,?)+)\s*\]", js):
        if re.search(rf"\b{re.escape(m.group(1))}\.join\(", js):
            secret = "".join(json.loads("[" + m.group(2).rstrip(", ") + "]"))
            break
    code = re.search(r"fromCharCode\(\s*(\d+)\s*\)", js)
    sl = re.search(r"\.slice\(\s*0\s*,\s*(\w+)\s*\)", js)
    length = 32
    if sl:
        length = int(sl.group(1)) if sl.group(1).isdigit() else int(
            (re.search(rf"\b{re.escape(sl.group(1))}\s*=\s*(\d+)", js) or [0, 32])[1])
    algo = re.search(r"\"SHA-\"\s*\+\s*\"(\d+)\"", js) or re.search(r"SHA-(\d+)", js)
    q = re.search(r"query:\s*(\"(?:[^\"\\]|\\.)*\")", js)
    fetch = re.search(r"fetch\(\s*[\"']([^\"']+)[\"']", js)
    sig = re.search(r"[\"'](x-[\w-]*sig[\w-]*)[\"']", js)
    build = re.search(r"[\"'](x-[\w-]*build[\w-]*)[\"']", js)
    meta = re.search(r"meta\[name=[\"']([^\"']+)[\"']\]", js)
    return {
        "secret": secret, "sep": chr(int(code.group(1))) if code else "/", "length": length,
        "algo": "sha" + (algo.group(1) if algo else "256"), "endpoint": fetch.group(1) if fetch else None,
        "query": json.loads(q.group(1)) if q else None, "sig_header": sig.group(1) if sig else "x-flux-sig",
        "build_header": build.group(1) if build else "x-flux-build", "meta": meta.group(1) if meta else "flux-build",
    }


def _flux_recipe(client: Client, page_url: str, soup: BeautifulSoup) -> Optional[dict]:
    tag = soup.find("script", src=True)
    if tag is None:
        return None
    bundle = urljoin(page_url, tag["src"])
    with _flux_lock:  # one parse per client and bundle, even when many threads start together
        cache = client.__dict__.setdefault("_flux_recipes", {})
        if bundle not in cache:
            cache[bundle] = parse_flux_bundle(client.get(bundle, headers={"Referer": page_url}).text)
        return cache[bundle]


def _flux_amount_cents(offer: dict) -> Optional[int]:
    """`unit: "major"` means amount is in major units ("1287.93" dollars); anything else is minor units (cents)."""
    amount = offer.get("amount")
    if amount is None or isinstance(amount, bool):
        return None
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        return None
    if str(offer.get("unit")).lower() == "major":
        value *= 100
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


@adapter("flux")
def extract_flux(client: Client, store: str, url: str, html: str) -> Observation:
    soup = BeautifulSoup(html, "html.parser")
    holder = soup.find(attrs={"data-sku": True})  # its position in the page varies; the attribute does not
    sku = holder["data-sku"] if holder else _pid_from_url(url)

    def fail(why: str) -> Observation:
        return Observation(store=store, product_id=sku, url=url, name="", price_cents=None, currency="USD", notes=[why])

    recipe = _flux_recipe(client, url, soup)
    if not recipe or not recipe["secret"] or not recipe["endpoint"] or not recipe["query"]:
        return fail("could not read the API recipe from the page script")
    meta = soup.find("meta", attrs={"name": recipe["meta"]})
    digest = hashlib.new(recipe["algo"], (recipe["secret"] + recipe["sep"] + sku).encode()).hexdigest()[: recipe["length"]]
    headers = {recipe["sig_header"]: digest, "Referer": url}
    if meta is not None:
        headers[recipe["build_header"]] = meta.get("content", "")
    endpoint = urljoin(url, recipe["endpoint"])

    product, last = None, "no response"
    for attempt in range(6):  # the API is intentionally flaky: back off and ask again
        r = client.post(endpoint, json={"query": recipe["query"], "variables": {"sku": sku}}, headers=headers)
        last = f"HTTP {r.status_code}"
        if r.status_code == 200:
            try:
                product = (r.json().get("data") or {}).get("product")
            except ValueError:
                product = None
            if product:
                break
            last = "empty product in reply"
        elif r.status_code not in (429, 500, 502, 503, 504):
            break
        time.sleep(min(parse_retry_after(r.headers.get("Retry-After")) or 1.0 * (attempt + 1), 15.0))
    if not product or not product.get("offer"):
        return fail(f"API gave no offer ({last})")

    offer = product["offer"]
    title = product.get("title") or ""
    m = re.search(r"pack of (\d+)", title, re.I)
    pack = int(m.group(1)) if m else 1
    price = _flux_amount_cents(offer)
    notes = ["stale price (last known)"] if offer.get("stale") else []
    return Observation(
        store=store, product_id=sku, url=url, name=re.sub(r"\s*\(Pack of \d+\)", "", title), price_cents=price,
        currency=offer.get("currency") or "USD", availability=_STOCK.get(str(offer.get("stock")).upper(), "unknown"),
        pack_size=pack, unit_price_cents=unit_price(price, pack), notes=notes if price is not None else notes + ["no price in offer"],
    )


def extract(client: Client, store: str, adapter_name: str, url: str, html: str) -> Observation:
    fn = ADAPTERS.get(adapter_name)
    if fn is None:
        raise KeyError(f"no adapter named {adapter_name!r}")
    return fn(client, store, url, html)
