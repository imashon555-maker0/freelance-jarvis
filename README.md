# gigloop

A local-first agent that runs the full freelance loop on your own machine, on a local
model, over Telegram, for $0 in tools: find jobs, score them, draft the proposal, read
client chat, build the work, deliver the milestone, and watch for payment. Every
proposal, client message and delivery **stops** for your approval tap.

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
8. **Read** unread client messages and draft a short reply; your tap sends it.
9. **Build** the work for a contract (`/work <contract_id>`) in `work/<contract_id>/`
   and run deterministic checks until they pass.
10. **Deliver** in two taps: start the Upwork upload (you open the link and attach the
    files), then submit the milestone once the files arrive.
11. **Track** the submitted milestone; the bot sends one message when the client
    releases payment.

## How it works

One process, `gigloop serve`, does the work. It runs the Telegram bot and a background
loop. Every `POLL_INTERVAL_SECONDS` (75s by default) the loop runs one **tick** in a
worker thread on its own SQLite connection. One tick does four things:

1. **Find jobs** (paused during quiet hours). Fetch, reject traps, score, draft, lint,
   and queue each passing job.
2. **Read client chat.** Find unread rooms, take the newest client message, draft a
   reply, and queue it.
3. **Check waiting uploads.** Read the upload status of every Deliver card you tapped.
4. **Check submitted milestones.** Read the milestone state from Upwork. Send one
   message when the client releases payment.

The Telegram commands run the same parts on demand: `/sweep`, `/chat`, `/work`,
`/queue`, `/status`, `/expire`.

### From one job to one proposal

1. **Fetch.** `gigloop serve` uses live Upwork jobs through the official Upwork MCP
   server when you are signed in. It uses fixtures when you are not.
2. **Reject and score.** Hard traps (unpaid tests, off-platform contact, a rate under
   your floor) are rejected first. The rest get a 1–5 rubric score. Anything under the
   threshold is dropped.
3. **Draft and lint.** The local model (Ollama) writes the proposal and one answer per
   screening question from your profile. A draft that fails the linter never reaches
   your phone.
4. **Queue and ask.** The bot stores the draft as a pending action in SQLite and sends
   you a Telegram card with the text, the bid, the budget and the screening answers.
5. **Tap.** `✅ Send` checks your user id, the TTL and the card text, marks the action
   approved once, calls Upwork `manage_proposals create` (preview), then calls
   `confirm_draft` once. Any other result sends nothing.

### Client chat, build, deliver, get paid

- **Client chat.** Each tick reads unread rooms through Upwork MCP. It skips messages
  already seen and its own messages. The model drafts a short reply. You see the
  client's message and the reply, and a tap calls `send_message`.
- **Build.** `/work <contract_id>` reads the contract and its chat, builds the brief,
  and asks the model for the files of a landing page or a CSV cleanup. The runner
  writes the files only inside `work/<contract_id>/`, runs the checks for that line,
  and sends failed checks back to the model for another round (3 by default). The
  generated `clean.py` is never run.
- **Deliver.** A passing build with an active milestone queues a **Deliver work** card.
  Tap **Deliver**: the bot starts an upload and sends you the upload link. You open
  the link and attach the files from `work/<contract_id>/`. When the files arrive, the
  bot confirms them with Upwork and queues a **Submit milestone** card. The model
  drafts the note to the client. Tap **Submit**: the bot previews the submission, then
  confirms the draft once. If Upwork asks for a step on its website, the bot sends that
  link and does not claim success.
- **Get paid.** After Submit, each tick reads the milestone state. When the client
  releases payment, the bot sends one message. `/status` shows pending approvals and
  each tracked delivery.

### Where your data lives

- `.env` — your Telegram token, user id and settings. Git ignores it.
- `data/upwork_tokens.json` — the Upwork login, readable only by your user account.
- `gigloop.db` (or `DB_PATH`) — SQLite: seen jobs, seen client messages, pending
  actions and outcomes.
- `work/<contract_id>/` — the built files and the client's input CSV.

### What the code can never do

- Send a proposal, a client message or a delivery without an approval tap.
- Send the same action twice, retry a failed confirm by itself, or offer two delivery
  cards for the same milestone.
- Submit a draft you did not see, or one that changed after you saw it.
- Write files outside the job folder, or run model-written code.
- Control a browser on upwork.com. `mcp.upwork.com/mcp` is the only path to Upwork.
  The upload link is the one page you open yourself.

## Why the gate is built the way it is

- **Content hash.** The approval is bound to the exact text you were shown, and that
  text includes the bid and the budget. Edit the draft, the bid, a screening answer, a
  milestone id or a file id afterwards and the approval is void.
- **At-most-once.** Approval is a conditional `UPDATE ... WHERE status='pending'`, so a
  double tap or a crash mid-send cannot send twice.
- **TTL.** Pending approvals expire (default 60 min) and a stale tap is refused.
- **Deny by default.** Timeout, unknown user, mismatched hash → no send.
- **Owner check.** The callback's user ID must be in `TELEGRAM_ALLOWED_USER_IDS`.

## Windows setup, step by step

You need Windows 10 or 11, a browser, and about 2 GB of disk space. You do **not** need
admin rights, and you do **not** need to install pip packages yourself.

