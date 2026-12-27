"""Model access.

Production: Ollama's OpenAI-compatible endpoint (`/v1/chat/completions`), so the rest of
the code never learns which model is installed. Demo/tests: `FakeModel`, which produces
deterministic drafts that pass the lint — that is what lets the whole pipeline be run
without a GPU.
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
from typing import Protocol

from .models import DATA, WEB, WRITING, Job, Profile, ProposalDraft, WorkBrief

SYSTEM_PROMPT = """You write short freelance proposals. Rules, all mandatory:
- 100-220 words.
- Line one mirrors the client's need and names the single most likely problem. No greeting.
- Never introduce yourself, never restate the job title, never use "I am a..." or "As an experienced...".
- Quote one risk phrase taken literally from the brief.
- Three numbered steps, concrete and specific to this brief.
- End with a next step, not a question. No question marks anywhere.
Return JSON only, with keys: mirror_line, risk_quote, plan_steps (array of 3 strings), close_line."""


ANSWER_PROMPT = """You answer a client's screening questions on a freelance proposal.
Answer each question in one or two short sentences, in the same order.
Use only facts from the profile you are given. Never invent years of experience, a
location, availability or a client name. If the profile does not say it, say what you
can do instead, honestly.
Return JSON only, with the key "answers": an array of strings, one per question."""


REPLY_PROMPT = """You write a short reply to a client on Upwork, on behalf of the freelancer.
Rules, all mandatory:
- 1 to 3 short sentences, in plain words. No greeting paragraph.
- Use only facts from the profile you are given. Never invent years of experience, a price, a date, availability or a client name.
- Never promise a fixed price or delivery date unless the profile states it. If the client asks, say you will confirm.
- Never give contact details off Upwork, and never agree to work or pay outside Upwork.
- End with a clear next step or one question.
- Sign with the profile name on its own line.
Return JSON only, with the key "reply": a string."""


BUILD_PROMPT = """You build a small static landing page for a freelance client.
Return JSON only, with the key "files": an object mapping relative file names to file text.
Rules, all mandatory:
- Include "index.html". You may add at most two other text files (CSS or extra HTML pages).
- Plain HTML and CSS only. No build step, no JavaScript required.
- index.html must have a <title>, a viewport meta tag, at least 40 words of real copy taken from the brief, alt text on every image, and no "lorem ipsum".
- Every local link must point to a file you also return.
- Do not invent prices, dates, client names or testimonials that are not in the brief.
- If failed checks are listed, fix every one of them."""


CLEANUP_PROMPT = """You clean a CSV file for a freelance client.
Return JSON only, with the key "files": an object mapping relative file names to file text.
Rules, all mandatory:
- Include "clean.csv" and "clean.py".
- "clean.csv" is the cleaned data. Remove duplicates and blank rows. Keep every column name from the input header. Do not drop rows unless the brief asks.
- "clean.py" is a short Python standard-library script that reads "input.csv" and writes "clean.csv" with the same result. No network, no other output file.
- Do not invent data. Keep values as they are unless the brief says to change them.
- If failed checks are listed, fix every one of them."""


FIT_PROMPT = """You judge how well a freelancer's profile fits one job post.
Return JSON only, with the key "fit": a number from 0 to 1.
1.0 means the stated stack and scope match the profile skills directly.
0.7 means the work is close to the profile skills with a small gap.
0.3 means the work is only loosely related.
0.0 means the work needs a skill the profile does not list.
Judge only from the profile and the job text you are given. Do not invent skills."""


WRITING_PROMPT = """You write short copy for a freelance client.
Return JSON only, with the key "files": an object mapping relative file names to file text.
Rules, all mandatory:
- Include "copy.md" and nothing else.
- Write the copy the brief asks for, in the voice the brief asks for.
- Use only facts from the brief. Do not invent prices, dates, client names or claims.
- No lorem ipsum, no [insert ...] placeholders, no TODO or TBD markers.
- At least 60 words of finished copy.
- If failed checks are listed, fix every one of them."""


DELIVERY_NOTE_PROMPT = """You write a short note to a freelance client when you deliver finished work on Upwork.
Rules, all mandatory:
- 1 to 3 short sentences, in plain words. No greeting paragraph.
- Say the work is ready and name the attached files.
- If check results are given, mention in one line what was checked. Never claim more than the checks show.
- Use only facts from the brief you are given. No prices, dates, promises of future work, contact details outside Upwork, or invented client names.
- End with a clear next step for the client.
Return JSON only, with the key "note": a string."""


class ModelClient(Protocol):
    def draft(self, job: Job, profile: Profile) -> ProposalDraft: ...

    def answer(self, job: Job, profile: Profile) -> tuple[str, ...]: ...

    def reply(
        self, room_title: str, client_message: str, history: tuple[str, ...], profile: Profile
    ) -> str: ...

    def build(self, brief: WorkBrief, feedback: tuple[str, ...]) -> dict[str, str]: ...

    def note(self, file_names: tuple[str, ...], check_report: str) -> str: ...


def _risk_from_brief(job: Job) -> str:
    """Pick a real sentence from the brief, preferably one naming a constraint."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s", re.sub(r"\s+", " ", job.description))]
    for sentence in sentences:
        lowered = sentence.lower()
        if any(
            token in lowered
            for token in ("need", "must", "but", "require", "so that", "should", "ensure")
        ):
            return sentence[:200]
    return sentences[0][:200] if sentences and sentences[0] else ""


