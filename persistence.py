"""
Shared write-path helpers behind report_store.py and flag_status.py.

Kept separate so those two modules stay thin wrappers whose public function
signatures are byte-for-byte identical to the file-based versions they replace -
app.py needs no changes at all.
"""
import hashlib

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite

from models import Flag, Merchant, Order, ReconciliationMatch, Transaction


# ---------------------------------------------------------------------------
# Amount extraction
# ---------------------------------------------------------------------------

def amount_paise_from_flag(flag):
    """
    The numeric "money at risk" for a flag, in paise, or None.

    reconcile.py now emits 'amount_paise' directly on each flag it builds, using
    the value it already had in scope - the order amount, the payment amount, or
    (for AMOUNT_MISMATCH) the settlement difference rather than the gross
    payment. This used to regex the rupee figure out of the human-readable
    message, which coupled persistence to display formatting; emitting it at
    construction removed that coupling entirely.

    Two flag types deliberately carry no amount, so this returns None for them:
    DUPLICATE_SETTLEMENT (settlement_amount is the batch total, not this
    payment's share) and UNKNOWN_SETTLEMENT_TRANSACTION (the referenced
    transaction is unknown, so its amount is unknowable). POSSIBLE_MATCH, built
    by fuzzy_match.py, carries none either.

    Missing stays NULL and is never coerced to 0 - a SUM() that under-reports
    visibly is far better than one that quietly claims an amountless flag is
    worth nothing.
    """
    amount = flag.get("amount_paise")
    return None if amount is None else int(amount)


# ---------------------------------------------------------------------------
# Dialect-portable upsert
# ---------------------------------------------------------------------------

def _insert(bind):
    """
    ON CONFLICT DO UPDATE works on both Postgres and SQLite (3.24+), but the
    construct lives in a dialect-specific module, so pick the right one.
    """
    return postgresql.insert if bind.dialect.name == "postgresql" else sqlite.insert


# ---------------------------------------------------------------------------
# Merchant identity
# ---------------------------------------------------------------------------

def hash_key_id(key_id):
    """sha256 of a Razorpay key id. The raw key and the secret are NEVER stored."""
    return hashlib.sha256(key_id.encode()).hexdigest()


def _connected_key_id():
    """
    The Razorpay key id connected in the current Flask request, or None.

    Read defensively: report_store/flag_status are also called from tests and
    scripts where there is no request context at all.
    """
    try:
        from flask import session as flask_session
        import accounts
        credentials = accounts.get_credentials(flask_session.get("rzp_token"))
        return credentials["key_id"] if credentials else None
    except Exception:
        return None


def resolve_merchant(session, sid):
    """
    Find-or-create the Merchant for this browser session.

    Prefers the hashed Razorpay key id when an account is connected, so the same
    merchant reconnecting from a new browser lands on the same row and their
    history stays whole. Falls back to session_sid for the upload/demo paths,
    which never require a connected account.
    """
    key_id = _connected_key_id()

    if key_id:
        key_hash = hash_key_id(key_id)
        merchant = session.scalars(
            select(Merchant).where(Merchant.razorpay_key_id_hash == key_hash)
        ).first()
        if merchant:
            # Keep the sid current so anonymous lookups still find them.
            merchant.session_sid = sid
            return merchant

        # An anonymous row may already exist for this sid - upgrade it in place
        # rather than orphaning its history under a second merchant row.
        merchant = session.scalars(
            select(Merchant).where(
                Merchant.session_sid == sid,
                Merchant.razorpay_key_id_hash.is_(None),
            )
        ).first()
        if merchant is None:
            merchant = Merchant(session_sid=sid)
            session.add(merchant)

        import accounts
        merchant.razorpay_key_id_hash = key_hash
        merchant.display_key_id = accounts.mask_key_id(key_id)
        session.flush()
        return merchant

    merchant = session.scalars(
        select(Merchant).where(Merchant.session_sid == sid)
    ).first()
    if merchant is None:
        merchant = Merchant(session_sid=sid)
        session.add(merchant)
        session.flush()
    return merchant


# ---------------------------------------------------------------------------
# Order / transaction stubs
# ---------------------------------------------------------------------------

def upsert_order(session, merchant_id, order_id, amount_paise):
    """
    Upsert an order by its natural key (merchant_id, order_id) and return its PK.

    Only what the report actually exposes is written. Full detail - email,
    order_date - lives in the uploaded CSV, which report_store.save() never
    receives; ingesting that would require a signature change app.py can't make.
    """
    if not order_id or amount_paise is None:
        return None

    insert = _insert(session.bind)
    statement = (
        insert(Order)
        .values(merchant_id=merchant_id, order_id=order_id, amount_paise=amount_paise)
        .on_conflict_do_update(
            index_elements=["merchant_id", "order_id"],
            set_={"amount_paise": amount_paise},
        )
        .returning(Order.id)
    )
    return session.execute(statement).scalar_one()