### 1. Install Python 3.12 or newer

1. Go to https://www.python.org/downloads/ and download the latest Python 3 installer.
2. Run it. On the first screen, tick **Add python.exe to PATH**.
3. Click **Install Now**.
4. Open a Command Prompt and check it: `py -3 --version`. You must see `3.12` or higher.

If you skip step 2, `setup.bat` cannot find Python and stops with a message.

### 2. Get the folder

1. Open https://github.com/imashon555-maker0/freelance-jarvis
2. Click the green **Code** button, then **Download ZIP**.
3. Right-click the ZIP file, click **Properties**, tick **Unblock**, then **OK**.
4. Unzip it to a short path, for example `C:\gigloop`.

Use a plain folder. Do not unzip it into `Program Files`, because Windows blocks writes
there without admin rights.

### 3. Run the setup

1. Open the folder and double-click **setup.bat**. A black window opens. Leave it open.
2. Your browser opens `http://127.0.0.1:8765/`. If it does not, open that address yourself.
3. Click each step in order, top to bottom. Each step shows what it did:
   - **Check Python** — must pass before the other steps work.
   - **Install gigloop** — makes `.venv` inside the folder. This needs network.
   - **Write .env** — paste your bot token here. Get it from **@BotFather** in Telegram
     (`/newbot`). Also put your numeric Telegram user ID in the allowed list. Send
     `/start` to **@userinfobot** to get your ID.
   - **Verify the bot** — calls Telegram and confirms the token works.
   - **Local model** — finds Ollama and pulls the model. Install Ollama first from
     https://ollama.com/download.
   - **Create the database** and **Offline smoke test** — these must pass.
4. Close the black window when the last step is green.

It is safe to run any step again. That is how you repair a half-finished install.

### 4. Start the agent

1. Open the folder in File Explorer. Click the address bar, type `cmd`, press Enter.
2. Turn on the virtual environment: `.venv\Scripts\activate.bat`
3. Try it with no network and no token: `gigloop demo`
4. Start the real bot: `gigloop serve`
5. Leave the window open. Press **Ctrl+C** to stop it.

Next time you start it, do steps 1, 2 and 4 only.

To connect Upwork, run `gigloop upwork login` in the same window and finish the browser
step. You need this for live jobs, client chat, `/work` and delivery. See
**Live test on your PC** below for the full order.

### If something fails

| What you see | What to do |
|---|---|
| `setup.bat` says Python is missing | Install Python 3.12+ and keep the PATH tick on |
| Browser page does not open | Run `py -3 -m setup_app` in the folder, or use `py -3 -m setup_app --cli` |
| SmartScreen says unknown publisher | Expected for an unsigned build. Click **More info**, then **Run anyway** |
| Step fails with `pip` network error | Check the internet, then click the step again |
| You want a clean start | Close the window, delete the `.venv` folder, run `setup.bat` again |

Your token is stored only in `.env` inside the folder, and git ignores that file. Never
put a token in the repo or in a chat message.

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
- **The token never comes back.** It is written to `.env` (gitignored, readable only by
  your user account) and the page only ever learns whether one is set, never its value.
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
- Scripted use still works once `.env` is in place: put `TELEGRAM_ALLOWED_USER_IDS=`
  (with your numeric ID) in `<root>\.env`, then run
  `GigloopSetup.exe --cli --yes --root C:\gigloop`. Without an allowed ID the
  `Write .env` step is a warning and the command exits 1, because `gigloop serve`
  refuses to start while nobody is authorised.

PyInstaller does not cross-compile: build the `.exe` on Windows. The resulting file is
unsigned, so Windows SmartScreen will ask about an unknown publisher — that is expected
for a build you made yourself.

GitHub builds it for you on a real Windows machine: the workflow
`.github/workflows/build-exe.yml` runs on every push and pull request, builds
`GigloopSetup.exe`, runs it through a full install, and uploads the file. To get it,
open the **Actions** tab, pick the latest **Build Windows installer** run, and download
the **GigloopSetup-windows** artifact.

## Quick start

```bash
cp .env.example .env          # add TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_IDS
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

gigloop demo                  # offline end-to-end: fixtures + fake model, no network
gigloop lint "path/to/draft.txt"
gigloop expire
gigloop work demo-contract --brief-file brief.txt --offline   # build + check a landing page
gigloop work data-contract --line data --brief-file brief.txt --input-file client.csv --offline
gigloop upwork login          # sign in to Upwork MCP once (opens your browser)
gigloop upwork work contract-1 --offline   # read contract + chat, build, queue a Deliver card
gigloop serve                 # Telegram bot; needs the token and your user ID
```

`gigloop demo` requires no GPU, no token and no Upwork login: it runs the real scoring,
the real linter, the real approval gate and the real evals against fixture data.

`gigloop serve` uses live Upwork jobs and a live submitter when `data/upwork_tokens.json`
exists, and fixture jobs with no submitter when it does not — so an approval can never
claim a fixture job was sent.

While it runs and Upwork is signed in, a background loop runs every
`POLL_INTERVAL_SECONDS` (75s, `0` disables). Each tick sweeps new jobs (paused during
quiet hours), reads unread client messages, checks waiting uploads and checks submitted
milestones. Chat, delivery and payment checks run at night too. Without Upwork tokens
the loop is off; `/sweep` still works. That loop is what puts a proposal in front of you
inside the 3–4 minute window where reply rate is +78%. Each tick runs on its own SQLite
connection in a worker thread, so a slow model never freezes the buttons; a failed tick
is reported once and the loop keeps polling.

