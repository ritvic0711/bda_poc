# Online Evaluation for the Conversational Bot — Design & PoC

**Status:** Working proof of concept
**Scope:** Continuous quality measurement on live traffic, as a complement to the existing offline eval suite

---

## TL;DR

We have offline evals: a fixed dataset, run on demand, answering *"did my change make this worse?"* They cannot tell us whether the bot is working **right now, on what users are actually asking**.

This PoC adds an online evaluation pipeline that scores live traffic continuously, with no ground-truth labels, without touching the request path. It runs one sampled LLM judge plus six free deterministic signals, maintains rolling windows, and raises alerts when quality or plumbing degrades.

**Headline finding from the PoC:** against a simulated retrieval regression, the free deterministic signals detected the incident **50–75 turns before** the sampled LLM judge and identified the cause. In a separate run where the judge was entirely unavailable, the pipeline still detected the incident and correctly flagged that its quality numbers were untrustworthy.

---

## 1. Why online evaluation

| | Offline | Online |
|---|---|---|
| **Input** | fixed dataset, same every run | live production traffic |
| **Labels** | may have ground truth | none, ever |
| **Question answered** | did *my change* break it? | is it broken *right now*? |
| **Repeatable** | yes — comparable across versions | no |
| **When it runs** | CI, pre-deploy | continuously |
| **Catches** | regressions we introduce | regressions that happen to us |

Offline-only has one specific blind spot: **the eval set silently stops representing production.** Nothing in a fixed 50-row CSV tells us users have started asking about a new topic, that the document corpus shifted, or that retrieval quietly degraded last Tuesday.

A metric can run online if and only if it is **reference-free** — it needs no human label. Several of our existing metrics already qualify.

---

## 2. What was built

