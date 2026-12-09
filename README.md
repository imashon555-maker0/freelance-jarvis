# gigloop

A local-first agent that finds freelance jobs, scores them against a rubric, drafts a
proposal, and **stops** for one tap of your approval. It runs on your own machine, on a
local model, over Telegram.

Design decisions live in [build-plan.md](build-plan.md) and [product-plan.md](product-plan.md).
This README is how the code works.

## What it does

1. **Fetch** jobs from a `JobSource` (Upwork MCP when wired, fixtures in demo mode).
2. **Reject** the obvious traps deterministically: unpaid tests, off-platform contact.
3. **Score** 1–5 on a weighted rubric — fit 30%, client history 20%, clarity 20%,
   freshness 15%, value 15% — and drop anything under the threshold.
4. **Draft** a proposal that obeys the measured rules: 100–220 words, line 1 mirrors the
   client's need, no self-intro, no restated title, no closing question, exactly one link,
   and a risk that must be quoted from the brief.
5. **Lint** the draft; a draft that fails never reaches your phone.
6. **Queue** it as a pending action with a content hash and a TTL.
7. **Ask** you on Telegram with inline buttons. Approve sends; anything else does not.

## Why the gate is built the way it is

- **Content hash.** The approval is bound to the exact text you were shown. Edit the
  draft afterwards and the approval is void.
- **At-most-once.** Approval is a conditional `UPDATE ... WHERE status='pending'`, so a
  double tap or a crash mid-send cannot send twice.
- **TTL.** Pending approvals expire (default 60 min) and a stale tap is refused.
- **Deny by default.** Timeout, unknown user, mismatched hash → no send.
- **Owner check.** The callback's user ID must be in `TELEGRAM_ALLOWED_USER_IDS`.

## Setup app (what you hand to someone else)

The whole folder is the installer. It needs **Python 3.12+ and nothing else**: no pip
packages, no network until a step asks for it. Everything else happens inside the `.venv`
it creates, so it cannot damage the Python you already have.

```
Windows          double-click setup.bat
macOS / Linux    ./setup.sh
Either, manual   python -m setup_app
```

That opens `http://127.0.0.1:8765/` — a local page with one button per step:

| Step | What it actually does |
|---|---|
| Check Python | Reads your version; refuses honestly if it is under 3.12 |
| Install gigloop | `python -m venv .venv`, then `pip install -e ".[dev]"` |
| Write .env | Saves your token and settings in place, keeping comments and other keys |
| Verify the bot | Calls Telegram `getMe` and checks your user IDs are numeric |
| Local model | Finds Ollama, checks its server, pulls the model if missing |
| Create the database | Runs the real schema from the installed package |
| Offline smoke test | Runs `gigloop demo`: scoring, linting, gate, evals |

Details that matter when you share it:

- **Every step is safe to re-run.** That is how someone fixes a half-finished install.
- **It is honest.** A step that cannot check something says *skipped* or *warning*;
  nothing reports success it did not observe.
- **The token never comes back.** It is written to `.env` (mode 0600, gitignored) and the
  page only ever learns whether one is set, never its value.
- **Loopback only by default**, because that page accepts a secret. `--host 0.0.0.0`
  exists for containers and says loudly what it costs.
- **No terminal needed**: `python -m setup_app --cli` does the same steps in the terminal
  for a machine with no browser, and `--yes` skips the token prompts.
- `--port` picks a port; if it is taken, the next nine are tried, so a stale installer
  cannot block a new one.

To share it: zip the folder without `.venv`, `.env`, `data/` and `*.db` — everything
needed to install is source. Then the other person runs `setup.bat` or `./setup.sh`.

## One .exe instead of a folder

If you would rather hand someone a single file, build the installer executable:

```bash
python -m pip install pyinstaller
python build_exe.py
```

That writes `dist/GigloopSetup.exe` (or `dist/GigloopSetup` on macOS/Linux) with the whole
project baked inside it. The other person double-clicks it and gets the same wizard at
`http://127.0.0.1:8765/`:

- On first run it unpacks the source into `~/gigloop` and installs there, so the .exe
  itself stays a single file you can pass around. `--root <dir>` installs elsewhere.
- It never overwrites `.env`, `data/`, `deliverables/` or `logs/`, so re-running it is how
  someone upgrades or repairs an install.
- It still needs **Python 3.12+ on that machine** to build the virtual environment — the
  "Check Python" step finds it with `py -3.x` / `python3` and says exactly what to install
  if it cannot. And it needs network once, for `pip install`.
- Scripted use still works: `GigloopSetup.exe --cli --yes --root C:\gigloop`.

PyInstaller does not cross-compile: build the `.exe` on Windows. The resulting file is
unsigned, so Windows SmartScreen will ask about an unknown publisher — that is expected
for a build you made yourself.

## Quick start

