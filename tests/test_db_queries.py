"""
Tests for the DB-backed persistence layer and the aggregate queries.

The most important test in this file is
test_money_at_risk_includes_flags_first_seen_in_earlier_months - it is the
regression test for the created_at bug, and it fails loudly if anyone ever
re-adds a date filter to total_money_at_risk().
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import db
import flag_status
import persistence
import queries
import report_store
from models import Flag, Merchant, Order, ReconciliationRun, Transaction


def make_flag(session, merchant_id, flag_key, flag_type="ORPHAN_ORDER",
              review_status="pending", amount_paise=100000, created_at=None):
    flag = Flag(
        merchant_id=merchant_id,
        flag_key=flag_key,
        flag_type=flag_type,
        review_status=review_status,
        amount_paise=amount_paise,
        message=f"{flag_type} test flag {flag_key}",
    )
    if created_at is not None:
        flag.created_at = created_at
    session.add(flag)
    session.flush()
    return flag


# ---------------------------------------------------------------------------
# The bug this migration had to fix
# ---------------------------------------------------------------------------

def test_money_at_risk_includes_flags_first_seen_in_earlier_months(session, merchant):
    """
    REGRESSION TEST for the created_at bug.

    Flags upsert on (merchant_id, flag_key), so created_at is FIRST-SEEN time
    and never moves. The original query filtered
    `created_at >= date_trunc('month', now())`, which silently dropped every
    still-pending flag first seen before this month - the exact aging backlog a
    merchant most needs to see.

    Money at risk is a point-in-time balance, not a calendar-window flow.
    """
    now = datetime.now(timezone.utc)

    make_flag(session, merchant.id, "seen_today", amount_paise=50000, created_at=now)
    make_flag(session, merchant.id, "seen_last_month", amount_paise=70000,
              created_at=now - timedelta(days=45))
    make_flag(session, merchant.id, "seen_six_months_ago", amount_paise=90000,
              created_at=now - timedelta(days=180))

    result = queries.total_money_at_risk(session, merchant.id)

    # All three are still pending, so all three are still money at risk.
    assert result["pending_flag_count"] == 3
    assert result["total_at_risk_paise"] == 50000 + 70000 + 90000

    # And the failure mode the bug produced: only the newest would have counted.
    assert result["total_at_risk_paise"] != 50000


def test_money_at_risk_excludes_resolved_flags(session, merchant):
    make_flag(session, merchant.id, "still_open", review_status="pending", amount_paise=10000)
    make_flag(session, merchant.id, "confirmed_one", review_status="confirmed", amount_paise=999999)
    make_flag(session, merchant.id, "dismissed_one", review_status="dismissed", amount_paise=888888)

    result = queries.total_money_at_risk(session, merchant.id)

    assert result["pending_flag_count"] == 1
    assert result["total_at_risk_paise"] == 10000


def test_money_at_risk_is_scoped_per_merchant(session, merchant):
    other = Merchant(session_sid="someone-else")
    session.add(other)
    session.flush()

    make_flag(session, merchant.id, "mine", amount_paise=30000)
    make_flag(session, other.id, "theirs", amount_paise=4000000)

    assert queries.total_money_at_risk(session, merchant.id)["total_at_risk_paise"] == 30000
    assert queries.total_money_at_risk(session, other.id)["total_at_risk_paise"] == 4000000


def test_money_at_risk_on_empty_merchant_returns_zero_not_none(session, merchant):
    result = queries.total_money_at_risk(session, merchant.id)
    assert result == {"total_at_risk_paise": 0, "pending_flag_count": 0}


def test_money_at_risk_ignores_null_amounts(session, merchant):
    """
    DUPLICATE_SETTLEMENT carries no rupee figure, so amount_paise is NULL rather
    than a fabricated 0. SUM must skip it without returning NULL overall.
    """
    make_flag(session, merchant.id, "has_amount", amount_paise=25000)
    make_flag(session, merchant.id, "no_amount", flag_type="DUPLICATE_SETTLEMENT",
              amount_paise=None)

    result = queries.total_money_at_risk(session, merchant.id)
    assert result["total_at_risk_paise"] == 25000
    assert result["pending_flag_count"] == 2  # counted, just not summed


# ---------------------------------------------------------------------------
# The other aggregates
# ---------------------------------------------------------------------------

def test_flag_counts_by_status(session, merchant):
    make_flag(session, merchant.id, "p1", review_status="pending", amount_paise=1000)
    make_flag(session, merchant.id, "p2", review_status="pending", amount_paise=2000)
    make_flag(session, merchant.id, "c1", review_status="confirmed", amount_paise=5000)

    counts = queries.flag_counts_by_status(session, merchant.id)

    assert counts["pending"] == {"flag_count": 2, "total_paise": 3000}
    assert counts["confirmed"] == {"flag_count": 1, "total_paise": 5000}
    # Statuses with no rows still appear, so a caller can render a stable table.
    assert counts["dismissed"] == {"flag_count": 0, "total_paise": 0}


def test_open_risk_by_flag_type_orders_by_exposure(session, merchant):
    make_flag(session, merchant.id, "a", flag_type="ORPHAN_ORDER", amount_paise=10000)
    make_flag(session, merchant.id, "b", flag_type="PAYMENT_NOT_SETTLED", amount_paise=80000)
    make_flag(session, merchant.id, "c", flag_type="PAYMENT_NOT_SETTLED", amount_paise=5000)
    make_flag(session, merchant.id, "d", flag_type="AMOUNT_MISMATCH",
              review_status="dismissed", amount_paise=999999)

    breakdown = queries.open_risk_by_flag_type(session, merchant.id)

    assert [row["flag_type"] for row in breakdown] == ["PAYMENT_NOT_SETTLED", "ORPHAN_ORDER"]
    assert breakdown[0] == {
        "flag_type": "PAYMENT_NOT_SETTLED", "flag_count": 2,
        "amount_known_count": 2, "total_paise": 85000,
    }
    # The dismissed AMOUNT_MISMATCH is resolved, so it is not open risk.
    assert "AMOUNT_MISMATCH" not in [row["flag_type"] for row in breakdown]


def test_amountless_group_is_distinguishable_from_a_genuine_zero(session, merchant):
    """
    A DUPLICATE_SETTLEMENT group sums to 0 only because every amount is NULL.
    amount_known_count is what lets the dashboard render that as an em-dash
    instead of claiming the exposure is zero rupees.
    """
    make_flag(session, merchant.id, "dup1", flag_type="DUPLICATE_SETTLEMENT",
              amount_paise=None)
    make_flag(session, merchant.id, "dup2", flag_type="DUPLICATE_SETTLEMENT",
              amount_paise=None)
    make_flag(session, merchant.id, "real_zero", flag_type="AMOUNT_MISMATCH",
              amount_paise=0)

    by_type = {row["flag_type"]: row for row in
               queries.open_risk_by_flag_type(session, merchant.id)}

    unknown = by_type["DUPLICATE_SETTLEMENT"]
    assert unknown["flag_count"] == 2
    assert unknown["amount_known_count"] == 0, "no flag here carries an amount"
    assert unknown["total_paise"] == 0, "sum is 0, but it means unknown"

    genuine_zero = by_type["AMOUNT_MISMATCH"]
    assert genuine_zero["amount_known_count"] == 1, "this really is zero rupees"
    assert genuine_zero["total_paise"] == 0


# ---------------------------------------------------------------------------
# Amount is read straight off the flag reconcile.py built
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flag,expected_paise", [
    ({"type": "ORPHAN_ORDER", "amount_paise": 120000}, 120000),
    ({"type": "PAYMENT_NOT_SETTLED", "amount_paise": 200000}, 200000),
    ({"type": "PAYMENT_WITHOUT_ORDER", "amount_paise": 120000}, 120000),
    # AMOUNT_MISMATCH carries the settlement DIFFERENCE, not the gross payment.
    ({"type": "AMOUNT_MISMATCH", "amount_paise": 12000}, 12000),
    # These two deliberately carry no amount -> NULL, never a fabricated 0.
    ({"type": "DUPLICATE_SETTLEMENT"}, None),
    ({"type": "UNKNOWN_SETTLEMENT_TRANSACTION"}, None),
])
def test_amount_read_from_flag_field(flag, expected_paise):
    assert persistence.amount_paise_from_flag(flag) == expected_paise


def test_amount_handles_negative_difference():
    """A settlement larger than the payment yields a negative difference."""
    assert persistence.amount_paise_from_flag(
        {"type": "AMOUNT_MISMATCH", "amount_paise": -5000}
    ) == -5000


def test_explicit_none_amount_is_not_coerced_to_zero():
    assert persistence.amount_paise_from_flag(
        {"type": "DUPLICATE_SETTLEMENT", "amount_paise": None}
    ) is None


def test_zero_amount_is_preserved_not_treated_as_missing():
    """A genuine zero difference is a real value and must survive as 0, not None."""
    assert persistence.amount_paise_from_flag(
        {"type": "AMOUNT_MISMATCH", "amount_paise": 0}
    ) == 0


# ---------------------------------------------------------------------------
# reconcile.py is now the source of truth for the amounts
# ---------------------------------------------------------------------------

def test_reconcile_emits_amount_paise_on_the_right_flag_types():
    """
    Runs the real reconciliation over the bundled mock dataset and checks the
    numeric amount each flag now carries at construction. This is what replaced
    parsing the rupee figure back out of the display message.
    """
    import reconcile

    results = reconcile.run_reconciliation()
    by_type = {flag["type"]: flag for flag in results["flags"]}

    # ord_1006 is ₹1200.00 in merchant_orders.csv
    assert by_type["ORPHAN_ORDER"]["amount_paise"] == 120000
    # pay_104 is ₹2000.00 and never settled
    assert by_type["PAYMENT_NOT_SETTLED"]["amount_paise"] == 200000
    # pay_106 is ₹1200.00 with no merchant order
    assert by_type["PAYMENT_WITHOUT_ORDER"]["amount_paise"] == 120000
    # pay_101 captured ₹4999.00, settled ₹4879.00 -> ₹120.00 at risk, NOT ₹4999.00
    assert by_type["AMOUNT_MISMATCH"]["amount_paise"] == 12000

    # Deliberately absent, so persistence stores NULL rather than 0.
    assert "amount_paise" not in by_type["DUPLICATE_SETTLEMENT"]
    assert persistence.amount_paise_from_flag(by_type["DUPLICATE_SETTLEMENT"]) is None


def test_reconcile_amount_matches_the_figure_in_its_own_message():
    """
    The numeric field and the human-readable message must not drift apart -
    they are now produced from the same in-scope value.
    """
    import re

    import reconcile

    results = reconcile.run_reconciliation()
    for flag in results["flags"]:
        if "amount_paise" not in flag:
            continue
        rupee_figures = re.findall(r"₹(-?\d+\.\d{2})", flag["message"])
        paise_figures = [int(Decimal(figure) * 100) for figure in rupee_figures]
        assert flag["amount_paise"] in paise_figures, (
            f"{flag['type']} amount_paise={flag['amount_paise']} appears nowhere "
            f"in its message {flag['message']!r}"
        )


# ---------------------------------------------------------------------------
# Upsert semantics - the reason flag_key exists
# ---------------------------------------------------------------------------

def test_rerun_preserves_human_review_decision(session, merchant):
    """
    THE critical behaviour carried over from the JSON file: re-running
    reconciliation on the same data refreshes the flag's message and AI text,
    but must NOT reset a human's confirm/dismiss decision.
    """
    run_one = ReconciliationRun(merchant_id=merchant.id, session_sid="sid", source="demo")
    session.add(run_one)
    session.flush()

    raw_flag = {
        "id": "abc1234567",
        "type": "ORPHAN_ORDER",
        "order_id": "ord_1006",
        "amount_paise": 120000,
        "message": "Order ord_1006 (₹1200.00) has no corresponding Razorpay payment.",
        "ai_explanation": "first explanation",
    }
    persistence.upsert_flag(session, merchant.id, run_one.id, raw_flag)

    stored = session.query(Flag).filter_by(flag_key="abc1234567").one()
    stored.review_status = "confirmed"
    session.flush()
    original_created_at = stored.created_at

    # Same flag id, re-run with refreshed AI text.
    run_two = ReconciliationRun(merchant_id=merchant.id, session_sid="sid", source="demo")
    session.add(run_two)
    session.flush()
    raw_flag["ai_explanation"] = "second explanation"
    persistence.upsert_flag(session, merchant.id, run_two.id, raw_flag)

    session.expire_all()
    stored = session.query(Flag).filter_by(flag_key="abc1234567").one()

    assert stored.review_status == "confirmed", "re-run must not reset a human decision"
    assert stored.ai_explanation == "second explanation", "re-run should refresh AI text"
    assert stored.last_seen_run_id == run_two.id
    assert stored.created_at == original_created_at, "created_at is first-seen, must not move"
    assert session.query(Flag).filter_by(flag_key="abc1234567").count() == 1


def test_same_flag_key_for_two_merchants_stays_separate(session, merchant):
    """UNIQUE is (merchant_id, flag_key), not flag_key alone."""
    other = Merchant(session_sid="other-sid")
    session.add(other)
    session.flush()

    run_a = ReconciliationRun(merchant_id=merchant.id, session_sid="a", source="demo")
    run_b = ReconciliationRun(merchant_id=other.id, session_sid="b", source="demo")
    session.add_all([run_a, run_b])
    session.flush()

    raw_flag = {"id": "shared_key", "type": "ORPHAN_ORDER", "order_id": "ord_1",
                "amount_paise": 1000,
                "message": "Order ord_1 (₹10.00) has no corresponding Razorpay payment."}

    persistence.upsert_flag(session, merchant.id, run_a.id, raw_flag)
    persistence.upsert_flag(session, other.id, run_b.id, raw_flag)

    assert session.query(Flag).filter_by(flag_key="shared_key").count() == 2


# ---------------------------------------------------------------------------
# report_store: same signatures, read-once preserved, data retained
# ---------------------------------------------------------------------------

REPORT_FIXTURE = {
    "matched": [
        {"order_id": "ord_1002", "transaction_id": "pay_102", "amount": 150000},
    ],
    "flags": [
        {"id": "flag_orphan", "type": "ORPHAN_ORDER", "order_id": "ord_1006",
         "amount_paise": 120000,
         "message": "Order ord_1006 (₹1200.00) has no corresponding Razorpay payment.",
         "ai_explanation": "No payment arrived.", "ai_action": "Check with customer.",
         "explanation_source": "fallback"},
        {"id": "flag_mismatch", "type": "AMOUNT_MISMATCH", "order_id": "ord_1001",
         "transaction_id": "pay_101", "amount_paise": 12000,
         "message": "Payment pay_101 was ₹4999.00 but settled as ₹4879.00. "
                    "Difference: ₹120.00 (fee or error)."},
    ],
}


def test_report_store_round_trip():
    report_store.save("sid-round-trip", report=REPORT_FIXTURE)
    state = report_store.pop("sid-round-trip")

    assert state["error"] is None
    assert state["razorpay_status"] is None

    flag_keys = {flag["id"] for flag in state["report"]["flags"]}
    assert flag_keys == {"flag_orphan", "flag_mismatch"}

    assert state["report"]["matched"] == [
        {"order_id": "ord_1002", "transaction_id": "pay_102", "amount": 150000}
    ]

    orphan = next(f for f in state["report"]["flags"] if f["id"] == "flag_orphan")
    assert orphan["order_id"] == "ord_1006"
    assert orphan["ai_explanation"] == "No payment arrived."
    assert orphan["status"] == "pending"


def test_pop_is_read_once_but_data_is_retained():
    """
    The old in-memory store deleted the entry on pop(). The DB version stamps
    consumed_at instead: the dashboard still shows a result exactly once, but
    the rows survive for reporting.
    """
    report_store.save("sid-read-once", report=REPORT_FIXTURE)

    first = report_store.pop("sid-read-once")
    assert first["report"] is not None

    second = report_store.pop("sid-read-once")
    assert second == {"report": None, "error": None, "razorpay_status": None}

    # ...but the flags are still in the database, unlike the old dict.
    with db.session_scope() as session:
        assert session.query(Flag).filter_by(flag_key="flag_orphan").count() == 1


def test_pop_on_unknown_session_returns_empty_state():
    assert report_store.pop("never-seen-this-sid") == {
        "report": None, "error": None, "razorpay_status": None,
    }


def test_save_records_error_and_razorpay_status():
    report_store.save(
        "sid-with-error", report=None, error="Could not process this file: boom",
        razorpay_status={"source": "mock_fallback", "note": "no live payments found"},
    )
    state = report_store.pop("sid-with-error")

    assert state["error"] == "Could not process this file: boom"
    assert state["razorpay_status"] == {"source": "mock_fallback",
                                        "note": "no live payments found"}


def test_saved_report_feeds_the_aggregate_queries():
    """End-to-end: what /upload writes is what the merchant dashboard reads."""
    report_store.save("sid-aggregate", report=REPORT_FIXTURE)

    with db.session_scope() as session:
        merchant = session.query(Merchant).filter_by(session_sid="sid-aggregate").one()
        result = queries.total_money_at_risk(session, merchant.id)

    # ORPHAN_ORDER ₹1200.00 = 120000 paise, AMOUNT_MISMATCH difference ₹120.00 = 12000
    assert result["pending_flag_count"] == 2
    assert result["total_at_risk_paise"] == 132000


# ---------------------------------------------------------------------------
# flag_status: same signatures as the JSON version
# ---------------------------------------------------------------------------

def test_flag_status_set_and_get():
    report_store.save("sid-status", report=REPORT_FIXTURE)
    report_store.pop("sid-status")

    assert flag_status.get_status("flag_orphan") == "pending"

    flag_status.set_status("flag_orphan", "confirmed")
    assert flag_status.get_status("flag_orphan") == "confirmed"

    flag_status.set_status("flag_orphan", "dismissed")
    assert flag_status.get_status("flag_orphan") == "dismissed"


def test_set_status_rejects_invalid_value():
    """app.py's route relies on this ValueError to return HTTP 400."""
    with pytest.raises(ValueError, match="Invalid status"):
        flag_status.set_status("flag_orphan", "not-a-real-status")


