"""Proposal rendering and linting.

Every rule here comes from measured data (product-plan.md §1):
  - line 1 mirrors the client's need and names a risk  (+0.5pp, best hook found)
  - no self-intro opener                                (-0.4pp)
  - no "insight" opener                                 (-0.5pp)
  - do not restate the job title                        (5.5% vs 6.4%)
  - 100-220 words, not longer                           (length is otherwise flat)
  - no closing question                                 (questions did not help)
  - at most one link; exactly one when the profile has proof samples

A draft that fails the lint is never queued to the human. The gate is the second
line of defence; this is the first.
"""

from __future__ import annotations

import re

from .models import DATA, WEB, WRITING, Job, Profile, ProposalDraft

MIN_WORDS = 100
MAX_WORDS = 220

BANNED_OPENERS = (
    "hello",
    "hi ",
    "hi,",
    "dear",
    "i am a",
    "i'm a",
    "my name is",
    "hope you",
    "greetings",
)

# "Insight" openers and résumé filler lose replies.
SOFT_BANNED_PHRASES = (
    "as an experienced",
    "i have been working",
    "in today's",
    "with over",
    "years of experience",
)

URL_RE = re.compile(r"https?://\S+")
WORD_RE = re.compile(r"[A-Za-z0-9']+")


def _close_line(line: str) -> str:
    return {
        DATA: "Happy to clean a 50-row sample first so you can see the format before the full file.",
        WRITING: "Happy to send one finished piece first so you can check the voice before the rest.",
        WEB: "Happy to build the first section as a milestone so you can see the quality before the full page.",
    }.get(line, "Happy to start with a small first milestone so you can check the quality.")


def render(draft: ProposalDraft, profile: Profile, job: Job) -> str:
    sample = profile.sample_for(draft.line)
    proof = ""
    if sample is not None:
        proof = f"{sample.label}"
        if sample.outcome:
            proof += f" — {sample.outcome}"
        proof += f": {sample.url}"

    steps = "\n".join(f"{i}. {step}" for i, step in enumerate(draft.plan_steps, start=1))

    blocks = [draft.mirror_line]
    if draft.risk_quote:
        blocks.append(f"The part that usually causes trouble: {draft.risk_quote}")
    if proof:
        blocks.append(proof)
    if steps:
        blocks.append(f"How I'd approach it:\n{steps}")
    blocks.append(draft.close_line or _close_line(job.line))
    return "\n\n".join(block.strip() for block in blocks if block and block.strip())


def _title_restated(first_lines: str, title: str) -> bool:
    title_tokens = set(WORD_RE.findall(title.lower()))
    if len(title_tokens) < 4:
        return False
    shown = set(WORD_RE.findall(first_lines.lower()))
    overlap = len(title_tokens & shown) / len(title_tokens)
    return overlap >= 0.85


def lint(text: str, job: Job, *, require_link: bool = True) -> list[str]:
    """Return a list of violations. Empty means it is safe to show a human.

    Set `require_link=False` when the profile has no proof samples: the proposal then
    goes out without a link, and only a second link is a violation.
    """
    violations: list[str] = []
    stripped = text.strip()

    words = WORD_RE.findall(stripped)
    if len(words) < MIN_WORDS:
        violations.append(f"too short: {len(words)} words (min {MIN_WORDS})")
    if len(words) > MAX_WORDS:
        violations.append(f"too long: {len(words)} words (max {MAX_WORDS})")

    lowered = stripped.lower()
    if any(lowered.startswith(opener) for opener in BANNED_OPENERS):
        violations.append("opens with a greeting or self-introduction")

    for phrase in SOFT_BANNED_PHRASES:
        if phrase in lowered:
            violations.append(f"résumé filler: {phrase!r}")

    first_two = "\n".join(stripped.splitlines()[:2])
    if _title_restated(first_two, job.title):
        violations.append("restates the job title in the first lines")

    links = URL_RE.findall(stripped)
    if len(links) > 1:
        violations.append(f"{len(links)} links (exactly one expected)")
    elif require_link and not links:
        violations.append("no proof link")

    if "?" in stripped:
        violations.append("contains a question (measured to lower reply rate)")

    return violations


def grounded_in_brief(draft: ProposalDraft, job: Job) -> bool:
    """The named risk must come from the brief, not be invented by the model."""
    quote = draft.risk_quote.strip().lower()
    if not quote:
        return False
    brief = re.sub(r"\s+", " ", job.description.lower())
    needle = re.sub(r"\s+", " ", quote)
    return needle[:80] in brief or needle in brief
