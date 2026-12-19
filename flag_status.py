"""
Tracks human-in-the-loop decisions on flags: pending / confirmed / dismissed.
Now a `flags.review_status` column instead of a JSON file.

The public API is UNCHANGED - get_status(flag_id), set_status(flag_id, status)
and apply_statuses(flags) keep their exact signatures and return shapes, so
app.py needed no edits.

SCOPING CAVEAT worth knowing: these signatures carry a flag_id but no merchant,
while the table is keyed (merchant_id, flag_key). Where a Flask request context
exists the merchant is resolved from the session and the lookup is properly
scoped. Outside one - scripts, tests - it falls back to flag_key alone. That
fallback is ambiguous only if two merchants generate an identical flag_key,
which needs identical order AND transaction ids; safe for payment-bearing flags
(Razorpay payment ids are globally unique) but genuinely possible for
ORPHAN_ORDER, whose key derives from a merchant-chosen order id like 'ord_1001'.
Passing a merchant explicitly would fix it, but that means changing the
signature and therefore app.py, which the migration brief rules out.
"""
from sqlalchemy import select

import db
import persistence
from models import Flag, REVIEW_STATUSES

DEFAULT_STATUS = "pending"


def _current_merchant_id(session):
    """The merchant for the active Flask request, or None outside one."""
    try:
        from flask import session as flask_session
        sid = flask_session.get("sid")
    except Exception:
        return None

    if not sid:
        return None
    return persistence.resolve_merchant(session, sid).id


def _flag_query(session, flag_ids):
    statement = select(Flag).where(Flag.flag_key.in_(flag_ids))
    merchant_id = _current_merchant_id(session)
    if merchant_id is not None:
        statement = statement.where(Flag.merchant_id == merchant_id)
    return statement


def get_status(flag_id):
    """Current review status for one flag, or 'pending' if it isn't stored."""
    with db.session_scope() as session:
        flag = session.scalars(_flag_query(session, [flag_id])).first()
        return flag.review_status if flag else DEFAULT_STATUS


def set_status(flag_id, status):
    """
    Record a human decision. Raises ValueError on an invalid status, exactly as
    the JSON version did - app.py's route depends on that to return HTTP 400.
    """
    if status not in REVIEW_STATUSES:
        raise ValueError(f"Invalid status: {status}")

    with db.session_scope() as session:
        flag = session.scalars(_flag_query(session, [flag_id])).first()
        if flag is None:
            # The JSON store happily recorded a status for an unknown flag id.
            # Here the row must exist, because review_status hangs off it - so
            # this is a no-op rather than an error, keeping the route's success
            # response identical for an id that no longer exists.
            return
        flag.review_status = status


def apply_statuses(flags):
    """Attach current status to each flag dict, in place. Returns the list."""
    if not flags:
        return flags

    flag_ids = [flag.get("id") for flag in flags if flag.get("id")]
    if not flag_ids:
        for flag in flags:
            flag["status"] = DEFAULT_STATUS
        return flags

    with db.session_scope() as session:
        stored = {
            flag.flag_key: flag.review_status
            for flag in session.scalars(_flag_query(session, flag_ids))
        }

    for flag in flags:
        flag["status"] = stored.get(flag.get("id"), DEFAULT_STATUS)
    return flags
