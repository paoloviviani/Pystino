"""Turn the PNGs of the last ``shoot.mjs`` run into the WebP files under ``docs/``.

uv run --with pillow python scripts/docs-screenshots/finish.py
"""

import os
from pathlib import Path

from PIL import Image

DOCS = Path(__file__).resolve().parents[2] / "docs"
OUT = Path(os.environ.get("SHOTS_OUT", "/var/tmp/pystino-shots"))  # noqa: S108

for source in sorted(OUT.glob("*.png")):
    folder = DOCS if source.stem.startswith("screenshot") else DOCS / "screenshots"
    target = folder / f"{source.stem}.webp"
    with Image.open(source) as image:
        image.convert("RGB").save(target, "WEBP", quality=82, method=6)
    print(f"{target.relative_to(DOCS.parent)}  {target.stat().st_size // 1024} KB")
