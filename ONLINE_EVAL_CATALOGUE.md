# Online evals for a chatbot — full catalogue, and how to feed them back into the system

Two parts. **Part 1** is every online metric worth considering, why it exists and what it buys. **Part 2** is which of them can drive an improvement loop, and how.

A metric can run online if and only if it is **reference-free** — no labels exist on live traffic. That single constraint decides everything below.

---

# Part 1 — The catalogue

## Tier 1 — Deterministic signals

Computed from the trace. No model, no network, no cost. **Run on 100% of traffic.**

| Metric | What it detects | Why it earns its place |
|---|---|---|
| `zero_retrieval` | search returned nothing | strongest leading indicator of a bad answer; fires before any judge |
| `empty_answer` | no output produced | hard failure, trivially detectable |
| `uncited_answer` | answer with no source attached | unattributable claims to a client |
| `dangling_citation` | cites a doc never fetched | integrity breach **no judge can see** — a judge never gets `doc_ids` |
| `schema_failure` | structured output rejected | with `strict=True` this is a true error, not a warning |
| `retry_rate` | per-node retry policy firing | upstream degradation before users feel it |
| `latency_p95` | per node, not just end-to-end | locates the slow stage |
| `token_cost` | per turn, per session | catches runaway context growth |
| `truncation_rate` | hit max tokens mid-answer | silent quality loss |
| `tool_error_rate` | tool/function call raised | agentic failure mode |

**Why this tier first:** free, deterministic, cannot time out or throttle, and in practice catches most incidents earlier than any judge. They tell you *why*, not just *that*. Build these before anything else.

**What they cannot do:** they measure plumbing, not quality. `zero_retrieval = 0` means retrieval returned *something*, not something *good*.

## Tier 2 — LLM judges (sampled, reference-free)

| Metric | Question | Inputs | Cost |
|---|---|---|---|
| **Answer relevance** | did it answer what was asked? | query + answer | low |
| **Faithfulness / groundedness** | is the answer supported by the retrieved docs? | docs + answer | high (docs in prompt) |
| **Context relevance** | were the retrieved docs worth retrieving? | query + docs | high |
| **Completeness** | did it cover the whole question, or one clause? | question + answer | low |
| **Citation support** | does each cited claim actually appear in that doc? | claim + cited doc | highest |
| **Refusal appropriateness** | declined something answerable, or answered something it shouldn't? | query + answer | low |
| **Persona / tone adherence** | does it sound like the brand? | answer + rubric | low |
| **Instruction compliance** | did it respect format/length constraints? | instruction + answer | low |

**Why sampled:** each costs money and latency. Relevance at 15% is cheap; faithfulness carries whole documents in the prompt and belongs at 2–5%.

**Relevance and faithfulness are independent.** A perfectly grounded answer to the wrong question passes one and fails the other. You need at least one of each kind.

**Caveat:** judges are unvalidated until you measure their agreement with humans. Label a few hundred turns and check correlation before trusting a judge's absolute numbers.

## Tier 3 — Implicit user signals

Free, lagging, and the **highest-validity signals available** — users telling you directly.

| Signal | Strength | Instrumentation |
|---|---|---|
| **Rephrase rate** (user re-asks in-session) | strongest free quality signal | session grouping only |
| Thumbs up/down | unambiguous but low volume and complaint-biased | product UI |
| Copy / export / share | positive intent | product UI |
| Follow-up depth (turns to resolution) | effort proxy | session grouping |
| Abandonment (session ends after an answer) | negative, noisy | session grouping |
| Escalation to a human analyst | the expensive failure; strongest negative | ticketing integration |
| Dwell time before next action | weak, noisy | product UI |

**Why they matter disproportionately:** no judge approximates "the user gave up and asked a colleague". These are ground truth about outcomes, which is exactly what reference-free judges lack.

**Biases to respect:** thumbs skew negative; abandoned sessions never rate; survivorship means your happiest and angriest users are over-represented.

## Tier 4 — Agentic / node-level

Specific to a multi-step graph. **These are what make feedback usable** — see Part 2.

| Metric | Detects |
|---|---|
| Per-node judge scores (retrieve / validate / synthesise) | **which stage** degraded |
| Tool-call correctness | right tool, right arguments |
| Tool-call necessity | called a tool it didn't need (latency and cost) |
| Trajectory length | loops, thrash, runaway iteration |
| Self-correction rate | retried and fixed vs retried and repeated |
| Plan adherence | executed the plan it produced |
| Inter-node consistency | validate said X, synthesis said not-X |

