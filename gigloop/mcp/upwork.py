"""Upwork's official MCP server, wrapped for this pipeline.

Endpoint: `mcp.upwork.com/mcp` (OAuth 2.1, free with any Upwork account).

The tool surface, as documented by Upwork's own agent plugin:
  find_jobs            actions: search | smart_search | get
  manage_proposals     actions: create (preview + draft_id / preview_id) — never submits
  confirm_preview      type=proposal, preview_id=… → submits (confirm_draft is the old alias)
  list_freelancer_proposals, get_freelancer_dashboard, get_job_posting, …

The live server does not always register the bare names above: it advertises them
namespaced (`upwork__find_jobs`, …) and can run in compact mode where only
`list_accounts`, `search_tools`, `execute_tool` and `get_tool_help` exist. So tool names
are resolved from `tools/list` once, and every call carries the `org_uid` that
`list_accounts` returns (the server's documented first step).

Two things that matter for us:

1. **`smart_search` with `mode: most_recent` is the only date-filtered path**
   (`days_posted`, `from_date`, `to_date`). Plain `search` cannot filter by date. Since
   reply rate is +78% inside 3-4 minutes and +21% in the 12-15 minute rebound, this is
   the difference between missing the window and hitting it.
2. **Writes are structurally two-step.** `manage_proposals create` returns a preview and
   a `draft_id`; nothing is submitted until `confirm_draft`. That is the same shape as
   our approval gate, so the mapping is honest rather than a workaround.

Search rows do not include `connects_cost` (read it with `find_jobs action=get`), and a
row with `applied: true` means this account already applied — never apply again.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from ..jobsources import JobSource
from ..models import DATA, WEB, WRITING, Job
from ..scoring import detect_line
from .transport import StreamableHttpTransport

UPWORK_MCP_URL = "https://mcp.upwork.com/mcp"

# The live `find_jobs` tool rejects any limit above 10 ("limit cannot exceed 10").
MAX_FIND_JOBS_LIMIT = 10


def _job_limit(limit: int) -> int:
    """Clamp a requested job count to what the live server accepts."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = MAX_FIND_JOBS_LIMIT
    return max(1, min(value, MAX_FIND_JOBS_LIMIT))

# Deprecated names and the current name first: whichever the server lists is used.
_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "confirm_draft": ("confirm_preview", "confirm_draft"),
    "get_draft": ("get_preview", "get_draft"),
}


def _bare(name: str) -> str:
    """`upwork__find_jobs` and `find_jobs` are the same tool for our purposes."""
    return name.rsplit("__", 1)[-1]


def _accounts_from(payload: Any) -> list[dict[str, Any]]:
    """Account rows from a `list_accounts` response, whatever wrapper the server uses."""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("accounts", "items", "results", "data"):
            value = payload.get(key)
            if isinstance(value, dict):
                found = _accounts_from(value)
                if found:
                    return found
            if isinstance(value, list) and value:
                return [row for row in value if isinstance(row, dict)]
        if payload.get("org_uid") or payload.get("orgUid"):
            return [payload]
    return []


def _to_minutes_ago(value: Any) -> int:
    """Accept ISO timestamps, epoch seconds, or a plain minute count."""
    if value is None:
        return 60
    if isinstance(value, (int, float)):
        number = float(value)
        # Heuristic: an epoch for this decade is a huge number.
        if number > 1_000_000_000:
            return max(0, int((datetime.now(tz=timezone.utc).timestamp() - number) / 60))
        return max(0, int(number))
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 60
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = datetime.now(tz=timezone.utc) - parsed
    return max(0, int(delta.total_seconds() / 60))


def _num(record: dict[str, Any], *keys: str, default: float = 0.0) -> float:
    for key in keys:
        if key in record and record[key] is not None:
            try:
                return float(record[key])
            except (TypeError, ValueError):
                continue
    return default


