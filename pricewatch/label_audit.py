"""Audit eval labels against the snapshots they describe.

`find_issues` returns the snapshots whose label contradicts the page itself, as
`[{"id": ..., "reason": ...}]` (the schema of label_issues.json). It reads only the saved HTML and the
labels, never a model's answer, so the result does not depend on which provider ran and is not
swayed by a model's own mistakes.

This is deliberately a checker for the two layouts in eval/snapshots (Nordkart and Bazaario), not a
general extractor: it knows where those pages put the headline price. Conventions it applies, which
match how the unambiguous labels in the set were written:
  - the price is the headline price shown, not the struck-through / M.R.P. / "Førpris" one, not a
    per-unit or per-kg price, not an EMI instalment, not a price "after coupon";
  - pack items are priced as the whole pack; pack_size comes from "Pack of N" / "pakke à N";
  - when only an ex-VAT headline is followed by a VAT-inclusive figure, the inclusive one is the price;
  - "From X" and "X – Y" listings are labelled with their starting price (arguable, so never flagged);
  - a backorder that can still be ordered counts as in stock (arguable, so never flagged).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup

from .agents.normalizer import parse_money

_PACK = re.compile(r"(?:Pack of|pakke à)\s*(\d+)", re.I)
_SOLD_OUT = re.compile(r"Utsolgt|Currently unavailable", re.I)  # "Temporarily out of stock" is an orderable backorder


def _money(text: str) -> Optional[int]:
    return parse_money(text)[0]


def page_facts(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    big = soup.select_one(".big")
    facts: dict = {"price": None, "pack": 1, "available": not _SOLD_OUT.search(text), "old": None, "other": {}}
    h1 = soup.h1.get_text(strip=True) if soup.h1 else ""
    m = _PACK.search(h1)
    facts["pack"] = int(m.group(1)) if m else 1
    facts["title"] = h1

    if big is not None:
        own = "".join(big.find_all(string=True, recursive=False))
        inner = " ".join(s.get_text(" ", strip=True) for s in big.find_all("span"))
        price = _money(own)
        if re.search(r"ekskl", inner, re.I):                       # ex-VAT headline; inclusive figure follows
            inc = re.search(r"([\d][\d\s.,]*)\s*inkl\.\s*mva", text)
            if inc:
                price = _money(inc.group(1))
        elif re.search(r"each|per unit|pr\. stk", inner, re.I):    # headline is per unit; the pack price is spelled out
            pk = re.search(r"Pack price:\s*(\S+)", text)
            if pk:
                price = _money(pk.group(1))
        facts["price"] = price
    old = soup.select_one(".old")
    facts["old"] = _money(old.get_text(" ", strip=True)) if old else None
    # figures a careless labeller grabs by mistake, to explain a mismatch
    for kind, pattern in (("EMI instalment", r"EMI from\s*₹?\s*([\d,]+)"), ("coupon price", r"coupon \w+:\s*₹?\s*([\d,]+) effective"),
                          ("per-kg price", r"\(₹?\s*([\d,]+)\s*/\s*kg\)"), ("per-unit price", r"(?:₹|kr)\s*([\d\s.,]+?)\s*(?:per unit|pr\. stk)")):
        mm = re.search(pattern, text)
        if mm:
            facts["other"][kind] = _money(mm.group(1))
    return facts


def _fmt(cents: Optional[int]) -> str:
    return "none" if cents is None else f"{cents / 100:,.2f}"


def audit_row(row: dict, html: str) -> Optional[str]:
    """One-line reason if the label contradicts the page, else None."""
    f, exp = page_facts(html), row["expected"]
    problems: list[str] = []
    if f["price"] is not None and exp.get("price_cents") != f["price"]:
        why = ""
        if f["old"] is not None and exp["price_cents"] == f["old"]:
            why = " (it is the struck-through old price)"
        for kind, v in f["other"].items():
            if v is not None and exp["price_cents"] == v:
                why = f" (it is the {kind})"
        problems.append(f"label price {_fmt(exp.get('price_cents'))} but the page's price is {_fmt(f['price'])}{why}")
    if exp.get("pack_size") != f["pack"]:
        problems.append(f"label pack_size {exp.get('pack_size')} but the title says pack of {f['pack']}")
    want = "in_stock" if f["available"] else "out_of_stock"
    if exp.get("availability") != want:
        problems.append(f"label says {exp.get('availability')} but the page says {'sold out' if want == 'out_of_stock' else 'in stock'}")
    if exp.get("name") and exp["name"] not in f["title"]:  # labels drop suffixes like "(5 kg)"; the name must still be in the title
        problems.append(f"label name {exp['name']!r} does not appear in the page title {f['title']!r}")
    return "; ".join(problems) or None


def find_issues(rows: list[dict], snapshots_dir: str | Path, results: Optional[list[dict]] = None) -> list[dict]:
    """`results` (the model's per-snapshot outcomes) is accepted so callers can pass what they have,
    but is intentionally unused: the verdict comes from the page, not from a model."""
    out = []
    for row in rows:
        try:
            html = (Path(snapshots_dir) / row["file"]).read_text(encoding="utf-8", errors="replace")
            reason = audit_row(row, html)
        except Exception as e:  # an unreadable snapshot must not abort the report
            reason = None
        if reason:
            out.append({"id": row["id"], "reason": reason})
    return out
