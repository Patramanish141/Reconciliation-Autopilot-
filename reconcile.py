import json
import csv
import hashlib

import config


def inr(paise):
    return f"₹{paise/100:.2f}"


def _flag_id(flag_type, *parts):
    """Stable ID for a flag based on its type + key fields, so re-running
    reconciliation on the same underlying data doesn't lose confirm/dismiss state."""
    raw = flag_type + "|" + "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode()).hexdigest()[:10]


def run_reconciliation(transactions_file=None, settlements_file=None, orders_file=None):
    """
    Run reconciliation and return results dict.
    results = {
        'matched': [ ... ],
        'flags': [ ... ]
    }
    Defaults to config.py paths if not explicitly provided (e.g. by an upload route).
    """
    transactions_file = transactions_file or config.TRANSACTIONS_FILE
    settlements_file = settlements_file or config.SETTLEMENTS_FILE
    orders_file = orders_file or config.ORDERS_FILE

    with open(transactions_file, 'r') as f:
        transactions_data = json.load(f)
    transactions = transactions_data.get('items', [])

    with open(settlements_file, 'r') as f:
        settlements_data = json.load(f)
    settlements = settlements_data.get('items', [])

    merchant_orders = []
    with open(orders_file, 'r') as f:
        reader = csv.DictReader(f)
        for row in reader:
            merchant_orders.append(row)

    transactions_by_id = {t['id']: t for t in transactions}
    transactions_by_order = {t.get('order_id'): t for t in transactions if t.get('order_id')}

    settlement_transactions = []
    for s in settlements:
        for tx_id in s.get('transactions', []):
            settlement_transactions.append({
                'settlement_id': s['id'],
                'transaction_id': tx_id,
                'settlement_amount': s['amount']
            })

    results = {'matched': [], 'flags': []}

    for order in merchant_orders:
        order_id = order['order_id']
        order_amount = int(order['amount'])
        tx = transactions_by_order.get(order_id)

        if not tx:
            results['flags'].append({
                'id': _flag_id('ORPHAN_ORDER', order_id),
                'type': 'ORPHAN_ORDER',
                'order_id': order_id,
                'amount_paise': order_amount,
                'message': f"Order {order_id} ({inr(order_amount)}) has no corresponding Razorpay payment."
            })
            continue

        tx_id = tx['id']
        tx_amount = tx['amount']
        matching_settlements = [s for s in settlement_transactions if s['transaction_id'] == tx_id]

        if len(matching_settlements) == 0:
            results['flags'].append({
                'id': _flag_id('PAYMENT_NOT_SETTLED', order_id, tx_id),
                'type': 'PAYMENT_NOT_SETTLED',
                'order_id': order_id,
                'transaction_id': tx_id,
                'amount_paise': tx_amount,
                'message': f"Payment {tx_id} for order {order_id} ({inr(tx_amount)}) was captured but not found in any settlement."
            })
        elif len(matching_settlements) > 1:
            # No 'amount_paise': the exposure here is whatever was over-credited,
            # and settlement_amount is the whole BATCH total rather than this
            # payment's share of it, so there is no honest figure to report.
            # Deliberately absent (NULL) rather than a misleading number or 0.
            results['flags'].append({
                'id': _flag_id('DUPLICATE_SETTLEMENT', order_id, tx_id),
                'type': 'DUPLICATE_SETTLEMENT',
                'order_id': order_id,
                'transaction_id': tx_id,
                'message': f"Payment {tx_id} for order {order_id} appears in {len(matching_settlements)} settlements (possible duplicate credit)."
            })
        else:
            settlement = matching_settlements[0]
            settlement_amount = settlement['settlement_amount']
            if tx_amount != settlement_amount:
                results['flags'].append({
                    'id': _flag_id('AMOUNT_MISMATCH', order_id, tx_id),
                    'type': 'AMOUNT_MISMATCH',
                    'order_id': order_id,
                    'transaction_id': tx_id,
                    # The money at risk is the DIFFERENCE, not the gross payment -
                    # the bulk of the payment did settle correctly.
                    'amount_paise': tx_amount - settlement_amount,
                    'message': f"Payment {tx_id} was {inr(tx_amount)} but settled as {inr(settlement_amount)}. Difference: {inr(tx_amount - settlement_amount)} (fee or error)."
                })
            else:
                results['matched'].append({
                    'order_id': order_id,
                    'transaction_id': tx_id,
                    'amount': tx_amount
                })

    for tx in transactions:
        if tx.get('order_id') not in [o['order_id'] for o in merchant_orders]:
            results['flags'].append({
                'id': _flag_id('PAYMENT_WITHOUT_ORDER', tx.get('order_id'), tx['id']),
                'type': 'PAYMENT_WITHOUT_ORDER',
                'order_id': tx.get('order_id'),
                'transaction_id': tx['id'],
                'amount_paise': tx['amount'],
                'message': f"Payment {tx['id']} ({inr(tx['amount'])}) has no matching order record from merchant."
            })

    known_tx_ids = set(transactions_by_id.keys())
    for s in settlement_transactions:
        if s['transaction_id'] not in known_tx_ids:
            # No 'amount_paise': the referenced transaction is unknown, so its
            # amount is genuinely unknowable from the data we have. Deliberately
            # absent (NULL) rather than a misleading number or 0.
            results['flags'].append({
                'id': _flag_id('UNKNOWN_SETTLEMENT_TRANSACTION', s['settlement_id'], s['transaction_id']),
                'type': 'UNKNOWN_SETTLEMENT_TRANSACTION',
                'settlement_id': s['settlement_id'],
                'transaction_id': s['transaction_id'],
                'message': f"Settlement {s['settlement_id']} references unknown transaction {s['transaction_id']}."
            })

    return results


if __name__ == "__main__":
    results = run_reconciliation()
    with open(config.RAW_REPORT_FILE, 'w') as f:
        json.dump(results, f, indent=2)
    print(f"Report saved to {config.RAW_REPORT_FILE}")
