"""The default profile: three samples (you said you have 3+), and one wedge per line.

Edit this file with your real details. The proposals are only as good as this is
specific — the agent assembles your material, it does not invent your voice.
"""

from __future__ import annotations

from .models import DATA, WEB, WRITING, Profile, Sample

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
    samples=(
        Sample(
            label="SaaS one-pager",
            url="https://example.com/work/saas-one-pager",
            outcome="Figma to shipped in 2 days, 98 Lighthouse performance",
        ),
        Sample(
            label="CSV cleanup script",
            url="https://example.com/work/csv-cleanup",
            outcome="4,200 rows deduped, re-runnable on next month's export",
        ),
        Sample(
            label="Product copy set",
            url="https://example.com/work/product-copy",
            outcome="40 descriptions rewritten in one voice, no claims added",
        ),
    ),
    wedges={
        WEB: "one page, from your Figma file, tested at 360px as well as desktop",
        DATA: "a script you can re-run, not a one-off cleaned file",
        WRITING: "your existing facts kept, only the voice changed",
    },
)