**Why this tier is strategically important:** without per-node scores you know the answer was bad but not whose fault it was. Credit assignment is a prerequisite for improving an agentic system from feedback.

## Tier 5 — Drift

| Monitor | Detects |
|---|---|
| Query topic distribution vs the offline eval set | **your eval set has stopped representing production** |
| Rolling score vs trailing baseline | slow degradation no threshold catches |
| Answer length / structure drift | prompt or model changed under you |
| Corpus staleness | documents aging out of relevance |
| Model version drift | provider silently updated the endpoint |

## Tier 6 — Online experimentation

**Pairwise A/B.** The only sound way to compare two prompts or two models on live traffic: route by session, judge the two outputs head-to-head rather than comparing absolute score distributions. Absolute judge scores drift with the judge; pairwise preference is far more stable — and it produces exactly the data shape a preference-learning loop needs.

**Interleaving.** For retrieval: mix results from two retrievers and see which gets cited. Cheap and strong.

## Build order

1. **Tier 1** — free, immediate, catches most incidents
2. **Tier 3 rephrase-rate** — free, only needs session grouping, highest validity
3. **Tier 2 relevance** — one judge, modest sampling
4. **Tier 4 node-level** — once you need to know *where* it broke
5. **Tier 5/6** — once the basics are trusted

---

# Part 2 — Feeding the loop: using online signals to improve the system

Most teams reach for RLHF far too early. The ladder below is ordered by cost and risk; **the first three rungs deliver most of the value** and need no training infrastructure at all.

## The ladder

### Rung 1 — Mine failures into the offline eval set (do this first)
Online scores identify real failing turns. Cluster the low scorers, pick representative cases, add them to the offline suite.

**Why it's first:** it converts production reality into a regression gate, costs nothing, and directly fixes the "eval set stopped representing production" blind spot. Every rung above depends on having a trustworthy offline set anyway.

### Rung 2 — Prompt and retrieval iteration driven by failure clusters
Group failures by cause (`zero_retrieval` → retrieval; relevance 2 with good retrieval → synthesis prompt; `dangling_citation` → citation formatting). Fix the biggest cluster, verify offline, canary online.

**Most quality problems die here.** They are prompt, chunking or retrieval problems, not model-weights problems.

### Rung 3 — Inference-time selection (best-of-N / rejection sampling)
Generate N candidate answers, score each with the judge, return the best. No training whatsoever.

**Why it's attractive:** immediate quality gain, fully reversible, and it generates labelled preference data as a by-product — which is precisely the input for rung 5. Cost is N× inference on whatever fraction of traffic you apply it to.

### Rung 4 — Supervised fine-tuning on corrections
Where a human (analyst, reviewer) edits an answer, the edited version is a gold target. Pairs of `(query + context) → corrected answer` are the cleanest training data you will ever get.

**Requires:** a correction workflow. If analysts already edit bot output anywhere, that data exists and is probably being discarded.

### Rung 5 — Preference optimisation (DPO and relatives)
Needs triples of `(prompt, chosen, rejected)`. Sources, in descending quality:

| Source | Quality | Notes |
|---|---|---|
| Human-labelled pairs | highest | expensive |
| Pairwise A/B between versions (Tier 6) | high | already preference-shaped |
| Best-of-N: top candidate vs bottom | good | free by-product of rung 3 |
| Rephrase signal: answer-after-rephrase vs original | good | implicit human judgement |
| Judge score gaps on similar queries | moderate | noisy; needs a wide margin filter |
| Thumbs up vs thumbs down | moderate | low volume, biased |

DPO is simpler and more stable than full RLHF and usually sufficient.

### Rung 6 — Reward model + RL (PPO/GRPO)
Train a reward model on preference data, then optimise the policy against it.

**Rarely worth it** for a RAG/agentic product. The cost is high, the failure modes are subtle, and the problems in these systems are usually retrieval and orchestration rather than generation. Consider it only after rungs 1–5 are exhausted and you have a validated reward model.

## Which metrics produce which training signal

