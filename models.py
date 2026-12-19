"""
SQLAlchemy models for reconciliation persistence.

Design notes worth knowing before reading:

* All money is BIGINT PAISE. Never a float, never rupees. Razorpay's API is
  already paise-native, so this avoids a conversion at every boundary and
  makes SUM() exact.

* `flags.flag_key` is reconcile.py's stable sha1(type|fields)[:10]. Upserting
  on (merchant_id, flag_key) is what preserves a human's confirm/dismiss
  decision across re-runs on the same underlying data - that stability is the
  entire reason reconcile.py hashes its flag IDs in the first place.

* `updated_at` uses SQLAlchemy's onupdate= rather than a Postgres trigger, so
  identical behaviour on Postgres and on the SQLite test database. Postgres
  does NOT auto-update a `DEFAULT now()` column on UPDATE.

* `transactions.razorpay_order_id` is deliberately NOT a foreign key: the
  PAYMENT_WITHOUT_ORDER flag exists precisely because that ID has no row in
  `orders`. A FK would make the app's most interesting flag type unstorable.
"""
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, Date, DateTime, ForeignKey, Index,
    Integer, Numeric, Text, UniqueConstraint, func, text,
)
from sqlalchemy.orm import DeclarativeBase, relationship


# BIGSERIAL on Postgres, plain INTEGER on SQLite. SQLite only auto-increments a
# column declared exactly INTEGER PRIMARY KEY - a BIGINT primary key silently
# fails to generate ids there, which breaks the test database and nothing else.
BigIntKey = BigInteger().with_variant(Integer, "sqlite")


REVIEW_STATUSES = ("pending", "confirmed", "dismissed")

FLAG_TYPES = (
    "ORPHAN_ORDER",
    "PAYMENT_NOT_SETTLED",
    "DUPLICATE_SETTLEMENT",
    "AMOUNT_MISMATCH",
    "PAYMENT_WITHOUT_ORDER",
    "UNKNOWN_SETTLEMENT_TRANSACTION",
    "POSSIBLE_MATCH",
)

RUN_SOURCES = ("upload", "demo", "live")


def _in_list(column_name, allowed):
    """Renders a portable `col IN ('a','b')` CHECK constraint."""
    rendered = ", ".join(f"'{value}'" for value in allowed)
    return f"{column_name} IN ({rendered})"


class Base(DeclarativeBase):
    pass


class Merchant(Base):
    """
    A merchant identity. Stores a HASH of the Razorpay key id - never the raw
    key, never the secret. `session_sid` is the fallback identity for the
    upload/demo paths, which work with no connected Razorpay account at all.
    """
    __tablename__ = "merchants"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    razorpay_key_id_hash = Column(Text, unique=True)
    display_key_id = Column(Text)          # masked for display: rzp_test_ab••••1234
    session_sid = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    runs = relationship("ReconciliationRun", back_populates="merchant",
                        cascade="all, delete-orphan")
    flags = relationship("Flag", back_populates="merchant", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(
            "razorpay_key_id_hash IS NOT NULL OR session_sid IS NOT NULL",
            name="merchant_has_some_identity",
        ),
        # Anonymous merchants are looked up by session sid on every request.
        Index("idx_merchants_session_sid", "session_sid"),
    )


class ReconciliationRun(Base):
    """
    One execution of /upload or /demo.

    `consumed_at` is what preserves report_store.pop()'s read-once contract
    WITHOUT destroying the data: pop() returns the newest unconsumed run and
    stamps it, so a dashboard refresh goes back to the empty state exactly as
    before, while the rows stay queryable forever.
    """
    __tablename__ = "reconciliation_runs"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    merchant_id = Column(BigIntKey, ForeignKey("merchants.id", ondelete="CASCADE"),
                         nullable=False)
    session_sid = Column(Text, nullable=False)
    source = Column(Text, nullable=False)
    razorpay_source = Column(Text)     # 'live' | 'mock_fallback' | None
    razorpay_note = Column(Text)
    error_message = Column(Text)
    consumed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    merchant = relationship("Merchant", back_populates="runs")
    matches = relationship("ReconciliationMatch", back_populates="run",
                           cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(_in_list("source", RUN_SOURCES), name="ck_run_source"),
        # PARTIAL index: only unconsumed runs are ever looked up this way, and a
        # run is consumed seconds after insert. Keeps the index proportional to
        # in-flight runs rather than to total history, so it stays cache-resident.
        Index(
            "idx_runs_pending_by_session",
            "session_sid", text("created_at DESC"),
            postgresql_where=text("consumed_at IS NULL"),
            sqlite_where=text("consumed_at IS NULL"),
        ),
        Index("idx_runs_merchant_time", "merchant_id", text("created_at DESC")),
    )


class Order(Base):
    """A merchant's own order record (one row of the uploaded CSV)."""
    __tablename__ = "orders"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    merchant_id = Column(BigIntKey, ForeignKey("merchants.id", ondelete="CASCADE"),
                         nullable=False)
    order_id = Column(Text, nullable=False)       # merchant's own ID, e.g. 'ord_1001'
    amount_paise = Column(BigInteger, nullable=False)
    email = Column(Text)
    order_date = Column(Date)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("amount_paise >= 0", name="ck_orders_amount_non_negative"),
        # Natural key AND the upsert target for a CSV re-upload. In Postgres a
        # UNIQUE constraint IS a btree index, so no separate CREATE INDEX.
        UniqueConstraint("merchant_id", "order_id", name="uq_orders_merchant_order"),
        Index("idx_orders_merchant_date", "merchant_id", "order_date"),
    )


