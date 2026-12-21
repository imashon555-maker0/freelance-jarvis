# Contributing

Short notes for anyone who wants to change this code. It is a small project with a
few rules that are not negotiable, because they protect the person whose account
this agent acts on.

## Local setup

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pre-commit install                              # optional: ruff on commit
```

`python -m setup_app` does the same thing with a local web page, and it can check
Ollama and Telegram for you. See [README.md](README.md) for both front ends.

## Tests and lint

```bash
./.venv/bin/python -m pytest -q
./.venv/bin/python -m ruff check .
```

Tests must run with **no token, no Ollama and no Upwork login**. The fake model in
`gigloop/llm.py`, the fixtures in `gigloop/fixtures.py` and the fake MCP server in
`gigloop/mcp/fake_server.py` exist for that reason: if a change needs a real
credential to test, the change is in the wrong layer.

Write a test for a bug before you fix it, and add the shape of a failed eval run to
`tests/` so it cannot come back silently.

## Rules that do not change

- **Nothing is sent without an approval.** The gate in `gigloop/approval.py` binds a
  tap to the exact draft text, refuses a stale tap, and can send at most once. Any
  change that could send on timeout, on a wrong user, or on a second tap will be
  rejected.
- **No browser automation of `upwork.com`.** The only allowed path is the official
  MCP server. Upwork treats scripted browsers as bots; that path ends in a suspended
  account.
- **The setup app stays stdlib-only.** `setup_app/` runs on a machine where the
  project does not exist yet, so it cannot import `httpx`, `dotenv` or anything
  else outside the standard library. Dependency work happens inside the `.venv` it
  creates.
- **Secrets never reach the page or the repo.** `.env` and `data/upwork_tokens.json`
  are readable only by their owner account and gitignored; the wizard reports only
  whether a token is set. Never paste a token into an issue or a test.
- **Local models only.** No hosted inference, in code or in defaults.

## Pull requests

- Keep one change per pull request, and say what you observed, not what you expect.
- Say what you did **not** run. A build that passes is not the same as a live send.
- Run the two commands above and mention the result.
- No formatting-only pull requests. `ruff format` is in pre-commit; a mixed patch
  is unreadable.

## Where the design lives

[build-plan.md](build-plan.md) holds the locked decisions and the build order.
[product-plan.md](product-plan.md) holds what wins proposals, with the evidence.
If your change contradicts one of them, change the document in the same pull
request.

## Known gaps

These are open, and a real contribution would close one:

- No live Upwork call has been made. The client is complete and tested against a
  fake server that speaks the same protocol.
- Telegram send is exercised only against that fake server.
- The Ollama and `getMe` installer steps are unverified without a token and a GPU.
- Screening questions are drafted from the profile and shown with the proposal for
  approval. No live Upwork screening question has been read or answered yet.
- Client chat reads rooms and messages and sends an approved reply, tested against the
  fake server only. No live message has been read or sent yet.
- The job runner builds a landing page or a CSV cleanup and checks it, tested against
  the fake model only. No real model build yet.
- `/work <contract_id>` reads the contract and chat through Upwork MCP and then runs the
  runner, tested against the fake server only. No live contract has been read yet.
- Delivery (upload link → Submit card → milestone preview + confirm), the upload
  reminder, the model-drafted client note and the payment-release notice are tested
  against the fake server and fake model only. No live upload, milestone submission or
  payment release has been seen yet.
