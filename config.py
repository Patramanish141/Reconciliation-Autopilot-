"""
Central configuration for Reconciliation Autopilot.
Import from here instead of hardcoding paths/model names in every file.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# --- Data file paths ---
DATA_DIR = os.getenv("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)

TRANSACTIONS_FILE = os.path.join(DATA_DIR, "transactions.json")
SETTLEMENTS_FILE = os.path.join(DATA_DIR, "settlements.json")
ORDERS_FILE = os.path.join(DATA_DIR, "merchant_orders.csv")

# Live Razorpay data gets its OWN files, separate from the mock demo data above.
# These used to share the same paths, which meant checking the "use live data"
# box would silently overwrite the mock dataset - breaking the demo path even
# after unchecking the box again. Keeping them separate means either mode is
# always available, independent of what you last ran.
LIVE_TRANSACTIONS_FILE = os.path.join(DATA_DIR, "live_transactions.json")
LIVE_SETTLEMENTS_FILE = os.path.join(DATA_DIR, "live_settlements.json")

RAW_REPORT_FILE = os.path.join(DATA_DIR, "reconciliation_report.json")
ENHANCED_REPORT_FILE = os.path.join(DATA_DIR, "enhanced_report.json")
FLAG_STATUS_FILE = os.path.join(DATA_DIR, "flag_status.json")

UPLOAD_FOLDER = "uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# --- Database ---
# Credentials live ONLY in the environment - never in this file, never in git.
# Example: postgresql+psycopg2://recon_user:secret@localhost:5432/reconciliation
#
# Falls back to a local SQLite file when DATABASE_URL is unset so `python app.py`
# still works on a fresh clone with no Postgres running. Production must set
# DATABASE_URL explicitly; DATABASE_URL_IS_FALLBACK lets callers warn about it.
DATABASE_URL = os.getenv("DATABASE_URL")
DATABASE_URL_IS_FALLBACK = DATABASE_URL is None
if DATABASE_URL_IS_FALLBACK:
    DATABASE_URL = "sqlite:///" + os.path.abspath(os.path.join(DATA_DIR, "reconciliation.db"))

# Echo every statement to stdout - useful when explaining query behaviour.
DATABASE_ECHO = os.getenv("DATABASE_ECHO", "false").lower() == "true"

# --- OpenAI settings ---
# Switched from Gemini's free tier, which hit both a per-minute AND a 20-per-day
# hard cap - unworkable for iterating on a demo. Paid OpenAI credit has much
# higher headroom, so this is the reliable choice for the remaining days before
# the deadline.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5-mini")
OPENAI_TIMEOUT_SECONDS = int(os.getenv("OPENAI_TIMEOUT_SECONDS", "8"))
OPENAI_MAX_RETRIES = int(os.getenv("OPENAI_MAX_RETRIES", "1"))
# Cap on concurrent OpenAI calls. Uncapped (one thread per flag) is fine for a
# handful of flags but could still be excessive on a much larger uploaded
# dataset - extra flags beyond this cap queue and run as earlier ones finish.
OPENAI_MAX_CONCURRENT_CALLS = int(os.getenv("OPENAI_MAX_CONCURRENT_CALLS", "8"))
# OpenAI's paid tier RPM limits are far higher than Gemini's free tier, but
# still finite - keep a generous-but-real cap as a safety net rather than
# assuming unlimited throughput. Raise via env var if your usage tier allows more.
OPENAI_RPM_LIMIT = int(os.getenv("OPENAI_RPM_LIMIT", "60"))

# --- Razorpay settings ---
# These are the app owner's own keys (from .env) - used as the default/fallback
# when a visiting merchant hasn't connected their own Razorpay account via the
# "Connect Razorpay Account" flow (see accounts.py + app.py's /connect route).
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
RAZORPAY_TEST_MODE = os.getenv("RAZORPAY_TEST_MODE", "true").lower() == "true"

# --- Flask session signing ---
# Only signs the session cookie (which holds a random per-connection token, never
# the merchant's actual API secret) - so a fresh random key on every restart is
# fine for this prototype. Set SECRET_KEY in .env for stable sessions across restarts.
SECRET_KEY = os.getenv("SECRET_KEY") or os.urandom(32).hex()

# --- Fallback explanations (used when Gemini fails / times out) ---
# Keeps the dashboard from ever showing a broken/blank message during a live demo.
FALLBACK_EXPLANATIONS = {
    "ORPHAN_ORDER": {
        "explanation": "This order exists in your internal records but has no matching Razorpay payment. This usually means the payment failed silently, was never initiated, or was recorded manually without going through checkout.",
        "action": "Check with the customer whether payment was completed elsewhere, or correct the order record if it was entered in error."
    },
    "PAYMENT_NOT_SETTLED": {
        "explanation": "This payment was successfully captured by Razorpay but hasn't appeared in any settlement batch yet. Settlements can take T+1 to T+3 business days depending on your account type.",
        "action": "Wait for the next settlement cycle. If it's been more than 3 business days, raise a ticket with Razorpay support."
    },
    "DUPLICATE_SETTLEMENT": {
        "explanation": "The same payment appears in more than one settlement batch, which could mean you were credited twice for the same transaction, or there's a data sync issue.",
        "action": "Verify your bank statement for a duplicate credit before assuming it's a reporting glitch — if duplicated, expect Razorpay to reverse the extra credit."
    },
    "AMOUNT_MISMATCH": {
        "explanation": "The settled amount differs from the original payment amount. This is most commonly explained by Razorpay's transaction fees and applicable taxes being deducted before settlement.",
        "action": "Cross-check the difference against your current Razorpay fee schedule. If it doesn't match expected fees, flag it to Razorpay support."
    },
    "PAYMENT_WITHOUT_ORDER": {
        "explanation": "Razorpay shows a successful payment that has no corresponding order in your internal system. This can happen with test transactions, manually created payment links, or a sync delay between systems.",
        "action": "Search your system by customer email/date for a matching order. If none exists, confirm this wasn't a test or duplicate payment link."
    },
    "UNKNOWN_SETTLEMENT_TRANSACTION": {
        "explanation": "A settlement references a transaction ID that doesn't appear in your payment records. This is unusual and may indicate a data export gap or a transaction from outside the selected date range.",
        "action": "Re-fetch transaction data for a wider date range before treating this as an anomaly."
    },
}

DEFAULT_FALLBACK = {
    "explanation": "Automated explanation is temporarily unavailable.",
    "action": "Please review this flag manually."
}