Telegram commands: `/start`, `/help`, `/sweep`, `/chat`, `/work <contract_id> [web|writing]`,
`/queue`, `/status` (pending approvals, deliveries and expiry), `/expire`, `/last`,
`/why <job_id>`, `/stats`, `/forget`, `/pause`, `/resume`, `/profile`, `/doctor`.

## Job search breadth

Upwork returns at most 10 jobs per call, so the bot widens the net with settings in
`.env` (also fields on the setup page):

| Key | Default | What it does |
|---|---|---|
| `UPWORK_DAYS_POSTED` | `1` | Days back for the 10 newest jobs. Bigger = more jobs. |
| `UPWORK_VERIFIED_PAYMENT_ONLY` | `1` | `1` only jobs with verified payment. `0` gives more jobs, more risk. |
| `UPWORK_SEARCH_KEYWORDS` | empty | Comma-separated extra keyword searches (for example `figma, csv, product description`). Each word adds up to 10 jobs from the same day window, so jobs outside the newest 10 are found. Keyword search has no date filter, so older rows are dropped by age. |
| `REFINE_FIT` | `1` | Let the local model refine the keyword fit, only for jobs near the threshold. A model failure keeps the deterministic score. |
| `CONNECTS_GUARD` | `5` | The Telegram header adds `Check your Connects before you approve.` when one sweep queues this many proposals. |

- **Invitations.** Each sweep also reads client invitations (`list_freelancer_proposals
action=invitations`). Invited jobs are marked `[INVITATION]` on the card and skip the
score threshold (hard rejects still apply). They still need your tap like any proposal.
- **Connects balance.** When the sweep can read the dashboard, the card shows the
Connects balance so you decide with the cost in view.
- **403 and other poll errors.** A 403 from Upwork is treated like an expired sign-in:
the bot sends one message with the fix (`gigloop upwork login`) instead of repeating the
error every 75 seconds, and pauses sweeps for 5 minutes. The same error is never sent
twice in a row; when it clears you get one `Poll works again.` message.

### Visibility and control commands

- **`/last`** — the last 10 jobs the bot read, with score, status and the reason it was
dropped (rejected, below threshold, blocked by lint, questions unanswered, queued).
- **`/why <job_id>`** — the five score parts (fit, client, clarity, freshness, value),
budget, client hires, age and the note for one job. A short id prefix is enough.
- **`/stats`** — last 7 days: jobs read, proposals queued/sent/rejected, client messages,
replies sent, payments released, and one line of advice (after 20 sent proposals it
suggests a lower threshold if replies are few).
- **`/forget`** — clears the seen-jobs list so the next sweep scores old jobs again with
your current floors and threshold. Nothing else is deleted.
- **`/pause` / `/resume`** — stop or restart background job sweeps. Stored in SQLite, so
it survives a restart. Client chat and delivery checks keep running. `/sweep` still
checks once while paused.
- **`/profile`** — your name, headline, skills, wedges and sample links. Reminds you when
no sample link is set.
- **`/doctor`** — checks the bot token and user IDs, the local model, the Upwork sign-in,
the database and sample links, in plain words. The same check runs in a terminal with
`gigloop doctor`.
- **Daily summary.** Once a day, when there was activity in the last 24 hours, the bot
sends one plain message with jobs read, proposals queued/sent, client messages and
payments.

The terminal has `gigloop forget`, `gigloop stats`, `gigloop last` and `gigloop doctor`
for the same views without Telegram.

## Client chat

The same tick also reads unread client messages. For each unread room it takes the newest
client message, drafts a short reply from your profile with the local model, and sends
you one card on Telegram: the client's message and your drafted reply, with **Send** and
**Cancel** buttons. Nothing goes to the client without your tap.

- **One reply per room per poll.** Older messages and your own messages are treated as
  history, so the first poll never floods you with old threads and the bot never answers
  itself.
- **Drafted from your profile only.** The prompt forbids inventing a price, date or
  availability, and forbids contact off Upwork. If the model returns an empty reply,
  nothing is queued and the next poll tries again.
- **Bound to what you saw.** The card text (client message + reply) is hashed; a tap after
  any change is refused. A sent reply is a direct MCP write (`send_message action=send`),
  so the gate is the only guard - there is no draft step on Upwork's side.
- **`/chat` checks now.** The CLI has `gigloop upwork chat --offline` for the same read
  without Telegram. Items queued there have no buttons, so use `/chat` in Telegram to
  approve one.
- **Any time.** Quiet hours pause job sweeps only. Client chat keeps running, so a client
  message reaches you at night with a draft reply.
- `UPWORK_ORG_UID` in `.env` picks the account to read messages for when the login has
  more than one.

## Job runner (step 2)

`gigloop work <contract_id> --brief-file brief.txt` builds the work for one job in its
own folder, `work/<contract_id>/`, and checks it. It sends nothing to the client.

When Upwork is signed in, the same runner can read the brief from Upwork:

