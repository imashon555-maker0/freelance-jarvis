"""Build a job brief from an Upwork contract and its chat, then run the job runner.

The contract record and message fields are read tolerantly: the live shapes are not
verified yet, so common key names are accepted and an unreadable chat never stops the
build (the contract title and description are usually enough).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Protocol

from .chat import _is_own_message, _message_text
from .llm import ModelClient
from .models import WEB, WorkBrief
from .work import MAX_ROUNDS, WorkResult, run_work

CONTRACT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ContractError(RuntimeError):
    """The contract could not be read well enough to build from."""


class ContractClient(Protocol):
    def get_contract(self, contract_id: str) -> dict[str, Any]: ...

    def find_contract_room(self, contract_id: str) -> str: ...

    def room_messages(self, room_id: str, *, limit: int = 20) -> list[dict[str, Any]]: ...


def _first_text(source: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _milestones_text(record: dict[str, Any]) -> str:
    offer = record.get("offer") if isinstance(record.get("offer"), dict) else {}
    milestones = record.get("milestones") or offer.get("milestones") or []
    parts: list[str] = []
    if isinstance(milestones, list):
        for item in milestones:
            if not isinstance(item, dict):
                continue
            title = _first_text(item, ("title", "name")).replace("\n", " ")
            description = _first_text(item, ("description", "scope", "details"))
            text = ": ".join(part for part in (title, description) if part)
            if text:
                parts.append(f"- {text}")
    return "\n".join(parts)


def contract_brief(
    record: dict[str, Any],
    *,
    contract_id: str,
    messages: tuple[str, ...] = (),
    line: str = WEB,
    input_csv: str = "",
) -> WorkBrief:
    """Map one contract record (and its chat) into the `WorkBrief` the runner needs."""
    offer = record.get("offer") if isinstance(record.get("offer"), dict) else {}
    title = ""
    description = ""
    for source in (record, offer):
        if not title:
            title = _first_text(
                source, ("title", "job_title", "jobTitle", "contract_title", "name")
            )
        if not description:
            description = _first_text(
                source,
                (
                    "description",
                    "job_description",
                    "jobDescription",
                    "scope",
                    "terms",
                    "contract_terms",
                    "summary",
                    "work_description",
                ),
            )
    if not title and not description and not messages:
        raise ContractError(
            f"contract {contract_id} has no readable title, description or chat"
        )
    milestones = _milestones_text(record)
    if milestones:
        description = f"{description}\n\nMilestones:\n{milestones}".strip()
    if not title:
        first_line = next((ln.strip() for ln in description.splitlines() if ln.strip()), "")
        title = first_line[:120] or f"Contract {contract_id}"
    return WorkBrief(
        contract_id=contract_id,
        title=" ".join(title.split()),
        description=description,
        line=line,
        messages=messages,
        input_csv=input_csv,
    )


def chat_lines(records: list[dict[str, Any]], limit: int = 10) -> tuple[str, ...]:
    """Recent chat as `Client: …` / `Me: …` lines, oldest first."""
    lines: list[str] = []
    for record in reversed(records):
        if not isinstance(record, dict):
            continue
        text = _message_text(record)
        if not text:
            continue
        who = "Me" if _is_own_message(record) else "Client"
        lines.append(f"{who}: {text}")
    return tuple(lines[-limit:])


def work_for_contract(
    client: ContractClient,
    contract_id: str,
    *,
    model: ModelClient,
    workspace: Path | str,
    line: str = WEB,
    input_csv: str = "",
    rounds: int = MAX_ROUNDS,
) -> WorkResult:
    """Read the contract and its chat, then build and check the work. Sends nothing."""
    contract_id = str(contract_id).strip()
    if not contract_id:
        raise ContractError("no contract id given")
    try:
        record = client.get_contract(contract_id)
    except Exception as exc:
        raise ContractError(str(exc)) from exc
    if not isinstance(record, dict) or not record:
        raise ContractError(f"contract {contract_id} returned no data")

    records: list[dict[str, Any]] = []
    try:
        room_id = client.find_contract_room(contract_id)
        if room_id:
            records = client.room_messages(room_id, limit=20)
    except Exception:  # chat is useful context, not required to build
        records = []
    brief = contract_brief(
        record,
        contract_id=contract_id,
        messages=chat_lines(records),
        line=line,
        input_csv=input_csv,
    )
    return run_work(brief, model=model, workspace=workspace, rounds=rounds)
