"""Where jobs come from.

`JobSource` is the seam that keeps the pipeline testable without your Upwork login.
`Fixtures` is a realistic offline source; `UpworkMcp` is the adapter with the network
call left unwired, plus the payload normaliser which is written and testable today.
"""

from __future__ import annotations

from typing import Protocol

from .models import DATA, WEB, WRITING, Job


class JobSource(Protocol):
    name: str

    def fetch(self, limit: int = 30) -> list[Job]: ...


class Fixtures:
    """Offline, deterministic job set covering every branch of the rubric."""

    name = "fixtures"

    def fetch(self, limit: int = 30) -> list[Job]:
        jobs = [
            # 1. Fresh, well-described, 8 prior hires: the target case.
            Job(
                id="fx-001",
                title="One-page landing site from an existing Figma file",
                description=(
                    "We have a Figma file for a single marketing page and need it built as a "
                    "responsive HTML page. It must look right on mobile, not just desktop. We "
                    "will supply the copy and images. The tricky part is that our designer used "
                    "a lot of overlapping elements on small screens, which usually breaks on "
                    "real phones."
                ),
                line=WEB,
                budget_type="fixed",
                budget_min=300,
                budget_max=450,
                posted_minutes_ago=3,
                client_prior_hires=8,
                skills=("html", "css", "responsive", "figma"),
                url="https://www.upwork.com/jobs/~fx001",
            ),
            # 2. Data cleanup with clear scope.
            Job(
                id="fx-002",
                title="Clean and dedupe a 4,000 row customer CSV",
                description=(
                    "We have an export with duplicate rows, inconsistent country names and some "
                    "blank emails. Need it cleaned into a spreadsheet we can import. Should "
                    "ensure the phone column is normalised and that no duplicate customer "
                    "remains."
                ),
                line=DATA,
                budget_type="fixed",
                budget_min=180,
                budget_max=250,
                posted_minutes_ago=9,
                client_prior_hires=12,
                skills=("csv", "spreadsheet", "data clean"),
            ),
            # 3. Writing, modest scope.
            Job(
                id="fx-003",
                title="Rewrite 20 product descriptions for a coffee store",
                description=(
                    "Need 20 short product descriptions rewritten so they are consistent in tone. "
                    "Each product needs 60-80 words. We will give you the existing copy and the "
                    "brand notes. Must keep the same facts, no new claims."
                ),
                line=WRITING,
                budget_type="fixed",
                budget_min=160,
                budget_max=200,
                posted_minutes_ago=25,
                client_prior_hires=5,
                skills=("copywriting", "product description"),
            ),
            # 4. Brand-new client: measured 2.1% reply rate, so it must score low.
            Job(
                id="fx-004",
                title="Build a landing page, potential for more long-term work",
                description=(
                    "Looking for a rockstar developer for a landing page. Potential for more "
                    "long-term work with our partnership. Budget is flexible for the right "
                    "person."
                ),
                line=WEB,
                budget_type="fixed",
                budget_min=120,
                budget_max=None,
                posted_minutes_ago=140,
                client_prior_hires=0,
                skills=("html",),
            ),
            # 5. Unpaid test: hard reject.
            Job(
                id="fx-005",
                title="Landing page developer, unpaid test required",
                description=(
                    "We require an unpaid test landing page before we hire. Build one section so "
                    "we can judge quality. Must be responsive."
                ),
                line=WEB,
                budget_type="fixed",
                budget_min=400,
                budget_max=600,
                posted_minutes_ago=6,
                client_prior_hires=6,
                skills=("html", "css"),
            ),
            # 6. Off-platform contact: hard reject.
            Job(
                id="fx-006",
                title="Data cleanup task, quick",
                description=(
                    "Quick csv cleanup. Contact me on whatsapp to discuss, we work outside "
                    "Upwork for speed."
                ),
                line=DATA,
                budget_type="hourly",
                budget_min=40,
                budget_max=60,
                posted_minutes_ago=12,
                client_prior_hires=3,
                skills=("csv",),
            ),
        ]
        return jobs[:limit]


def job_from_mcp_payload(payload: dict[str, object]) -> Job:
    """Normalise an Upwork MCP job record into our `Job`.

    Kept pure and tested so that wiring the network call later is a small change.
    """
    from .scoring import detect_line

    def _num(key: str, default: float = 0.0) -> float:
        value = payload.get(key, default)
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    budget = payload.get("budget") or {}
    if not isinstance(budget, dict):
        budget = {}

    job = Job(
        id=str(payload.get("id") or payload.get("jobId") or "unknown"),
        title=str(payload.get("title") or ""),
        description=str(payload.get("description") or payload.get("snippet") or ""),
        line=str(payload.get("line") or ""),
        budget_type=str(budget.get("type") or payload.get("budgetType") or "fixed"),
        budget_min=_num_from(budget, "min", payload, "budgetMin"),
        budget_max=_num_from(budget, "max", payload, "budgetMax") or None,
        posted_minutes_ago=int(_num("postedMinutesAgo", 30.0)),
        client_prior_hires=int(_num("clientPriorHires", 0.0)),
        client_payment_verified=bool(payload.get("clientPaymentVerified", True)),
        skills=tuple(str(s) for s in (payload.get("skills") or ())),
        url=str(payload.get("url") or ""),
    )
    if job.line not in (WEB, DATA, WRITING):
        return Job(**{**job.__dict__, "line": detect_line(job)})
    return job


def _num_from(
    primary: dict, primary_key: str, fallback: dict, fallback_key: str
) -> float:
    for source, key in ((primary, primary_key), (fallback, fallback_key)):
        if key in source:
            try:
                return float(source[key])
            except (TypeError, ValueError):
                continue
    return 0.0


class UpworkMcp:
    """The sanctioned adapter: mcp.upwork.com/mcp over OAuth 2.1.

    Deliberately not wired yet. The MCP server is free with any Upwork account and needs
    your interactive login, which cannot happen from here. When you wire it:

      1. `claude mcp add --transport http upwork mcp.upwork.com/mcp` then `/mcp` to sign in.
      2. Call the job-search tool with `sort: newest` and no date filter (it has none).
      3. Pass each record through `job_from_mcp_payload`.
      4. Keep proposal submission on the MCP write path ONLY. Never automate upwork.com
         with a browser: Upwork defines a bot as any script acting faster than a human,
         and that ends in suspension.

    Poll every 60-90s and dedupe against `db.is_seen`; the measured reply-rate peak is
    12-15 minutes after posting, so freshness is the product.
    """

    name = "upwork-mcp"

    def __init__(self, transport: object | None = None) -> None:
        self.transport = transport

    def fetch(self, limit: int = 30) -> list[Job]:
        if self.transport is None:
            raise NotImplementedError(
                "Upwork MCP is not wired yet: run `gigloop demo` for the offline pipeline, "
                "or inject an MCP transport into UpworkMcp(transport=...)."
            )
        records = getattr(self.transport, "search_jobs")(sort="newest", limit=limit)
        return [job_from_mcp_payload(record) for record in records]
