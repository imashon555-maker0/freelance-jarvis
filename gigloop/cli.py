"""Command line entry point."""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
from pathlib import Path

from .approval import ApprovalGate
from .config import Settings
from .db import Database
from .doctor import FAIL, format_doctor, run_doctor
from .evals import run_all
from .fixtures import DEFAULT_PROFILE
from .jobsources import Fixtures
from .llm import FakeModel, build_model
from .models import Job
from .orchestrator import run_sweep
from .proposal import lint
from .reports import last_jobs_text, stats_text
from .scoring import score_job


def _open_db(settings: Settings) -> Database:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return Database(settings.db_path)


def cmd_demo(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    settings = Settings(**{**settings.__dict__, "db_path": Path(":memory:")})
    db = Database(":memory:")
    gate = ApprovalGate(db, ttl_minutes=settings.approval_ttl_minutes)

    result = run_sweep(
        source=Fixtures(),
        db=db,
        gate=gate,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=settings,
        chat_id=1,
    )

    print("=" * 72)
    print("DEMO — offline, no Upwork login, no GPU, no network")
    print("=" * 72)
    print(f"\n{result.summary()}\n")

    print(f"{'job':10} {'score':>5}  {'fit':>4} {'cli':>4} {'clr':>4} {'frsh':>4} {'val':>4}  note")
    print("-" * 72)
    for candidate in result.candidates:
        score = candidate.score
        note = score.rejected_reason or (
            "; ".join(candidate.violations)[:34] if candidate.violations else ""
        )
        print(
            f"{candidate.job.id:10} {score.total:5.2f}  {score.fit:4.2f} {score.client:4.2f} "
            f"{score.clarity:4.2f} {score.freshness:4.2f} {score.value:4.2f}  {note}"
        )

    if result.queued:
        action = result.queued[0]
        print("\n" + "-" * 72)
        print(f"PENDING PROPOSAL {action.id} (waiting for one tap)\n")
        print(action.render)
        print("\n" + "-" * 72)

        # Each guarantee gets its own fresh action, so no check masks another.
        tamper_probe = gate.propose(
            kind="proposal",
            job_id=action.job_id,
            chat_id=action.chat_id,
            payload={"body": action.render},
            render=action.render,
        )
        tampered = gate.approve(tamper_probe.id, "0" * 64)
        expired_probe = gate.propose(
            kind="proposal",
            job_id=action.job_id,
            chat_id=action.chat_id,
            payload={"body": action.render},
            render=action.render,
        )
        stale = gate.approve(
            expired_probe.id, expired_probe.content_hash, now=expired_probe.expires_at + 1
        )

        decision = gate.approve(action.id, action.content_hash)
        again = gate.approve(action.id, action.content_hash)
        print(f"first approve      : ok={decision.ok} ({decision.reason})")
        print(f"second approve     : ok={again.ok} ({again.reason})  <- at-most-once")
        print(f"changed content    : ok={tampered.ok} ({tampered.reason})")
        print(f"expired approval   : ok={stale.ok} ({stale.reason})")
        print(f"approval TTL       : {settings.approval_ttl_minutes} minutes")

    print("\n" + "=" * 72)
    print("EVALS")
    print("=" * 72)
    with tempfile.TemporaryDirectory() as tmp:
        suites = run_all(DEFAULT_PROFILE, Path(tmp))
    failures = [suite for suite in suites if not suite.passed]
    for suite in suites:
        print(suite.report())
        print()
    print(f"{len(suites) - len(failures)}/{len(suites)} suites passed")
    return 0 if not failures and result.queued else 1


def cmd_score(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    jobs = {job.id: job for job in Fixtures().fetch(100)}
    job = jobs.get(args.job_id)
    if job is None:
        print(f"unknown job {args.job_id!r}; known: {', '.join(jobs)}", file=sys.stderr)
        return 2
    score = score_job(job, DEFAULT_PROFILE, settings)
    print(f"{job.id}  total={score.total}")
    print(
        f"fit={score.fit} client={score.client} clarity={score.clarity} "
        f"freshness={score.freshness} value={score.value}"
    )
    if score.rejected:
        print(f"REJECTED: {score.rejected_reason}")
    return 0


def cmd_lint(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 2
    job: Job = Fixtures().fetch(1)[0]
    if args.job_id:
        job = next((j for j in Fixtures().fetch(100) if j.id == args.job_id), job)
    problems = lint(
        path.read_text(encoding="utf-8"), job, require_link=bool(DEFAULT_PROFILE.samples)
    )
    if not problems:
        print("clean: this draft is safe to send to a human")
        return 0
    for problem in problems:
        print(f"- {problem}")
    return 1


def cmd_expire(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open_db(settings)
    count = ApprovalGate(db, settings.approval_ttl_minutes).expire()
    print(f"expired {count} pending action(s)")
    return 0


def cmd_serve(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    if not settings.allowed_user_ids:
        print(
            "refusing to start: TELEGRAM_ALLOWED_USER_IDS is empty, which authorises nobody",
            file=sys.stderr,
        )
        return 2

    from .mcp.oauth import TokenStore
    from .telegram_bot import PollConfig, build_application

    db = _open_db(settings)
    gate = ApprovalGate(db, settings.approval_ttl_minutes)
    model = build_model(settings)

    # Live jobs and a live submitter only when we are actually signed in; otherwise the
    # bot runs fixtures and refuses to pretend a fixture job was submitted.
    source = Fixtures()
    sender = None
    reply_sender = None
    chat_client = None
    connects_reader = None
    if TokenStore(settings.upwork_token_path).load() is not None:
        from .mcp.upwork import UpworkJobSource, connects_balance
        from .submit import send_reply_action, submit_action

        client, _store = _upwork_client(settings)
        source = UpworkJobSource(
            client,
            days_posted=settings.upwork_days_posted,
            verified_payment_only=settings.upwork_verified_payment_only,
            keywords=settings.upwork_search_keywords,
        )
        chat_client = client

        def connects_reader():
            return connects_balance(client.dashboard())

        def sender(action):  # deliberately replaces the None placeholder
            return submit_action(client=client, action=action, db=db)

        def reply_sender(action):  # sends one approved client reply
            return send_reply_action(client=client, action=action)

        def work_runner(contract_id, line="web", chat_id=0):
            from .contract import work_for_contract
            from .delivery import propose_delivery

            result = work_for_contract(
                client,
                contract_id,
                model=model,
                workspace=Path("work") / contract_id,
                line=line,
            )
            action, note = propose_delivery(
                client=client,
                db=db,
                gate=gate,
                contract_id=contract_id,
                result=result,
                chat_id=chat_id,
            )
            return result, action, note

        def delivery_start_sender(action):
            from .delivery import start_delivery

            return start_delivery(client=client, action=action)

        def delivery_submit_sender(action):
            from .delivery import submit_delivery

            return submit_delivery(client=client, action=action, db=db)
    else:
        print(
            "no Upwork tokens found: /sweep runs fixture jobs and approvals cannot submit.\n"
            "Run `gigloop upwork login` first."
        )

    application = build_application(settings, db, gate)

    # These two run in a worker thread (so the bot stays responsive), and sqlite3
    # connections belong to the thread that made them: each call opens its own.
    def sweep(chat_id_for_notify: int):
        worker_db = Database(settings.db_path)
        try:
            result = run_sweep(
                source=source,
                db=worker_db,
                gate=ApprovalGate(worker_db, settings.approval_ttl_minutes),
                model=model,
                profile=DEFAULT_PROFILE,
                settings=settings,
                chat_id=chat_id_for_notify,
                connect_balance=connects_reader() if connects_reader else None,
            )
            print(result.summary())
            return result.queued
        finally:
            worker_db.close()

    def chat(chat_id_for_notify: int):
        from .chat import run_chat

        worker_db = Database(settings.db_path)
        try:
            result = run_chat(
                client=chat_client,
                db=worker_db,
                gate=ApprovalGate(worker_db, settings.approval_ttl_minutes),
                model=model,
                profile=DEFAULT_PROFILE,
                settings=settings,
                chat_id=chat_id_for_notify,
            )
            print(result.summary())
            return result.queued
        finally:
            worker_db.close()

    application.bot_data["profile"] = DEFAULT_PROFILE
    application.bot_data["sweep"] = sweep
    application.bot_data["send_proposal"] = sender
    if chat_client is not None:
        application.bot_data["chat"] = chat
        application.bot_data["send_reply"] = reply_sender
        application.bot_data["work"] = work_runner
        application.bot_data["send_delivery_start"] = delivery_start_sender
        application.bot_data["send_delivery_submit"] = delivery_submit_sender

    if sender is not None and settings.poll_interval_seconds > 0:
        # The owner is the first allowed id; in a private chat that is also the chat id.
        application.bot_data["poll"] = PollConfig(
            source=source,
            model=model,
            profile=DEFAULT_PROFILE,
            db_path=settings.db_path,
            chat_id=min(settings.allowed_user_ids),
            interval_seconds=float(settings.poll_interval_seconds),
            messages=chat_client,
            deliveries=chat_client,
            connects=connects_reader,
        )
    elif settings.poll_interval_seconds <= 0:
        print("POLL_INTERVAL_SECONDS=0: background polling is off; /sweep still works.")
    else:
        print(
            "background polling is off until you sign in to Upwork "
            "(`gigloop upwork login`); /sweep still works."
        )

    print("gigloop running. Ctrl+C to stop.")
    application.run_polling()
    return 0


def cmd_evals(_args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        suites = run_all(DEFAULT_PROFILE, Path(tmp))
    failed = [suite for suite in suites if not suite.passed]
    for suite in suites:
        print(suite.report())
        print()
    return 0 if not failed else 1


def cmd_work(args: argparse.Namespace) -> int:
    from .models import DATA, WorkBrief
    from .work import run_work

    settings = Settings.from_env()
    brief_path = Path(args.brief_file)
    if not brief_path.exists():
        print(f"no such brief file: {brief_path}", file=sys.stderr)
        return 2
    description = brief_path.read_text(encoding="utf-8").strip()
    if not description:
        print(f"brief file is empty: {brief_path}", file=sys.stderr)
        return 2
    input_csv = ""
    if args.line == DATA:
        if not args.input_file:
            print("data cleanup needs --input-file (the client's CSV)", file=sys.stderr)
            return 2
        input_path = Path(args.input_file)
        if not input_path.exists():
            print(f"no such input CSV: {input_path}", file=sys.stderr)
            return 2
        input_csv = input_path.read_text(encoding="utf-8-sig")
    contract_id = args.contract_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", contract_id):
        print(
            "contract id may contain only letters, digits, dot, dash and underscore",
            file=sys.stderr,
        )
        return 2
    title = args.title.strip() or next(
        (line.strip() for line in description.splitlines() if line.strip()), ""
    )[:120]
    workspace = Path(args.work_dir) / contract_id
    brief = WorkBrief(
        contract_id=contract_id,
        title=title,
        description=description,
        line=args.line,
        input_csv=input_csv,
    )
    model = FakeModel() if args.offline else build_model(settings)
    try:
        result = run_work(brief, model=model, workspace=workspace, rounds=args.rounds)
    except Exception as exc:  # noqa: BLE001 - show the real reason
        print(f"work failed: {exc}", file=sys.stderr)
        return 1
    print(result.report())
    return 0 if result.passed else 1


def _upwork_client(settings: Settings):
    from .mcp.oauth import OAuthTokenProvider, TokenStore
    from .mcp.transport import StreamableHttpTransport
    from .mcp.upwork import UpworkMcpClient

    store = TokenStore(settings.upwork_token_path)
    transport = StreamableHttpTransport(
        settings.upwork_mcp_url, token_provider=OAuthTokenProvider(store)
    )
    return UpworkMcpClient(transport, org_uid=settings.upwork_org_uid), store


def cmd_upwork_login(args: argparse.Namespace) -> int:
    from .mcp.oauth import TokenStore, login

    settings = Settings.from_env()
    store = TokenStore(settings.upwork_token_path)
    try:
        tokens = login(settings.upwork_mcp_url, store, open_browser=not args.no_browser)
    except Exception as exc:  # noqa: BLE001 - surface the real reason to the user
        print(f"login failed: {exc}", file=sys.stderr)
        return 1
    print(f"signed in. Token stored at {store.path}")
    print(f"expires in {int(tokens.expires_in)}s; refresh token held for renewal")
    return 0


def cmd_upwork_tools(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    client, _store = _upwork_client(settings)
    try:
        tools = client.tools()
    except Exception as exc:  # noqa: BLE001
        print(f"could not list tools: {exc}", file=sys.stderr)
        return 1
    for tool in tools:
        print(f"{tool.get('name', '?'):32} {str(tool.get('description', ''))[:70]}")
    print(f"\n{len(tools)} tools")
    return 0


def cmd_upwork_dashboard(_args: argparse.Namespace) -> int:
    import json

    settings = Settings.from_env()
    client, _store = _upwork_client(settings)
    try:
        print(json.dumps(client.dashboard(), indent=2)[:2000])
    except Exception as exc:  # noqa: BLE001
        print(f"dashboard failed: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_upwork_search(args: argparse.Namespace) -> int:
    from .mcp.upwork import job_from_upwork_record

    settings = Settings.from_env()
    days = args.days or settings.upwork_days_posted
    client, _store = _upwork_client(settings)
    try:
        records = client.recent_jobs(
            days_posted=days,
            limit=args.limit,
            verified_payment_only=settings.upwork_verified_payment_only,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"search failed: {exc}", file=sys.stderr)
        return 1

    jobs = [job_from_upwork_record(r) for r in records if not r.get("applied")]
    print(f"{len(jobs)} job(s) from the last {days} day(s)\n")
    print(f"{'job id':20} {'score':>5} {'age':>6} {'hires':>5}  title")
    print("-" * 78)
    for job in jobs:
        score = score_job(job, DEFAULT_PROFILE, settings)
        note = f"  REJECT: {score.rejected_reason}" if score.rejected else ""
        print(
            f"{job.id[:20]:20} {score.total:5.2f} {job.posted_minutes_ago:5}m "
            f"{job.client_prior_hires:5}  {job.title[:38]}{note}"
        )
    return 0


def cmd_upwork_work(args: argparse.Namespace) -> int:
    from .contract import CONTRACT_ID, work_for_contract

    settings = Settings.from_env()
    contract_id = args.contract_id.strip()
    if not CONTRACT_ID.fullmatch(contract_id):
        print(
            "contract id may contain only letters, digits, dot, dash and underscore",
            file=sys.stderr,
        )
        return 2
    input_csv = ""
    if args.line == "data":
        if not args.input_file:
            print("data cleanup needs --input-file (the client's CSV)", file=sys.stderr)
            return 2
        input_path = Path(args.input_file)
        if not input_path.exists():
            print(f"no such input CSV: {input_path}", file=sys.stderr)
            return 2
        input_csv = input_path.read_text(encoding="utf-8-sig")

    client, _store = _upwork_client(settings)
    model = FakeModel() if args.offline else build_model(settings)
    try:
        result = work_for_contract(
            client,
            contract_id,
            model=model,
            workspace=Path(args.work_dir) / contract_id,
            line=args.line,
            input_csv=input_csv,
            rounds=args.rounds,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"work failed: {exc}", file=sys.stderr)
        return 1
    print(result.report())
    if result.passed:
        from .delivery import propose_delivery

        db = _open_db(settings)
        gate = ApprovalGate(db, settings.approval_ttl_minutes)
        action, note = propose_delivery(
            client=client,
            db=db,
            gate=gate,
            contract_id=contract_id,
            result=result,
            chat_id=args.chat_id,
        )
        if action is not None:
            print(
                f"\nDelivery card queued {action.id} (expires in "
                f"{settings.approval_ttl_minutes}m; no Telegram buttons: use /work in Telegram)"
            )
        elif note:
            print(f"\n{note}")
        print("Nothing was submitted. Delivery needs your tap in Telegram.")
    return 0 if result.passed else 1


def cmd_upwork_chat(args: argparse.Namespace) -> int:
    from .chat import run_chat
    from .telegram_bot import announce_text

    settings = Settings.from_env()
    client, _store = _upwork_client(settings)
    db = _open_db(settings)
    gate = ApprovalGate(db, settings.approval_ttl_minutes)
    model = FakeModel() if args.offline else build_model(settings)

    try:
        result = run_chat(
            client=client,
            db=db,
            gate=gate,
            model=model,
            profile=DEFAULT_PROFILE,
            settings=settings,
            chat_id=args.chat_id,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"chat failed: {exc}", file=sys.stderr)
        return 1

    print(result.summary())
    for action in result.queued:
        print(
            f"\nqueued reply {action.id} (expires in {settings.approval_ttl_minutes}m; "
            "no Telegram buttons: use /chat in Telegram to approve)"
        )
        print(announce_text(action))
    print("\nNothing was sent. Approval is required for every reply.")
    return 0


def cmd_upwork_sweep(args: argparse.Namespace) -> int:
    from .mcp.upwork import UpworkJobSource

    settings = Settings.from_env()
    from .mcp.upwork import connects_balance

    days = args.days or settings.upwork_days_posted
    client, _store = _upwork_client(settings)
    source = UpworkJobSource(
        client,
        days_posted=days,
        verified_payment_only=settings.upwork_verified_payment_only,
        keywords=settings.upwork_search_keywords,
    )
    try:
        balance = connects_balance(client.dashboard())
    except Exception:  # noqa: BLE001 - dashboard is a bonus on the card
        balance = None
    db = _open_db(settings)
    gate = ApprovalGate(db, settings.approval_ttl_minutes)
    model = FakeModel() if args.offline else build_model(settings)

    try:
        result = run_sweep(
            source=source,
            db=db,
            gate=gate,
            model=model,
            profile=DEFAULT_PROFILE,
            settings=settings,
            chat_id=args.chat_id,
            connect_balance=balance,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"sweep failed: {exc}", file=sys.stderr)
        return 1

    print(result.summary())
    for candidate in result.candidates:
        note = candidate.score.rejected_reason or "; ".join(candidate.violations)
        print(f"  {candidate.job.id[:20]:20} {candidate.score.total:4.2f}  {note}")
    for action in result.queued:
        print(
            f"\nqueued {action.id} (expires in {settings.approval_ttl_minutes}m; "
            "no Telegram buttons: only /sweep in Telegram can approve)"
        )
        print(action.render)
    print("\nNothing was submitted. Approval is required for every proposal.")
    return 0


def cmd_forget(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open_db(settings)
    count = db.clear_seen_jobs()
    print(f"forgot {count} seen job(s); the next sweep scores them again")
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open_db(settings)
    print(stats_text(db))
    return 0


def cmd_last(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open_db(settings)
    print(last_jobs_text(db, args.limit))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open_db(settings)
    items = run_doctor(settings, db, DEFAULT_PROFILE)
    print(format_doctor(items))
    return 1 if any(item.level == FAIL for item in items) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gigloop", description="Local freelance agent")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="offline end-to-end run with fixture jobs")
    demo.set_defaults(func=cmd_demo)

    score = sub.add_parser("score", help="score one fixture job")
    score.add_argument("job_id")
    score.set_defaults(func=cmd_score)

    lint_cmd = sub.add_parser("lint", help="lint a proposal draft file")
    lint_cmd.add_argument("path")
    lint_cmd.add_argument("--job-id", default=None)
    lint_cmd.set_defaults(func=cmd_lint)

    expire = sub.add_parser("expire", help="expire stale pending approvals")
    expire.set_defaults(func=cmd_expire)

    forget = sub.add_parser("forget", help="forget seen jobs so the next sweep scores them again")
    forget.set_defaults(func=cmd_forget)

    stats = sub.add_parser("stats", help="last 7 days: jobs, proposals, replies, payments")
    stats.set_defaults(func=cmd_stats)

    last = sub.add_parser("last", help="the last jobs the bot read, with score and reason")
    last.add_argument("--limit", type=int, default=10)
    last.set_defaults(func=cmd_last)

    doctor = sub.add_parser("doctor", help="check Telegram, local model, Upwork sign-in, database")
    doctor.set_defaults(func=cmd_doctor)

    serve = sub.add_parser("serve", help="run the Telegram bot")
    serve.set_defaults(func=cmd_serve)

    work = sub.add_parser(
        "work", help="build and check a landing page in its own folder (sends nothing)"
    )
    work.add_argument("contract_id")
    work.add_argument("--brief-file", required=True, help="text file with the job brief")
    work.add_argument("--title", default="", help="job title (default: first line of the brief)")
    work.add_argument(
        "--line",
        choices=("web", "data", "writing"),
        default="web",
        help="work type: web page (default), data cleanup or writing",
    )
    work.add_argument("--input-file", default="", help="client's CSV, required for --line data")
    work.add_argument("--rounds", type=int, default=3, help="build/check rounds (default 3)")
    work.add_argument(
        "--offline", action="store_true", help="use the fake model instead of Ollama"
    )
    work.add_argument("--work-dir", default="work", help="where job folders go (default: work)")
    work.set_defaults(func=cmd_work)

    evals = sub.add_parser("evals", help="run the eval suites")
    evals.set_defaults(func=cmd_evals)

    upwork = sub.add_parser("upwork", help="Upwork MCP: login, tools, search, sweep")
    up_sub = upwork.add_subparsers(dest="upwork_command", required=True)

    p_login = up_sub.add_parser("login", help="OAuth login (opens your browser)")
    p_login.add_argument(
        "--no-browser", action="store_true", help="print the URL instead of opening a browser"
    )
    p_login.set_defaults(func=cmd_upwork_login)

    p_tools = up_sub.add_parser("tools", help="list the tools the server exposes")
    p_tools.set_defaults(func=cmd_upwork_tools)

    p_dash = up_sub.add_parser("dashboard", help="Connects balance, invitations, offers")
    p_dash.set_defaults(func=cmd_upwork_dashboard)

    p_search = up_sub.add_parser("search", help="date-filtered recent jobs, scored")
    p_search.add_argument("--days", type=int, default=None, help="days back (default from .env)")
    p_search.add_argument("--limit", type=int, default=10, help="job count, at most 10 (Upwork cap)")
    p_search.set_defaults(func=cmd_upwork_search)

    p_work = up_sub.add_parser(
        "work", help="read a contract and its chat, build and check the work (sends nothing)"
    )
    p_work.add_argument("contract_id")
    p_work.add_argument(
        "--line",
        choices=("web", "data", "writing"),
        default="web",
        help="work type (default: web)",
    )
    p_work.add_argument("--input-file", default="", help="client's CSV, required for --line data")
    p_work.add_argument("--rounds", type=int, default=3, help="build/check rounds (default 3)")
    p_work.add_argument("--offline", action="store_true", help="use the fake model instead of Ollama")
    p_work.add_argument("--work-dir", default="work", help="where job folders go (default: work)")
    p_work.add_argument("--chat-id", type=int, default=0)
    p_work.set_defaults(func=cmd_upwork_work)

    p_chat = up_sub.add_parser(
        "chat", help="read client messages; queues reply drafts, sends nothing"
    )
    p_chat.add_argument(
        "--offline", action="store_true", help="use the fake model instead of Ollama"
    )
    p_chat.add_argument("--chat-id", type=int, default=0)
    p_chat.set_defaults(func=cmd_upwork_chat)

    p_sweep = up_sub.add_parser(
        "sweep", help="full sweep over live jobs; queues approvals, submits nothing"
    )
    p_sweep.add_argument("--days", type=int, default=None, help="days back (default from .env)")
    p_sweep.add_argument(
        "--offline", action="store_true", help="use the fake drafter instead of Ollama"
    )
    p_sweep.add_argument("--chat-id", type=int, default=0)
    p_sweep.set_defaults(func=cmd_upwork_sweep)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
