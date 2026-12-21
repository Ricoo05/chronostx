"""Record both demos as a GIF of about one minute. Run: uv run --with pillow==13.0.0 python -m demos.record_demo

The text is the demos' real output from this run. Only the pace is changed, so that a person can read along.
Pillow is needed only here, so it is not one of the project's dependencies.
"""

import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

COLUMNS, ROWS, FONT_SIZE = 112, 30, 15
TARGET_SECONDS = 60
FONTS = ("C:/Windows/Fonts/consola.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
BACKGROUND, TEXT = "#0d1117", "#c9d1d9"
COLOURS = {  # the first match decides a line's colour
    "$ ": "#ffffff",
    "=== ": "#58a6ff",
    "  -> BLOCKED": "#ff7b72",
    "  -> REJECTED": "#ff7b72",
    "  -> ": "#7ee787",
    "     ": "#8b949e",
    "DEMO PASSED": "#7ee787",
}
OUTPUT = Path(__file__).parent.parent / "docs" / "demo.gif"


def run_demos() -> list[str]:
    lines = []
    for name in ("demo_refund_smurfing", "demo_secret_exfil"):
        result = subprocess.run([sys.executable, "-m", f"demos.{name}"], capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit(f"{name} failed, nothing recorded:\n{result.stdout}{result.stderr}")
        lines += [f"$ python -m demos.{name}", *result.stdout.splitlines(), ""]
    return [part for line in lines for part in wrap(line)]


def wrap(line: str) -> list[str]:
    return [line[i : i + COLUMNS] for i in range(0, len(line), COLUMNS)] or [""]


def weight(line: str) -> float:
    """How long to stay on a line, relative to the others. Verdicts and headings deserve more time."""
    if line.startswith(("===", "  -> BLOCKED", "DEMO PASSED")):
        return 3.0
    return 1.0 if line else 0.1


def draw(lines: list[str], font: ImageFont.FreeTypeFont) -> Image.Image:
    cell_width, cell_height = font.getlength("M"), FONT_SIZE + 5
    image = Image.new("RGB", (int(cell_width * COLUMNS) + 24, cell_height * ROWS + 24), BACKGROUND)
    canvas = ImageDraw.Draw(image)
    for row, line in enumerate(lines[-ROWS:]):
        colour = next((c for start, c in COLOURS.items() if line.startswith(start)), TEXT)
        canvas.text((12, 12 + row * cell_height), line, font=font, fill=colour)
    return image.quantize(16)


def main() -> None:
    font = ImageFont.truetype(next(f for f in FONTS if Path(f).exists()), FONT_SIZE)
    lines = run_demos()
    frames = [draw(lines[: i + 1], font) for i in range(len(lines))]
    scale = TARGET_SECONDS * 1000 / sum(map(weight, lines))
    # GIF durations are stored in hundredths of a second.
    durations = [max(20, round(weight(line) * scale / 10) * 10) for line in lines]
    frames[0].save(OUTPUT, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)
    size_kb = OUTPUT.stat().st_size // 1024
    print(f"{OUTPUT.name}: {len(lines)} lines, {sum(durations) / 1000:.0f} s, {size_kb} KB")


if __name__ == "__main__":
    main()