| Metric | Signal type | Can it train? | Trains what |
|---|---|---|---|
| Answer relevance (judge) | scalar 0/1/2 | ✅ | reward model, DPO pairs, best-of-N scoring |
| Faithfulness (judge) | scalar 0/1/2 | ✅ | grounding behaviour; strong anti-hallucination reward |
| Completeness | scalar | ✅ | coverage |
| Citation support | scalar | ✅ | citation discipline |
| Pairwise A/B preference | preference pair | ✅✅ | **the native DPO input** |
| Human correction | gold target | ✅✅ | SFT, highest quality |
| Rephrase (user re-asked) | implicit negative | ✅ | weak negative label |
| Thumbs down | explicit negative | ✅ | low volume |
| Escalation to human | strong negative | ✅ | rare, high signal |
| Tool-call correctness | per-step reward | ✅ | **process supervision for the agent** |
| `zero_retrieval` | binary | ❌ | fix retrieval; not a generation reward |
| `schema_failure` | binary | ⚠️ | constrained decoding beats training |
| `dangling_citation` | binary | ⚠️ | **hard constraint, not reward** |
| `latency_ms` | continuous | ❌ | engineering, not learning |
| `token_cost` | continuous | ❌ | engineering |

**The distinction that matters:** quality judgements make rewards; plumbing failures make tickets. Training a model to avoid `zero_retrieval` is incoherent — the generator didn't cause it.

## The pipeline, concretely

```
live traffic
   │
   ├─▶ deterministic signals ──▶ alerts + engineering tickets
   │
   ├─▶ sampled judges ──────────▶ scores.jsonl
   │                                  │
   │                                  ├─▶ low scorers ──▶ failure clusters ──▶ offline eval set (rung 1)
   │                                  │                                     └─▶ prompt fixes      (rung 2)
   │                                  └─▶ best-of-N scoring ──▶ (chosen, rejected) pairs
   │
   ├─▶ implicit user signals ───▶ outcome labels (rephrase / escalation / copy)
   │
   └─▶ pairwise A/B ────────────▶ preference pairs
                                          │
                        ┌─────────────────┴─────────────────┐
                   SFT on corrections                  DPO on pairs
                        └─────────────────┬─────────────────┘
                                   candidate model
                                          │
                        offline eval gate ─▶ canary ─▶ online eval confirms
```

**The loop only closes if the last step exists.** A model trained on online signals must be validated by online signals — offline gates alone will not reveal reward hacking.

## Credit assignment in an agentic system

The hardest part, and the reason Tier 4 matters.

A bad final answer in a `retrieve → validate → synthesise` graph could be: retrieval fetched the wrong documents; validate summarised them badly; synthesis ignored a good validation. **Rewarding the final answer trains all three for one node's mistake.**

Two approaches:

- **Outcome supervision** — reward the final answer only. Simple, but noisy credit assignment and slow to learn in long trajectories.
- **Process supervision** — score each node separately and reward per step. Far better signal, needs per-node judges (Tier 4), and consistently outperforms outcome supervision on multi-step reasoning.

**Practical rule:** do not attempt preference learning on an agentic system until you have per-node scores. Without them you cannot tell a generation problem from a retrieval problem, and you will train the wrong component.

## Pitfalls

**Reward hacking.** Optimise against an LLM judge and the policy learns to please *that judge* — verbosity, hedging, confident formatting. Mitigations: hold out a judge the policy is never trained against; rotate judge models; keep a human spot-check sample; cap how far the policy may drift (KL penalty); and watch whether deterministic metrics and user signals move in the same direction as the judge. **If judge scores improve while rephrase-rate is flat or worse, you are hacking the judge.**

**Hard constraints are not rewards.** `dangling_citation` and `schema_failure` should be enforced at decode or validation time, not traded off against other objectives. A reward function lets the model accept occasional fabricated citations for a higher average score. Unacceptable for client-facing advice.

**Judge bias transfers.** Any systematic bias in the judge — length preference, self-preference for its own model family, position bias in pairwise comparisons — gets baked into the policy. Randomise pairwise order; never judge with the same model you're training.

**Implicit signals are confounded.** A rephrase may mean the answer was bad, or that the user's question changed. Escalation may mean failure, or that the query was always out of scope. Filter before training.

**Distribution shift from sampling.** If you only judge 15% of sessions and those skew (a hash bucket correlating with something real), your training set is biased. Verify sampled traffic resembles overall traffic on a few key dimensions.

**Stale data.** Preference pairs collected against last quarter's prompt may teach behaviour the current prompt already produces. Timestamp everything and expire it.

## Recommended starting point

1. Ship Tier 1 and the relevance judge; run for a month.
2. Mine failures into the offline eval set weekly **(rung 1)** — highest return of anything here.
3. Instrument rephrase-rate and escalation **(Tier 3)**.
4. Add per-node judges **(Tier 4)** so failures are attributable.
5. Only then evaluate whether best-of-N **(rung 3)** justifies its inference cost.
6. Revisit preference learning once you have months of attributable, timestamped signal.

Most of the gain is in steps 1–4, and none of them require touching model weights.