def test_get_status_defaults_to_pending_for_unknown_flag():
    assert flag_status.get_status("no-such-flag") == "pending"


def test_apply_statuses_attaches_status_in_place():
    report_store.save("sid-apply", report=REPORT_FIXTURE)
    report_store.pop("sid-apply")
    flag_status.set_status("flag_mismatch", "confirmed")

    flags = [{"id": "flag_orphan"}, {"id": "flag_mismatch"}, {"id": "unknown"}]
    returned = flag_status.apply_statuses(flags)

    assert returned is flags, "must mutate in place and return the same list"
    assert flags[0]["status"] == "pending"
    assert flags[1]["status"] == "confirmed"
    assert flags[2]["status"] == "pending"


def test_apply_statuses_handles_empty_list():
    assert flag_status.apply_statuses([]) == []


# ---------------------------------------------------------------------------
# Schema-level guarantees
# ---------------------------------------------------------------------------

def test_updated_at_moves_on_update_but_created_at_does_not(session, merchant):
    """
    Postgres does NOT auto-update a `DEFAULT now()` column, so updated_at is
    maintained by SQLAlchemy's onupdate= - which also makes it work on SQLite.
    """
    flag = make_flag(session, merchant.id, "timestamps")
    session.commit()

    created_at, updated_at = flag.created_at, flag.updated_at

    flag.review_status = "confirmed"
    session.commit()
    session.refresh(flag)

    assert flag.created_at == created_at
    assert flag.updated_at >= updated_at


