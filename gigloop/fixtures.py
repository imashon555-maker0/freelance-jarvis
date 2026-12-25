"""The default profile: one wedge per line, and no proof samples yet.

Add `Sample` entries only when a real page exists (for example a GitHub Pages link).
Proposals then carry one proof link. With no samples, proposals go out without a link.
Never put example.com links here: the bot would show them to real clients.
"""

from __future__ import annotations

from .models import DATA, WEB, WRITING, Profile

DEFAULT_PROFILE = Profile(
    name="Your Name",
    headline="One-page sites from a Figma file, built and tested in 48 hours",
    skills=(
        "html",
        "css",
        "javascript",
        "responsive",
        "figma",
        "react",
        "csv",
        "spreadsheet",
        "data clean",
        "copywriting",
        "product description",
    ),
    samples=(),
    wedges={
        WEB: "one page, from your Figma file, tested at 360px as well as desktop",
        DATA: "a script you can re-run, not a one-off cleaned file",
        WRITING: "your existing facts kept, only the voice changed",
    },
)
