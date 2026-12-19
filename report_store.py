"""
Holds the last reconciliation result per browser session - now backed by
PostgreSQL instead of an in-memory dict.

The public API is UNCHANGED: save(sid, report=, error=, razorpay_status=) and
pop(sid) have exactly the signatures and return shapes app.py already expects,
so no route needed editing.

The read-once contract is preserved too, but without throwing data away. The
old version deleted the dict entry on pop(); this one stamps `consumed_at` on
the run instead. GET /reconcile still shows a result exactly once - a refresh
still goes back to the empty state - while every flag, match and run stays
queryable for the aggregate reporting in queries.py.
"""
from datetime import datetime, timezone

from sqlalchemy import select

import db
import persistence
from models import ReconciliationRun

EMPTY_STATE = {"report": None, "error": None, "razorpay_status": None}


def _run_source(razorpay_status):
    if razorpay_status and razorpay_status.get("source") == "live":
        return "live"
    return "upload"


def save(sid, report=None, error=None, razorpay_status=None):
    """
    Persist one reconciliation run for this browser session.

    Same signature as the in-memory version. Errors are stored on the run row
    rather than raised, matching the old behaviour where a failed run still
    produced a displayable state.
    """
    with db.session_scope() as session:
        merchant = persistence.resolve_merchant(session, sid)

        run = ReconciliationRun(
            merchant_id=merchant.id,
            session_sid=sid,
            source=_run_source(razorpay_status),
            razorpay_source=(razorpay_status or {}).get("source"),
            razorpay_note=(razorpay_status or {}).get("note"),
            error_message=error,
        )
        session.add(run)
        session.flush()

        if report:
            persistence.persist_report(session, merchant, run, report)


def pop(sid):
    """
    Return the newest unconsumed run for this session and mark it consumed.

    Returns the same dict shape as before:
        {"report": {"matched": [...], "flags": [...]} | None,
         "error": str | None,
         "razorpay_status": {...} | None}
    """
    with db.session_scope() as session:
        run = session.scalars(
            select(ReconciliationRun)
            .where(ReconciliationRun.session_sid == sid)
            .where(ReconciliationRun.consumed_at.is_(None))
            .order_by(ReconciliationRun.created_at.desc(), ReconciliationRun.id.desc())
            .limit(1)
        ).first()

        if run is None:
            return dict(EMPTY_STATE)

        run.consumed_at = datetime.now(timezone.utc)

        razorpay_status = None
        if run.razorpay_source:
            razorpay_status = {"source": run.razorpay_source, "note": run.razorpay_note}

        report = _load_report(session, run)
        return {"report": report, "error": run.error_message, "razorpay_status": razorpay_status}


def _load_report(session, run):
    """
    Rebuild the {'matched': [...], 'flags': [...]} dict the templates render.

    Flags are read back by their last_seen_run_id so a re-run that resolved a
    flag doesn't resurface it, and each carries its CURRENT review_status -
    which is why app.py's flag_status.apply_statuses() call remains a no-op-safe
    idempotent overlay rather than something that had to be removed.
    """
    from models import Flag, Order, ReconciliationMatch, Transaction

    flags = session.scalars(
        select(Flag)
        .where(Flag.last_seen_run_id == run.id)
        .order_by(Flag.id)
    ).all()

    flag_dicts = []
    for flag in flags:
        order_ref = flag.external_order_ref
        if order_ref is None and flag.order_pk is not None:
            order_ref = session.get(Order, flag.order_pk).order_id

        transaction_ref = None
        if flag.transaction_pk is not None:
            transaction_ref = session.get(Transaction, flag.transaction_pk).razorpay_payment_id

        flag_dict = {
            "id": flag.flag_key,
            "type": flag.flag_type,
            "message": flag.message,
            "status": flag.review_status,
        }
        if order_ref is not None:
            flag_dict["order_id"] = order_ref
        if transaction_ref is not None:
            flag_dict["transaction_id"] = transaction_ref
        if flag.settlement_ref is not None:
            flag_dict["settlement_id"] = flag.settlement_ref
        if flag.ai_explanation is not None:
            flag_dict["ai_explanation"] = flag.ai_explanation
        if flag.ai_action is not None:
            flag_dict["ai_action"] = flag.ai_action
        if flag.explanation_source is not None:
            flag_dict["explanation_source"] = flag.explanation_source
        if flag.confidence is not None:
            flag_dict["confidence"] = float(flag.confidence)
        flag_dicts.append(flag_dict)

    matches = session.scalars(
        select(ReconciliationMatch)
        .where(ReconciliationMatch.run_id == run.id)
        .order_by(ReconciliationMatch.id)
    ).all()

    matched_dicts = []
    for match in matches:
        matched_dicts.append({
            "order_id": session.get(Order, match.order_pk).order_id if match.order_pk else None,
            "transaction_id": (
                session.get(Transaction, match.transaction_pk).razorpay_payment_id
                if match.transaction_pk else None
            ),
            "amount": match.amount_paise,
        })

    return {"matched": matched_dicts, "flags": flag_dicts}
