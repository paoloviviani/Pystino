#!/usr/bin/env python3
"""Check docs/assets/moved-sections.js against a built documentation site.

Every old page it names must still exist (a short page that says where the text
went), no old id may still be a heading there (the entry would never be used),
and every target page and heading must exist. The page "index" is the site root.

Usage: docs-check-moved.py <site dir>   (the output of `mkdocs build`)
"""

import json
import re
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "docs/assets/moved-sections.js"


def load_map() -> dict[str, dict[str, str]]:
    match = re.search(r"const MOVED_SECTIONS = (\{.*?\});\n", SOURCE.read_text(), re.S)
    if not match:
        sys.exit(f"{SOURCE}: MOVED_SECTIONS not found")
    text = re.sub(r"^\s*//.*$", "", match[1], flags=re.M)
    text = re.sub(r"^(\s*)([A-Za-z_*][\w-]*):", r'\1"\2":', text, flags=re.M)
    return json.loads(re.sub(r",(\s*\})", r"\1", text))


def main() -> None:
    site = Path(sys.argv[1])
    cache: dict[str, set[str] | None] = {}

    def ids(page: str) -> set[str] | None:
        if page not in cache:
            file = site / ("" if page == "index" else page) / "index.html"
            cache[page] = (
                set(re.findall(r'\sid="([^"]+)"', file.read_text())) if file.is_file() else None
            )
        return cache[page]

    problems = []
    count = 0
    for page, sections in load_map().items():
        here = ids(page)
        if here is None:
            problems.append(
                f"{page}: the old page is gone; keep a short page that says where it went"
            )
            continue
        for old, target in sections.items():
            count += 1
            if old in here:
                problems.append(f"{page}#{old}: still a heading there, so the entry is never used")
            new_page, _, new_id = target.partition("#")
            there = ids(new_page.rstrip("/"))
            if there is None:
                problems.append(f"{page}#{old}: no page {new_page}")
            elif new_id and new_id not in there:
                problems.append(f"{page}#{old}: no heading {target}")
    if problems:
        sys.exit("\n".join(problems))
    print(f"{count} moved sections, every target exists")


if __name__ == "__main__":
    main()
