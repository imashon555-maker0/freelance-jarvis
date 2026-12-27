"""Core value types. Frozen so a scored/drafted job cannot drift after approval."""

from __future__ import annotations

from dataclasses import dataclass, field

# Service lines
WEB = "web"
DATA = "data"
WRITING = "writing"


@dataclass(frozen=True)
class Sample:
    """A piece of proof for the proposal: one label, one link, one outcome."""

    label: str
    url: str
    outcome: str = ""


@dataclass(frozen=True)
class Profile:
    name: str
    headline: str
    skills: tuple[str, ...]
    samples: tuple[Sample, ...] = ()
    wedges: dict[str, str] = field(default_factory=dict)

    def sample_for(self, line: str) -> Sample | None:
        if not self.samples:
            return None
        # Stable rotation so consecutive proposals do not cite the same sample.
        index = sum(map(ord, line)) % len(self.samples)
        return self.samples[index]


@dataclass(frozen=True)
class Job:
    id: str
    title: str
    description: str
    line: str
    budget_type: str  # "hourly" | "fixed"
    budget_min: float
    budget_max: float | None
    posted_minutes_ago: int
    client_prior_hires: int
    client_payment_verified: bool = True
    skills: tuple[str, ...] = ()
    url: str = ""
    screening_questions: tuple[str, ...] = ()
    # True when the client invited this account to the job (a warm lead).
    invited: bool = False

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.description}\n{' '.join(self.skills)}"

    @property
    def budget_mid(self) -> float:
        if self.budget_max is None:
            return self.budget_min
        return (self.budget_min + self.budget_max) / 2


@dataclass(frozen=True)
class ScoreBreakdown:
    fit: float
    client: float
    clarity: float
    freshness: float
    value: float
    total: float
    rejected_reason: str | None = None

    @property
    def rejected(self) -> bool:
        return self.rejected_reason is not None


@dataclass(frozen=True)
class ProposalDraft:
    """Structured fields the template renders; the model fills these in."""

    mirror_line: str
    risk_quote: str
    plan_steps: tuple[str, ...]
    close_line: str
    line: str = WEB


@dataclass(frozen=True)
class WorkBrief:
    """What the job runner needs to build a deliverable for one contract."""

    contract_id: str
    title: str
    description: str
    line: str = WEB
    messages: tuple[str, ...] = ()
    # The client's CSV as text, for data cleanup briefs.
    input_csv: str = ""


@dataclass(frozen=True)
class PendingAction:
    id: str
    kind: str
    job_id: str
    chat_id: int
    render: str
    content_hash: str
    created_at: float
    expires_at: float
    payload: dict[str, object] = field(default_factory=dict)
    status: str = "pending"

    @property
    def expired(self) -> bool:
        return self.status == "expired"
