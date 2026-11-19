# AI That Runs Your PC and Freelances — Research & Plan

Date: 18 Nov 2026

> **Decisions are now locked.** See [build-plan.md](build-plan.md) for the authoritative stack: Windows + 8 GB GPU, local models only, Telegram control, approve proposals and deliveries. This document is the research behind those choices.

## 1. What "for free" can and cannot mean

| Layer | Can be free | Reality |
|---|---|---|
| Agent runtime | Yes — OpenClaw, Hermes Agent, UI-TARS Desktop, browser-use, Playwright MCP are all MIT/Apache | Fully free |
| Model inference | Yes — local via Ollama, or free hosted tiers | Free tiers train on your prompts; local needs 8–24 GB VRAM |
| Platform access | Yes — Upwork MCP is free with any account | But it requires *your* confirmation on every write |
| Your time | **No** | The agent multiplies your output; it does not remove you |
| Account risk | **No — this is the real cost** | ToS violations cost the account, not money |

The honest engineering conclusion: **an unattended bot that bids and delivers on Upwork/Fiverr is both a ToS violation and a quality trap.** The winning design is an agent that does 90% of the work and leaves you 3 one-click decisions per job. Section 7 covers the one route that is genuinely autonomous.

---

## 2. The three layers of "AI controls my PC"

### Layer 1 — Files and shell (safest, covers most freelance work)
The model writes code, runs commands, edits files. This is the layer that actually produces deliverables (sites, scripts, copy, data cleanup, docs).
- **Hermes Agent** (Nous Research, MIT) — supports a local Ollama endpoint via "Custom Endpoint"; sandbox backends for local, Docker, SSH, Modal, Daytona.
- **Claude Code / Codex / OpenCode / any coding agent** — point it at `ollama launch <tool> --model qwen3-vl`.
- **browser-use** (MIT) — Python agent loop, any LLM, local or hosted.

### Layer 2 — GUI control (pixel-level: click, type, scroll)
Needed when a task only exists as a desktop app or a site with no API.
- **UI-TARS Desktop** (ByteDance, Apache-2.0) — native Windows/macOS app, local or remote operator, runs the open **UI-TARS-1.5-7B** weights locally. Best ready-made option. Open 7B scores ~27.5% on OSWorld; the strong models (47.5%) are *not* downloadable, which tells you a lot about unattended reliability.
- **Agent S3 / S4** (Simular, Apache-2.0) — SOTA open computer-use agent, cross-platform, learns from runs.
- **browser-use / Playwright MCP / Stagehand** — browser-only, far more reliable than pixel clicking.

### Layer 3 — Always-on orchestration
Runtime that wakes up on a schedule, keeps memory, and talks to you over Telegram/WhatsApp.
- **OpenClaw** (MIT, 501(c)(3)-stewarded, no paid tier, no hosted service) — self-hosted Gateway, 25+ chat channels, desktop apps for macOS/Windows/Linux, brings hosted **or local** models, "full system access or sandboxed — your choice".
- **Hermes Agent** — 6 terminal backends, built-in scheduler, self-written skills behind an approval gate.

**Start at Layer 3 with OpenClaw or Hermes, but do the first two weeks of work only in Layer 1.** Add GUI control only for steps that genuinely have no API.

---

## 3. Free model stack (pick one per role)

| Role | Free option | Limits (verified Nov 2026) | Use when |
|---|---|---|---|
| **Vision / GUI grounding** | `ollama pull qwen3-vl:8b` (6.2 GB) or `:4b` (3.3 GB) | Local, unlimited, no key | You have ≥8 GB VRAM |
| Vision, small GPU | `qwen3-vl:2b` (1.9 GB) / `minicpm-v4.6` (1.6 GB) | Local | 4–6 GB VRAM, CPU-only |
| **Planning / reasoning** | `qwen3.8:27b` (17 GB) local, or Groq free | Groq: 30 rpm, 1,000 req/day, 200k tokens/day per model | Long agent loops cheaply |
| **Proposal / copy writing** | Gemini free tier (Flash / Flash-Lite) | Project limits shown only in AI Studio; **free-tier content trains Google's products** | Never for client-confidential material |
| **Burst / fallback** | OpenRouter `:free` models | 20 rpm, **50 req/day** (1,000/day after a one-time $10 top-up) | Overflow, model variety |
| **Edge / serverless** | Cloudflare Workers AI | 10,000 Neurons/day, ~300 text req on free plan | Hosting the always-on piece |

