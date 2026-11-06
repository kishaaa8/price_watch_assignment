"""Reproduces the symptoms reported in tasks/ISSUE-1.md (European prices, sale vs compare-at price)."""
from pricewatch.agents.extractor import extract_maple
from pricewatch.http import Client

URL = "http://x/stores/maple/products/kestrel-lumen-notebook"
HTML = """<html><body><div class="product"><h1 class="product__title">Kestrel Lumen Notebook</h1>
<div class="price"><span class="price price--compare"><s>937,20 €</s></span> <span class="price price--sale">720,92 €</span></div>
<p class="muted">In stock · prices shown in EUR</p></div></body></html>"""


def page(price_block: str, status: str = "In stock", variants: str = "") -> str:
    return f"""<html><body><div class="product" data-product-id="1002"><h1 class="product__title">Thing</h1>
<div class="price">{price_block}</div>{variants}
<p class="muted">{status} · prices shown in EUR</p></div></body></html>"""


def test_maple_sale_item_reports_sale_price():
    o = extract_maple(Client(), "maple", URL, HTML)
    assert o.price_cents == 72092
    assert o.currency == "EUR"
    assert o.compare_at_cents == 93720
    assert o.availability == "in_stock"


def test_maple_non_sale_item_has_single_price():
    o = extract_maple(Client(), "maple", URL, page('<span class="price price--sale">1.393,62 €</span>'))
    assert o.price_cents == 139362
    assert o.compare_at_cents is None


def test_maple_sold_out_only_from_status_line():
    # "Sold out" elsewhere on the page must not flip availability.
    html = page('<span class="price price--sale">10,00 €</span>', status="Sold out")
    assert extract_maple(Client(), "maple", URL, html).availability == "out_of_stock"
    other = page('<span class="price price--sale">10,00 €</span>').replace("</body>", "<p>Sold out items ship later</p></body>")
    assert extract_maple(Client(), "maple", URL, other).availability == "in_stock"


def test_maple_price_comes_from_selected_variant_not_first_in_list():
    variants = ('<select name="variant"><option value="a">Rust / L — 1.485,90 €</option>'
                '<option value="b" selected>Sand / M — 1.926,91 €</option></select>')
    block = '<span class="price price--compare"><s>2.504,98 €</s></span> <span class="price price--sale">1.926,91 €</span>'
    o = extract_maple(Client(), "maple", URL, page(block, variants=variants))
    assert o.price_cents == 192691
    assert o.notes == []


def test_maple_selected_variant_wins_when_price_block_disagrees():
    variants = '<select name="variant"><option value="b" selected>Sand / M — 19,99 €</option></select>'
    o = extract_maple(Client(), "maple", URL, page('<span class="price price--sale">10,00 €</span>', variants=variants))
    assert o.price_cents == 1999
    assert any("disagrees" in n for n in o.notes)


def test_maple_missing_price_is_null_not_a_crash():
    o = extract_maple(Client(), "maple", URL, page(""))
    assert o.price_cents is None
    assert "no price found" in o.notes
