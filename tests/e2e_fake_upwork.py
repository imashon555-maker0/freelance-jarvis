"""Manual end-to-end harness: runs the CLI against the in-process fake MCP server.

Not a pytest test (it shells out to subprocesses); run it with:
    ./.venv/bin/python tests/e2e_fake_upwork.py
It proves the login flow, the transport, the mapping, the scoring and the sweep all work
together through the real CLI entry point, with no Upwork credentials.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from gigloop.mcp.fake_server import FakeMcpServer  # noqa: E402
from gigloop.mcp.oauth import TokenStore, login  # noqa: E402


def main() -> int:
    failures = 0
    with FakeMcpServer() as fake:
        tmp = Path(tempfile.mkdtemp(prefix="gigloop-e2e-"))
        token_path = tmp / "tokens.json"
        tokens = login(
            fake.mcp_url,
            TokenStore(token_path),
            browser=lambda url: httpx.get(url, follow_redirects=True, timeout=10.0),
            open_browser=False,
        )
        print(f"login ok: token len={len(tokens.access_token)} expires_in={int(tokens.expires_in)}s")

        env = {
            **os.environ,
            "UPWORK_MCP_URL": fake.mcp_url,
            "UPWORK_TOKEN_PATH": str(token_path),
            "DB_PATH": str(tmp / "gigloop.db"),
            "DATA_DIR": str(tmp / "data"),
        }

        brief = tmp / "brief.txt"
        brief.write_text(
            "One-page site for a coffee shop\nShow opening hours and a contact link.",
            encoding="utf-8",
        )
        data_brief = tmp / "data_brief.txt"
        data_brief.write_text(
            "Clean the client list\nRemove duplicate rows and trim spaces.", encoding="utf-8"
        )
        data_input = tmp / "input.csv"
        data_input.write_text(
            "name,email\nA,a@x.com\nA,a@x.com\nB,b@x.com\n", encoding="utf-8"
        )
        writing_brief = tmp / "writing_brief.txt"
        writing_brief.write_text(
            "Product descriptions for a bakery\nWrite three short descriptions in a warm "
            "voice for our bread, cakes and coffee. Keep the facts from the brief.",
            encoding="utf-8",
        )
        commands = [
            ["upwork", "tools"],
            ["upwork", "dashboard"],
            ["upwork", "search", "--days", "1", "--limit", "5"],
            ["upwork", "sweep", "--days", "1", "--offline", "--chat-id", "1"],
            ["last"],
            ["stats"],
            ["forget"],
            ["upwork", "chat", "--offline", "--chat-id", "1"],
            ["upwork", "work", "contract-1", "--offline", "--work-dir", str(tmp / "upwork-work")],
            [
                "work",
                "demo-contract",
                "--brief-file",
                str(brief),
                "--offline",
                "--work-dir",
                str(tmp / "work"),
            ],
            [
                "work",
                "data-contract",
                "--brief-file",
                str(data_brief),
                "--line",
                "data",
                "--input-file",
                str(data_input),
                "--offline",
                "--work-dir",
                str(tmp / "work"),
            ],
            [
                "work",
                "writing-contract",
                "--brief-file",
                str(writing_brief),
                "--line",
                "writing",
                "--offline",
                "--work-dir",
                str(tmp / "work"),
            ],
        ]
        for args in commands:
            result = subprocess.run(
                [sys.executable, "-m", "gigloop.cli", *args],
                env=env,
                capture_output=True,
                text=True,
                cwd=Path(__file__).resolve().parents[1],
            )
            print(f"\n$ gigloop {' '.join(args)}\nexit={result.returncode}")
            print(result.stdout.rstrip())
            if result.stderr.strip():
                print("stderr:", result.stderr.strip())
            if result.returncode != 0:
                failures += 1

        print(f"\nconfirmed submissions: {fake.confirmed} (must be empty — nothing auto-sends)")
        if fake.confirmed:
            failures += 1
        print(f"sent messages: {fake.sent_messages} (must be empty — nothing auto-sends)")
        if fake.sent_messages:
            failures += 1
        print(
            f"submitted milestones: {fake.submitted_milestones} "
            "(must be empty — delivery needs a tap)"
        )
        if fake.submitted_milestones:
            failures += 1

    print(f"\n{'FAIL' if failures else 'PASS'}: {failures} failing command(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
