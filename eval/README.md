# Fuzzy-match evaluation harness

Measures whether `fuzzy_match.py`'s match / no-match decision is actually
correct. Nothing in `eval/` modifies app code, prompts, or `.env` - it only
imports and calls the existing `fuzzy_match` module.

## What is actually being measured (read this first)

`find_fuzzy_matches()` decides "same transaction or not" using a fully
deterministic score - `_score_candidate()` adds points for amount match,
email match, and date proximity - compared against `CONFIDENCE_THRESHOLD`
(0.5). **OpenAI is only called after that decision is already made**, purely
to phrase the plain-English explanation shown to the finance team. It never
sees a rejected pair, and it cannot flip a match into a non-match or vice
versa (its own failure path is a template sentence, not a re-decision).

So this harness evaluates the scoring/threshold logic - that's where the
actual matching accuracy lives. It is not evaluating "is the AI good at
matching," because the AI doesn't make the matching decision here.

## The dataset - review this before trusting any number

`dataset.jsonl` has 34 hand-drafted order/payment pairs, one JSON object per
line:

```json
{"id": "case_021", "order": {...}, "payment": {...}, "label": "no_match", "reason": "..."}
```

- `label` is the ground truth a human reconciler would assign.
- `reason` explains *why* - useful when a row turns out to be misclassified.

**These labels were drafted by an LLM (me) based on realistic scenarios, not
verified against real merchant data.** Before you trust any precision/recall
number from this harness, read through `dataset.jsonl` yourself and fix any
label you disagree with. Several rows are deliberately adversarial - e.g.
`case_021` and `case_034` are partial payments where amount is wildly off but
email+date alone still clear the 0.5 threshold, which is exactly the kind of
disagreement a human reviewer might have with the current scoring formula.
If you decide those *should* count as matches, flip the label and re-run.

The dataset spans three groups:
- **Clean true matches** (`case_001`-`case_009`): unambiguous, should score high.
- **Clean true non-matches** (`case_010`-`case_018`): unambiguous, should score low.
- **Hard edge cases** (`case_019`-`case_034`): rounding, boundary timestamps
  (exactly 1 day / exactly 3 days), near-duplicate order IDs, partial
  payments/refunds. This is where the metric earns its keep - a matcher that
  scores 100% on the clean cases but fails most of the hard ones is not
  actually reliable in production.

## Running it

```bash
python eval/run_eval.py                      # mocked - free, deterministic, no API key needed
python eval/run_eval.py --live                # hits the real OpenAI API - costs money, needs OPENAI_API_KEY
python eval/run_eval.py --prompt-version v2   # tag this run (defaults to config.OPENAI_MODEL)
```

By default, `_openai_reasoning()` is monkeypatched to replay a small set of
real, previously-recorded responses from `cached_responses.json` (keyed by
`order_id|payment_id`). Any pair not in that cache falls back to
`fuzzy_match.py`'s own built-in template sentence - the exact same one the
app shows in production if OpenAI itself is down. No response is ever
fabricated by the eval harness; the OpenAI text plays no role in the metrics.

`--live` removes the mock and calls the real API for every candidate that
clears the threshold. It will not change precision/recall/F1, since those
are computed from the deterministic score - use `--live` only if you want to
sanity-check the real explanation text, not to "improve the numbers."

## Reading the output

- **Precision** - of everything the matcher flagged as a match, what fraction
  actually were? Low precision means finance keeps getting handed suggestions
  that turn out to be unrelated transactions (wasted review time, or worse, a
  wrong transaction gets linked).
- **Recall** - of everything that actually was a match, what fraction did the
  matcher find? Low recall means real matches are silently left as unresolved
  `ORPHAN_ORDER` / `PAYMENT_WITHOUT_ORDER` flags for a human to find manually.
- **F1** - harmonic mean of the two, one number to track over time.
- **Confusion matrix** - TP/FP/TN/FN counts behind those percentages.
- **Misclassified rows** - the specific cases the matcher got wrong, each
  tagged `FALSE POSITIVE` (flagged as a match, shouldn't have been) or
  `FALSE NEGATIVE` (should have been flagged, wasn't), with the confidence
  score and the hand-written reason for the ground-truth label. Start here
  when deciding whether to touch `_score_candidate`'s weights or threshold.

Every run is saved to `eval/results/<version>_<timestamp>.json` (git-ignored
if you add it to `.gitignore` - these are just local run logs) with the full
metrics and per-row predictions, so nothing is lost between runs.

## Comparing two versions

Say you change `CONFIDENCE_THRESHOLD` from 0.5 to 0.6, or reweight the amount
score in `_score_candidate`. To compare before/after:

```bash
python eval/run_eval.py --prompt-version before
# make your change to fuzzy_match.py
python eval/run_eval.py --prompt-version after
```

The second run automatically prints a one-line diff against the most
recently modified file in `eval/results/`:

```
vs previous run (before, before_20260910T163703Z.json): precision 0.833->0.900 (+0.067), recall 0.882->0.882 (+0.000), f1 0.857->0.891 (+0.034)
```

For a deeper look than the one-line diff, open both JSON files in
`eval/results/` and diff the `rows` arrays directly - that shows exactly
which case IDs flipped from correct to wrong (or vice versa) between the two
versions.

## Why "prompt version" if there's no prompt being evaluated?

The `--prompt-version` flag is a generic run label, not tied specifically to
an OpenAI prompt - it defaults to `config.OPENAI_MODEL` since that's the
closest thing this codebase has to a "version" for the AI-adjacent part of
the matcher. Use it to tag whatever you actually changed (a threshold, a
scoring weight, a model name) so `eval/results/` stays legible over time.
