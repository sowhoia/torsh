"""Turn Textual's SVG frames into trimmed PNGs and an animated demo GIF.

qlmanage renders each SVG onto a padded square canvas, so every frame is
auto-cropped to its content first. Run after make_screenshots.py:

    .venv/bin/python scripts/render_assets.py            # PNGs + demo GIF
    .venv/bin/python scripts/render_assets.py --png-only # skip the GIF
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent
for _entry in (str(SCRIPTS_DIR), str(ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

ASSETS = ROOT / "docs" / "assets"
RENDER_SCALE = 2400  # qlmanage max side; generous, crops happen later
GIF_WIDTH = 1160  # README displays ~830px; this keeps text legible when scaled
PAD = 24  # breathing room around the cropped window, px


def render_svg(svg: Path, out_dir: Path) -> Image.Image:
    subprocess.run(
        ["qlmanage", "-t", "-s", str(RENDER_SCALE), "-o", str(out_dir), str(svg)],
        check=True,
        capture_output=True,
    )
    with Image.open(out_dir / f"{svg.name}.png") as im:
        return im.copy()


def crop_content(img: Image.Image, background: tuple[int, int, int] = (255, 255, 255)) -> Image.Image:
    """Trim the padded canvas down to the terminal window plus a small margin."""
    rgb = Image.new("RGB", img.size, background)
    rgb.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
    bg = Image.new("RGB", rgb.size, background)
    diff = ImageChops.difference(rgb, bg)
    bbox = diff.point(lambda px: 255 if px > 2 else 0).getbbox()
    if bbox:
        rgb = rgb.crop(bbox)
    return rgb


def shoot(svg_text: str, tmp: Path, index: int) -> Image.Image:
    """Render one exported SVG string to a cropped, rounded image."""
    svg_file = tmp / f"frame-{index}.svg"
    svg_file.write_text(svg_text, encoding="utf-8")
    return rounded(pad_to(crop_content(render_svg(svg_file, tmp))))


def pad_to(
    img: Image.Image,
    pad: int = PAD,
    color: tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    out = Image.new("RGB", (img.width + 2 * pad, img.height + 2 * pad), color)
    out.paste(img, (pad, pad))
    return out


def rounded(img: Image.Image, radius: int = 28) -> Image.Image:
    """Round the window's corners so it sits nicely on any README background."""
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def png_assets(svgs: list[Path]) -> dict[str, Image.Image]:
    done: dict[str, Image.Image] = {}
    with tempfile.TemporaryDirectory() as tmp:
        for svg in svgs:
            img = rounded(pad_to(crop_content(render_svg(svg, Path(tmp)))))
            out = ASSETS / f"{svg.stem}.png"
            img.save(out)
            print(f"{out.name}: {img.width}x{img.height}, {out.stat().st_size // 1024} KiB")
            done[svg.stem] = img
    return done


def _on_canvas(img: Image.Image, width: int, height: int) -> Image.Image:
    canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    canvas.paste(img, ((width - img.width) // 2, (height - img.height) // 2), img)
    return canvas


def demo_gif(frames: list[Image.Image], durations: list[int]) -> None:
    if len(frames) != len(durations):
        raise ValueError(f"frame count ({len(frames)}) != duration count ({len(durations)})")
    scaled = [
        img.resize((GIF_WIDTH, round(img.height * (GIF_WIDTH / img.width))), Image.Resampling.LANCZOS)
        for img in frames
    ]
    sizes = {(img.width, img.height) for img in scaled}
    if len(sizes) > 1:  # pad every frame to the largest canvas
        width = max(w for w, _ in sizes)
        height = max(h for _, h in sizes)
        scaled = [_on_canvas(img, width, height) for img in scaled]
    out = ASSETS / "tui-demo.gif"
    scaled[0].save(
        out,
        save_all=True,
        append_images=scaled[1:],
        loop=0,
        duration=durations,
        optimize=True,
    )
    print(f"{out.name}: {out.stat().st_size // 1024} KiB")


async def _shoot_demo_frames() -> list[Image.Image]:
    from make_screenshots import HEIGHT, SESSION, WIDTH, FakeClient, sparkline_wave
    from textual.widgets import Input

    from torsh import config as config_mod
    from torsh.tui.app import TorshApp

    cfg = config_mod.load()
    cfg.ui.show_details = True
    cfg.ui.sort = "id"
    app = TorshApp(cfg)
    app.client = FakeClient()  # type: ignore[assignment]
    app._down_hist = deque(
        sparkline_wave(SESSION["down_rate"], SESSION["down_rate"] * 0.2, seed=1),
        maxlen=60,
    )
    app._up_hist = deque(
        sparkline_wave(SESSION["up_rate"], SESSION["up_rate"] * 0.25, seed=2),
        maxlen=60,
    )

    frames: list[Image.Image] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        async with app.run_test(size=(WIDTH, HEIGHT)) as pilot:
            for _ in range(6):
                await app.refresh_data()
                await asyncio.sleep(0)
            await pilot.pause()
            frames.append(shoot(app.export_screenshot(title="torsh"), tmp_path, 0))
            # Set the filter value directly: pilot char presses can be delivered
            # twice to the Input in headless mode.
            app.action_focus_filter()
            finput = app.query_one("#filter-input", Input)
            for idx, text in enumerate(("u", "ub", "ubunt"), start=1):
                finput.value = text
                await pilot.pause()
                frames.append(shoot(app.export_screenshot(title="torsh"), tmp_path, idx))
            finput.value = ""
            app.action_clear_ui()
            await pilot.pause()
            frames.append(shoot(app.export_screenshot(title="torsh"), tmp_path, 4))
            await pilot.press("ctrl+p")
            await pilot.pause()
            frames.append(shoot(app.export_screenshot(title="torsh"), tmp_path, 5))
    return frames


def main() -> None:
    svgs = sorted(ASSETS.glob("*.svg"))
    if not svgs:
        sys.exit("no SVGs in docs/assets — run make_screenshots.py first")
    png_assets(svgs)
    if "--png-only" in sys.argv:
        return

    with tempfile.TemporaryDirectory() as home:
        os.environ.update(
            TORSH_CONFIG_DIR=f"{home}/config",
            TORSH_STATE_DIR=f"{home}/state",
            TORSH_CACHE_DIR=f"{home}/cache",
        )
        frames = asyncio.run(_shoot_demo_frames())
        demo_gif(frames, durations=[1400, 500, 500, 900, 700, 1400])


if __name__ == "__main__":
    main()
