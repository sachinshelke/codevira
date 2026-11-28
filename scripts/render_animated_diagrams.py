#!/usr/bin/env python3
"""Render website/assets/src/animated-diagrams.html into animated WebP + still PNG.

Maintainer-only tool (not shipped, no new package dependency): needs Google
Chrome and Pillow with WebP support in the Python that runs it.

    python3 scripts/render_animated_diagrams.py            # both scenes
    python3 scripts/render_animated_diagrams.py routing    # one scene

Each frame is a pure function of time in the HTML, so frames are exact. Frames
are captured 10 per screenshot (stacked vertically), at 1.25x and 10 fps (each
file must stay under the repo's 500 KB pre-commit limit), then sliced.
Outputs (website/assets/):  <name>.webp (animated, loops)  and  <name>.png
(still frame, palette-quantised) for places that cannot animate (PyPI).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "website" / "assets" / "src" / "animated-diagrams.html"
OUT = ROOT / "website" / "assets"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
W, H, SCALE = 900, 540, 1.25
FPS = 10
BATCH = 10

# name -> (scene id, loop seconds, time of the still frame)
SCENES = {
    "daemon-routing": ("routing", 8.0, 2.95),
    "worktrees": ("worktrees", 10.0, 6.9),
}


def capture(scene: str, t0: float, n: int, dt: float, work: Path) -> list[Image.Image]:
    shot = work / f"{scene}-{t0:.3f}.png"
    url = f"file://{SRC}?scene={scene}&t0={t0}&n={n}&dt={dt}"
    subprocess.run(
        [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            f"--force-device-scale-factor={SCALE}",
            f"--window-size={W},{H * n}",
            f"--user-data-dir={work / 'profile'}",
            "--allow-file-access-from-files",
            "--virtual-time-budget=2000",
            f"--screenshot={shot}",
            url,
        ],
        check=True,
        capture_output=True,
    )
    img = Image.open(shot).convert("RGB")
    fw, fh = int(W * SCALE), int(H * SCALE)
    return [img.crop((0, k * fh, fw, (k + 1) * fh)) for k in range(n)]


def render(name: str) -> None:
    scene, loop_s, still_t = SCENES[name]
    total = round(loop_s * FPS)
    dt = 1.0 / FPS
    frames: list[Image.Image] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for start in range(0, total, BATCH):
            n = min(BATCH, total - start)
            frames += capture(scene, start * dt, n, dt, work)
        still = capture(scene, still_t, 1, dt, work)[0]
    webp = OUT / f"{name}.webp"
    frames[0].save(
        webp,
        save_all=True,
        append_images=frames[1:],
        duration=round(1000 / FPS),
        loop=0,
        quality=76,
        method=6,
        minimize_size=True,
    )
    png = OUT / f"{name}.png"
    still.quantize(colors=256, method=Image.Quantize.MEDIANCUT).save(png, optimize=True)
    print(
        f"{name}: {len(frames)} frames -> {webp.name} {webp.stat().st_size // 1024} KB, "
        f"{png.name} {png.stat().st_size // 1024} KB"
    )


if __name__ == "__main__":
    for name in sys.argv[1:] or SCENES:
        render(
            name
            if name in SCENES
            else next(k for k, v in SCENES.items() if v[0] == name)
        )
