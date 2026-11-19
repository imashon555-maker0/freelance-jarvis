# Build Plan — Locked Decisions

Authoritative plan. Supersedes the open questions in [ai-pc-freelance-plan.md](ai-pc-freelance-plan.md) and [phone-control-plan.md](phone-control-plan.md). Date: 18 Nov 2026.

> **Model picks and proposal strategy corrected in [product-plan.md](product-plan.md)** after measured data contradicted this doc's first draft. Read both: this is the build order, that is what makes it win.

## 1. Decisions, locked

| Question | Answer | Consequence |
|---|---|---|
| Machine | Windows, GPU ≥ 8 GB VRAM | Fully local models; no hosted API calls ever |
| Services sold | Web dev / landing pages, data cleanup & analysis, writing & content | Three deliverable templates needed |
| Channel | Telegram only | Official Bot API, polling, no public URL, no ban vector |
| Budget | Strictly $0 | Local inference only; one unavoidable exception (see §7) |
| Autonomy | Agent approves nothing; you approve proposals and deliveries | Two gates, everything else autonomous |

**Out of scope by your choices:** WhatsApp (and its ban risk), Meta Cloud API, OpenRouter/Gemini/Groq free tiers (they log or train on prompts, and you asked for local-only), public webhooks, paid browsers.

---

## 2. Model routing on 8 GB VRAM — the constraint to design around

You cannot keep two models resident. Ollama evicts one to load the other, and a swap costs seconds to tens of seconds. So **route by task, never interleave**, and accept the swap.

| Task | Model | Size | Why |
|---|---|---|---|
| **Coding + tool calling** | `qwen3.5:9b` Q4_K_M | 6.6 GB | Best tool-caller that fits 8 GB (66.1 BFCL-V4, 79.1 TAU2-Bench). Short tasks only — which is what landing pages are. |
| Coding fallback | `qwen3.5:4b`, thinking **off** | ~3 GB | Passed 4/5 coding tasks on an 8 GB machine — twice any other small setup |
| Writing proposals, client messages, copy | `qwen3.5:9b` | 6.6 GB | Same load, no reload needed after coding |
| Screenshot / GUI grounding | `qwen3-vl:4b` | 3.3 GB | 8b at 6.2 GB leaves too little for image tokens + KV cache on 8 GB |
| Fast triage / scoring 20 job posts | `qwen3-vl:4b` | 3.3 GB | Cheap and good enough for 1–5 scoring |

Do **not** attempt `gpt-oss:20b` (~17 GB working set) or a dense 27B (measured ~3.9 tok/s when spilling on 8 GB — the six-hour-run trap).

Hardware reality check on 8 GB — three rules that matter more than the model choice:
1. **Cap context at 4–8K.** The KV cache, not the weights, is what OOMs an 8 GB card. One benchmark went from ~3.6 to ~37 tok/s purely by capping context — so extract the brief instead of pasting whole job pages.
2. **Verify residency with `ollama ps`.** It must show 100% GPU. Any CPU share collapses speed to 4–5 tok/s.
3. **Use Q4_K_M, never Q3.** Quantisation syntax errors cost more than the VRAM saves.

> Honest expectation: a local 9B writes weaker proposals than a frontier hosted model. The mitigation is not a better model, it's **your own material in context** — profile, three past work samples, and a template per service line. The agent assembles; it does not invent your voice.

```powershell
winget install Ollama.Ollama
ollama pull qwen3.5:9b          # coding + tool calling + writing
ollama pull qwen3-vl:4b         # screenshots + fast scoring
ollama ps                       # must read 100% GPU
```

---

## 3. Stack

| Layer | Choice | Cost |
|---|---|---|
| Runtime / gateway | **Hermes Agent** (MIT) — documented Ollama "Custom Endpoint", exec approvals in chat, Docker sandbox backends | $0 |
| Alternative | OpenClaw (MIT) — Windows desktop app, Telegram channel | $0 |
| Models | Ollama + `qwen3.5:9b` / `qwen3-vl:4b` | $0 |
| Chat | Telegram bot via BotFather | $0 |
| Job source | Upwork MCP — `mcp.upwork.com/mcp`, OAuth 2.1, free with any account | $0 |
| Isolation | Docker Desktop (WSL2) for per-job deliverable builds | $0 |
| GUI control | **Deferred.** UI-TARS Desktop later, in a VM, only if a task truly needs it | $0 |

Windows specifics:
- Keep the gateway on loopback (`127.0.0.1:18789`). Do not bind `0.0.0.0`; do not port-forward. Allow it through Windows Defender only for loopback, not the network.
- Docker Desktop on WSL2 is the sandbox — no GPU passthrough needed for deliverable builds.
- Approvals: `approvals.mode: smart` for shell noise; the two business actions stay always-manual (§5).

---

## 4. The three service lines

Each needs a job filter, a template, and a **verification method** — how the agent proves to itself the work is done before it ever reaches you.

### A. Web dev / landing pages — primary line
- **Filter:** "landing page", "website", "webflow/framer/next", fixed-price, budget floor, no "urgent 24h" riders.
- **Deliverable:** repo with `index.html` or a Vite/Next app, responsive, real copy (never lorem), built and screenshotted locally.
- **Verify:** `npm run build` exits 0; a headless screenshot renders; no console errors; links resolve. **Report the build output, not a claim.**
- **Why primary:** highest job volume and the most objectively checkable output — the agent can prove this one.