def test_invalid_review_status_is_rejected_by_check_constraint(session, merchant):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        make_flag(session, merchant.id, "bad_status", review_status="banana")
        session.commit()
    session.rollback()


def test_payment_without_order_keeps_razorpay_ref_out_of_the_orders_fk(session, merchant):
    """
    PAYMENT_WITHOUT_ORDER exists because its order_id has no row in `orders`.
    It must land in external_order_ref, not become a dangling FK.
    """
    run = ReconciliationRun(merchant_id=merchant.id, session_sid="sid", source="demo")
    session.add(run)
    session.flush()

    persistence.upsert_flag(session, merchant.id, run.id, {
        "id": "pwo", "type": "PAYMENT_WITHOUT_ORDER",
        "order_id": "ord_1006_alt", "transaction_id": "pay_106",
        "amount_paise": 120000,
        "message": "Payment pay_106 (₹1200.00) has no matching order record from merchant.",
    })

    stored = session.query(Flag).filter_by(flag_key="pwo").one()
    assert stored.external_order_ref == "ord_1006_alt"
    assert stored.order_pk is None
    assert session.query(Order).filter_by(order_id="ord_1006_alt").count() == 0
    # The payment itself is a real transaction and should be stored.
    assert stored.transaction_pk is not None
    assert session.get(Transaction, stored.transaction_pk).amount_paise == 120000