- In Telegram: `/work <contract_id>`. The bot reads the contract
  (`list_contracts action=get`) and its chat (`get_messages action=find_room`, then
  `list_messages`), uses title, description, milestones and recent chat as the brief,
  builds in `work/<contract_id>/`, and replies with the report.
- In a terminal: `gigloop upwork work <contract_id> --offline` does the same, with the
  fake model. For data cleanup add `--line data --input-file client.csv`; `/work` in
  Telegram runs web pages only, because the CSV cannot be read there yet.
- If the contract has no chat room yet, or the room cannot be read, the build still runs
  from the contract text alone. An unknown contract is reported, not guessed at.

1. The local model returns a set of text files as JSON (`index.html`, plus at most two
   CSS or extra HTML files).
2. The runner checks every path first, then writes the files. Absolute paths, `..`,
   hidden names, more than 20 files, a file over 512 KB or over 1 MB in total are refused
   before anything reaches disk. Files only land inside the job folder.
3. `check_landing_page` runs: title, viewport meta, 40+ visible words, no lorem ipsum,
   alt text on every image, local links resolve.
4. Failed checks go back to the model for another round (3 by default). The runner stops
   as soon as they pass, or after the last round.
5. The report shows the files, every check, what was not checked (how the page looks in a
   real browser; whether the copy matches the brief in meaning), and the exit code is 0
   only when every check passed.

For data cleanup, add `--line data --input-file client.csv`. The runner copies the CSV
into the job folder as `input.csv`; the model returns `clean.csv` and `clean.py`; the
checks reconcile row counts, columns, blank cells and duplicate rows, and confirm the
script writes an output file. The generated script is **never executed** by the runner:
the report says the script was not run, so a person can run it later if they want to.

Writing uses `--line writing` (or `/work <contract_id> writing` in Telegram). The model
returns `copy.md`; the checks require the file, 40+ words, no lorem ipsum and no
`[insert ...]`, `TODO` or `TBD` placeholders. Data cleanup needs the client's CSV from
your PC, so it does not run from `/work`; use the terminal command shown above.

- **More work types.** Unknown service lines are refused before anything is written, and
the report says why. A passing build still needs your Deliver tap.
- **Checks on the Deliver card.** The card shows `Checks: N of M passed` above the full
check report, so you know what you are about to upload.
- **After payment.** When the client releases payment, the bot also queues a short
review-request card (once per milestone). If a submitted milestone stays unpaid for 3
days, it queues a polite follow-up card (once). Both are ordinary reply cards: nothing
is sent without your tap, and a missing chat room just logs a note.

Use `--offline` to run the runner with the fake model, with no GPU and no network.

## Delivery (step 3)

When `/work` finishes a passing build and the contract has an active milestone, the bot
queues a **Deliver work** card on Telegram: the milestone, the files and the full check
report. Delivery takes two taps, because the official MCP cannot take local file bytes
(`start_attachment_upload` returns a link that the person opens in a browser):

1. **Tap Deliver.** The bot opens a milestone upload session and sends you the upload
   link and the files to attach from `work/<contract_id>/`. Nothing is submitted yet.
   The bot then checks `get_upload_status` each tick.
2. **Files arrive.** The bot retains them with `confirm_attachment_upload` and queues a
   **Submit milestone** card: the milestone, the uploaded file names, and the note to the
   client. Tap **Submit** to send, or **Cancel** to stop.
3. **Tap Submit.** The bot calls `submit_milestones submit` (preview), stores the
   `draft_id`, then calls `confirm_draft type=milestone_submit` once. If Upwork returns
   `action_required` or a `finalize_url`, the bot shows the link and says what remains,
   instead of claiming the milestone was submitted.

Both cards use the same gate as proposals and replies: the tap is bound to the card text
you saw (and its stored fields), a second tap is refused, and a failed confirm is never
retried automatically. If no active milestone can be found, no card is queued and the
report says so.

- **Upload reminder.** If the files are still not on Upwork 30 minutes after you tap
  Deliver, the bot sends one reminder with the upload link. It keeps checking until the
  files arrive or you tap Cancel, and a card that expires does nothing. If the upload
  session ends on Upwork, the bot sends one message that says nothing was submitted.
- **One delivery per milestone.** `/work` does not queue a second Deliver or Submit
  card for a milestone that already has an open or submitted delivery.
- **Note to client.** The local model writes the note from the attached file names and
  the check report; the fixed short text is the fallback if the model fails or returns
  nothing. You always read the note on the Submit card before you tap Submit.
- **Payment tracking.** Each tick after Submit checks `list_milestones` for the
  submitted milestone. When the client releases payment, the bot sends one message with
  the milestone and its Upwork state. `/status` shows pending approvals and each tracked
  delivery with its last Upwork state.

## Live test on your PC

Do these in order when you are back at your PC. Each step has the command or Telegram
message, what you should see if it works, and what to send back if it fails.

**Before you start.** Your gigloop folder is the one you unzipped for `setup.bat` (for
example `C:\gigloop`) or, if you used `GigloopSetup.exe`, `C:\Users\<you>\gigloop`.
Open that folder in File Explorer. Click the address bar, type `cmd`, press Enter. Turn
on the virtual environment in that window:

```bat
.venv\Scripts\activate.bat
```

