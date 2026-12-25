"""Evals.

Deterministic checks first (free, reproducible), model/human judgement only for what code
cannot decide. One rubric per dimension — a single prompt grading everything at once
tells you nothing when it fails. Every escaped bug becomes a case here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .gates import check_data_cleanup, check_landing_page
from .jobsources import Fixtures
from .models import DATA, WEB, WRITING, Profile
from .proposal import lint
from .scoring import client_score, freshness_score

WORD_RE = re.compile(r"[A-Za-z0-9']+")


@dataclass
class Case:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class Suite:
    name: str
    cases: list[Case] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(case.passed for case in self.cases)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.cases.append(Case(name, ok, detail))

    def report(self) -> str:
        head = f"[{'PASS' if self.passed else 'FAIL'}] {self.name}"
        lines = [head]
        for case in self.cases:
            mark = "ok  " if case.passed else "FAIL"
            detail = ""
            # A multi-line gate report on a passing case reads like a failure.
            if case.detail and (not case.passed or "\n" not in case.detail):
                detail = f" — {case.detail}"
            lines.append(f"  {mark} {case.name}{detail}")
        return "\n".join(lines)


def eval_rubric() -> Suite:
    """The measured mappings must not drift."""
    suite = Suite("scoring rubric")
    cases = [
        (client_score(8), 1.0, "5-19 hires is the sweet spot"),
        (client_score(2), 0.7, "1-4 hires"),
        (client_score(30), 0.5, "20+ hires (agencies)"),
        (client_score(0), 0.1, "no hires is near-useless"),
        (freshness_score(2), 1.0, "under 5 min"),
        (freshness_score(10), 0.8, "5-15 min rebound window"),
        (freshness_score(45), 0.5, "15-60 min"),
        (freshness_score(180), 0.2, "over an hour"),
    ]
    for actual, expected, label in cases:
        suite.add(label, abs(actual - expected) < 1e-9, f"got {actual}")
    return suite


def eval_proposal_rules() -> Suite:
    """A draft must obey the evidence-derived rules, and the linter must catch breaches."""
    suite = Suite("proposal rules")
    job = Fixtures().fetch(1)[0]

    good = (
        "You need a single Figma page built as a responsive site, and the risk is the "
        "overlapping elements your designer used, which break on real phones. "
        "The tricky part is not the desktop view, it is 360px. "
        "I built a one-page site from a Figma file for a small studio last month and shipped "
        "it with breakpoint screenshots so the client could check each one: "
        "https://example.com/work/figma-page "
        "How I'd approach it: 1. Confirm the breakpoints from your file. "
        "2. Build and test on a real phone viewport. "
        "3. Hand over the repo with screenshots at each breakpoint. "
        "Happy to build the first section as a milestone so you can check quality first."
    )
    suite.add("a well-formed draft passes", not lint(good, job), "; ".join(lint(good, job)))

    without_link = good.replace("https://example.com/work/figma-page ", "")
    suite.add(
        "allows no link when the profile has no samples",
        not lint(without_link, job, require_link=False),
        "; ".join(lint(without_link, job, require_link=False)),
    )

    bad_cases = {
        "catches a greeting opener": "Hi there, " + good,
        "catches a question": good + " Should we start?",
        "catches a second link": good + " https://example.com/second",
        "catches a restated title": job.title + ". " + good,
        "catches a too-short draft": "You need a page built. https://example.com/x",
    }
    for label, text in bad_cases.items():
        suite.add(label, bool(lint(text, job)))

    return suite


def eval_gates(tmp: Path) -> Suite:
    """Deterministic delivery gates must accept good work and reject placeholder work."""
    suite = Suite("delivery gates")

    good_dir = tmp / "good_site"
    good_dir.mkdir(parents=True, exist_ok=True)
    (good_dir / "index.html").write_text(
        """<!doctype html><html><head><title>Acme</title>
        <meta name="viewport" content="width=device-width, initial-scale=1"></head>
        <body><h1>Acme sells widgets for small teams</h1>
        <p>We build the thing that does the work you keep postponing, on time and without fuss.
        Trusted by forty small teams across three countries since twenty twenty one. Every
        order ships within two working days, and every widget is tested before it leaves the
        workshop floor. If something goes wrong you get a person on the phone, not a form.
        Book a call and we will tell you honestly whether a widget is the right answer.</p>
        <img src="hero.png" alt="Product photo">
        <a href="contact.html">Contact</a></body></html>""",
        encoding="utf-8",
    )
    (good_dir / "contact.html").write_text("<html><body>Contact</body></html>", encoding="utf-8")
    (good_dir / "hero.png").write_bytes(b"\x89PNG\r\n")
    suite.add("accepts a complete page", check_landing_page(good_dir).ok,
              check_landing_page(good_dir).report())

    bad_dir = tmp / "bad_site"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "index.html").write_text(
        '<html><body><h1>Lorem ipsum dolor sit amet</h1><img src="x.png"><a href="gone.html">x</a>'
        "</body></html>",
        encoding="utf-8",
    )
    result = check_landing_page(bad_dir)
    suite.add("rejects a placeholder page", not result.ok, result.report())
    suite.add(
        "reports the specific failures",
        any("lorem" in c.name for c in result.failures())
        and any("alt" in c.name for c in result.failures()),
    )

    in_csv = tmp / "in.csv"
    out_csv = tmp / "out.csv"
    script = tmp / "clean.py"
    in_csv.write_text("name,email\nA,a@x.com\nB,b@x.com\nA,a@x.com\n", encoding="utf-8")
    out_csv.write_text("name,email\nA,a@x.com\nB,b@x.com\n", encoding="utf-8")
    script.write_text("open('out.csv','w').write('x')\n", encoding="utf-8")
    suite.add(
        "accepts a reconciled csv",
        check_data_cleanup(in_csv, out_csv, script, required_columns=("name", "email")).ok,
    )
    dup_out = tmp / "dup.csv"
    dup_out.write_text("name,email\nA,a@x.com\nA,a@x.com\n", encoding="utf-8")
    dup_result = check_data_cleanup(in_csv, dup_out, script, required_columns=("name",))
    suite.add(
        "rejects duplicate rows",
        any("duplicate" in check.name for check in dup_result.failures()),
        dup_result.report(),
    )

    missing = check_data_cleanup(tmp / "none.csv", tmp / "none2.csv", tmp / "none.py")
    suite.add("reports missing artefacts", len(missing.failures()) == 3)
    return suite


def eval_profiles(profile: Profile) -> Suite:
    suite = Suite("profile readiness")
    suite.add("has skills", bool(profile.skills), f"{len(profile.skills)} skills")
    samples_ok = all(
        sample.label and sample.url.startswith(("http://", "https://"))
        for sample in profile.samples
    )
    suite.add(
        "proof samples, when added, are real links",
        samples_ok,
        f"{len(profile.samples)} samples"
        + ("" if profile.samples else " (optional; proposals go out without a proof link)"),
    )
    suite.add(
        "every wedge is filled",
        all(line in profile.wedges and profile.wedges[line] for line in (WEB, DATA, WRITING)),
        "missing wedge for a service line",
    )
    return suite


def run_all(profile: Profile, tmp: Path) -> list[Suite]:
    return [
        eval_rubric(),
        eval_proposal_rules(),
        eval_gates(tmp),
        eval_profiles(profile),
    ]


def main() -> int:
    import tempfile

    from .fixtures import DEFAULT_PROFILE

    with tempfile.TemporaryDirectory() as tmp:
        suites = run_all(DEFAULT_PROFILE, Path(tmp))
    failed = [s for s in suites if not s.passed]
    for suite in suites:
        print(suite.report())
        print()
    print(f"{len(suites) - len(failed)}/{len(suites)} suites passed")
    return 0 if not failed else 1
