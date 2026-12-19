"""
Display-layer tests for the rupees filter.

The distinction that matters: an amountless flag must render as an em-dash, not
as a confident "₹0.00" - those are materially different claims to make to a
merchant about an unresolved discrepancy.
"""
import app


def test_rupees_formats_a_known_amount():
    assert app.format_rupees(120000) == "₹1,200.00"


def test_rupees_formats_a_genuine_zero_as_zero():
    """A real zero difference IS zero rupees and must not be hidden."""
    assert app.format_rupees(0) == "₹0.00"


def test_rupees_renders_none_as_em_dash():
    assert app.format_rupees(None) == "—"


def test_rupees_renders_unknown_amount_as_em_dash_even_when_sum_is_zero():
    """
    open_risk_by_flag_type COALESCEs a NULL sum to 0, so the template passes
    amount_known=False to say "that 0 means unknown".
    """
    assert app.format_rupees(0, amount_known=False) == "—"


def test_rupees_handles_negative_amounts():
    """An over-settlement produces a negative difference."""
    assert app.format_rupees(-5000) == "₹-50.00"


def test_rupees_is_registered_as_a_jinja_filter():
    assert "rupees" in app.app.jinja_env.filters