The prompt now starts with `(.venv)`. If `gigloop` is not recognised as a command, the
venv is not active: run `.venv\Scripts\gigloop.exe` instead of `gigloop` in the
commands below. Run every terminal command below in this window, unless a step says
otherwise. To copy a message from the black window: drag the mouse over the text, then
press Enter. To copy a Telegram message: long-press it or right-click it, then Copy.
**Never send `.env` or `data/upwork_tokens.json`** — they hold your keys. Send only the
text you see.

### 1. Install and start the bot

1. If you have not installed yet, run `GigloopSetup.exe` from the latest **Build Windows
   installer** Actions run (artifact `GigloopSetup-windows`). It unpacks gigloop to
   `C:\Users\<you>\gigloop` and opens the setup page. Click each step in order. In
   **Write .env**, paste your bot token from **@BotFather** and your numeric user id
   from **@userinfobot**.
2. In the black window of the gigloop folder (with `(.venv)` in the prompt), run:

   ```bat
   gigloop serve
   ```

3. Send `/start` in Telegram.

**You should see:** the black window prints these lines, in this order:

```
no Upwork tokens found: /sweep runs fixture jobs and approvals cannot submit.
Run `gigloop upwork login` first.
background polling is off until you sign in to Upwork (`gigloop upwork login`); /sweep still works.
gigloop running. Ctrl+C to stop.
```

The `no Upwork tokens found` lines are normal at this step. Telegram replies `gigloop
ready.` and this list:

```
/sweep — run a sweep now
/chat — check client messages now
/work <contract_id> [web|writing] — build the work for a contract
/queue — list pending approvals
/status — pending approvals, deliveries and expiry
/expire — drop stale approvals
... and more: send /help for the full list (/last, /why, /stats, /forget, /pause,
/resume, /profile, /doctor).
```

If the window says `refusing to start: TELEGRAM_ALLOWED_USER_IDS is empty, which
authorises nobody`, the allowed user id is missing from `.env`. Run the setup page
**Write .env** step again.

**If it fails, send:** the full text the black window shows (or the error from the setup
page), what you typed, and whether `/start` got any reply. Remove your token and your
user id before you send.

### 2. Sign in to Upwork

Keep `gigloop serve` running in the first window. Open File Explorer on the gigloop
folder again, click the address bar, type `cmd`, press Enter, and run
`.venv\Scripts\activate.bat`. Then run:

```bat
gigloop upwork login
gigloop upwork tools
gigloop upwork dashboard
```

Finish the browser sign-in when it opens.

**You should see:**

- `login`: `signed in. Token stored at ...\data\upwork_tokens.json` and
  `expires in <number>s; refresh token held for renewal`.
- `tools`: one tool per line, each a tool name and a short description, then a blank
  line and `<number> tools`.
- `dashboard`: a block of JSON text, up to 2000 characters.

After `login` works, go to the first window, stop `gigloop serve` with Ctrl+C, and run
`gigloop serve` again. It only turns on the background loop at start. The window now
prints `gigloop running. Ctrl+C to stop.`, then `polling for new jobs every 75s`, and
**not** the `no Upwork tokens found` or `background polling is off` lines.

**If it fails, send:** the command you ran, the full error line (for example `login
failed: ...`, `could not list tools: ...` or `dashboard failed: ...`), and the page or
message the browser showed. Never send the contents of `upwork_tokens.json`.

### 3. Proposals

Send `/sweep` in Telegram.

**You should see:** `Sweeping…`, then either `Nothing cleared the bar this sweep.`
(a normal result, not an error) or `Queued 1 for approval.` (or more) and one card per
job: `[score N] <title>`, the job link, `Bid: $<amount> (budget: ...)`, any
`Screening questions` block with `Q1:`/`A1:` lines, the proposal text, and two buttons:
`✅ Send` and `✖ Cancel`. Each card is a separate message.

Read the draft and the screening answers. Tap **✅ Send** on one card. Connects are spent
on Send.

**You should see after the tap:** the card changes to `Submitted to Upwork. Draft
<id>. Connects were spent on this one.` If you tap Cancel, it changes to `Rejected.`

**If it fails, send:** the exact card text you tapped, the text the card changed to
(for example `Not sent: ...` or `Approved, but not submitted (preview): ...`), and any
line from the black window at the same time. If `/sweep` fails before a card, you see
`Sweep failed: ...`. A card can expire after 60 minutes (`Not sent: approval expired`)
— run `/sweep` again for a fresh card.

### 4. Client chat

Send `/chat` in Telegram. `gigloop serve` also checks chat on every tick, at night too.

**You should see:** `Checking client messages…`, then either `No new client messages.`
or `Queued 1 for approval.` and a card: `Client message · <room title>`, a `From:
<sender>` line when the sender name is not the room title, `Client: <their message>`,
`Your reply:` and the drafted reply, with `✅ Send` and `✖ Cancel` buttons. Tap
**✅ Send** on one card. If `/chat` fails before a card, you see `Chat failed: ...`.

**You should see after the tap:** the card changes to `Sent to the client on Upwork.`

**If it fails, send:** the command, the card text (in full if it is short), the text the
card changed to (for example `Approved, but not sent (send): ...`), and any line from
the black window. If the card shows the wrong client
message or the wrong sender name, send that card text — the real Upwork field names can
be fixed from it.