def upsert_transaction(session, merchant_id, payment_id, amount_paise, razorpay_order_id=None):
    """Upsert a payment by (merchant_id, razorpay_payment_id); returns its PK."""
    if not payment_id or amount_paise is None:
        return None

    insert = _insert(session.bind)
    values = {
        "merchant_id": merchant_id,
        "razorpay_payment_id": payment_id,
        "amount_paise": amount_paise,
    }
    if razorpay_order_id:
        values["razorpay_order_id"] = razorpay_order_id

    statement = (
        insert(Transaction)
        .values(**values)
        .on_conflict_do_update(
            index_elements=["merchant_id", "razorpay_payment_id"],
            set_={"amount_paise": amount_paise},
        )
        .returning(Transaction.id)
    )
    return session.execute(statement).scalar_one()


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------

def upsert_flag(session, merchant_id, run_id, flag):
    """
    Insert a flag, or refresh an existing one, keyed on (merchant_id, flag_key).

    THE IMPORTANT PART: on conflict, `review_status` is deliberately left out of
    the SET clause. Re-running reconciliation refreshes the message, the AI
    explanation and last_seen_run_id, but a human's confirm/dismiss decision
    survives untouched. That is exactly what the JSON file did, and the reason
    reconcile.py bothers to hash a stable flag id in the first place.

    `created_at` is likewise never updated, which is what makes it first-seen
    time - and precisely why total_money_at_risk() must not filter on it.
    """
    flag_type = flag["type"]
    amount_paise = amount_paise_from_flag(flag)

    order_ref = flag.get("order_id")
    transaction_ref = flag.get("transaction_id")

    # A PAYMENT_WITHOUT_ORDER's order_id is a Razorpay-side reference that by
    # definition has no row in `orders` - keep it as free text, not an FK.
    order_pk = None
    external_order_ref = None
    if flag_type == "PAYMENT_WITHOUT_ORDER":
        external_order_ref = order_ref
    elif order_ref:
        order_amount = amount_paise if flag_type == "ORPHAN_ORDER" else None
        order_pk = upsert_order(session, merchant_id, order_ref, order_amount)
        if order_pk is None:
            external_order_ref = order_ref

    transaction_pk = None
    if transaction_ref:
        transaction_amount = amount_paise if flag_type in (
            "PAYMENT_NOT_SETTLED", "PAYMENT_WITHOUT_ORDER"
        ) else None
        transaction_pk = upsert_transaction(
            session, merchant_id, transaction_ref, transaction_amount
        )

    values = {
        "merchant_id": merchant_id,
        "flag_key": flag["id"],
        "flag_type": flag_type,
        "review_status": "pending",
        "amount_paise": amount_paise,
        "order_pk": order_pk,
        "transaction_pk": transaction_pk,
        "external_order_ref": external_order_ref,
        "settlement_ref": flag.get("settlement_id"),
        "message": flag.get("message") or "",
        "ai_explanation": flag.get("ai_explanation"),
        "ai_action": flag.get("ai_action"),
        "explanation_source": flag.get("explanation_source"),
        "confidence": flag.get("confidence"),
        "first_seen_run_id": run_id,
        "last_seen_run_id": run_id,
    }

    insert = _insert(session.bind)
    statement = (
        insert(Flag)
        .values(**values)
        .on_conflict_do_update(
            index_elements=["merchant_id", "flag_key"],
            set_={
                "amount_paise": values["amount_paise"],
                "order_pk": values["order_pk"],
                "transaction_pk": values["transaction_pk"],
                "external_order_ref": values["external_order_ref"],
                "settlement_ref": values["settlement_ref"],
                "message": values["message"],
                "ai_explanation": values["ai_explanation"],
                "ai_action": values["ai_action"],
                "explanation_source": values["explanation_source"],
                "confidence": values["confidence"],
                "last_seen_run_id": run_id,
                # ON CONFLICT bypasses the ORM, so SQLAlchemy's onupdate= does
                # not fire here - updated_at has to be set explicitly.
                "updated_at": func.now(),
                # review_status and created_at intentionally omitted, see above.
            },
        )
        .returning(Flag.id)
    )
    return session.execute(statement).scalar_one()


def persist_report(session, merchant, run, report):
    """Write every flag and matched pair from one reconciliation run."""
    for flag in report.get("flags") or []:
        upsert_flag(session, merchant.id, run.id, flag)

    for matched in report.get("matched") or []:
        amount = matched.get("amount")
        order_pk = upsert_order(session, merchant.id, matched.get("order_id"), amount)
        transaction_pk = upsert_transaction(
            session, merchant.id, matched.get("transaction_id"), amount,
            razorpay_order_id=matched.get("order_id"),
        )
        insert = _insert(session.bind)
        session.execute(
            insert(ReconciliationMatch)
            .values(
                merchant_id=merchant.id, run_id=run.id, order_pk=order_pk,
                transaction_pk=transaction_pk, amount_paise=amount or 0,
            )
            .on_conflict_do_nothing(
                index_elements=["run_id", "order_pk", "transaction_pk"],
            )
        )
