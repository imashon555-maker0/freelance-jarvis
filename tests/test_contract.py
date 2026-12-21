"""Contract brief: read the contract and its chat through MCP, then build and check."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from gigloop.cli import main
from gigloop.contract import (
    ContractError,
    chat_lines,
    contract_brief,
    work_for_contract,
)
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkMcpClient
from gigloop.models import WEB, WorkBrief


@pytest.fixture()
def signed_in(tmp_path: Path):
    with FakeMcpServer() as fake:
        store = TokenStore(tmp_path / "tokens.json")
        login(
            fake.mcp_url,
            store,
            browser=lambda url: httpx.get(url, follow_redirects=True, timeout=10.0),
            open_browser=False,
        )
        transport = StreamableHttpTransport(
            fake.mcp_url, token_provider=OAuthTokenProvider(store)
        )
        yield fake, UpworkMcpClient(transport)


class RecordingModel(FakeModel):
    def __init__(self) -> None:
        self.briefs: list[WorkBrief] = []

    def build(self, brief, feedback):
        self.briefs.append(brief)
        return super().build(brief, feedback)


def test_work_for_contract_reads_the_contract_and_chat(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    model = RecordingModel()

    result = work_for_contract(client, "contract-1", model=model, workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert "index.html" in result.files
    page = (tmp_path / "job" / "index.html").read_text(encoding="utf-8")
    assert "One-page site for a coffee shop" in page
    brief = model.briefs[0]
    assert brief.contract_id == "contract-1"
    assert "opening hours" in brief.description.lower()
    assert brief.messages == (
        "Client: Hello, are you available for a small landing page?",
        "Client: Can you start on Monday? The budget is $300.",
    )
    assert fake.sent_messages == []


def test_an_unknown_contract_is_reported(signed_in, tmp_path: Path) -> None:
    _fake, client = signed_in

    with pytest.raises(ContractError) as failure:
        work_for_contract(client, "no-such", model=FakeModel(), workspace=tmp_path / "job")

    assert "unknown contract" in str(failure.value)
    assert not (tmp_path / "job").exists()


def test_a_contract_without_a_chat_room_still_builds(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    fake.contract_rooms.pop("contract-1")

    result = work_for_contract(client, "contract-1", model=FakeModel(), workspace=tmp_path / "job")

    assert result.passed, result.report()


def test_contract_brief_maps_other_common_shapes() -> None:
    record = {
        "contract_id": "c9",
        "jobTitle": "Spreadsheet repair",
        "offer": {
            "description": "Clean the file and keep the columns.",
            "milestones": [
                {"title": "Clean", "description": "Remove duplicate rows."},
                {"name": "Report"},
            ],
        },
    }

    brief = contract_brief(record, contract_id="c9", messages=("Client: hi",))

    assert isinstance(brief, WorkBrief)
    assert brief.title == "Spreadsheet repair"
    assert "Clean the file and keep the columns." in brief.description
    assert "- Clean: Remove duplicate rows." in brief.description
    assert "- Report" in brief.description
    assert brief.line == WEB
    assert brief.messages == ("Client: hi",)


def test_contract_brief_refuses_an_empty_record() -> None:
    with pytest.raises(ContractError):
        contract_brief({"id": "c1"}, contract_id="c1")


def test_chat_lines_orders_oldest_first_and_marks_own_messages() -> None:
    records = [  # newest first, as the server returns them
        {"id": "2", "sender": "Me", "text": "Sure, Monday works.", "is_mine": True},
        {"id": "1", "sender": "Client", "text": "Can you start Monday?", "is_mine": False},
    ]

    assert chat_lines(records) == (
        "Client: Can you start Monday?",
        "Me: Sure, Monday works.",
    )


def test_cli_upwork_work_offline(signed_in, tmp_path: Path, monkeypatch, capsys) -> None:
    fake, _client = signed_in
    token_path = tmp_path / "tokens-cli.json"
    login(
        fake.mcp_url,
        TokenStore(token_path),
        browser=lambda url: httpx.get(url, follow_redirects=True, timeout=10.0),
        open_browser=False,
    )
    monkeypatch.setenv("UPWORK_MCP_URL", fake.mcp_url)
    monkeypatch.setenv("UPWORK_TOKEN_PATH", str(token_path))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli.db"))

    code = main(
        ["upwork", "work", "contract-1", "--offline", "--work-dir", str(tmp_path / "work")]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "Checks passed. Nothing was sent to the client." in out
    assert "Delivery card queued" in out
    assert (tmp_path / "work" / "contract-1" / "index.html").exists()
    assert fake.sent_messages == []
    assert fake.submitted_milestones == []


def test_cli_upwork_work_data_needs_an_input_file(
    signed_in, tmp_path: Path, monkeypatch, capsys
) -> None:
    fake, _client = signed_in
    monkeypatch.setenv("UPWORK_MCP_URL", fake.mcp_url)

    code = main(["upwork", "work", "contract-1", "--line", "data", "--offline"])

    assert code == 2
    assert "needs --input-file" in capsys.readouterr().err