### 5. Build

Pick a real contract that has an active milestone. Send `/work <contract_id>` in
Telegram, for example `/work contract-123`.

**You should see:** `Reading the contract and building. This can take a few minutes.`
Then a report like this:

```
Work for <contract_id> (web)
Folder: work\<contract_id>
Files: index.html, styles.css, ...

PASS  index.html exists
PASS  no lorem ipsum
...

Checks passed. Nothing was sent to the client.

Not checked:
- how the page looks in a real browser
- whether the copy matches the meaning of the brief
```

The check names depend on the service line. A failed check starts with `FAIL` and ends
with `— <reason>`, and the report ends with `Checks failed after the last round.
Nothing was sent to the client.`

If the build passed and a milestone is active, `Queued 1 for approval.` follows, then a
**Deliver work** card: `Deliver work · contract <id>`, `Milestone:`, `Files:`, `Folder:
work\<contract_id>`, the check report, the line `Tap Deliver to start the Upwork upload
step. Nothing is submitted yet.`, and `✅ Deliver` / `✖ Cancel` buttons. No tap happens
yet.

If the build failed, the report ends with `Checks failed after the last round. Nothing
was sent to the client.` and no card is queued. If the build passed but the contract
has no active milestone, a note follows instead, for example `No delivery card queued:
no active milestone was found on this contract (states: ...). Submit the work on Upwork
yourself.`

**If it fails, send:** the contract id, the first line of the message after `/work` (for
example `Work failed: ...`), the report text if it arrived, and the last lines from the
black window.

### 6. Deliver

Tap **✅ Deliver** on the card from step 5.

**You should see:** the card changes to:

```
Upload started on Upwork. Open this link and attach the files:
<link>
Files: <file names>
I will check when they arrive, then ask you to tap Submit milestone.
```

If no link comes back, the card says `Upload started on Upwork, but no upload link came
back. Open the contract workroom on Upwork and attach: <file names>. I will check for
the files.` In that case open the contract workroom on Upwork and attach the files
there.

Open the link on your PC. Attach the files from `work\<contract_id>\` (the same names
as on the card). Wait one tick (up to about 75 seconds).

**You should see:** `Queued 1 for approval.` and a **Submit milestone** card: `Submit
milestone · contract <id>`, `Milestone:`, `Attachments:` with the file names, a blank
line, `Note to client:` with the drafted note, a blank line, `Tap Submit to send this
for client review.`, and `✅ Submit` / `✖ Cancel`. Read the note first. Then tap
**✅ Submit**.

**You should see after the tap:** the card changes to `Milestone submitted for client
review. Nothing else is sent.` OR `Milestone sent for review, but one step finishes on
Upwork's website: <link>`. In the second case, open that link and finish the step on
Upwork. The bot does not claim the milestone was submitted.

**If it fails, send:** the card text after each tap, any message like `Approved, but not
sent (upload): ...` or `(preview): ...` or `(confirm): ...`, and whether the files show
in the Upwork workroom. Also tell me if you get `Upload session expired. Nothing was
submitted. Run /work <id> again to start a new delivery.` (or `failed` / `error` in
place of `expired`) or the reminder that starts `Reminder: the files are not on Upwork
yet.` and ends `Tap Cancel on the Deliver card to stop.` If the upload link or the
`action_required` link is wrong or missing, send the text of that message (no need to
send the link itself).

### 7. Payment

Send `/status` in Telegram.

**You should see:** `Pending: <number>` and `Deliveries:` followed by one line per
submitted milestone, for example `- <contract_id> · <milestone label>: submitted ·
Upwork: <state>`, or `Deliveries: none tracked.` if nothing is submitted yet. Before the
first tick, the state reads `not checked yet`. After a tick, the line shows the current
Upwork state.

When the client releases the payment, the bot sends one plain message, with no buttons:
`Payment released: <label> on contract <id>. Upwork state: <state>. Check your Upwork
reports.` You get this message once.

**If it fails, send:** the full `/status` text, the contract id and milestone name, what
Upwork shows for that milestone on its website, and the last lines from the black
window. If the bot sends `Poll failed: ...`, send that line — the loop keeps running.

### When something else goes wrong

- A Telegram card is wrong or cut off? Send the card text as you see it. Cards over 4000
  characters end with `… (cut)` on purpose. A long client message on a chat card ends
  with `… (cut for display)`.
- A tap says `Not sent: ...`? The words after `Not sent:` are the reason: `content
  changed since you were shown it`, `approval expired`, `already approved`, `already
  rejected`, or `not the owner of this action`. `Unknown or expired action.` means the
  card is gone. Send those words. Do not tap again; ask for a fresh card (`/sweep`,
  `/chat`, or `/work <contract_id>`).
- The bot stops or the window closes? Note the last 10 lines in the window, start
  `gigloop serve` again, and send those lines.


## Upwork MCP

The official server at `mcp.upwork.com/mcp`, over OAuth 2.1. Free with any Upwork account.

```bash
gigloop upwork login          # dynamic registration + PKCE, opens your browser
gigloop upwork tools          # confirm what the server exposes
gigloop upwork dashboard      # Connects balance, invitations, offers
gigloop upwork search --days 1        # date-filtered recent jobs, scored
gigloop upwork sweep --days 1 --offline   # full sweep; queues approvals, submits nothing
gigloop upwork work <contract_id> --offline   # read contract + chat, build and check the work
```