### B. Data cleanup & analysis
- **Filter:** "clean", "dedupe", "format", "scrape to CSV", "spreadsheet", "reconcile".
- **Deliverable:** input file + script + output file + a short diff summary of row/column changes.
- **Verify:** row counts reconcile; schema matches the brief; a sample of 10 rows eyeballed against input. Never deliver an output whose transformation you can't reproduce from the script.

### C. Writing & content — smallest line, most saturation
- **Filter:** **exclude** anything requiring human voice, interviews, or named expertise. Take: product descriptions, structured docs, rewrites, outlines.
- **Deliverable:** Markdown in the client's required format.
- **Verify:** none that is meaningful — correctness is subjective. **This is the line most likely to earn a bad review**, so keep it as fill-in work at fixed low scope, and never let the agent send content work without you reading every word.
- **Fiverr note:** AI-assisted delivery is permitted there but must be customised per order and disclosed on request — no bulk identical output.

---

## 5. The two gates

Per your choice, the agent asks for exactly two things.

**Gate 1 — submit proposal.** Agent polls `find_jobs action=smart_search, mode=most_recent, days_posted=1` every 60–90s (`gigloop upwork sweep`), dedupes against a seen-jobs table, scores 1–5, drafts anything ≥4 **on arrival so the draft is ready when you look**, and sends you the exact text plus the Connects cost → you tap **✅ Send** or **✖ Cancel**. Upwork's own write path is two-step (`manage_proposals create` returns a preview + `draft_id`; only `confirm_draft` submits), so our gate and theirs line up. Nothing sends on timeout, on an ambiguous reply, or twice.

**Gate 2 — submit delivery.** Agent builds in the sandbox → runs the verification for that service line → sends you the artefact (diff, zip, or build log) → you tap **✅ Deliver** or **✖ Cancel**.

Everything between the gates is autonomous: searching, reading, drafting, building, verifying, committing locally.

Implementation rules (from [phone-control-plan.md](phone-control-plan.md) §4): Telegram inline-keyboard buttons; persisted pending action referenced by a short ID (`callback_data` is capped at 64 bytes); approval bound to a **content hash** so an edited draft voids the approval; at-most-once execution; verify the callback's user ID against `TELEGRAM_ALLOWED_USERS`; deny by default on timeout.

---

## 6. Build order — 7 days, each with an acceptance check

**Day 1 — models answer locally**
- [ ] Ollama up; both tags pulled.
- [ ] `ollama run qwen3.5:9b` writes 300 words of coherent copy on your machine.
- ✅ *Check:* GPU memory shows the model loaded; no network calls; a job brief summarises correctly.

**Day 2 — Telegram control**
- [ ] BotFather `/newbot`; your numeric ID from `@userinfobot`.
- [ ] `hermes gateway setup` → Telegram → token + ID → `hermes gateway`.
- ✅ *Check:* a second Telegram account messages the bot and is **ignored**; your own message gets a reply.

**Day 3 — Upwork read path**
- [ ] `claude mcp add --transport http upwork mcp.upwork.com/mcp` → `/mcp` → sign in.
- [ ] "Search Upwork for landing-page jobs above $X sorted newest, drop anything already seen, score each 1–5, draft the ≥4s."
- ✅ *Check:* a scored shortlist arrives in Telegram. **No writes yet.**

**Day 4 — Gate 1**
- [ ] Pending-action store + inline buttons + content-hash binding.
- ✅ *Check:* four cases pass — approve sends exactly once; reject sends nothing; timeout sends nothing; editing the draft after approval voids it.

**Day 5 — Web dev pipeline**
- [ ] Docker sandbox, one repo per job, template `index.html` + build + screenshot step.
- ✅ *Check:* it takes a real Upwork brief and produces a built, screenshotted page you'd be willing to send.

**Day 6 — Gate 2 + the other two lines**
- [ ] Delivery gate wired; data-cleanup and writing templates added.
- ✅ *Check:* a data job reconciles row counts and hands you script + output + summary.

**Day 7 — unattended**
- [ ] Two scheduled sweeps/day; `/sethome` set; quiet hours configured.
- ✅ *Check:* a sweep arrives unprompted. Kill the gateway, restart it, confirm the session and pending approvals survive.

---

## 7. The one thing that isn't free — and it's structural

**Upwork Connects.** Searching and drafting are free and unlimited. *Submitting* a proposal spends Connects, and Connects run out and then cost money. Upwork gives a small balance at signup and occasionally for activity; after that they're a paid resource with no free path around it.

So "strictly $0" means: **free to find, score, draft and build — but the number of proposals you can actually send is capped by a consumable you don't control.** Connects were **$0.15 each as of October 2026**. Three ways to live with that:

1. **Treat Connects as the only spend.** Still $0 in tooling; you're just spending Upwork's currency, not yours. This is the honest version of the plan.
2. **Be ruthlessly selective.** Score ≥4 only, and only for jobs where your profile genuinely fits — a 5% reply rate on 10 well-chosen proposals beats 2% on 50.
3. **Shift volume to the other channels.** Fiverr gigs (no per-proposal cost, 20% fee) and the agent bounty boards cost nothing to enter. Your writing and data lines fit gigs better than bids anyway.

**Do not** try to dodge this with browser automation on upwork.com. Upwork defines a bot as any script or extension acting faster than a human; that path ends in a suspension, which costs you the entire channel.

---

## 8. What "done" looks like

A Telegram message twice a day with a scored job shortlist. You tap approve on one or two proposals. A few hours later, a second message with a built page and a diff. You tap deliver. The PC does the work while you're away from it, entirely on your own hardware, for $0 in tooling — and every irreversible step waited for your thumb.
