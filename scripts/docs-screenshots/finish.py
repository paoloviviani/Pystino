"""Turn the PNGs of ``shoot.mjs`` into the WebP files under ``docs/``.

uv run --with pillow python scripts/docs-screenshots/finish.py [SHOTS_OUT]
"""

import sys
from pathlib import Path

from PIL import Image

DOCS = Path(__file__).resolve().parents[2] / "docs"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/var/tmp/pystino-shots")  # noqa: S108

for source in sorted(OUT.glob("*.png")):
    folder = DOCS if source.stem.startswith("screenshot") else DOCS / "screenshots"
    target = folder / f"{source.stem}.webp"
    with Image.open(source) as image:
        image.convert("RGB").save(target, "WEBP", quality=82, method=6)
    print(f"{target.relative_to(DOCS.parent)}  {target.stat().st_size // 1024} KB")
