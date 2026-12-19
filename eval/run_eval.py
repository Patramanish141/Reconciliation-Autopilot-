"""
Evaluation harness for fuzzy_match.py's match / no-match decision.

WHAT THIS MEASURES
-------------------
fuzzy_match.find_fuzzy_matches() decides whether an orphan order and an
unmatched payment are "the same transaction" using a deterministic score
(fuzzy_match._score_candidate: amount + email + date proximity) compared
against fuzzy_match.CONFIDENCE_THRESHOLD. OpenAI is only called *after* that
decision, to phrase the plain-English explanation shown to the finance team -
it never sees a rejected pair and can never flip a decision. So this harness
evaluates the scoring/threshold logic, not the OpenAI call. See eval/README.md
for the full reasoning behind that scope choice.

IMPORTANT: eval/dataset.jsonl is a hand-written, LLM-drafted set of labels.
Review every "label" and "reason" in that file yourself before trusting any
number this script prints - a wrong ground-truth label produces a confident,
wrong metric.

USAGE
-----
    python eval/run_eval.py                      # mocked OpenAI calls (free, deterministic)
    python eval/run_eval.py --live                # real OpenAI calls (costs money, needs OPENAI_API_KEY)
    python eval/run_eval.py --prompt-version v2   # tag this run for later comparison
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

# fuzzy_match.py, config.py etc. live one directory up from eval/.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import fuzzy_match  # noqa: E402  (import after sys.path fix)

EVAL_DIR = os.path.dirname(os.path.abspath(__file__))
DATASET_FILE = os.path.join(EVAL_DIR, "dataset.jsonl")
CACHED_RESPONSES_FILE = os.path.join(EVAL_DIR, "cached_responses.json")
RESULTS_DIR = os.path.join(EVAL_DIR, "results")


def load_dataset(path):
    """Each line is one order/payment pair plus its hand-reviewed ground truth."""
    cases = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            cases.append(json.loads(line))
    return cases


def load_cached_responses(path):
    with open(path, "r", encoding="utf-8") as f:
        cache = json.load(f)
    cache.pop("_comment", None)
    return cache


def install_mocked_reasoning(cache):
    """
    Replace fuzzy_match._openai_reasoning with a version that never calls the
    network: known pairs replay a real recorded response, unknown pairs get
    the same crash-proof template fuzzy_match.py itself falls back to when
    OpenAI is unavailable. Returns the original function so it can be restored.
    """
    original_reasoning = fuzzy_match._openai_reasoning

    def mocked_reasoning(order, payment, reasons):
        key = f"{order['order_id']}|{payment['id']}"
        if key in cache:
            return cache[key], "cached"

        # No recorded response for this pair - reuse fuzzy_match's own
        # fallback path (built from `reasons`, not the network) so we don't
        # duplicate that template string here.
        real_client, fuzzy_match.client = fuzzy_match.client, None
        try:
            return original_reasoning(order, payment, reasons)
        finally:
            fuzzy_match.client = real_client

    fuzzy_match._openai_reasoning = mocked_reasoning
    return original_reasoning


def predict(order, payment):
    """
    Runs one order/payment pair through the real matcher exactly the way
    run_fuzzy_matching() does in production: a single-candidate call to
    find_fuzzy_matches(). Returns (predicted_label, confidence_score).
    """
    suggestions = fuzzy_match.find_fuzzy_matches([order], [payment])
    if suggestions:
        return "match", suggestions[0]["confidence"]

    # No suggestion means it never cleared CONFIDENCE_THRESHOLD - recompute
    # the score directly so the report can still show *how close* it was.
    score, _reasons = fuzzy_match._score_candidate(order, payment)
    return "no_match", round(score, 2)


def evaluate(cases):
    rows = []
    for case in cases:
        predicted_label, confidence = predict(case["order"], case["payment"])
        rows.append({
            "id": case["id"],
            "order_id": case["order"]["order_id"],
            "payment_id": case["payment"]["id"],
            "true_label": case["label"],
            "predicted_label": predicted_label,
            "confidence": confidence,
            "reason": case["reason"],
        })
    return rows


def score_rows(rows):
    """Precision/recall/F1 treating 'match' as the positive class."""
    tp = sum(1 for r in rows if r["true_label"] == "match" and r["predicted_label"] == "match")
    fp = sum(1 for r in rows if r["true_label"] == "no_match" and r["predicted_label"] == "match")
    tn = sum(1 for r in rows if r["true_label"] == "no_match" and r["predicted_label"] == "no_match")
    fn = sum(1 for r in rows if r["true_label"] == "match" and r["predicted_label"] == "no_match")

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0

    return {
        "true_positive": tp,
        "false_positive": fp,
        "true_negative": tn,
        "false_negative": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def print_report(metrics, rows, prompt_version):
    print(f"\n=== Fuzzy-match eval: {prompt_version} ===")
    print(f"Cases: {len(rows)}")
    print(f"Precision: {metrics['precision']:.3f}   Recall: {metrics['recall']:.3f}   F1: {metrics['f1']:.3f}")
    print("\nConfusion matrix (positive class = 'match'):")
    print(f"  TP={metrics['true_positive']}  FP={metrics['false_positive']}  "
          f"TN={metrics['true_negative']}  FN={metrics['false_negative']}")

    wrong = [r for r in rows if r["true_label"] != r["predicted_label"]]
    print(f"\nMisclassified rows ({len(wrong)}):")
    if not wrong:
        print("  (none)")
    for r in wrong:
        kind = "FALSE POSITIVE" if r["predicted_label"] == "match" else "FALSE NEGATIVE"
        print(f"  [{kind}] {r['id']} ({r['order_id']} / {r['payment_id']}) "
              f"confidence={r['confidence']} - {r['reason']}")


def find_previous_result(results_dir, current_path):
    if not os.path.isdir(results_dir):
        return None
    candidates = [
        os.path.join(results_dir, name)
        for name in os.listdir(results_dir)
        if name.endswith(".json")
    ]
    candidates = [p for p in candidates if os.path.abspath(p) != os.path.abspath(current_path)]
    if not candidates:
        return None
    candidates.sort(key=os.path.getmtime)
    return candidates[-1]


def print_diff_vs_previous(previous_path, metrics, prompt_version):
    with open(previous_path, "r", encoding="utf-8") as f:
        previous = json.load(f)

    prev_metrics = previous["metrics"]
    prev_version = previous["prompt_version"]

    def delta(key):
        return metrics[key] - prev_metrics[key]

    print(
        f"\nvs previous run ({prev_version}, {os.path.basename(previous_path)}): "
        f"precision {prev_metrics['precision']:+.3f}->{metrics['precision']:.3f} ({delta('precision'):+.3f}), "
        f"recall {prev_metrics['recall']:+.3f}->{metrics['recall']:.3f} ({delta('recall'):+.3f}), "
        f"f1 {prev_metrics['f1']:+.3f}->{metrics['f1']:.3f} ({delta('f1'):+.3f})"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--live", action="store_true",
        help="Call the real OpenAI API for match explanations instead of replaying cached ones. "
             "Costs money and needs OPENAI_API_KEY set. Does NOT change any precision/recall number, "
             "since the match/no-match decision never depends on OpenAI - see module docstring."
    )
    parser.add_argument(
        "--prompt-version", default=None,
        help="Tag for this run, used in the results filename and the vs-previous-run diff. "
             "Defaults to config.OPENAI_MODEL (e.g. 'gpt-5-mini')."
    )
    args = parser.parse_args()

    prompt_version = args.prompt_version or fuzzy_match.config.OPENAI_MODEL

    original_reasoning = None
    if not args.live:
        cache = load_cached_responses(CACHED_RESPONSES_FILE)
        original_reasoning = install_mocked_reasoning(cache)

    try:
        cases = load_dataset(DATASET_FILE)
        rows = evaluate(cases)
    finally:
        if original_reasoning is not None:
            fuzzy_match._openai_reasoning = original_reasoning

    metrics = score_rows(rows)
    print_report(metrics, rows, prompt_version)

    os.makedirs(RESULTS_DIR, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    result_path = os.path.join(RESULTS_DIR, f"{prompt_version}_{timestamp}.json")

    previous_path = find_previous_result(RESULTS_DIR, result_path)

    with open(result_path, "w", encoding="utf-8") as f:
        json.dump({
            "prompt_version": prompt_version,
            "live": args.live,
            "timestamp": timestamp,
            "metrics": metrics,
            "rows": rows,
        }, f, indent=2)
    print(f"\nResults written to {os.path.relpath(result_path, REPO_ROOT)}")

    if previous_path:
        print_diff_vs_previous(previous_path, metrics, prompt_version)
    else:
        print("\n(no previous run found to compare against)")


if __name__ == "__main__":
    main()
