# Controlling the Freelance Agent From Your Phone — Plan

Companion to [ai-pc-freelance-plan.md](ai-pc-freelance-plan.md). Date: 18 Nov 2026.

> **Superseded in part by [build-plan.md](build-plan.md).** Telegram was chosen as the only channel, so §2b's WhatsApp routes are researched but out of scope.

## 1. First, decide what "control" means

Four different jobs get bundled into "control it from my phone". They have very different security costs, so pick the surface per job, not one app for everything.

| Job | Frequency | Needs | Best surface |
|---|---|---|---|
| **Instruct** — "sweep for jobs", "draft a proposal for #3" | Constant | Text in, text out | Chat (Telegram) |
| **Approve** — "send this proposal", "deliver this milestone" | 3–10×/day | A decision + the exact content | Chat with inline buttons |
| **Watch** — see the job queue, logs, what it's doing now | Daily | A read-only dashboard | Mobile app / Control UI |
| **Interrupt** — kill a runaway task, fix a broken config | Rare | A real shell | SSH over VPN |

**Rule: chat is the primary surface, everything else is an escalation.** A phone-driven agent whose only channel is a public web dashboard gets attacked; one that only ever talks outbound on polling has no attack surface at all.

---

## 2. The four paths, ranked

### Path A — Telegram bot with long polling ⭐ recommended
Your agent runs on the PC and *polls* Telegram's API for messages. No inbound port, no VPN, no public URL, no reverse proxy, nothing for a scanner to find. Works behind CGNAT and on hotel wifi. This is the single highest-value choice in the whole plan.

- **Hermes Agent** ships this: `hermes gateway setup` → Telegram → paste token + your numeric user ID. The dashboard/desktop even has **"Create with QR"** which creates the bot via BotFather, detects your Telegram user ID, writes `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USERS` into `.env`, and restarts the gateway.
- **OpenClaw** supports Telegram via grammY, plus WhatsApp (Baileys), Signal (signal-cli), Discord, Slack, iMessage, Matrix, Teams, and 20-odd more.
- Features you get for free: voice memos auto-transcribed, images, file attachments (a zip of deliverables comes back as a chat file), sessions that persist between terminal and phone, `/model` picker, `/sethome` to set where scheduled output lands, `/topic` for parallel sessions in one DM.
- Access control: `TELEGRAM_ALLOWED_USERS=<your id>` — anyone else messages the bot and gets ignored. OpenClaw's default is stronger still: an unknown DM sender receives a pairing code instead of being processed.

**Cost: $0. Effort: ~20 minutes.**

---

## 2b. Telegram vs WhatsApp — the decision that actually matters

Both work. They are not equally safe, and the difference is not cosmetic: **Telegram has an official bot API that is free and sanctioned. WhatsApp has no official API for personal accounts** — the official product is a business platform, and every personal-account bridge is unofficial and can get your number banned.

| | **Telegram** | **WhatsApp (Baileys bridge)** | **WhatsApp (Cloud API)** |
|---|---|---|---|
| Officially supported | ✅ Yes, Bot API | ❌ No — emulates a linked device | ✅ Yes, Meta business product |
| Ban risk | None | **Yes** — the number, not the tool, is what gets banned | None from the client |
| Public URL needed | No (polling) | No | **Yes** — HTTPS webhook |
| Cost | Free | Free | 1,000 free service msgs/month per number, then ~$0.0034 US each; your messages to it are free |
| Setup | ~20 min via BotFather | ~15 min, QR scan | Hours (Meta business account, App Review) |
| Extra requirement | — | Spare number strongly advised | Dedicated business number; 24-hour reply window; templates outside it |

### Recommendation

**Telegram as the primary channel, WhatsApp only as a convenience second channel.** Reason: your agent controls a PC and holds your Upwork session. Putting that behind a channel that can be terminated at Meta's discretion — on a number you also use for 2FA and banking — trades a real, permanent risk for a nicer chat UI. Telegram costs nothing, has no ban vector, and needs no public URL.

If you specifically want WhatsApp, pick by what you can tolerate:

- **Want it to just work today, and accept the risk →** Baileys bridge on a **spare number or eSIM**. Never your primary number.
- **Want it stable and official, and will pay ~$0 + some setup →** Cloud API on a dedicated number. Note the two traps: a number registered on Cloud API **stops working in the normal WhatsApp app** (unless a Business-app number on coexistence), and moving a personal number over means deleting that WhatsApp account and its history. Also, free-form replies only work inside a **24-hour customer-service window** — so *scheduled* sweeps pushing to you outside that window need a pre-approved template. Your replies to it do open the window, so approvals stay fine.

Hermes can run both adapters side by side on different numbers, so this isn't a permanent choice.

### Telegram setup (do this first)

```bash
# 1. In Telegram: @BotFather → /newbot → copy the token
# 2. Get your numeric user ID: message @userinfobot
# 3. Either the wizard or by hand:
hermes gateway setup            # pick Telegram, paste token + your user ID
#   or ~/.hermes/.env:
#   TELEGRAM_BOT_TOKEN=123456:AA...
#   TELEGRAM_ALLOWED_USERS=123456789
hermes gateway                  # bot comes online in seconds
```

The desktop app / dashboard has a **Create with QR** button that does all of the above for you (creates the bot, detects your ID, writes the env, restarts the gateway). On OpenClaw: `openclaw onboard` → add the Telegram channel. Useful in-chat commands: `/model`, `/sethome` (where scheduled output lands), `/topic` (parallel sessions in one DM).

### WhatsApp setup — Route A: Baileys bridge (unofficial, fast)

```bash
hermes whatsapp                 # wizard: choose bot or self-chat, then scan QR
# ~/.hermes/.env
#   WHATSAPP_ENABLED=true
#   WHATSAPP_MODE=bot                     # or self-chat
#   WHATSAPP_ALLOWED_USERS=15551234567     # country code, no +, no spaces
hermes gateway
```

- **Two modes:** `bot` = the agent gets its own number (clean UX, multiple users, *lower* ban risk); `self-chat` = you message yourself on your own number (fastest way to try it, but puts your main account in the blast radius).
- Session lives at `~/.hermes/platforms/whatsapp/session` and survives restarts; you re-pair only when it breaks.
- `whatsapp: unauthorized_dm_behavior: ignore` silences strangers.
- OpenClaw equivalent: `openclaw plugins install @openclaw/whatsapp` → `openclaw channels login --channel whatsapp` (QR-only, so you need the QR visible on the phone).

**Why the ban risk is real, not theoretical:** Baileys states it is *not affiliated with WhatsApp* and connects via the WebSocket protocol using Linked Devices, explicitly *not* the Business API. WhatsApp's terms prohibit automated access, auto-messaging and non-personal use unless authorised, and its Help Center warns that unofficial apps can lead to temporary or permanent bans. The bridge docs themselves flag the risk. Practical mitigations that actually move the needle: spare number, only message people who expect it, low volume, don't let a fresh number blast on day one, and never run the same number in two sessions at once.

### WhatsApp setup — Route B: Cloud API (official, stable)

```bash
hermes whatsapp-cloud
# ~/.hermes/.env
#   WHATSAPP_CLOUD_ALLOWED_USERS=15551234567,15557654321
```

- Needs a Meta Business account, a dedicated number, and a **public HTTPS webhook** — the one place this plan has to expose something. Put it behind Cloudflare Tunnel (with an Access policy) or Tailscale Funnel; never a raw port-forward.
- Dev mode restricts who the bot can message to **5 verified numbers** until App Review — fine for a personal agent, since that's you.
- **No allowlist means every inbound message is denied** — intentional, so a loosened Meta whitelist can't be invoked by strangers. Keep it set.
- Display name and profile photo can't be set via the API; they live in Meta Business Manager.

---

### Path B — The vendor's mobile app + Tailscale Serve
When you want the real dashboard on the phone (job queue, devices, canvas, approvals UI), use the official **OpenClaw iOS/Android app** and put the gateway on your tailnet instead of the internet.

Documented flow:
1. Keep `gateway.bind: "loopback"` (default, `127.0.0.1:18789`).
2. `tailscale serve` → real HTTPS cert on your MagicDNS name, no config.
3. Control UI → **Devices → Connect a device** → choose **Full access** → **Create setup code**.
4. Phone app → **Settings → Gateway** → scan the QR (or paste the code).

