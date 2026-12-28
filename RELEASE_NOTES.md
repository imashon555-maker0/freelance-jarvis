# WorkJarvis v0.2.0

This release adds **WorkJarvis**, a desktop window for gigloop. The old commands still
work: `gigloop`, `start_bot.bat` and Telegram.

## Files in this release

- `GigloopSetup.exe` — the Windows installer. It unpacks gigloop into `~/gigloop`,
  builds `.venv` with the dev tools and the window library, and writes `.env`.
- `freelance-jarvis-source.zip` — the full source. Copy it over your folder, keep
  `.env` and `data`, then run `update.bat`.

## WorkJarvis (new)

- One window with buttons: **Start bot / Stop bot**, **Pause / Resume searches**,
  **New sweep**, **Check chat**, **Doctor**, **Expire stale**, **Forget seen jobs**.
- **Approval queue** shows every pending card (proposals, client replies, review
  requests, follow-ups, Deliver and Submit cards) with **Approve** and **Reject**
  buttons. Approvals use the same gate as Telegram, so the same card can be sent only
  once from either place. Every send still needs your tap; nothing is sent by itself.
- **Works** lists each contract with its stage: needs a tap, waiting for files on
  Upwork, submitted, waiting for payment, paid. You can start a build for a contract
  from the window (web page or writing).
- **Recent jobs** shows the last jobs with score, status and reason.
- **Last 7 days** shows jobs read, proposals sent, replies sent and payments, plus
  advice and the Doctor checks.
- The window starts and stops the bot itself. Closing the window stops the bot too.
- Futuristic dark design, local only, no new account and no cost. The page is served
  on 127.0.0.1 with a per-run token and a Host check, the same protections as setup.

## Also in this release

- Search breadth: `UPWORK_DAYS_POSTED`, `UPWORK_VERIFIED_PAYMENT_ONLY`,
  `UPWORK_SEARCH_KEYWORDS`, model fit refinement and a Connects guard.
- Telegram commands: `/help`, `/last`, `/why <job_id>`, `/stats`, `/forget`, `/pause`,
  `/resume`, `/profile`, `/doctor` and a daily summary.
- Invitations bypass the score threshold and are marked `[INVITATION]`.
- HTTP 403 from Upwork pauses sweeps and asks for `gigloop upwork login` once.
- Writing work line (`copy.md`) and `gigloop forget`, `stats`, `last`, `doctor`.
- Review request after payment and a 3-day follow-up card. Both need your tap.
- `update.bat`: backs up `.env`, the database and `data`, reinstalls, runs the demo
  and doctor.

## New files

- `workjarvis.bat` — double-click to open the WorkJarvis window.
- `update.bat` — run after you copy a new source ZIP over your folder.

## Not verified in this release

- The native window (pywebview) was not opened from the cloud build machine. The
  server and page were tested; the window itself needs one first run on Windows.
- Live Upwork, live Telegram, live Ollama, live delivery and the Windows `.bat` files
  were not run from this build machine.