Queued items from the CLI sweep have no Telegram buttons, so they cannot be approved
there. Use `/sweep` in Telegram to get items you can approve.

How it works, and the details that matter:

- **Freshness.** `find_jobs action=smart_search, mode=most_recent` is the only
date-filtered path (`days_posted`, `from_date`, `to_date`); plain `search` cannot filter by
date at all. Reply rate is +78% inside 3–4 minutes, so that mode is what the pipeline uses.
- **Two-step writes.** `manage_proposals create` returns a preview and a `draft_id`;
nothing is submitted until `confirm_draft`. That mirrors our gate exactly, so there is no
way for this code to submit a proposal it did not show you first.
- **Screening questions.** Search rows do not carry them, so each job that passes the
  score is read with `find_jobs action=get` before drafting. The local model drafts one
  answer per question from your profile, the approval message shows every question with
  its answer, and `create` sends them as `answers`. If the model cannot answer every
  question, the job is skipped and nothing is queued.

One tap on `✅ Send` in Telegram is the whole submission: it calls
`manage_proposals create`, stores the returned `draft_id` on the pending action, then
calls `confirm_draft` once. A failure reports the stage it failed at and is never retried
by itself, because a confirm that timed out may already have landed. If the process dies
between the preview and the confirm, the retry confirms the draft it already has instead
of previewing a second one.

Tokens live in `data/upwork_tokens.json`, readable only by your user account, refreshed
automatically before expiry. Never put a token in `.env` or in the repo.

To verify the whole client without credentials:

```bash
./.venv/bin/python tests/e2e_fake_upwork.py
```

## WorkJarvis (desktop window)

WorkJarvis is a window for gigloop. It puts buttons in front of the commands. Telegram
and the commands still work, and you can approve a card in either place.

**Open it.** Double-click `workjarvis.bat`. The first run installs the window library
(`pywebview`, free) into `.venv` if it is missing. If the window cannot open, the same
page opens in your browser. Closing the window stops the app **and the bot it started**.

**Buttons in the top row:**

| Button | What it does |
|---|---|
| `▶ Start bot` / `■ Stop bot` | Starts or stops the Telegram bot inside the app. |
| `⏸ Pause searches` / `▶ Resume searches` | Same as `/pause` and `/resume` in Telegram. |
| `⟳ New sweep` | Same as `/sweep`: reads jobs and queues proposal cards. |
| `✉ Check chat` | Same as `/chat`: reads client messages and queues reply cards. |
| `✚ Doctor` | Same as `/doctor`: checks Telegram, the model, Upwork, the database. |
| `✕ Expire stale` | Drops cards whose time ran out. |
| `⌫ Forget seen jobs` | Same as `/forget`: the next sweep scores those jobs again. |

**Approval queue.** Shows every card that waits for your tap: proposals, client
replies, review requests, follow-ups, Deliver cards and Submit cards. Each card has
**Approve** and **Reject**. Approve uses the same gate as Telegram: the card is bound
to the text on the screen, it can be sent only once, and it expires. Nothing is sent
without your tap.

**Works.** One line per contract: needs a tap, waiting for files on Upwork, submitted,
waiting for payment, paid, or built with no delivery card yet. The form under the list
starts a new build for a contract (web page or writing). Data cleanup needs the
client's CSV file from your PC, so use the black window for that.

**Recent jobs** and **Last 7 days.** The last jobs with score and reason, the week
numbers, the advice line and the Doctor result. The Activity box shows what the app
did, with times.

**Safety.** The page is served only on `127.0.0.1`. The server checks a per-run token
in every API call, checks the `Host` header and refuses cross-origin POSTs, the same
rules as the setup page. No new account, no cloud service, no cost.

## Update, doctor and start with Windows