Details that matter:
- Plaintext LAN `ws://` is **automatically downgraded to Limited access** for bearer-token safety. Full access needs `wss://` or Tailscale Serve — so the HTTPS path isn't optional polish, it's what unlocks the app's settings.
- The setup code is a **short-lived bootstrap credential — treat the QR like a password**.
- Each browser profile gets its own device ID; clearing browser data means re-pairing.
- Use a **mobile setup code** from Control UI or `openclaw qr`, *not* the join URL from `openclaw devices join-code` (different artifact, rejected by the apps).
- iOS may suspend foreground connections when the app backgrounds — approval prompts can lag. Don't rely on the app alone for time-sensitive approvals; Telegram push is more reliable.

OpenClaw's own exposure runbook ranks patterns narrowest-first: **loopback + SSH tunnel** → **loopback + Tailscale Serve** → **tailnet/LAN bind with gateway auth + firewall allowlist** → trusted reverse proxy with SSO → public internet (rare, high-risk, needs identity-aware proxy, TLS, rate limits, sandboxed non-main sessions). It states plainly: **avoid direct public port-forwarding to the Gateway.**

### Path C — SSH from the phone (break-glass)
For the 1% case: agent wedged, config broken, need a real shell. Tailscale + an SSH client (Termius, Blink for iOS/Android) and `tailscale ssh` gives you authenticated terminal access with nothing exposed. Not a daily driver — too slow for approvals.

### Path D — What not to do
- ❌ `bind: 0.0.0.0` on a home router with UPnP — that's "exposed to the open internet" without you realising.
- ❌ Port-forwarding 18789 to the gateway.
- ❌ Putting the Control UI on a public Cloudflare Tunnel with no Access policy in front.
- ❌ Replying to the agent's approval requests from a group chat that has other people in it.
- ⚠️ Every doc path that makes phone access convenient weakens something: a LAN bind, a reverse proxy, a UPnP hole. Accept the weakening *deliberately* or use Path A and weaken nothing.

---

## 3. Reference setup (Path A + B, both free)

```
   phone (Telegram)  ──poll──▶  Telegram cloud  ◀──poll──  agent on your PC   ← primary
   phone (WhatsApp)  ──bridge/API──▶  Meta  ◀───────────  same agent        ← optional second channel
        │                                                    (127.0.0.1:18789)
        │  inline buttons: [✅ Approve] [✖ Cancel]
        │
   phone (OpenClaw app) ──WireGuard──▶ tailnet ──▶ Tailscale Serve ──▶ 127.0.0.1:18789
                        (read-only watching; no inbound port open on the router)
```

Everything outbound. Your router forwards nothing. The PC is never addressable from the internet.

---

## 4. The approval gate — the part worth engineering

Approvals are the whole point of phone control: you're the human-in-the-loop that Upwork requires. Get this wrong and the agent either stalls waiting for a reply you never see, or sends something you didn't read.

**Risk-tier every action:**

| Tier | Examples | Behaviour |
|---|---|---|
| Routine | search jobs, read messages, draft, commit to local repo | Just do it, report after |
| Consequential | submit proposal (spends Connects), send client message, submit milestone | **Propose → persist → wait for explicit yes** |
| Forbidden without a real second step | anything on upwork.com's money path, deleting data, changing credentials | Finish on the website, never in the agent |

**Build rules for the gate:**
1. **Buttons, not free text.** Telegram inline keyboards with `callback_data: "ok:<id>"` come back as a `callback_query`. Hermes' `clarify` tool already renders these; a ~40-line Telegram bot reproduces it.
2. **Persist the pending action server-side and reference it by short ID.** `callback_data` has a hard **64-byte limit** — never cram the proposal text in it.
3. **Bind the approval to a content hash.** If the draft changes after you tapped Approve, the approval is void. (`telegram-approve` does exactly this, plus at-most-once execution so a crash never double-sends.)
4. **Verify who pressed the button** — check the callback's user ID against `TELEGRAM_ALLOWED_USERS`. Never trust `callback_data` as authorisation.
5. **Deny by default on timeout.** Ambiguous reply, network error, expired window → non-zero exit, no send.
6. **At-most-once for anything that spends money or sends externally.** A duplicate payment is worse than a delayed one.
7. **Show the exact artifact in the message** — proposal text, the diff, the price. An approval prompt you can't read on a phone is theatre.
8. **Hard blocks stay hard.** Hermes' `approvals.deny` patterns apply even in YOLO mode, and `rm -rf /`, fork bombs and raw block-device writes sit below every setting.

