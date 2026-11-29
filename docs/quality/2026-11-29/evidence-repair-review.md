# Evidence quality repair — 2026-11-29

This change repairs evidence handling after the DeepSeek Flash migration. It
does not establish that either model is better. Historical digests, evidence
cards, delivery records and quality reports are retained unchanged.

## Behavior

- Numeric checks normalize currency prefixes, Chinese magnitudes, English
  cardinal/count units, percentages and exchange-rate denominators. Explicit
  currencies/count dimensions are checked separately; untyped magnitude-only
  legacy evidence remains compatible. Model versions, years, URLs and display
  modes are not monetary/quantity claims.
- A claim is classified as `supported`, `extraction_miss` (present in captured
  text but omitted by the old number extractor), `headline_only`, or
  `unsupported` (absent from this article's captured evidence). These are
  evidence-availability classifications, not truth/falsehood verdicts.
- Quality schema 2 preserves item-level `unsupported_ratio` and adds evidence
  coverage, title-only numeric claims and claim-level provenance. Do not compare
  schema 1 directly with schema 2. Window summaries refuse to average mixed
  versions. Hermes exports carry the quality schema and repair status.
- Recovery applies to important items from every publisher, including failed
  SCMP/FT/CoinDesk fetches. Priority is the triage score (or legacy score), with
  at most three searches per digest and two fetches per target. HTTPS whitelist,
  same-event titles, matching article text and a 200-character minimum are
  required. Actual search rank, URL, publisher, timestamp and normalized text
  hash are retained. The original publisher/URL are never relabeled.
- An item without fulltext becomes a deterministic, attributed source bulletin.
  It retains the source headline and link, may therefore contain English, and
  does not invent analysis. Existing three-label layout remains compatible.
  Old generated lead/editorial text is removed when thin analysis is discarded;
  the quick-read section is subsequently built from the final article blocks.
  Thin items do not enter self-media topic generation.
- Evidence-driven repair is enabled. Numeric issues trigger a bounded local
  repair regardless of judge score or judge outage. At score 6 or below,
  judge issues naming a specific article ID also trigger local repair. Global
  issues that cannot be mapped to an article are recorded, not used to rewrite
  unrelated material. At most three items invoke a model; additional issues or
  failed/invalid repairs fall back to source bulletins. Article IDs, source
  lines, layout and numeric support are checked before acceptance.
- Judge failure is recorded as `overall=null` with a failure status, never 10/10.
  Final reports persist judge model/status/score, whether repair was triggered,
  and each item's accepted/fallback/unresolved outcome. Provider-rejected
  source-only editions continue to skip subsequent AI calls.

## Offline replay

The following reruns the new validator on **unchanged historical drafts**. It
does not regenerate articles or demonstrate the effect of future model repairs.
`headline_only` is reported separately from unsupported evidence in schema 2.

| AM date | Archived flagged items (schema 1) | Replayed unsupported items (schema 2) | Items with headline-only numeric support |
|---|---:|---:|---:|
| 11-20 | 3/13 | 2/13 | 0 |
| 11-21 | 4/13 | 3/13 | 1 |
| 11-23 | 4/13 | 4/13 | 0 |
| 11-24 | 2/12 | 2/12 | 1 |
| 11-25 | 4/13 | 3/13 | 2 |
| 11-26 | 1/13 | 1/13 | 0 |
| 11-27 | 2/12 | 1/12 | 0 |
| 11-28 | 2/13 | 2/13 | 0 |
| 11-29 | 5/13 | 1/13 | 1 |

On November 29, `20 people` and the WLFI dollar-prefixed token prices no longer
produce false alarms. The Ukraine figures are separated into summary support
and headline-only support. `1 USD` in the Iran exchange rate matches the source's
implicit “per dollar” denominator. The remaining unsupported item is the
Blackwell story's $3 million historical comparison, absent from that item's
evidence card. This is a local evidence gap, not proof the number is false.

Using the **same new validator** on both periods, Nov 24–26 gives 6/38 items
(15.8%) and Nov 27–29 gives 4/38 (10.5%). Source contents and schedules differ;
these observational results still cannot isolate a causal model improvement.

Reproduce without network access, model calls, delivery or archive writes:

```bash
python -m digest.quality_replay 2026-11-24-AM 2026-11-25-AM 2026-11-26-AM 2026-11-27-AM 2026-11-28-AM 2026-11-29-AM
```

## Controlled model comparison

The optional command sends exactly the same frozen evidence to each writer,
then asks each judge to score exactly the same historical draft. It performs
no searches, delivery or model repair retries. Failed model calls, damaged
layout and substituted citations are failures, not passing scores. It makes
two logical calls per model per run key; the existing API client may retry
transient transport errors or empty reasoning output.

```bash
python -m digest.quality_replay 2026-11-29-AM --models deepseek-flash deepseek-v4-pro
```

This requires `DEEPSEEK_API_KEY` in the process environment and incurs provider
usage. It was **not run live** during this repair because no key was available.
Offline tests inject model responses to verify that material, prompts and judge
drafts remain identical across models. An actual multi-day comparison is still
needed before choosing to restore Pro.

To test a separate production judge without changing every pipeline stage:

```bash
export DIGEST_CRITIQUE_MODEL=deepseek-v4-pro
```

The default remains DeepSeek Flash. A matching number alone does not establish
the correct entity, attribution, causal inference, publication date or factual
truth; these checks complement source review rather than replace it.