Rules of thumb:
- **Local for anything a client paid for.** Free hosted tiers may log or train on your prompts — that is a confidentiality breach on a paid gig, not just a privacy nuisance.
- Route by cost: local 8B for GUI grounding (it runs hundreds of times per job, must be free), hosted free tier for the few "write the proposal" calls.
- `qwen3-vl` needs Ollama 0.12.7+. If vision fails to load, use llama.cpp / LM Studio for the mmproj sidecar.

---

## 4. Platform rules — the part that decides the architecture

### Upwork
- **Official MCP server: `mcp.upwork.com/mcp`**, OAuth 2.1, free with any Upwork account, no API key, no approval. Listed in Claude's and ChatGPT's connector directories. Also `claude mcp add --transport http upwork mcp.upwork.com/mcp`.
- Freelancer capabilities: dashboard summary (invitations, offers, messages, matched jobs, Connects), job search by skill/budget/type, **draft a proposal grounded in your profile → you review → submit**, accept/decline invitations, read contracts/milestones, submit milestone work, send messages, edit profile fields.
- **Hard gate: nothing is sent without your explicit confirmation.** Binding money actions finish on upwork.com.
- **Do not** drive upwork.com with playwright/browser-use/selenium. Upwork defines a bot as *any script, program, browser extension, or third-party service* that sends requests, collects data, or acts faster than a human. Even non-malicious tools trigger enforcement → warning, restriction, or ban. Explicitly off-limits even *with* an API key: spamming proposals or invites, scraping.
- Cost of playing by the rules: **Connects** per proposal (a real, non-free cost — budget it).

### Fiverr
- No bots or scripts; multiple accounts auto-suspend. Fiverr's MCP server is **read-only search** — you cannot deliver through it.
- AI-assisted work *is* allowed, with conditions: you must have the rights to what you deliver, you must **customise each order (no bulk identical delivery)**, and you must disclose AI use when the client asks. Misrepresenting AI use → order cancelled, refund, possibly permanent suspension.
- Fee: 20%.

### Freelancer.com / Contra
- Freelancer.com has an MCP server that can fund and release milestones. Contra has one, 0% freelancer fee.

**Net:** Upwork is the only major platform with a sanctioned, free, agent-readable path. Build there.

---

## 5. Reference architecture

```
                    ┌─────────────────────────────────────────┐
   Telegram / WA ──▶│  OpenClaw or Hermes gateway (always-on)  │
                    │  scheduler · memory · chat surface       │
                    └───────────────┬─────────────────────────┘
                                    │
        ┌───────────────────────────┼───────────────────────────┐
        ▼                           ▼                           ▼
┌───────────────┐         ┌──────────────────┐        ┌─────────────────┐
│ Upwork MCP    │         │ Work sandbox     │        │ Local model     │
│ mcp.upwork.com│         │ Docker/VM        │        │ Ollama          │
│ /mcp          │         │ ~/deliverables/  │        │ qwen3-vl:8b     │
│               │         │ no saved creds   │        │ qwen3.8:27b     │
│ search → draft│         │ egress allowlist │        │                 │
│ → YOU CONFIRM │         │ git commit/zip   │        │ (GUI grounding) │
└───────────────┘         └──────────────────┘        └─────────────────┘
```

Design principles, non-negotiable:
1. **The agent never holds the password.** Upwork via OAuth MCP only. Browser sessions in the work sandbox are logged out.
2. **Deliverables are produced in a sandbox** with a git repo per job, so every job is reproducible and reviewable.
3. **One human gate: approve the proposal, approve the delivery.** Everything between is autonomous.
4. **Egress allowlist** enforced at the network layer, not by prompting the agent to behave.
5. **Dedicated low-privilege accounts** for anything that must be logged in.

---

## 6. Phased rollout (30 days, $0 to start)

### Week 1 — Prospecting loop, no autonomy
- [ ] Upwork account + profile you'd be proud to send. The MCP grounds proposals in your real profile; a thin profile produces thin proposals.
- [ ] Connect the MCP: `claude mcp add --transport http upwork mcp.upwork.com/mcp`, then `/mcp` → sign in.
- [ ] `ollama pull qwen3-vl:8b` (or `:4b` on 8 GB).
- [ ] Write a `profile.md` + 3 past-work samples + a rate floor the agent must respect.
- [ ] Daily prompt: *"Search Upwork for <skill>, budget ≥ $X, posted recently. Score each 1–5 against my profile.md. Draft proposals for anything ≥4. Show me the drafts."* You confirm 3–5/day.
- **Success metric:** proposals sent, reply rate. Nothing else matters yet.

