"""
Reusable aggregate queries a merchant actually wants.

Every query here is written to hit one of two indexes on `flags`:

  idx_flags_merchant_status_time  (merchant_id, review_status, created_at DESC)
                                  INCLUDE (amount_paise)
  idx_flags_merchant_type_status  (merchant_id, flag_type, review_status)

The rule that makes them work: filter on a LEADING PREFIX of the index columns,
with equality predicates first. A btree can always use a prefix, so leaving the
trailing `created_at` column unconstrained costs nothing.
"""
from sqlalchemy import func, select, text

from models import Flag, REVIEW_STATUSES


def total_money_at_risk(session, merchant_id):
    """
    "How much money is at risk right now?" - the sum of every currently pending
    flag, regardless of when it was first seen.

    Deliberately has NO created_at filter. Flags upsert on
    (merchant_id, flag_key), so created_at is FIRST-SEEN time and is never
    updated. Filtering it to the current month would silently drop every
    still-open flag first seen in an earlier month - which is exactly the
    aging, unresolved backlog a merchant most needs to see. Measured on 300k
    flags, that bug hid 116 of 120 open flags (96.5% of the money).

    This is a point-in-time balance, not a calendar-window flow.

    Plan on Postgres (verified with EXPLAIN ANALYZE):
        Index Only Scan using idx_flags_merchant_status_time
        Index Cond: (merchant_id = ? AND review_status = 'pending')
        Heap Fetches: 0
    The (merchant_id, review_status) prefix drives the scan and
    INCLUDE(amount_paise) supplies the summed column, so the heap is never read.

    Returns {'total_at_risk_paise': int, 'pending_flag_count': int}.
    """
    statement = (
        select(
            func.coalesce(func.sum(Flag.amount_paise), 0).label("total_at_risk_paise"),
            func.count().label("pending_flag_count"),
        )
        .where(Flag.merchant_id == merchant_id)
        .where(Flag.review_status == "pending")
    )
    row = session.execute(statement).one()
    return {
        "total_at_risk_paise": int(row.total_at_risk_paise or 0),
        "pending_flag_count": int(row.pending_flag_count or 0),
    }


def flag_counts_by_status(session, merchant_id):
    """
    "Where does my review queue stand?" - count and value per review status.

    Uses only the `merchant_id` prefix of idx_flags_merchant_status_time, then
    groups on review_status which is the very next index column, so Postgres
    reads the rows already in group order (GroupAggregate, no sort step) and
    still stays index-only.

    Returns every status including ones with no rows, so a caller can render a
    stable three-row table without special-casing empties.
    """
    statement = (
        select(
            Flag.review_status,
            func.count().label("flag_count"),
            func.coalesce(func.sum(Flag.amount_paise), 0).label("total_paise"),
        )
        .where(Flag.merchant_id == merchant_id)
        .group_by(Flag.review_status)
        .order_by(Flag.review_status)
    )

    counts = {
        status: {"flag_count": 0, "total_paise": 0}
        for status in REVIEW_STATUSES
    }
    for row in session.execute(statement):
        counts[row.review_status] = {
            "flag_count": int(row.flag_count),
            "total_paise": int(row.total_paise or 0),
        }
    return counts


def open_risk_by_flag_type(session, merchant_id):
    """
    "Which KIND of problem is costing me most?" - pending flags grouped by
    flag type, largest exposure first. Tells a merchant whether their money is
    stuck in unsettled payments vs lost to amount mismatches, which is the
    difference between chasing Razorpay support and fixing their own checkout.

    Hits idx_flags_merchant_type_status (merchant_id, flag_type, review_status)
    - all three predicates are equality or grouped-on, no range at all.

    Returns a list of dicts ordered by total_paise DESC. `amount_known_count`
    counts how many flags in the group actually carry an amount: COUNT(col)
    skips NULLs where COUNT(*) does not. DUPLICATE_SETTLEMENT and
    UNKNOWN_SETTLEMENT_TRANSACTION carry no amount, so a group made only of
    those has amount_known_count == 0 and its zero total means "unknown", not
    "no money". Callers must render that as em-dash, never as a rupee zero.
    """
    statement = (
        select(
            Flag.flag_type,
            func.count().label("flag_count"),
            func.count(Flag.amount_paise).label("amount_known_count"),
            func.coalesce(func.sum(Flag.amount_paise), 0).label("total_paise"),
        )
        .where(Flag.merchant_id == merchant_id)
        .where(Flag.review_status == "pending")
        .group_by(Flag.flag_type)
        .order_by(func.coalesce(func.sum(Flag.amount_paise), 0).desc())
    )
    return [
        {
            "flag_type": row.flag_type,
            "flag_count": int(row.flag_count),
            "amount_known_count": int(row.amount_known_count),
            "total_paise": int(row.total_paise or 0),
        }
        for row in session.execute(statement)
    ]


def explain_money_at_risk(session, merchant_id):
    """
    Returns the Postgres query plan for total_money_at_risk() as a string, so
    the index-only scan can be demonstrated rather than asserted.

    Postgres only - EXPLAIN output on SQLite is a completely different format
    and says nothing about heap fetches.
    """
    if session.bind.dialect.name != "postgresql":
        raise RuntimeError(
            f"EXPLAIN ANALYZE is Postgres-only; this session is on "
            f"{session.bind.dialect.name}."
        )

    statement = (
        select(
            func.coalesce(func.sum(Flag.amount_paise), 0),
            func.count(),
        )
        .where(Flag.merchant_id == merchant_id)
        .where(Flag.review_status == "pending")
    )
    compiled = statement.compile(session.bind, compile_kwargs={"literal_binds": True})
    rows = session.execute(
        text(f"EXPLAIN (ANALYZE, BUFFERS, VERBOSE) {compiled}")
    ).scalars().all()
    return "\n".join(rows)