```bash
cp .env.example .env          # add TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_IDS
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

gigloop demo                  # offline end-to-end: fixtures + fake model, no network
gigloop lint "path/to/draft.txt"
gigloop expire
gigloop serve                 # Telegram bot; needs the token and your user ID
```

`gigloop demo` requires no GPU, no token and no Upwork login: it runs the real scoring,
the real linter, the real approval gate and the real evals against fixture data.

`gigloop serve` uses live Upwork jobs and a live submitter when `data/upwork_tokens.json`
exists, and fixture jobs with no submitter when it does not — so an approval can never
claim a fixture job was sent.

While it runs, a background loop sweeps every `POLL_INTERVAL_SECONDS` (75s, `0` disables),
skips quiet hours instead of sweeping and suppressing, and pushes each new job to you with
its buttons. That loop is what puts a proposal in front of you inside the 3–4 minute
window where reply rate is +78%. Each tick runs on its own SQLite connection in a worker
thread, so a slow model never freezes the buttons; a failed tick is reported once and the
loop keeps polling.

## Upwork MCP

The official server at `mcp.upwork.com/mcp`, over OAuth 2.1. Free with any Upwork account.

```bash
gigloop upwork login          # dynamic registration + PKCE, opens your browser
gigloop upwork tools          # confirm what the server exposes
gigloop upwork dashboard      # Connects balance, invitations, offers
gigloop upwork search --days 1        # date-filtered recent jobs, scored
gigloop upwork sweep --days 1 --offline   # full sweep; queues approvals, submits nothing
```

How it works, and the two details that matter:

- **Freshness.** `find_jobs action=smart_search, mode=most_recent` is the only
date-filtered path (`days_posted`, `from_date`, `to_date`); plain `search` cannot filter by
date at all. Reply rate is +78% inside 3–4 minutes, so that mode is what the pipeline uses.
- **Two-step writes.** `manage_proposals create` returns a preview and a `draft_id`;
nothing is submitted until `confirm_draft`. That mirrors our gate exactly, so there is no
way for this code to submit a proposal it did not show you first.

One tap on `✅ Send` in Telegram is the whole submission: it calls
`manage_proposals create`, stores the returned `draft_id` on the pending action, then
calls `confirm_draft` once. A failure reports the stage it failed at and is never retried
by itself, because a confirm that timed out may already have landed. If the process dies
between the preview and the confirm, the retry confirms the draft it already has instead
of previewing a second one.

Tokens live in `data/upwork_tokens.json`, mode 0600, refreshed automatically before
expiry. Never put a token in `.env` or in the repo.

To verify the whole client without credentials:

```bash
./.venv/bin/python tests/e2e_fake_upwork.py
```

## Layout

| Path | Role |
|---|---|
| `gigloop/config.py` | Settings from env; rate floor, TTL, quiet hours |
| `gigloop/models.py` | `Job`, `Profile`, `ScoreBreakdown`, `ProposalDraft`, `PendingAction` |
| `gigloop/db.py` | SQLite: seen jobs, pending actions, outcomes |
| `gigloop/approval.py` | The gate: content hash, TTL, at-most-once |
| `gigloop/scoring.py` | Rubric + hard rejects |
| `gigloop/proposal.py` | Render + lint (the measured proposal rules) |
| `gigloop/gates.py` | Deterministic delivery checks per service line |
| `gigloop/llm.py` | Ollama OpenAI-compatible client + offline fake |
| `gigloop/jobsources.py` | Fixtures, and the Upwork MCP adapter seam |
| `gigloop/orchestrator.py` | One sweep: fetch → score → draft → lint → queue |
| `gigloop/evals.py` | Rubric evals for proposals and gates |
| `gigloop/telegram_bot.py` | Telegram surface (lazy import) |
| `gigloop/mcp/transport.py` | Streamable-HTTP JSON-RPC, session id, SSE parsing |
| `gigloop/mcp/oauth.py` | Discovery, DCR, PKCE, loopback callback, refresh |
| `gigloop/mcp/upwork.py` | Upwork tools, record mapping, two-step proposals |
| `gigloop/mcp/fake_server.py` | Fake server for tests: same protocol, no credentials |

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short: tests must pass without a token,
an Ollama server or an Upwork login, `setup_app/` stays stdlib-only, and no change may
send anything without an approval.

## License

MIT — see [LICENSE](LICENSE).

## Not done yet

- **No live Upwork call has been made.** The client is complete and tested against a fake
  server that speaks the same protocol; the only missing ingredient is your OAuth login,
  which needs a browser on your machine.
- The Docker sandbox for building landing pages is specified in `gates.py` but not run.
- The Telegram button now submits for real (`create` → `confirm_draft`), but only
  against the fake server; no live tap has been made. `clarify` is still unused, so jobs
  with screening questions are skipped rather than answered.
- GUI control is deliberately absent.