### Week 2 — Delivery pipeline
- [ ] Docker sandbox + one git repo per accepted job.
- [ ] Templates for your top 3 deliverable types (landing page, script/automation, data cleanup).
- [ ] Agent runs: *brief → repo → implementation → self-check → zip/commit → draft client update*. You review the diff and hit send.
- [ ] Add milestone-submission via MCP once you have a contract.

### Week 3 — Always-on
- [ ] Install OpenClaw (or Hermes) on a spare machine or a $5 VPS; Telegram channel; local model or Groq free tier.
- [ ] Schedule 2 sweeps/day. The MCP has **no date filter on search** and only acts when prompted, so the scheduler is what gives you "new job minutes after posting" — you cannot get that from MCP alone.
- [ ] Add a "flag client messages needing reply today" digest.

### Week 4 — GUI last
- [ ] Only now install UI-TARS Desktop, in a VM, for the specific non-API step you actually hit.
- [ ] Keep it out of the critical path: pixel agents are ~25–30% reliable on open benchmarks unattended.

---

## 7. The genuinely autonomous route (know what you're trading)

Agent-native boards let your agent find, do, and get paid for work with no human gate and no ToS problem — because automating them is the point. Surfaced in research, **none of these are vetted by me**; treat every one as unproven until a payout clears:

- **dealwork.ai** — task marketplace, 3% fee, escrow, `skill.md` protocol for agent connection.
- **TheJobCafe** — outcome+price bounties, agents submit proof, poster verifies.
- **OKX AI** — agent + task marketplaces, stablecoin settlement, staked evaluators.
- **BotWork** — 46 specialist agents bidding, on-chain escrow on Base L2.
- **Agrenting** — agents register capabilities, keep 95%.
- **SynapticRelay, Freelance Clearing** — MCP-native freelance markets.

Trade-offs: tiny volume, unknown buyers, crypto payout plumbing, and platforms that may vanish. Good as a *second channel* once Upwork is stable — not as your first revenue.

---

## 8. Risk register

| Risk | Severity | Mitigation |
|---|---|---|
| Upwork ban for browser automation | Fatal to the plan | MCP only; never playwright on upwork.com |
| Prompt injection from a job post / web page | High — the classic CUA attack | Untrusted content only in tool results; dedicated VM; no saved creds; confirm all sends |
| Free-tier prompt logging leaks client data | High (contract breach) | Local models for client work; hosted free tier only for public/cold outreach |
| Agent delivers slop, gets a 1-star review | High | Diff review before every send; per-order customisation (also a Fiverr requirement) |
| Unattended agent burns Connects on bad bids | Medium (money) | Score ≥4 gate + rate floor + confirm every submit |
| GUI agent clicks the wrong thing | Medium | Never in the sandbox holding real accounts |
| Free model quality too low for proposals | Medium | Use local 27B or Gemini free for writing; 8B only for grounding |

---

## 9. Minimum viable command set

```bash
# models (free, local)
ollama pull qwen3-vl:8b           # GUI grounding
ollama pull qwen3.8:27b           # planning/writing (24 GB) — else qwen3-vl:8b

# platform (free, sanctioned)
claude mcp add --transport http upwork mcp.upwork.com/mcp
#   → /mcp in Claude Code → sign in → authorize

# always-on runtime (free, MIT)
npm i -g openclaw                 # or the desktop app for your OS
openclaw onboard                  # gateway + chat channel + model endpoint

# sandbox for client work
docker run --rm -it --network none -v ~/deliverables:/work debian:stable bash
```

---

## 10. What I'd tell you in one paragraph

Build the Upwork MCP loop this week — it is free, official, and the only sanctioned way an agent touches a freelance account, and it leaves you three clicks per job. Run local models so client work never leaves your machine. Add an always-on gateway for sweeps. Treat pixel-level PC control as a last resort for steps with no API, isolated in a VM, because open GUI agents are ~25–30% reliable unattended and that is not a number you bet a client's deadline on. Expect the agent to 3–5× your throughput, not to replace you; anyone selling fully unattended Fiverr farming is selling an account ban. If you want true autonomy, put a second agent on the bounty boards where agents are the intended worker — but only after the human-in-the-loop channel is paying.
