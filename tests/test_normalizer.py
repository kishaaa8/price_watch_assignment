import pytest

from pricewatch.agents.normalizer import parse_money


def test_usd_plain():
    assert parse_money("$596.85") == (59685, "USD")


def test_usd_thousands():
    assert parse_money("$1,299.00") == (129900, "USD")


def test_no_number():
    assert parse_money("Price unavailable", "USD") == (None, "USD")


@pytest.mark.parametrize("text,cents,cur", [
    # European: comma decimal, dot or space thousands. This was the ISSUE-1 root cause: the comma
    # was dropped, making every Maple price 100x too large.
    ("720,92 €", 72092, "EUR"),
    ("937,20 €", 93720, "EUR"),
    ("1.393,62 €", 139362, "EUR"),
    ("1.234.567,89 €", 123456789, "EUR"),
    ("2 926,00", 292600, None),
    ("2 926,00 kr", 292600, "SEK"),
    ("€ 12,5", 1250, "EUR"),
    # US / UK
    ("£1,234.50", 123450, "GBP"),
    ("$5", 500, "USD"),
    ("$0.99", 99, "USD"),
    # Indian: lakh grouping; a lone comma followed by three digits is a thousands separator
    ("₹99,398", 9939800, "INR"),
    ("₹1,23,456.50", 12345650, "INR"),
    # Swiss apostrophe
    ("CHF 1'299.90", 129990, "CHF"),
    # trailing annotation must not leak into the amount
    ("₹33,133 per unit", 3313300, "INR"),
])
def test_locale_formats(text, cents, cur):
    assert parse_money(text) == (cents, cur)


def test_kr_uses_caller_default_for_norwegian_pages():
    assert parse_money("kr 2 926,00", "NOK") == (292600, "NOK")


def test_no_float_rounding_error():
    assert parse_money("$0.29")[0] == 29  # float(0.29) * 100 == 28.999999999999996
    assert parse_money("$19.99")[0] == 1999