def screening_questions_from(record: dict[str, Any]) -> tuple[str, ...]:
    """Question texts a job record carries, from whichever key the server uses.

    Search rows do not include these; `find_jobs action=get` does. Items can be plain
    strings or objects with the text under `question`, `text`, `title` or `prompt`.
    """
    content = record.get("content")
    sources: list[Any] = [
        record.get("screening_questions"),
        record.get("screeningQuestions"),
        record.get("questions"),
    ]
    if isinstance(content, dict):
        sources.append(content.get("screening_questions"))
        sources.append(content.get("screeningQuestions"))
    for raw in sources:
        if not isinstance(raw, list):
            continue
        questions: list[str] = []
        for item in raw:
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = ""
                for key in ("question", "text", "title", "prompt", "label"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        text = value
                        break
            else:
                text = ""
            text = " ".join(str(text).split())
            if text:
                questions.append(text)
        if questions:
            return tuple(questions)
    return ()


def job_from_upwork_record(record: dict[str, Any]) -> Job:
    """Map one Upwork MCP job record into our `Job`."""
    client = record.get("client") or {}
    if not isinstance(client, dict):
        client = {}

    budget = record.get("budget") or {}
    if not isinstance(budget, dict):
        budget = {}

    content = record.get("content")
    if not isinstance(content, dict):
        content = {}

    posted = (
        record.get("created_date")
        or record.get("published_date")
        or record.get("posted_date")
        or record.get("createdAt")
    )

    budget_type = str(budget.get("type") or record.get("job_type") or "fixed").lower()
    budget_min = _num(budget, "min", "minimum") or _num(record, "budget_min", "amount_min")
    budget_max = _num(budget, "max", "maximum") or _num(record, "budget_max", "amount_max")

    job = Job(
        id=str(record.get("id") or record.get("job_id") or record.get("ciphertext") or "unknown"),
        title=str(record.get("title") or record.get("name") or content.get("title") or ""),
        description=str(
            record.get("description")
            or record.get("snippet")
            or record.get("shortDescription")
            or content.get("description")
            or ""
        ),
        line=str(record.get("line") or ""),
        budget_type="hourly" if budget_type.startswith("hour") else "fixed",
        budget_min=budget_min,
        budget_max=budget_max or None,
        posted_minutes_ago=_to_minutes_ago(posted),
        client_prior_hires=int(
            _num(client, "total_hires", "totalHires")
            or _num(record, "client_hires", "clientPriorHires")
        ),
        client_payment_verified=bool(
            client.get("payment_verified", record.get("clientPaymentVerified", True))
        ),
        skills=tuple(str(s) for s in (record.get("skills") or ())),
        url=str(record.get("url") or ""),
        screening_questions=screening_questions_from(record),
    )

    line = job.line if job.line in (WEB, DATA, WRITING) else detect_line(job)
    # Upwork job URLs are derivable from the id (numeric or ~02… ciphertext).
    url = job.url or (
        f"https://www.upwork.com/jobs/{job.id}" if job.id != "unknown" else ""
    )
    return Job(**{**job.__dict__, "line": line, "url": url})


def _raise_on_error_payload(tool: str, payload: Any) -> None:
    if isinstance(payload, dict) and (payload.get("error") or payload.get("error_code")):
        raise RuntimeError(f"{tool} failed: {payload.get('error') or payload.get('error_code')}")


def _tool_error_text(result: Any) -> str | None:
    """MCP tools report failure with `isError`; read that first, never the prose."""
    if not isinstance(result, dict) or not result.get("isError"):
        return None
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
            return str(block["text"])[:500]
    return "tool returned isError"


class UpworkMcpClient:
    """Thin, explicit wrapper over the tools we actually use."""

    def __init__(self, transport: StreamableHttpTransport, *, org_uid: str | None = None) -> None:
        self.transport = transport
        self.org_uid = org_uid
        self._names: dict[str, str] | None = None
        self._account_loaded = False
        self._account: dict[str, Any] | None = None

    # --- discovery --------------------------------------------------------
    def tools(self) -> list[dict[str, Any]]:
        return self.transport.list_tools()

    def _names_map(self) -> dict[str, str]:
        """Bare tool name -> the exact name this server advertises."""
        if self._names is None:
            names: dict[str, str] = {}
            try:
                tools = self.tools()
            except Exception:  # a failed list must not block the call itself
                return {}
            for tool in tools:
                name = str(tool.get("name") or "") if isinstance(tool, dict) else ""
                if name:
                    names.setdefault(_bare(name), name)
            if names:
                self._names = names
        return self._names or {}

    def _live_name(self, tool: str) -> str | None:
        names = self._names_map()
        for candidate in _TOOL_ALIASES.get(tool, (tool,)):
            if candidate in names:
                return names[candidate]
        return None

    def _call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        resolved = self._live_name(tool)
        if resolved is not None:
            return self.transport.call_tool(resolved, arguments)
        names = self._names_map()
        if "execute_tool" in names:
            return self._call_via_execute(tool, arguments, names["execute_tool"])
        # The listing was unavailable or did not help: send the documented name.
        return self.transport.call_tool(tool, arguments)

    def _call_via_execute(
        self, tool: str, arguments: dict[str, Any], execute_name: str
    ) -> dict[str, Any]:
        """Compact (search and execute) mode: every tool goes through `execute_tool`."""
        forwarded: dict[str, Any] = {"tool_name": tool, "params": arguments.get("params") or {}}
        action = arguments.get("action")
        if action is not None:
            forwarded["action"] = action
        org = arguments.get("org_uid") or self._org(None)
        if org:
            forwarded["org_uid"] = org
        role = self._role()
        if role:
            forwarded["role"] = role
        return self.transport.call_tool(execute_name, forwarded)

    # --- accounts ---------------------------------------------------------
    def accounts(self) -> list[dict[str, Any]]:
        """Accounts this login can act as. The server's documented first call."""
        return _accounts_from(self._unwrap(self._call_checked("list_accounts")))

    def _account_row(self) -> dict[str, Any] | None:
        if not self._account_loaded:
            self._account_loaded = True
            try:
                rows = self.accounts()
            except Exception:  # no account list: calls still go out without org_uid
                rows = []
            chosen = None
            for row in rows:
                if str(row.get("role") or "").upper() in ("TALENT", "FL_AGENCY"):
                    chosen = row
                    break
            if chosen is None and rows:
                chosen = rows[0]
            self._account = chosen
        return self._account

    def _role(self) -> str | None:
        account = self._account_row()
        role = str(account.get("role") or "").strip() if account else ""
        return role or None

    def _call_checked(self, tool: str, **arguments: Any) -> dict[str, Any]:
        raw = self._call(tool, **arguments)
        error = _tool_error_text(raw)
        if error:
            raise RuntimeError(f"{tool} failed: {error}")
        return raw

    def _unwrap(self, result: dict[str, Any]) -> Any:
        """MCP tool results arrive as content blocks; prefer structured content."""
        if isinstance(result, dict) and "structuredContent" in result:
            return result["structuredContent"]
        blocks = (result or {}).get("content") or []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text":
                import json

                try:
                    return json.loads(block.get("text", ""))
                except json.JSONDecodeError:
                    return {"text": block.get("text", "")}
        return result

    # --- jobs -------------------------------------------------------------
    def recent_jobs(
        self,
        *,
        days_posted: int = 1,
        limit: int = MAX_FIND_JOBS_LIMIT,
        verified_payment_only: bool = True,
        proposals_max: int | None = None,
        client_hires_min: int | None = None,
        org_uid: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first, date-filtered: the only path that can hit the fast window."""
        params: dict[str, Any] = {
            "mode": "most_recent",
            "days_posted": days_posted,
            "limit": _job_limit(limit),
        }
        if verified_payment_only:
            params["verified_payment_only"] = True
        if proposals_max is not None:
            params["proposals_max"] = proposals_max
        if client_hires_min is not None:
            params["client_hires_min"] = client_hires_min

        arguments: dict[str, Any] = {"action": "smart_search", "params": params}
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)

        payload = self._unwrap(self._call_checked("find_jobs", **arguments))
        return _records(payload)

    def search_jobs(
        self,
        query: str,
        *,
        limit: int = MAX_FIND_JOBS_LIMIT,
        sort: str = "recency",
        extra: dict[str, Any] | None = None,
        org_uid: str | None = None,
    ) -> list[dict[str, Any]]:
        """Keyword search. No date filter exists here — use recent_jobs for freshness."""
        params: dict[str, Any] = {"query": query, "limit": _job_limit(limit), "sort": sort}
        params.update(extra or {})
        arguments: dict[str, Any] = {"action": "search", "params": params}
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        return _records(self._unwrap(self._call_checked("find_jobs", **arguments)))

    def get_job(self, job_reference: str) -> dict[str, Any]:
        """Accepts a numeric id, a ~02… ciphertext, or a full job URL."""
        arguments: dict[str, Any] = {"action": "get", "params": {"id": job_reference}}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        payload = self._unwrap(self._call_checked("find_jobs", **arguments))
        _raise_on_error_payload("find_jobs", payload)
        if isinstance(payload, dict) and isinstance(payload.get("job"), dict):
            return payload["job"]
        return payload if isinstance(payload, dict) else {}

    # --- proposals (two-step, never one-shot) -----------------------------
    def preview_proposal(
        self,
        *,
        job_id: str,
        cover_letter: str,
        charged_amount: float,
        answers: list[dict[str, Any]] | None = None,
        boost_connects: int | None = None,
        milestone: dict[str, Any] | None = None,
        team_org_id: str | None = None,
    ) -> dict[str, Any]:
        """Step 1. Returns a preview and a draft_id. Nothing is submitted."""
        if len(cover_letter) > 5000:
            raise ValueError("cover_letter is capped at 5000 characters by Upwork")
        params: dict[str, Any] = {
            "job_reference": job_id,
            "cover_letter": cover_letter,
            "charged_amount": float(charged_amount),
        }
        if answers:
            params["answers"] = answers
        if boost_connects is not None:
            params["boost_connects"] = boost_connects
        if milestone:
            params["milestone"] = milestone
        if team_org_id:
            params["team_org_id"] = team_org_id
        arguments: dict[str, Any] = {"action": "create", "params": params}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        return self._unwrap(self._call_checked("manage_proposals", **arguments))

    def confirm_proposal(self, draft_id: str) -> dict[str, Any]:
        """Step 2 — the only call that spends Connects. Our gate guards this."""
        return self.confirm_draft("proposal", draft_id)

    def confirm_draft(self, draft_type: str, draft_id: str) -> dict[str, Any]:
        """Confirm a prepared preview. `confirm_preview` takes `preview_id`; the old
        `confirm_draft` alias takes `draft_id`."""
        live = self._live_name("confirm_draft")
        id_key = "preview_id" if live is None or _bare(live) == "confirm_preview" else "draft_id"
        arguments: dict[str, Any] = {
            "action": "confirm",
            "params": {"type": str(draft_type), id_key: str(draft_id)},
        }
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        return self._unwrap(self._call_checked("confirm_draft", **arguments))

    def invitations(self) -> list[dict[str, Any]]:
        """Client invitations: warm leads. Tolerant of whichever keys the server uses."""
        arguments: dict[str, Any] = {"action": "invitations", "params": {"limit": 50}}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        payload = self._unwrap(self._call_checked("list_freelancer_proposals", **arguments))
        return _records(payload)

    def pending_invitation(self, job_id: str) -> bool:
        """Invitations cannot be 'applied' to; apply would be the wrong call."""
        for record in self.invitations():
            reference = str(record.get("job_id") or record.get("job_reference") or "")
            if reference == str(job_id):
                return True
        return False

    def dashboard(self) -> dict[str, Any]:
        arguments: dict[str, Any] = {"action": "check"}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        return self._unwrap(self._call_checked("get_freelancer_dashboard", **arguments))

    # --- client messages --------------------------------------------------
    def _org(self, org_uid: str | None) -> str | None:
        if org_uid:
            return org_uid
        if self.org_uid:
            return self.org_uid
        account = self._account_row()
        if account:
            value = account.get("org_uid") or account.get("orgUid") or account.get("organization_id")
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
        return None

    def list_rooms(
        self,
        *,
        limit: int = 20,
        unread_only: bool = True,
        org_uid: str | None = None,
    ) -> list[dict[str, Any]]:
        """Rooms with unread messages. `get_messages action=list_rooms`."""
        arguments: dict[str, Any] = {
            "action": "list_rooms",
            "params": {"limit": limit, "unread_only": unread_only},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        payload = self._unwrap(self._call_checked("get_messages", **arguments))
        return _records(
            payload, keys=("rooms", "conversations", "data", "items", "results")
        )

    def room_messages(
        self,
        room_id: str,
        *,
        limit: int = 20,
        org_uid: str | None = None,
    ) -> list[dict[str, Any]]:
        """Messages in one room, newest first as the server returns them."""
        arguments: dict[str, Any] = {
            "action": "list_messages",
            "params": {"room_id": room_id, "limit": limit},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        payload = self._unwrap(self._call_checked("get_messages", **arguments))
        return _records(
            payload, keys=("messages", "stories", "data", "items", "results")
        )

    # --- milestones and delivery ------------------------------------------
    def list_milestones(
        self, contract_id: str, *, org_uid: str | None = None
    ) -> list[dict[str, Any]]:
        arguments: dict[str, Any] = {
            "action": "list",
            "params": {"contract_id": str(contract_id)},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        payload = self._unwrap(self._call_checked("list_milestones", **arguments))
        return _records(payload, keys=("milestones", "items", "data", "results"))

    def start_milestone_upload(self, *, reason: str = "") -> dict[str, Any]:
        """Open an upload session for milestone deliverables.

        The server does not take local file bytes: it returns task_id and a fallback URL
        that the person opens in a browser to upload the files.
        """
        params: dict[str, Any] = {"context": "milestones"}
        if reason:
            params["reason"] = reason
        arguments: dict[str, Any] = {"action": "upload", "params": params}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        payload = self._unwrap(self._call_checked("start_attachment_upload", **arguments))
        _raise_on_error_payload("start_attachment_upload", payload)
        return payload if isinstance(payload, dict) else {"raw": payload}

    def upload_status(self, task_id: str) -> dict[str, Any]:
        arguments: dict[str, Any] = {"action": "get", "params": {"task_id": str(task_id)}}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        payload = self._unwrap(self._call_checked("get_upload_status", **arguments))
        return payload if isinstance(payload, dict) else {"raw": payload}

    def confirm_upload(self, file_uids: list[str]) -> dict[str, Any]:
        """Retain uploaded files in Upwork storage; returns file_uid values to attach."""
        arguments: dict[str, Any] = {
            "action": "confirm",
            "params": {"context": "milestones", "file_ids": [str(uid) for uid in file_uids]},
        }
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        payload = self._unwrap(self._call_checked("confirm_attachment_upload", **arguments))
        _raise_on_error_payload("confirm_attachment_upload", payload)
        return payload if isinstance(payload, dict) else {"raw": payload}

    def preview_milestone_submit(
        self,
        *,
        milestone_id: str,
        message: str,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Step 1 of a milestone submission: returns a preview and a draft_id. Submits nothing."""
        params: dict[str, Any] = {
            "milestone_id": str(milestone_id),
            "message": message,
        }
        if attachments:
            params["attachments"] = [str(uid) for uid in attachments]
        arguments: dict[str, Any] = {"action": "submit", "params": params}
        if self._org(None):
            arguments["org_uid"] = self._org(None)
        return self._unwrap(self._call_checked("submit_milestones", **arguments))

    # --- contracts --------------------------------------------------------
    def contracts(
        self,
        *,
        statuses: tuple[str, ...] = ("ACTIVE",),
        limit: int = 10,
        org_uid: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search contracts. `list_contracts action=search` is the discovery call."""
        arguments: dict[str, Any] = {
            "action": "search",
            "params": {"contract_statuses": list(statuses), "limit": limit},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        payload = self._unwrap(self._call_checked("list_contracts", **arguments))
        return _records(
            payload, keys=("contracts", "results", "items", "nodes", "data", "edges")
        )

    def get_contract(
        self, contract_id: str, *, org_uid: str | None = None
    ) -> dict[str, Any]:
        """Full contract record by id. Raises when the server reports an error."""
        arguments: dict[str, Any] = {
            "action": "get",
            "params": {"contract_id": str(contract_id)},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        payload = self._unwrap(self._call_checked("list_contracts", **arguments))
        if not isinstance(payload, dict):
            raise RuntimeError(f"contract {contract_id}: unexpected response")
        if payload.get("error") or payload.get("error_code"):
            raise RuntimeError(
                f"contract {contract_id}: {payload.get('error') or payload.get('error_code')}"
            )
        for source in (payload, payload.get("data"), payload.get("node")):
            if not isinstance(source, dict):
                continue
            nested = source.get("contract")
            if isinstance(nested, dict):
                return nested
            if source is not payload and any(
                key in source for key in ("title", "description", "offer", "contract_id")
            ):
                return source
        return payload

    def find_contract_room(
        self, contract_id: str, *, org_uid: str | None = None
    ) -> str:
        """Room id for a contract's chat, or "" when there is none yet."""
        arguments: dict[str, Any] = {
            "action": "find_room",
            "params": {"context_type": "contract", "context_id": str(contract_id)},
        }
        org = self._org(org_uid)
        if org:
            arguments["org_uid"] = org
            arguments["params"]["organization_id"] = org
        try:
            payload = self._unwrap(self._call_checked("get_messages", **arguments))
        except Exception:  # no room yet, or the lookup failed: build without the chat
            return ""
        return _room_id_from(payload)

    def send_message(
        self,
        room_id: str,
        message: str,
        *,
        org_uid: str | None = None,
    ) -> dict[str, Any]:
        """Send one message to an existing room.

        Unlike proposals this is a single write with no draft step, so our approval gate
        is the only guard. Failures raise; nothing here retries or sends twice.
        """
        if len(message) > 10240:
            raise ValueError("message is capped at 10240 characters by Upwork")
        arguments: dict[str, Any] = {
            "action": "send",
            "params": {"room_id": room_id, "message": message},
        }
        if self._org(org_uid):
            arguments["org_uid"] = self._org(org_uid)
        raw = self._call_checked("send_message", **arguments)
        payload = self._unwrap(raw)
        if isinstance(payload, dict) and (
            payload.get("error")
            or payload.get("success") is False
            or payload.get("status") == "error"
        ):
            raise RuntimeError(f"send_message failed: {payload}")
        return payload if isinstance(payload, dict) else {"raw": payload}


def _room_id_from(payload: Any) -> str:
    """Room id from a `find_room` response, whichever key the server uses."""
    if isinstance(payload, list):
        return _room_id_from(payload[0]) if payload else ""
    if not isinstance(payload, dict):
        return ""
    if payload.get("error") or payload.get("error_code"):
        return ""
    for key in ("room_id", "roomId", "id"):
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    room = payload.get("room")
    if isinstance(room, dict):
        for key in ("id", "room_id", "roomId"):
            value = room.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
    for key in ("rooms", "data", "items", "results"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            return _room_id_from(value[0])
        if isinstance(value, dict):
            found = _room_id_from(value)
            if found:
                return found
    return ""


def _records(
    payload: Any,
    keys: tuple[str, ...] = ("jobs", "results", "items", "data", "proposals", "invitations"),
) -> list[dict[str, Any]]:
    """Upwork returns records under different keys depending on the tool version."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        if not payload or payload.get("error") or payload.get("error_code"):
            return []
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
        return [payload]
    return []


def connects_balance(dashboard: Any) -> float | None:
    """Connects balance from a dashboard response, whichever key it uses."""
    if not isinstance(dashboard, dict):
        return None
    keys = (
        "connects",
        "connects_balance",
        "connectsBalance",
        "available_connects",
        "availableConnects",
        "connects_available",
        "balance",
    )
    for key in keys:
        value = dashboard.get(key)
        number = _as_number(value)
        if number is not None:
            return number
    for value in dashboard.values():
        if isinstance(value, dict):
            found = connects_balance(value)
            if found is not None:
                return found
    return None


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().lstrip("$").replace(",", "")
        try:
            return float(cleaned)
        except ValueError:
            return None
    if isinstance(value, dict):
        for key in ("amount", "value", "displayValue", "count"):
            number = _as_number(value.get(key))
            if number is not None:
                return number
    return None


class UpworkJobSource(JobSource):
    """`JobSource` over the live MCP server, ready for `run_sweep`."""

    name = "upwork-mcp"

    def __init__(
        self,
        client: UpworkMcpClient,
        *,
        days_posted: int = 1,
        skip_applied: bool = True,
        org_uid: str | None = None,
        verified_payment_only: bool = True,
        keywords: tuple[str, ...] = (),
    ) -> None:
        self.client = client
        self.days_posted = max(1, int(days_posted))
        self.skip_applied = skip_applied
        self.org_uid = org_uid
        self.verified_payment_only = verified_payment_only
        self.keywords = tuple(keywords)

    def fetch(self, limit: int = MAX_FIND_JOBS_LIMIT) -> list[Job]:
        records = self.client.recent_jobs(
            days_posted=self.days_posted,
            limit=limit,
            org_uid=self.org_uid,
            verified_payment_only=self.verified_payment_only,
        )
        jobs: list[Job] = []
        seen: set[str] = set()
        for record in records:
            if self.skip_applied and record.get("applied"):
                continue
            job = job_from_upwork_record(record)
            if job.id in seen:
                continue
            seen.add(job.id)
            jobs.append(job)
        # Keyword search has no date filter, so keep only jobs inside the day window.
        max_minutes = self.days_posted * 24 * 60 + 5
        for keyword in self.keywords:
            try:
                rows = self.client.search_jobs(keyword, limit=limit, org_uid=self.org_uid)
            except Exception:  # one bad keyword search must not lose the others
                continue
            for record in rows:
                if self.skip_applied and record.get("applied"):
                    continue
                job = job_from_upwork_record(record)
                if job.id in seen or job.posted_minutes_ago > max_minutes:
                    continue
                seen.add(job.id)
                jobs.append(job)
        return jobs

    def fetch_invitations(self, limit: int = MAX_FIND_JOBS_LIMIT) -> list[Job]:
        """Client invitations as jobs marked `invited`; skipped when already applied."""
        jobs: list[Job] = []
        seen: set[str] = set()
        for record in self.client.invitations():
            if not isinstance(record, dict):
                continue
            source = record
            nested = record.get("job")
            if isinstance(nested, dict):
                source = {**nested, **{k: v for k, v in record.items() if k != "job"}}
            if self.skip_applied and source.get("applied"):
                continue
            job = job_from_upwork_record(source)
            if job.id == "unknown" or job.id in seen:
                continue
            seen.add(job.id)
            jobs.append(replace(job, invited=True))
            if len(jobs) >= limit:
                break
        return jobs

    def detail(self, job: Job) -> Job:
        """Read one job's full record. Search rows omit screening questions."""
        record = self.client.get_job(job.id)
        questions = screening_questions_from(record) if record else ()
        if not questions:
            return job
        return replace(job, screening_questions=questions)