- **Update.** Download the new ZIP (or `freelance-jarvis-source.zip` from the release)
  and copy its files over your gigloop folder. Your `.env`, `data\`, `gigloop.db` and
  `.venv\` stay as they are. Then double-click `update.bat`: it backs up `.env`,
  `gigloop.db` and `data\` into a `backup-...` folder, reinstalls the package into
  `.venv` with the dev tools and the window library, runs the offline demo and prints
  `gigloop doctor`.
- **Update from the terminal** (with `(.venv)` active): `.venv\Scripts\python.exe -m pip
  install -e ".[dev,app]"` then `gigloop doctor`. Add `--quiet` to pip if you do not
  want the log.
- **Start the app.** Double-click `workjarvis.bat`. The app can start the bot with its
  own button.
- **Start the bot.** Double-click `start_bot.bat` (same as `gigloop serve` in the black
  window). It keeps running until you press Ctrl+C or close the window. Do not start
  the bot twice (once in WorkJarvis and once in `start_bot.bat`): Telegram allows one
  poller at a time.
- **Start with Windows.** Press `Win+R`, type `shell:startup`, press Enter. Right-click
  `start_bot.bat` in your gigloop folder, choose **Copy**, then **Paste shortcut** into
  the Startup folder. On the next sign-in the bot starts in its own window. Sign in to
  Upwork once before that (`gigloop upwork login`), because the background loop needs
  `data\upwork_tokens.json`.
- **`gigloop doctor`** checks: bot token and user IDs, Ollama and the model, the Upwork
  sign-in, the database and sample links. Each line starts with `OK`, `WARN` or `FAIL`.
  It exits with code 1 only when an item is `FAIL`.

## Layout

| Path | Role |
|---|---|
| `gigloop/config.py` | Settings from env; rate floor, TTL, quiet hours, job search breadth |
| `gigloop/models.py` | `Job`, `Profile`, `ScoreBreakdown`, `ProposalDraft`, `PendingAction` |
| `gigloop/db.py` | SQLite: seen jobs, job log, state, seen client messages, pending actions, outcomes |
| `gigloop/reports.py` | Plain-text reports: `/last`, `/why`, `/stats`, `/profile`, daily summary |
| `gigloop/doctor.py` | Plain-word health checks for `/doctor` and `gigloop doctor` |
| `gigloop/followups.py` | Review-request and unpaid-milestone follow-up cards |
| `gigloop/approval.py` | The gate: content hash, TTL, at-most-once |
| `gigloop/scoring.py` | Rubric + hard rejects |
| `gigloop/proposal.py` | Render + lint (the measured proposal rules) |
| `gigloop/gates.py` | Deterministic delivery checks per service line |
| `gigloop/llm.py` | Ollama OpenAI-compatible client + offline fake (drafts, answers, replies, builds, delivery notes) |
| `gigloop/jobsources.py` | Fixtures, and the Upwork MCP adapter seam |
| `gigloop/orchestrator.py` | One sweep: fetch → score → draft → lint → queue |
| `gigloop/chat.py` | Client chat: read unread messages → draft reply → queue for a tap |
| `gigloop/work.py` | Job runner: build a page, CSV cleanup or copy in its own folder → check → fix |
| `gigloop/contract.py` | Brief from an Upwork contract and its chat, then run the job runner |
| `gigloop/delivery.py` | Deliver card → upload link → Submit card → milestone preview + confirm → payment tracking |
| `gigloop/evals.py` | Rubric evals for proposals and gates |
| `gigloop/telegram_bot.py` | Telegram surface (lazy import) |
| `gigloop/mcp/transport.py` | Streamable-HTTP JSON-RPC, session id, SSE parsing |
| `gigloop/mcp/oauth.py` | Discovery, DCR, PKCE, loopback callback, refresh |
| `gigloop/mcp/upwork.py` | Upwork tools, record mapping, two-step proposals |
| `gigloop/mcp/fake_server.py` | Fake server for tests: same protocol, no credentials |
| `gigloop/runtime.py` | Shared wiring for the Telegram bot and WorkJarvis: parts, sweeps, chat, work, app |
| `setup_app/` | Stdlib-only setup wizard (browser page + `--cli`) |
| `workjarvis/` | Desktop window: local server, controller, futuristic page (stdlib + pywebview) |
| `workjarvis.bat` | Windows launcher for the WorkJarvis window |
| `start_bot.bat` | Windows launcher for `gigloop serve` |
| `update.bat` | Windows helper after copying a new ZIP: backup, reinstall, demo, doctor |
| `RELEASE_NOTES.md` | Notes for the GitHub Release created by `.github/workflows/release.yml` |
| `build_exe.py` | Builds the one-file installer with PyInstaller |
| `tests/` | Offline tests; `tests/e2e_fake_upwork.py` runs the whole MCP client end to end |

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
- The Telegram button now submits for real (`create` → `confirm_draft`), but only
  against the fake server; no live tap has been made. Screening questions are drafted
  from your profile and shown with the proposal for approval, but no live Upwork
  screening question has been read or answered yet.
- Client chat (`get_messages list_rooms` / `list_messages`, `send_message send`) is
  tested against the fake server only. The field names in real message records (sender,
  own-message flag) are read tolerantly; if a live room parses wrong, send the shape and
  it can be fixed.
- The job runner is tested with the fake model only. No real Ollama build has been made,
  and it builds landing pages, CSV cleanups and writing (`copy.md`).
- Invitations, the model-refined fit score, the Connects balance on cards, the review
  request after payment and the 3-day follow-up are tested against the fake server and
  fake model only. The live shapes for invitations and the dashboard may differ; the
  parsing is tolerant, and a failed invitation or dashboard read never stops a sweep.
- `start_bot.bat`, `update.bat` and `workjarvis.bat` are plain batch files and were not
  run on Windows from this build environment. Check their output the first time you
  double-click them.
- WorkJarvis was tested from the cloud build machine as a local server and page only.
  The native window (`pywebview`) and the first-run pip install of that library have
  not been run on Windows yet. The buttons call the same gate and runners as Telegram;
  approvals, pause/resume, sweep, doctor and the queue were tested here.
- Reading a contract and its chat through Upwork MCP is tested against the fake server
  only. The real contract fields (title, description, milestones) and the room lookup
  are parsed tolerantly; `/work` has not been run against a live contract yet.
- Delivery is tested against the fake server only. The upload link flow, uploaded-file
  metadata, milestone submit preview and `confirm_draft` have not been run live yet.
  The upload reminder, model-drafted client note and payment-release notice are tested
  against the fake server and fake model only.
