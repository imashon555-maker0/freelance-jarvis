# Product Plan — Making It Actually Win

Upgrade layer over [build-plan.md](build-plan.md). Date: 18 Nov 2026. Evidence-first: this doc changes three earlier decisions because measured data contradicts them.

---

## 1. What measurably wins proposals (166k + 9.8k proposals of evidence)

Two independent datasets on real Upwork proposals. Most "proposal tips" are noise; these are not.

| Variable | Effect on reply rate | Source |
|---|---|---|
| **Reply speed** | **Within 3–4 min of posting: 11.86% (+78% vs median). 5–6 min: 6.91%. 30–60 min: 5.34% (−20%).** | 59,339 proposals |
| **Boost** | Boost recovers ~+0.83pp. But **weekend + sub-5min + boosted = 9.92%, vs weekend + sub-5min + no boost = 13.33%** — over-boosting *hurts* | same |
| **Line 1 mirrors the client's need** (dev jobs) | **+0.5pp** — the best hook found | 166,000 proposals |
| Self-intro opener | **−0.4pp** | same |
| "Insight" opener | **−0.5pp** | same |
| Restating the job title word-for-word | 5.5% vs 6.4% baseline — **worse** | same |
| Paraphrasing the title | 6.8% — slightly better | same |
| Attachments | ~neutral (+0.1pp within same agency) | same |
| Letter length | Flat. <150 words 5.1%, 150–299 4.9%, 300+ 4.0%, overlapping intervals. Inside boosted sends the gap vanishes | 9,816 proposals |
| Ending on a question | No help: no question mark 5.4%, one 4.8%, two+ 3.9% | same |
| Hour sent | Flat, 4.4–5.4% across all six-hour bands | same |
| **Client hire history** | **No prior hires 2.1% · 1–4 hires 4.3% · 5–19 hires 5.5% · 20+ hires 3.3%** | same |

### What this changes in the product

1. **Speed is the product.** The single biggest lever isn't wording, it's being in the client's list within minutes. A beautiful proposal at 45 minutes loses to a decent one at 4. That reprioritises the whole architecture: freshness detection and drafting latency matter more than model quality.
2. **The proposal template is now evidence-specified.** No greeting paragraph. No "Hello, I'm a full-stack developer". Line 1 **mirrors their need and names the thing most likely to go wrong**. No insight opener, no self-intro. Don't restate the title. Skip the closing question. Keep it 120–200 words. One proof point with one link.
3. **The scoring rubric must weight client history** — 0-hire clients reply at 2.1%, and 20+ hire clients (agencies, usually) at 3.3%. The sweet spot is **5–19 prior hires**.
4. **Don't sell boosts.** Evidence says the money is better spent on speed, and boost can actively hurt on weekend/fast sends. This also protects your Connects.

---

## 2. The speed problem — the hard constraint nobody mentions

The 3–4 minute window is where the +78% lives. Two things block it:

- **Corrected (Nov 18, after wiring the client): `find_jobs action=smart_search` with `mode: most_recent` DOES filter by date** — `days_posted`, `from_date`, `to_date`. Plain `action=search` has no date filter, which is where the earlier claim came from. So the fast window **is** reachable: poll `smart_search` with minute-granularity `from_date`. What MCP still cannot do is *push*: it runs only when prompted, so a 60–90s poll loop is what turns this into near-real-time.
- **Your approval gate adds latency by design.** A one-tap approval is 20–90 seconds if you're holding the phone, and hours if you're not.

### The honest design target: the rebound window

The data shows a second peak at **12–15 minutes: 8.07% (+21% vs median)** — after the 7–8 min local minimum (6.47%). That window is reachable with the allowed tooling, and it beats spraying proposals at random times by a fifth.