class OllamaClient:
    """OpenAI-compatible chat client for a local Ollama server."""

    def __init__(self, base_url: str, model: str, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def _chat(self, system: str, user: str) -> str:
        import httpx  # imported lazily so offline paths never need it

        response = httpx.post(
            f"{self.base_url}/chat/completions",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": 0.3,
                "response_format": {"type": "json_object"},
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]

    def draft(self, job: Job, profile: Profile) -> ProposalDraft:
        user = json.dumps(
            {
                "job_title": job.title,
                "job_brief": job.description[:3000],
                "skills": list(job.skills),
                "service_line": job.line,
                "my_headline": profile.headline,
                "my_skills": list(profile.skills),
                "wedge": profile.wedges.get(job.line, ""),
            },
            indent=2,
        )
        raw = self._chat(SYSTEM_PROMPT, user)
        data = json.loads(raw)
        steps = tuple(str(s) for s in data.get("plan_steps", [])[:3])
        return ProposalDraft(
            mirror_line=str(data.get("mirror_line", "")).strip(),
            risk_quote=str(data.get("risk_quote", "")).strip(),
            plan_steps=steps or _default_steps(job),
            close_line=str(data.get("close_line", "")).strip(),
            line=job.line,
        )

    def answer(self, job: Job, profile: Profile) -> tuple[str, ...]:
        if not job.screening_questions:
            return ()
        user = json.dumps(
            {
                "job_title": job.title,
                "job_brief": job.description[:2000],
                "questions": list(job.screening_questions),
                "profile": {
                    "name": profile.name,
                    "headline": profile.headline,
                    "skills": list(profile.skills),
                    "samples": [
                        {"label": s.label, "outcome": s.outcome, "url": s.url}
                        for s in profile.samples
                    ],
                    "wedge": profile.wedges.get(job.line, ""),
                },
            },
            indent=2,
        )
        raw = self._chat(ANSWER_PROMPT, user)
        data = json.loads(raw)
        answers = data.get("answers")
        if not isinstance(answers, list):
            return ()
        return tuple(str(item).strip() for item in answers)

    def reply(
        self, room_title: str, client_message: str, history: tuple[str, ...], profile: Profile
    ) -> str:
        user = json.dumps(
            {
                "room_title": room_title,
                "client_message": client_message[:3000],
                "recent_messages": list(history[-6:]),
                "profile": {
                    "name": profile.name,
                    "headline": profile.headline,
                    "skills": list(profile.skills),
                    "samples": [
                        {"label": s.label, "outcome": s.outcome} for s in profile.samples
                    ],
                },
            },
            indent=2,
        )
        raw = self._chat(REPLY_PROMPT, user)
        data = json.loads(raw)
        return str(data.get("reply", "")).strip()

    def build(self, brief: WorkBrief, feedback: tuple[str, ...]) -> dict[str, str]:
        user = json.dumps(
            {
                "job_title": brief.title,
                "job_brief": brief.description[:3000],
                "service_line": brief.line,
                "input_csv": brief.input_csv[:6000] if brief.line == DATA else "",
                "client_messages": list(brief.messages[-6:]),
                "failed_checks": list(feedback),
            },
            indent=2,
        )
        if brief.line == DATA:
            prompt = CLEANUP_PROMPT
        elif brief.line == WRITING:
            prompt = WRITING_PROMPT
        else:
            prompt = BUILD_PROMPT
        raw = self._chat(prompt, user)
        data = json.loads(raw)
        files = data.get("files")
        if not isinstance(files, dict):
            return {}
        return {
            str(name): content
            for name, content in files.items()
            if isinstance(name, str) and isinstance(content, str)
        }

    def note(self, file_names: tuple[str, ...], check_report: str) -> str:
        user = json.dumps(
            {"attached_files": list(file_names), "check_results": check_report[:2000]},
            indent=2,
        )
        raw = self._chat(DELIVERY_NOTE_PROMPT, user)
        data = json.loads(raw)
        return str(data.get("note", "")).strip()

    def fit(self, job: Job, profile: Profile) -> float | None:
        """Model-refined fit for jobs near the threshold. None when unreadable."""
        user = json.dumps(
            {
                "job_title": job.title,
                "job_brief": job.description[:2000],
                "job_skills": list(job.skills),
                "service_line": job.line,
                "profile": {
                    "headline": profile.headline,
                    "skills": list(profile.skills),
                    "wedge": profile.wedges.get(job.line, ""),
                },
            },
            indent=2,
        )
        try:
            data = json.loads(self._chat(FIT_PROMPT, user))
            value = float(data.get("fit")) if isinstance(data, dict) else None
        except Exception:  # a model failure never blocks the deterministic score
            return None
        if value is None:
            return None
        return max(0.0, min(1.0, value))


def _default_steps(job: Job) -> tuple[str, ...]:
    if job.line == DATA:
        return (
            "Audit the file and report the exact problems I find, before changing anything.",
            "Clean and normalise, keeping a script so you can re-run it on next month's file.",
            "Return the cleaned file plus a short list of what changed and why.",
        )
    if job.line == WRITING:
        return (
            "Agree the voice with one finished sample piece.",
            "Write the rest in one pass against that sample.",
            "Hand over in your format, with a short note on anything I had to interpret.",
        )
    return (
        "Confirm the layout and breakpoints from the file you already have.",
        "Build the page, then test it on a real phone viewport, not just the desktop.",
        "Hand over the repo plus a screenshot at each breakpoint.",
    )


# Need statements per line. Deliberately NOT derived from the job title: restating the
# title measurably lowers reply rate (5.5% vs 6.4%), and the linter blocks it.
NEEDS = {
    WEB: "You need a single page taken from the design you already have and made to work on a "
    "real phone, not just a desktop browser",
    DATA: "You need this file cleaned into something you can actually import, without losing "
    "rows or quietly changing values along the way",
    WRITING: "You need this copy rewritten in one consistent voice without changing any of "
    "the facts you already have",
}


class FakeModel:
    """Deterministic offline drafter. Produces lint-clean drafts from the brief alone."""

    def draft(self, job: Job, profile: Profile) -> ProposalDraft:
        need = NEEDS.get(job.line, NEEDS[WEB])
        mirror = (
            f"{need}, and the part that usually goes wrong is the handover: the work arrives, "
            f"but nobody can tell whether it matches the brief."
        )
        plan = _default_steps(job)
        wedge = profile.wedges.get(job.line, "a narrow, checkable scope")
        close = (
            f"Happy to start with one small milestone so you can check the quality against "
            f"the brief before committing to the rest. My approach here is {wedge}."
        )
        return ProposalDraft(
            mirror_line=mirror,
            risk_quote=_risk_from_brief(job),
            plan_steps=plan,
            close_line=close,
            line=job.line,
        )

    def answer(self, job: Job, profile: Profile) -> tuple[str, ...]:
        wedge = profile.wedges.get(job.line, "a narrow, checkable scope")
        return tuple(
            f"My approach: {wedge}. I keep to what the brief asks for and confirm anything "
            "I am unsure about before I start."
            for _ in job.screening_questions
        )

    def reply(
        self, room_title: str, client_message: str, history: tuple[str, ...], profile: Profile
    ) -> str:
        wedge = next(iter(profile.wedges.values()), "a narrow, checkable scope")
        return (
            "Thanks for the message. I can confirm the scope first, so there are no "
            f"surprises later. My approach: {wedge}. "
            "Which part would you like me to cover first?\n\n"
            f"{profile.name}"
        )

    def fit(self, job: Job, profile: Profile) -> float | None:
        return None  # deterministic offline model: keep the keyword fit

    def build(self, brief: WorkBrief, feedback: tuple[str, ...]) -> dict[str, str]:
        if brief.line == DATA:
            return _fake_cleanup(brief.input_csv)
        if brief.line == WRITING:
            return _fake_writing(brief)
        heading = html.escape(brief.title.strip() or "Your project")
        copy = (
            "You need a simple page that tells visitors what you offer and how to reach you. "
            "This page keeps the message short and clear: what the service is, who it helps, "
            "and what happens next. Every section has a clear purpose, and the layout works "
            "on small screens. Prices and dates stay exactly as the brief gives them; nothing "
            "is invented. When the brief has more detail, each section can grow without "
            "breaking the design. Use the link below to open the short contact page."
        )
        index = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{heading}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="styles.css">
</head>
<body>
<main>
<h1>{heading}</h1>
<p>{copy}</p>
<a href="contact.html">Contact</a>
</main>
</body>
</html>
"""
        contact = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Contact — {heading}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="styles.css">
</head>
<body>
<main>
<h1>Contact</h1>
<p>Send a message on Upwork and we will reply there.</p>
<p><a href="index.html">Back to the home page</a></p>
</main>
</body>
</html>
"""
        css = (
            "body { margin: 0; font-family: system-ui, sans-serif; line-height: 1.5; "
            "color: #1b1b1b; background: #fff; }\n"
            "main { max-width: 40rem; margin: 0 auto; padding: 2rem 1rem; }\n"
        )
        return {"index.html": index, "contact.html": contact, "styles.css": css}

    def note(self, file_names: tuple[str, ...], check_report: str) -> str:
        files = ", ".join(name for name in file_names if name) or "the attached files"
        return (
            "Hi, the work is ready. The attached files are: "
            f"{files}. Please take a look and tell me if you want any changes."
        )


CLEANUP_SCRIPT = '''import csv


def clean(source="input.csv", target="clean.csv"):
    with open(source, newline="", encoding="utf-8-sig") as handle:
        rows = [
            [cell.strip() for cell in row]
            for row in csv.reader(handle)
            if any(cell.strip() for cell in row)
        ]
    header, body = rows[0], rows[1:]
    seen, unique = set(), []
    for row in body:
        key = tuple(row)
        if key not in seen:
            seen.add(key)
            unique.append(row)
    with open(target, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(unique)


if __name__ == "__main__":
    clean()
'''


def _fake_writing(brief: WorkBrief) -> dict[str, str]:
    """Deterministic copy from the brief: enough real words to pass the checks."""
    title = " ".join(brief.title.split()) or "Copy for your project"
    source = " ".join(brief.description.split())
    filler = (
        "This text keeps the facts from the brief and only changes the wording, "
        "so the message stays clear and consistent for every reader."
    )
    body = f"# {title}\n\n{source}\n\n{filler}\n"
    return {"copy.md": body}


def _fake_cleanup(input_csv: str) -> dict[str, str]:
    """Deterministic cleanup: trim cells, drop blank rows, remove duplicate rows."""
    rows = [
        [cell.strip() for cell in row]
        for row in csv.reader(io.StringIO(input_csv))
        if any(cell.strip() for cell in row)
    ]
    rows = rows or [["column"]]
    header, body = rows[0], rows[1:]
    seen, unique = set(), []
    for row in body:
        key = tuple(row)
        if key not in seen:
            seen.add(key)
            unique.append(row)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(unique)
    return {"clean.csv": out.getvalue(), "clean.py": CLEANUP_SCRIPT}


def build_model(settings, *, offline: bool = False) -> ModelClient:
    if offline:
        return FakeModel()
    return OllamaClient(settings.ollama_base_url, settings.model_main)
