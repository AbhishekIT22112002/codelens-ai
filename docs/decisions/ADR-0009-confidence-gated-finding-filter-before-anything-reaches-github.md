# ADR-0009: Confidence-gated finding filter before anything reaches GitHub

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The product's core principle is Signal > Noise. Every comment posted spends the reviewer's
attention and the bot's credibility. A tool that posts fifteen style nits alongside one real
breaking change has hidden the breaking change.

## Decision

No finding reaches GitHub without passing an explicit filter pipeline:

1. **Confidence gate** — drop below `FINDING_CONFIDENCE_THRESHOLD` (default 0.70).
2. **Evidence validation** — every claim must reference a symbol, edge or tool finding that
   actually exists in the evidence bundle; unsupported findings are dropped, not softened.
3. **Line-scope filter** — the finding must land on a line the PR touched (plus 3 lines of
   context). Pre-existing issues are reported in the summary, never as inline comments.
4. **Deduplication** — by `dedupe_key` (category + path + bucketed line + normalised title).
5. **Severity gate** — below `MIN_SEVERITY_TO_PUBLISH` (default `medium`) goes to the dashboard
   only.
6. **Cap** — at most `MAX_INLINE_COMMENTS` (default 15), highest severity x confidence first.

Everything filtered out is still persisted with `status=SUPPRESSED`, so precision can be measured
rather than guessed.

## Consequences

- Comment volume is bounded and predictable regardless of model behaviour.
- Suppressed findings give us the data to tune thresholds against real outcomes.
- Real issues will occasionally be withheld. For a review bot, a false positive costs far more
  trust than a false negative costs value.

## Alternatives considered

- **Post everything, let users filter** — the standard failure mode of AI review tools.
- **Model self-reported confidence alone** — LLM confidence is not calibrated; it is one input to
  the gate, not the gate.
