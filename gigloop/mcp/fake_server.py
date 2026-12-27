"""A fake Upwork-shaped MCP server, used by tests.

It speaks enough of the real thing that the transport, the OAuth flow and the job mapping
are all exercised end to end without credentials: protected resource metadata, an
authorization server with dynamic registration, PKCE verification, a bearer-protected
`/mcp` endpoint with `initialize` → `tools/list` → `tools/call`, and the two-step
proposal write where `create` returns a draft_id and only `confirm_draft` submits.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

JOBS: list[dict[str, Any]] = [
    {
        "id": "01234567890123456789",
        "title": "One-page landing site from an existing Figma file",
        "description": (
            "We have a Figma file for a single marketing page and need it built responsive. "
            "It must look right on mobile, not just desktop. The tricky part is overlapping "
            "elements on small screens, which usually breaks on real phones."
        ),
        "job_type": "fixed",
        "budget": {"type": "fixed", "min": 300, "max": 450},
        "created_date": None,  # filled relative to now in _handler
        "client": {"total_hires": 8, "payment_verified": True},
        "skills": ["HTML", "CSS", "Figma"],
        "url": "https://www.upwork.com/jobs/~01234567890123456789",
        "applied": False,
        "screening_questions": [
            "How many years of experience do you have with Figma?",
            "When can you start?",
        ],
    },
    {
        "id": "99999999999999999999",
        "title": "Already applied job",
        "description": "Landing page, responsive.",
        "job_type": "fixed",
        "budget": {"type": "fixed", "min": 500, "max": 600},
        "created_date": None,
        "client": {"total_hires": 10, "payment_verified": True},
        "skills": ["HTML"],
        "url": "",
        "applied": True,
    },
]


FULL_TOOLS: tuple[str, ...] = (
    "upwork__list_accounts",
    "upwork__find_jobs",
    "upwork__manage_proposals",
    "upwork__confirm_preview",
    "upwork__get_preview",
    "upwork__get_messages",
    "upwork__send_message",
    "upwork__list_contracts",
    "upwork__list_milestones",
    "upwork__start_attachment_upload",
    "upwork__get_upload_status",
    "upwork__confirm_attachment_upload",
    "upwork__submit_milestones",
    "upwork__list_freelancer_proposals",
    "upwork__get_freelancer_dashboard",
)
COMPACT_TOOLS: tuple[str, ...] = (
    "upwork__list_accounts",
    "upwork__search_tools",
    "upwork__execute_tool",
    "upwork__get_tool_help",
)


class FakeMcpServer:
    def __init__(self) -> None:
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None
        # Compact (search and execute) mode, like the live server's set_tool_mode.
        self.compact = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.codes: dict[str, dict[str, Any]] = {}
        self.confirmed: list[str] = []
        self.drafts: dict[str, dict[str, Any]] = {}
        self.token_requests = 0
        # Client chat: rooms start with one old and one new client message, newest last.
        self.rooms: dict[str, list[dict[str, Any]]] = {
            "room-1": [
                {
                    "id": "msg-old",
                    "sender": "Client",
                    "text": "Hello, are you available for a small landing page?",
                    "is_mine": False,
                    "sent_at": "2026-12-20T10:00:00Z",
                },
                {
                    "id": "msg-1",
                    "sender": "Client",
                    "text": "Can you start on Monday? The budget is $300.",
                    "is_mine": False,
                    "sent_at": "2026-12-21T09:00:00Z",
                },
            ],
        }
        self.sent_messages: list[dict[str, str]] = []
        self.contracts: dict[str, dict[str, Any]] = {
            "contract-1": {
                "id": "contract-1",
                "title": "One-page site for a coffee shop",
                "description": (
                    "Build a one-page site. It must list opening hours and a contact link."
                ),
                "status": "ACTIVE",
            },
        }
        self.contract_rooms: dict[str, str] = {"contract-1": "room-1"}
        self.milestones: dict[str, list[dict[str, Any]]] = {
            "contract-1": [
                {
                    "id": "milestone-1",
                    "title": "Landing page",
                    "state": "Active",
                    "depositAmount": {"displayValue": "$375.00"},
                }
            ]
        }
        self.uploads: dict[str, list[dict[str, str]]] = {}
        self.confirmed_uploads: list[list[str]] = []
        self.milestone_drafts: dict[str, dict[str, Any]] = {}
        self.submitted_milestones: list[str] = []
        # Test hook: when set, confirming a milestone draft returns this instead.
        self.milestone_confirm_result: dict[str, Any] | None = None
        # Client invitations returned by list_freelancer_proposals action=invitations.
        self.invitations: list[dict[str, Any]] = []

    # --- lifecycle --------------------------------------------------------
    def __enter__(self) -> FakeMcpServer:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            # --- helpers
            def _json(self, payload: dict[str, Any], status: int = 200,
                      headers: dict[str, str] | None = None) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    return json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return {}

            def _form(self) -> dict[str, str]:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode() if length else ""
                return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

            # --- GET
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path in ("/.well-known/oauth-protected-resource",
                                   "/.well-known/oauth-protected-resource/mcp"):
                    self._json(
                        {
                            "resource": fake.mcp_url,
                            "authorization_servers": [fake.base_url],
                            "scopes_supported": ["mcp:tools"],
                        }
                    )
                    return
                if parsed.path == "/.well-known/oauth-authorization-server":
                    self._json(
                        {
                            "issuer": fake.base_url,
                            "authorization_endpoint": f"{fake.base_url}/authorize",
                            "token_endpoint": f"{fake.base_url}/token",
                            "registration_endpoint": f"{fake.base_url}/register",
                            "code_challenge_methods_supported": ["S256"],
                        }
                    )
                    return
                if parsed.path == "/authorize":
                    params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                    if params.get("code_challenge_method") != "S256":
                        self._json({"error": "pkce_required"}, status=400)
                        return
                    code = "code-" + str(len(fake.codes) + 1)
                    fake.codes[code] = params
                    location = params["redirect_uri"] + "?" + urllib.parse.urlencode(
                        {"code": code, "state": params.get("state", "")}
                    )
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.end_headers()
                    return
                self._json({"error": "not found"}, status=404)

            # --- POST
            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)

                if parsed.path == "/register":
                    self._json(
                        {
                            "client_id": "fake-client",
                            "redirect_uris": self._read_json().get("redirect_uris", []),
                        },
                        status=201,
                    )
                    return

                if parsed.path == "/token":
                    form = self._form()
                    fake.token_requests += 1
                    if form.get("grant_type") == "refresh_token":
                        self._json(
                            {"access_token": "refreshed-token", "expires_in": 3600,
                             "token_type": "Bearer"}
                        )
                        return
                    stored = fake.codes.get(form.get("code", ""))
                    if stored is None:
                        self._json({"error": "invalid_grant"}, status=400)
                        return
                    verifier = form.get("code_verifier", "")
                    challenge = (
                        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                        .decode()
                        .rstrip("=")
                    )
                    if challenge != stored.get("code_challenge"):
                        self._json({"error": "invalid_grant", "detail": "pkce"}, status=400)
                        return
                    if form.get("redirect_uri") != stored.get("redirect_uri"):
                        self._json({"error": "invalid_grant", "detail": "redirect"}, status=400)
                        return
                    self._json(
                        {
                            "access_token": "fake-access-token",
                            "refresh_token": "fake-refresh-token",
                            "expires_in": 3600,
                            "token_type": "Bearer",
                            "scope": "mcp:tools",
                        }
                    )
                    return

                if parsed.path == "/mcp":
                    auth = self.headers.get("Authorization", "")
                    if auth != "Bearer fake-access-token":
                        self._json(
                            {"error": "unauthorized"},
                            status=401,
                            headers={
                                "WWW-Authenticate": (
                                    'Bearer resource_metadata="'
                                    f'{fake.base_url}/.well-known/oauth-protected-resource"'
                                )
                            },
                        )
                        return
                    self._mcp(self._read_json())
                    return

                self._json({"error": "not found"}, status=404)

            def _mcp(self, payload: dict[str, Any]) -> None:
                method = payload.get("method")
                request_id = payload.get("id")

                if method == "initialize":
                    self._json(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {
                                "protocolVersion": "2025-11-25",
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": {"name": "fake-upwork", "version": "1"},
                            },
                        },
                        headers={"Mcp-Session-Id": "sess-123"},
                    )
                    return

                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return

                if method == "tools/list":
                    exposed = COMPACT_TOOLS if fake.compact else FULL_TOOLS
                    self._json(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {
                                "tools": [
                                    {"name": name, "description": name.removeprefix("upwork__")}
                                    for name in exposed
                                ]
                            },
                        }
                    )
                    return

                if method == "tools/call":
                    params = payload.get("params") or {}
                    name = params.get("name")
                    args = params.get("arguments") or {}
                    exposed = COMPACT_TOOLS if fake.compact else FULL_TOOLS
                    if name not in exposed:
                        # The live server refuses names it did not list, with HTTP 400.
                        message = f"invalid tool name {name}: invalid resource name: {name}"
                        self._json({"error": message}, status=400)
                        return
                    fake.calls.append((str(name), dict(args)))
                    outcome = fake.tool_result(name, args)
                    result: dict[str, Any] = {"structuredContent": outcome}
                    if isinstance(outcome, dict) and outcome.get("error_code"):
                        # The live server reports tool errors as isError with JSON text.
                        result["isError"] = True
                        result["content"] = [{"type": "text", "text": json.dumps(outcome)}]
                    self._json(
                        {"jsonrpc": "2.0", "id": request_id, "result": result}
                    )
                    return

                self._json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": f"unknown method {method}"},
                    }
                )

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.mcp_url = f"{self.base_url}/mcp"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()

    def complete_upload(self, task_id: str, names: list[str]) -> None:
        """Test helper: act like the person finished uploading these files."""
        files = self.uploads[task_id]
        for index, name in enumerate(names, start=1):
            files.append(
                {"file_uid": f"file-{index}", "file_name": name, "status": "ok"}
            )

    def release_milestone(
        self, contract_id: str, milestone_id: str, state: str = "Paid"
    ) -> None:
        """Test helper: act like the client released payment for a milestone."""
        for item in self.milestones.get(contract_id, []):
            if item.get("id") == milestone_id:
                item["state"] = state

    # --- tool behaviour ---------------------------------------------------
    def tool_result(self, name: str | None, args: dict[str, Any]) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        def minutes_ago(minutes: int) -> str:
            return (datetime.now(tz=timezone.utc) - timedelta(minutes=minutes)).isoformat()

        if name and name.startswith("upwork__"):
            name = name.removeprefix("upwork__")

        if name == "execute_tool":
            # Compact mode forwards every tool through execute_tool.
            return self.tool_result(
                str(args.get("tool_name") or ""),
                {"action": args.get("action"), "params": args.get("params") or {}},
            )

        if name == "list_accounts":
            return {
                "accounts": [
                    {
                        "org_uid": "org-1",
                        "name": "Fake Freelancer",
                        "role": "TALENT",
                        "role_label": "Freelancer",
                    }
                ]
            }

        if name == "find_jobs":
            action = args.get("action")
            if action == "get":
                return {"job": {**JOBS[0], "created_date": minutes_ago(3)}}
            params = args.get("params") or {}
            if params.get("limit") is not None and int(params["limit"]) > 10:
                return {
                    "error_code": "CLIENT",
                    "reason": "limit cannot exceed 10",
                    "status": "error",
                }
            rows = []
            for index, job in enumerate(JOBS):
                # Search rows carry no screening questions; only `get` does.
                row = {k: v for k, v in job.items() if k != "screening_questions"}
                rows.append({**row, "created_date": minutes_ago(3 + index * 10)})
            return {"jobs": rows, "params_echo": params}

        if name == "manage_proposals":
            draft_id = f"preview-{len(self.drafts) + 1}"
            self.drafts[draft_id] = args.get("params") or {}
            return {
                "preview": True,
                "preview_id": draft_id,
                "type": "proposal",
                "connects_cost": 12,
            }

        if name == "confirm_preview":
            params = args.get("params") or {}
            draft_id = str(
                params.get("preview_id") or params.get("draft_id") or args.get("draft_id") or ""
            )
            if draft_id in self.milestone_drafts:
                if self.milestone_confirm_result is not None:
                    return self.milestone_confirm_result
                self.submitted_milestones.append(draft_id)
                return {"submitted": True, "preview_id": draft_id}
            if draft_id not in self.drafts:
                return {"error": "unknown preview_id"}
            self.confirmed.append(draft_id)
            return {"submitted": True, "preview_id": draft_id}

        if name == "list_milestones":
            contract_id = str((args.get("params") or {}).get("contract_id") or "")
            return {"milestones": list(self.milestones.get(contract_id, []))}

        if name == "start_attachment_upload":
            params = args.get("params") or {}
            if params.get("context") != "milestones":
                return {"error": "unsupported upload context"}
            task_id = f"task-{len(self.uploads) + 1}"
            self.uploads[task_id] = []
            return {
                "task_id": task_id,
                "fallback_url": f"https://upwork.test/upload/{task_id}",
                "status": "pending",
            }

        if name == "get_upload_status":
            task_id = str((args.get("params") or {}).get("task_id") or "")
            files = self.uploads.get(task_id)
            if files is None:
                return {"status": "expired", "files": []}
            return {
                "task_id": task_id,
                "status": "ok" if files else "pending",
                "files": files,
            }

        if name == "confirm_attachment_upload":
            params = args.get("params") or {}
            file_ids = params.get("file_ids") or []
            if params.get("context") != "milestones" or not file_ids:
                return {"error": "bad confirm request"}
            self.confirmed_uploads.append([str(uid) for uid in file_ids])
            return {"confirmed": True, "file_uids": file_ids}

        if name == "submit_milestones":
            params = args.get("params") or {}
            if args.get("action") != "submit":
                return {"error": f"unknown submit_milestones action {args.get('action')}"}
            draft_id = f"milestone-draft-{len(self.milestone_drafts) + 1}"
            self.milestone_drafts[draft_id] = {
                "milestone_id": str(params.get("milestone_id") or ""),
                "message": str(params.get("message") or ""),
                "attachments": list(params.get("attachments") or []),
            }
            return {"preview": True, "preview_id": draft_id, "type": "milestone_submit"}

        if name == "list_freelancer_proposals":
            if args.get("action") == "invitations":
                return {"invitations": self.invitations}
            return {"invitations": []}

        if name == "get_freelancer_dashboard":
            return {"connects": 42, "invitations": 0, "offers": 0}

        if name == "list_contracts":
            action = args.get("action")
            params = args.get("params") or {}
            if action == "get":
                contract_id = str(params.get("contract_id") or "")
                contract = self.contracts.get(contract_id)
                if contract is None:
                    return {"error": "unknown contract"}
                return {"contract": contract}
            if action == "search":
                return {
                    "contracts": [
                        {"id": c["id"], "title": c["title"], "status": c.get("status")}
                        for c in self.contracts.values()
                    ]
                }
            return {"error": f"unknown list_contracts action {action}"}

        if name == "get_messages":
            action = args.get("action")
            params = args.get("params") or {}
            if action == "find_room":
                if params.get("context_type") != "contract":
                    return {"error": "unsupported context"}
                room_id = self.contract_rooms.get(str(params.get("context_id") or ""))
                if room_id is None or room_id not in self.rooms:
                    return {"error": "room not found"}
                return {"room_id": room_id}
            if action == "list_rooms":
                rooms = [
                    {
                        "id": room_id,
                        "title": "Landing page job",
                        "unread": any(not m.get("is_mine") for m in messages),
                    }
                    for room_id, messages in self.rooms.items()
                ]
                if params.get("unread_only", True):
                    rooms = [r for r in rooms if r["unread"]]
                return {"rooms": rooms, "hasMore": False}
            if action == "list_messages":
                room_id = str(params.get("room_id") or "")
                messages = self.rooms.get(room_id)
                if messages is None:
                    return {"error": "unknown room"}
                limit = int(params.get("limit") or 20)
                # Newest first, as the real server returns them.
                return {"messages": list(reversed(messages))[:limit], "hasMore": False}
            return {"error": f"unknown get_messages action {action}"}

        if name == "send_message":
            params = args.get("params") or {}
            room_id = str(params.get("room_id") or "")
            text = str(params.get("message") or "")
            if args.get("action") != "send":
                return {"error": f"unknown send_message action {args.get('action')}"}
            if room_id not in self.rooms:
                return {"error": "unknown room"}
            if not text.strip():
                return {"error": "empty message"}
            message_id = f"msg-sent-{len(self.sent_messages) + 1}"
            self.rooms[room_id].append(
                {"id": message_id, "sender": "Me", "text": text, "is_mine": True}
            )
            self.sent_messages.append(
                {"room_id": room_id, "message": text, "id": message_id}
            )
            return {"sent": True, "message_id": message_id}

        return {"error": f"unknown tool {name}"}