class Transaction(Base):
    """A Razorpay payment."""
    __tablename__ = "transactions"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    merchant_id = Column(BigIntKey, ForeignKey("merchants.id", ondelete="CASCADE"),
                         nullable=False)
    razorpay_payment_id = Column(Text, nullable=False)   # 'pay_101'
    razorpay_order_id = Column(Text)                     # 'ord_1001'; NOT a FK, see module docstring
    amount_paise = Column(BigInteger, nullable=False)
    status = Column(Text)                                # 'captured', 'failed', ...
    method = Column(Text)                                # 'upi', 'card', ...
    email = Column(Text)
    captured_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("amount_paise >= 0", name="ck_transactions_amount_non_negative"),
        UniqueConstraint("merchant_id", "razorpay_payment_id",
                         name="uq_transactions_merchant_payment"),
        Index("idx_transactions_merchant_time", "merchant_id", text("captured_at DESC")),
        Index("idx_transactions_merchant_order", "merchant_id", "razorpay_order_id"),
    )


class ReconciliationMatch(Base):
    """
    A clean order <-> payment pair. Separate from `flags` because a match is
    not a discrepancy and carries no human review decision.
    """
    __tablename__ = "reconciliation_matches"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    merchant_id = Column(BigIntKey, ForeignKey("merchants.id", ondelete="CASCADE"),
                         nullable=False)
    run_id = Column(BigIntKey, ForeignKey("reconciliation_runs.id", ondelete="CASCADE"),
                    nullable=False)
    order_pk = Column(BigIntKey, ForeignKey("orders.id", ondelete="SET NULL"))
    transaction_pk = Column(BigIntKey, ForeignKey("transactions.id", ondelete="SET NULL"))
    amount_paise = Column(BigInteger, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    run = relationship("ReconciliationRun", back_populates="matches")

    __table_args__ = (
        UniqueConstraint("run_id", "order_pk", "transaction_pk", name="uq_match_run_pair"),
        Index("idx_matches_merchant_run", "merchant_id", "run_id"),
    )


class Flag(Base):
    """
    A reconciliation discrepancy plus the human review decision on it.

    review_status (pending/confirmed/dismissed) is a HUMAN decision and is
    orthogonal to whether something matched - matched pairs live in
    ReconciliationMatch and never become flags.
    """
    __tablename__ = "flags"

    id = Column(BigIntKey, primary_key=True, autoincrement=True)
    merchant_id = Column(BigIntKey, ForeignKey("merchants.id", ondelete="CASCADE"),
                         nullable=False)
    flag_key = Column(Text, nullable=False)        # reconcile.py's sha1[:10]
    flag_type = Column(Text, nullable=False)
    review_status = Column(Text, nullable=False, server_default=text("'pending'"),
                           default="pending")
    amount_paise = Column(BigInteger)              # money at risk; NULL when not derivable
    order_pk = Column(BigIntKey, ForeignKey("orders.id", ondelete="SET NULL"))
    transaction_pk = Column(BigIntKey, ForeignKey("transactions.id", ondelete="SET NULL"))
    external_order_ref = Column(Text)              # Razorpay-side order id with no merchant row
    settlement_ref = Column(Text)
    message = Column(Text, nullable=False)
    ai_explanation = Column(Text)
    ai_action = Column(Text)
    explanation_source = Column(Text)              # 'ai' | 'fallback' | 'cached'
    confidence = Column(Numeric(3, 2))             # POSSIBLE_MATCH only
    first_seen_run_id = Column(BigIntKey, ForeignKey("reconciliation_runs.id", ondelete="SET NULL"))
    last_seen_run_id = Column(BigIntKey, ForeignKey("reconciliation_runs.id", ondelete="SET NULL"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    merchant = relationship("Merchant", back_populates="flags")

    __table_args__ = (
        CheckConstraint(_in_list("review_status", REVIEW_STATUSES), name="ck_flag_review_status"),
        CheckConstraint(_in_list("flag_type", FLAG_TYPES), name="ck_flag_type"),
        # The upsert target. Re-running reconciliation on the same data hits
        # this and keeps the existing review_status.
        UniqueConstraint("merchant_id", "flag_key", name="uq_flags_merchant_key"),
        # THE aggregate index. Equality columns first, sort/range column last,
        # so `merchant_id = ? AND review_status = ?` walks one contiguous btree
        # range. INCLUDE(amount_paise) makes the money-at-risk SUM index-only
        # (Heap Fetches: 0) - the heap is never touched.
        Index(
            "idx_flags_merchant_status_time",
            "merchant_id", "review_status", text("created_at DESC"),
            postgresql_include=["amount_paise"],
        ),
        # Serves "how many AMOUNT_MISMATCH are still pending" - all equality.
        Index("idx_flags_merchant_type_status", "merchant_id", "flag_type", "review_status"),
    )