Target design:
- **Poll on a tight schedule** (every 60–90s) with `find_jobs action=smart_search, mode=most_recent, from_date=<last poll>`, dedupe against a seen-jobs table, and push new matches to Telegram **immediately** with score + one-tap approve already attached.
- **Pre-compute the proposal before you approve.** The draft is generated on arrival, so your tap sends immediately rather than starting a generation.
- **Cache the profile context** (profile, 3 samples, templates) in the model's prompt so drafting is one call, not a tool-loop.
- **Do the work in the morning/evening sweeps when you're at your desk**; accept that overnight jobs are a 30-min-plus bet. That's reality, not failure.
- **Weekend is your best window** (13.33% at sub-5min, no boost). Staff the weekend.

**Optional acceleration, your call:** a *pre-approved allowlist* — jobs scoring ≥4.5 that match an exact service template — where the agent submits without a tap, using your pre-written approval for that template class. This is faster but shifts you from "approve each proposal" to "approve the template". Given you chose per-proposal approval, this is a deliberate upgrade to consider later, not a default.

---

## 3. Model choice — corrected, with evidence

My earlier 8 GB recommendation was wrong for coding. The measured picks:

| Role | Model | Size | Evidence |
|---|---|---|---|
| **Coding + tool calling** | **`qwen3.5:9b` Q4_K_M** | 6.6 GB | Best tool-caller that fits 8 GB: **66.1 BFCL-V4, 79.1 TAU2-Bench**. 256K ctx. "Short tasks only" at 8 GB — which is exactly what landing pages are |
| Coding fallback / speed | `qwen3.5:4b`, thinking **off** | ~3 GB | Passed **4 of 5** coding tasks on an 8 GB M1 — twice any other small setup |
| Legacy reliable coder | `qwen2.5-coder:7b` Q4_K_M | 4.7 GB | 4/8 on harder tasks; nothing newer in the 8 GB envelope has clearly beaten it for completion |
| **Screenshot / GUI grounding** | `qwen3-vl:4b` | 3.3 GB | 8b (6.2 GB) leaves too little for image tokens + KV on 8 GB |
| Fast scoring / triage | `qwen3-vl:4b` | 3.3 GB | Cheap 1–5 scoring of 20 posts |

**Three operational rules that matter more than the model choice on 8 GB:**
1. **Cap context at 4–8K.** The KV cache, not the weights, is what OOMs an 8 GB card. One benchmark went from ~3.6 to ~37 tok/s purely by capping context.
2. **Verify residency: `ollama ps` must show 100% GPU.** Any CPU share collapses speed to 4–5 tok/s (dense 27B measured at 3.9 tok/s when spilling).
3. **Use Q4_K_M, never Q3.** Q3's syntax errors cost more than the VRAM saves.

Do **not** try gpt-oss:20b (needs ~17 GB working set) or a dense 27B (4 tok/s on 8 GB — the six-hour-run trap).

---

## 4. Quality gates as evals, not vibes

The product's real risk is shipping plausible slop to a paying client. Evals are how a solo builder fixes that.

**Three suites, each with the cheapest grader that works:**

| Suite | Deterministic checks (free, run every time) | Model/human judge (only when needed) |
|---|---|---|
| **Proposal** | Word count 120–200; no self-intro opener; no title restatement; exactly one link; names one risk from the brief; no closing question; mirrors a phrase from the brief | Does line 1 name *their* need? Is the risk actually from the brief, not invented? |
| **Landing page** | `npm run build` exit 0; no console errors; screenshot renders; all links resolve; no lorem ipsum; images have alt text; viewport meta present | Visual hierarchy; does it match the brief's intent |
| **Data cleanup** | Row count reconciles; schema matches brief; script reproduces output byte-for-byte; no NaN in required columns; 10-row sample diff | Is the transformation the one the client described |

**Build the rubric from observed failures, not from a catalogue.** Each escaped bug becomes a test case; that's how a golden dataset stays useful instead of ornamental.

Rules that keep evals honest:
- **One judge prompt per dimension.** A single prompt grading correctness, tone, completeness and format at once tells you nothing when it fails.
- **Deterministic before model-graded.** A grader that costs nothing and can't disagree with itself should be tried first.
- **Calibrate the judge against your own labels.** Run 20 outputs, grade them yourself, compare. If the judge disagrees with you more than ~20% of the time, the rubric is wrong, not the outputs.
- **Store every failure.** A `failures/` folder with the brief, the output and your one-line reason. Re-run after each model or prompt change.