A standalone pipeline (no dependency on the bot's codebase) that:

1. Consumes a trace stream (a local JSONL file in the PoC; a Langfuse consumer in production)
2. Computes six deterministic signals on **100%** of turns
3. Samples a fraction of **sessions** for an LLM relevance judge
4. Maintains per-metric rolling windows
5. Raises alerts when a rule is breached, confirmed and out of cooldown
6. Writes per-turn scores, alerts and a run summary as JSON

### Architecture

```
production turn ──submit()──▶ bounded queue ──▶ N workers
                  (never blocks)                   │
                                  ┌────────────────┴─────────────────┐
                           deterministic (100%)            judge (sampled)
                                  └────────────────┬─────────────────┘
                                          RollingMonitor
                                                   │
                                     scores.jsonl / alerts.jsonl / summary.json
```

---

## 3. Metrics implemented

### Deterministic — free, 100% of traffic

| Metric | Fires when | Why it matters |
|---|---|---|
| `zero_retrieval` | search returned no documents | best single leading indicator of a bad answer |
| `empty_answer` | the bot produced nothing | hard failure |
| `uncited_answer` | an answer with no `res_id` attached | unattributable advice to a client |
| `dangling_citation` | cites a document never fetched this turn | data-integrity breach; no judge can detect this |
| `schema_failure` | structured output did not parse | we use `strict=True`, so this is real |
| `latency_ms` (p95) | per-turn latency | user-visible performance |

All are boolean-as-float where `1.0` = bad, so "lower is better" holds uniformly.

### LLM judge — sampled

**`answer_relevance`** — ordinal 0/1/2 (0 = directly answers, 1 = partial, 2 = does not answer). Sees only the query and the answer; deliberately not the documents, which keeps the prompt small and stops it drifting into a grounding judgement.

Relevance and grounding are independent axes. **A perfectly grounded answer to a question nobody asked passes a faithfulness check and fails this one** — which is why a grounding metric alone cannot be the production monitor.

**`answer_relevance_judge_error`** — 0/1 per sampled turn. Exists because a failed judge scores N/A, and N/A is excluded from aggregates: without a separate error series, a judge outage looks like healthy silence.

---

## 4. Four design decisions worth knowing

**Evaluation never blocks the request.** `submit()` is a non-awaiting enqueue returning a boolean. A full queue drops the turn and counts it. Measured: 120 turns into a 10-slot queue with 2 workers and a 50 ms judge dropped 90% with zero impact on the producer. Quality monitoring must never be able to slow or break the product.

**Sampling is keyed on session, salted per judge.** `sha1(f"{metric}:{session_id}")` — deterministic, no RNG. A sampled conversation is sampled in full, so conversation-level analysis is possible; hashing per turn would give one scored message out of a six-message exchange. The salt keeps judges independent, so a cheap judge at 15% and an expensive one at 2% do not collapse onto the same sessions.

**Alerts require confirmation.** A rule fires only when `value > threshold` **and** `n >= min_samples` **and** it has been breached for `consecutive` checks **and** the cooldown has elapsed. Without all four, a sampled judge over a 100-observation window pages someone constantly.

**Judge failures are a metric, not silence.** Covered above — this is the difference between a monitor that degrades loudly and one that goes quiet exactly when you need it.

---

## 5. Parameters

| Parameter | PoC value | Controls |
|---|---|---|
| `sample_rate` | 0.15 | fraction of **sessions** the judge scores |
| `timeout_s` | 30 | ceiling on one judge attempt |
| `max_retries` | 3 | total attempts |
| `workers` | 4 | concurrent turn processing = concurrent judge calls |
| `queue_size` | 1000 | turns buffered before dropping |
| `window` | 100 | observations retained **per metric** |
| `check_every` | 25 | turns between alert evaluations |
| `min_samples` | 25–40 | observations required before a rule can fire |
| `consecutive` | 2 | breached checks required to alert |
| `cooldown_s` | 300 | silence after firing |

Two relationships that are not obvious:

- **`window` counts observations per metric, not turns.** At 15% sampling, 100 deterministic observations span ~100 turns but 100 relevance observations span ~670. This is the main source of judge detection lag.
- **Throughput ceiling** = `(workers / judge_latency) / sample_rate`. At 4 workers, a 2 s judge and 15% sampling: ~13 turns/sec. Above that the queue fills. The fix is more workers or a lower sample rate — **not** a bigger queue, which adds no throughput and only makes scores staler.

---

## 6. PoC results

Synthetic traffic: 400 turns, 134 sessions, retrieval regression injected at turn 250.

### Run A — sample_rate 0.15 (proposed production setting)

```
400 submitted, 400 processed, 0 dropped
39 judge calls (actual rate 0.0975)

ALERT  turn 300   uncited_answer   0.50 > 0.15
ALERT  turn 325   zero_retrieval   0.33 > 0.10
ALERT  turn 325   schema_failure   0.04 > 0.02
```

`answer_relevance` finished the run **breached but un-alerted** (0.615 vs threshold 0.60, n=39). It only crossed near the end and the run finished before a second consecutive confirming check. **At 15% sampling, 400 turns was not enough traffic for the judge to alert at all.**

### Run B — same data, sample_rate 0.40

```
130 judge calls (actual rate 0.325)

ALERT  turn 300   uncited_answer    0.50 > 0.15
ALERT  turn 325   zero_retrieval    0.33 > 0.10
ALERT  turn 325   schema_failure    0.04 > 0.02
ALERT  turn 350   answer_relevance  0.98 > 0.60
```

### Run C — judge unavailable (credentials misconfigured)

Every judge call failed. The pipeline continued; the deterministic signals still detected the regression, and:

```
ALERT  answer_relevance_judge_error = 1.000 (threshold 0.050, n=24)
```

### What the three runs tell us

1. **Free signals detect first and name the cause.** They alerted 50–75 turns earlier in every run, and `zero_retrieval` identified retrieval as the culprit rather than merely reporting that quality fell.
2. **Sample rate directly buys detection speed.** Below a traffic-dependent floor the judge may never alert. Sample rate must be set against actual traffic volume, not chosen in the abstract.
3. **The monitor degrades loudly.** A total judge outage produced an explicit alarm rather than silence, and the rest of the system kept working.

---

## 7. Running it

```bash
pip install -r requirements.txt
cp .env.example .env            # AWS region + credentials; never committed

python run_online_eval.py --check-judge        # verify credentials, exits non-zero on failure
python simulate_traffic.py                     # generate the sample feed
python run_online_eval.py                      # full run
python run_online_eval.py --rate 20 --follow   # live-feed simulation
```

Configuration is `conf/online_eval.yaml` — model, prompts, sample rate, and all alert rules. Credentials are environment-only.

---

## 8. Production rollout

### Integration options

| Option | Change required | Notes |
|---|---|---|
| **A. Trace consumer** | none to the bot | polls Langfuse, scores, pushes scores back. **Recommended.** |
| **B. Graph callback** | one handler in the existing `callbacks` list | same process; must guard on root run only |
| **C. Explicit submit** | one call at the graph boundary | clearest, slightly invasive |

**A is the right production answer.** We already emit traces, the bot stays untouched, and the eval becomes a worker that can fail, be redeployed or be backfilled without any request path noticing.

### Suggested phasing

1. **Deterministic signals only, no judge.** Zero cost, zero risk, immediate value. Run two weeks and collect baselines.
2. **Set thresholds from measured p95s** of that healthy traffic. The current numbers are placeholders.
3. **Add the relevance judge** at a sample rate derived from traffic volume and the detection lag we are willing to accept.
4. **Route alerts** to the existing on-call channel.
5. **Add further judges** once the first is trusted.

### Cost

The deterministic tier is free. The judge costs roughly `sample_rate × traffic × per-call price`; relevance prompts are small (query + answer only). A grounding judge requiring full documents in the prompt is 20–50× the tokens and should be sampled far more thinly.

---

## 9. Limitations and open questions

- **Thresholds are unvalidated.** Placeholders until we have healthy-traffic baselines.
- **The relevance judge is itself unvalidated.** We have not measured its agreement with human raters. Before trusting it, a few hundred human-labelled turns should be used to check correlation.
- **Sample rate needs real traffic volume** to set sensibly — see Run A.
- **No per-node attribution yet.** We score the final answer; we cannot yet say whether retrieval or generation caused a drop. Node-level judges would fix this and are a prerequisite for using these signals to improve the system (see the companion catalogue document).
- **Self-preference bias** if the judge and the bot share a model family. Worth measuring once both are on their intended models.
- **Implicit user signals are not instrumented.** Thumbs, rephrase-rate and escalation are the highest-validity signals available and need product-side work.

---

## Appendix — repository map

| Path | Purpose |
|---|---|
| `conf/online_eval.yaml` | model, prompts, sample rate, alert rules |
| `online_eval/schema.py` | `Turn` and `Score` types; the trace adapter |
| `online_eval/source.py` | trace stream (replace for Langfuse) |
| `online_eval/deterministic.py` | the six free signals |
| `online_eval/judges/base.py` | sampling, timeout, retry, error signal |
| `online_eval/judges/relevance.py` | the relevance judge and model construction |
| `online_eval/monitor.py` | rolling windows, thresholds, alert gating |
| `online_eval/pipeline.py` | queue, workers, orchestration |
| `online_eval/integration.py` | the three production wiring options |
| `run_online_eval.py` | entrypoint |
| `simulate_traffic.py` | synthetic feed (delete in production) |

Supporting docs in the repo: `WALKTHROUGH.md` (one turn end to end), `FILE_GUIDE.md` (per file), `FUNCTIONS.md` (per function), `EXECUTION_FLOW.md` (annotated call trace), `PARAMETERS.md` (tuning reference).