**Hermes approval modes** (`approvals.mode`): `smart` (default — an auxiliary model judges whether a flagged command is really dangerous; low-risk auto-approves once, uncertain escalates to you), `manual` (always ask), `off` (YOLO, don't). Use `smart` for shell noise and make the *business* actions (proposal, delivery) always-manual — those are yours by design.

---

## 5. Rollout plan

**Day 1 — chat only (30 min)**
- [ ] Telegram first (see §2b). BotFather → `/newbot` → token. Get your numeric ID via a bot like `@userinfobot`.
- [ ] `hermes gateway setup` → Telegram → token + your ID. (Or OpenClaw's Telegram channel.)
- [ ] WhatsApp is optional — if you want it, use a **spare number**, not the one holding your 2FA.
- [ ] Phone: DM the bot. Verify allowlist by messaging from a second account — it must be ignored.
- [ ] Set `approvals.mode: smart`, and confirm a dangerous command prompts you and a "yes" passes.
- **Check:** you can read the job queue and answer a question from the sofa.

**Day 2 — approval gate**
- [ ] Wrap the two business actions (proposal submit, milestone submit) in a pending-action store + inline buttons.
- [ ] Test the four failure cases: reject, timeout, changed draft, double-tap.
- **Check:** tapping ✅ sends exactly once; letting it expire sends nothing.

**Day 3 — scheduled sweeps**
- [ ] Two sweeps/day via the scheduler; `/sethome` to this chat so results land here.
- [ ] Quiet hours, so it doesn't ping at 3am.
- **Check:** a sweep result arrives unprompted and includes per-job scores.

**Day 4 — dashboard (optional)**
- [ ] `tailscale serve` on the PC; keep gateway loopback-only.
- [ ] Control UI → Devices → Create setup code → scan in the OpenClaw app.
- [ ] Confirm the app shows **Full access**, not Limited.
- **Check:** the app opens over HTTPS MagicDNS; nothing new is listening on the WAN.

**Day 5 — break-glass**
- [ ] Tailscale SSH from the phone; save the connection.
- [ ] Rehearse: kill a stuck task from the phone shell.
- **Check:** you can intervene without a laptop.

---

## 6. Security checklist (phone side too)

- [ ] Phone has a real lock screen; the agent bot is a way into your PC, not just a chat.
- [ ] Telegram account: 2FA on, no logged-in sessions you don't recognise.
- [ ] `TELEGRAM_ALLOWED_USERS` set, and tested with a second account.
- [ ] Never add the bot to a group with other people — anyone in that group can instruct it.
- [ ] `TELEGRAM_ALLOWED_USERS` / `WHATSAPP_ALLOWED_USERS` set explicitly; never `*` and never blank on an agent with terminal access.
- [ ] If on WhatsApp: confirm which route you accepted — unofficial bridge (accept possible number ban) or Cloud API (accept Meta business account + public webhook). Don't drift between them by accident.
- [ ] If on the Baileys bridge: one session per number, never two devices logged into the same bot account.
- [ ] Gateway stays on `127.0.0.1`; remote reach is Tailscale, never a port-forward.
- [ ] The work sandbox has **no saved browser passwords and no logged-in sensitive sessions** — this is what bounds the damage when a job post tries prompt injection.
- [ ] Treat any QR/setup code as a one-time password.
- [ ] Rotate the bot token if the phone is lost; revoke the device from Control UI → Devices.
- [ ] Separate bots for separate purposes (jobs vs personal) so a compromise doesn't span both.
- [ ] `openclaw devices list` / `approve` as the audit trail of what can reach the gateway.

---

## 7. What this buys you, honestly

The phone surface doesn't make the agent smarter — it removes the *latency* that otherwise kills the model. Unattended proposal bots lose because they can't wait for a human; a human-in-the-loop pipeline loses when the human is away from the desk. Telegram polling closes that gap for $0, with no exposed port: you approve a $200 proposal from a queue while waiting for coffee, and the agent's 10-minute turnaround stays 10 minutes.

The one thing to not do: never let convenience tempt you into `--yolo`, `approvals.mode: off`, or a public bind "just for now". Each of those turns a helpful assistant into an unauthenticated remote-code-execution endpoint that also happens to hold your Upwork login.