---

## 5. Scoring rubric v1 (concrete)

Score each job 1–5. Weights reflect the data in §1.

```
score = 0.30 * fit        (my profile genuinely matches the stated stack/scope)
      + 0.20 * client     (5-19 prior hires = 1.0 | 1-4 = 0.7 | 20+ = 0.5 | 0 hires = 0.1)
      + 0.20 * clarity    (concrete deliverable, defined scope, no "long-term partnership" bait)
      + 0.15 * freshness  (minutes since posted, decayed: <5 = 1.0, 5-15 = 0.8, 15-60 = 0.5, >60 = 0.2)
      + 0.15 * value      (budget vs effort; penalise unpaid "tests" and off-platform contact)
```

Hard rejects, no scoring: requests a large unpaid test, asks for contact/payment off-platform, demands a named expertise you don't have, or is a writing job needing human voice (client interviews, bylined thought leadership).

**Only ≥4 goes to you.** Below that, it's logged and dropped — Connects are a finite currency.

---

## 6. Positioning — the multiplier nobody budgets for

"Web developer" loses to **"Shopify speed optimization"**. Narrower beats broader for a new profile with no reviews, because every signal a client uses to reduce risk — title, first 250 characters of the overview, samples — gets sharper.

Pick **one wedge per service line**, not three general categories:
- Landings → "one-page sites from a Figma file, built and tested in 48h" (a promise the agent can actually keep).
- Data → "messy CSV → clean, validated spreadsheet with a script you can re-run".
- Writing → "product descriptions and structured docs at volume, in your brand voice".

The wedge is also the eval boundary: you only need your agent to be excellent at one shape of work.

---

## 7. The five numbers that matter

Track weekly. Everything else is vanity.

| Metric | Target after 4 weeks | Why |
|---|---|---|
| **Median minutes from posting → proposal** | ≤ 15 | The +21% rebound window. The number to optimise first |
| Reply rate | > 6% | Baseline median is ~6.4%; speed alone should clear it |
| Proposals per Connects spent | ≥ 1 per 2 Connects | Catches score-gate drift |
| Delivery acceptance (first submission, no rework) | > 80% | The quality-gate health check |
| Effective hourly rate | rising | The only number that says the product works |

Kill criterion: if reply rate is under 4% after 40 proposals with median time-to-reply under 15 minutes, the problem is positioning or profile, not the agent. Stop tuning prompts and fix the wedge.

---

## 8. Roadmap

**v1 (weeks 1–2):** the build-plan pipeline, three tempates, deterministic gates, manual weekly review. Optimise *speed to draft*.

**v2 (weeks 3–4):** golden dataset from real failures; judge calibrated on 20 samples; rubric v2 from observed wins. Add a `wins/` corpus — every proposal that got a reply becomes retrieval context for the next one. This is the compounding asset: the agent gets better at *your* niche specifically, which a generic model never will.

**v3 (month 2+):** pre-approved template allowlist for high-score exact matches (if you want the speed); second wedge per line; consider Fiverr gigs as the zero-Connects channel for the writing and data lines.

**Explicitly not on the roadmap:** browser automation of upwork.com (ban), WhatsApp (you chose Telegram), hosted models (you chose local-only), GUI agents (deferred until a task proves it needs one).

---

## 9. Updated risk view

| Risk | Now | Mitigation |
|---|---|---|
| Speed ceiling from MCP's lack of date filters | **High — caps the main lever** | Poll `sort: newest` tightly; target the 12–15 min rebound, not the 3–4 min peak; staff weekends |
| Local 8B/9B writing weaker than hosted | Medium | Your material in context + template + judge rubric; you read every word before send |
| Qwen3.5 tool-call parser quirks | Medium | Pin the tag, test tool calls in the eval suite before trusting a pipeline |
| Shipping slop → bad review | Medium | Deterministic gates block the obvious; judge blocks the plausible; your read blocks the rest |
| Connects burn on bad fits | Medium | Score ≥4 only; hard rejects; refuse boosts |
