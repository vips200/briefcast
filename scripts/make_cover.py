"""Draw the podcast cover art: src/briefcast/static/cover.png (1400x1400).

Run once, only when the design changes:
    uv run --with pillow python scripts/make_cover.py

Pillow is loaded just for this run (--with), so it isn't a dependency of the
app. Apple Podcasts wants square art, 1400-3000 px, RGB PNG or JPEG.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SIZE = 1400
OUT = Path(__file__).resolve().parent.parent / "src" / "briefcast" / "static" / "cover.png"
FONT = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"  # ships with macOS

img = Image.new("RGB", (SIZE, SIZE))
draw = ImageDraw.Draw(img)

# Vertical gradient from deep navy to indigo.
for y in range(SIZE):
    t = y / SIZE
    draw.line([(0, y), (SIZE, y)], fill=(int(20 + 50 * t), int(24 + 14 * t), int(58 + 80 * t)))

# A waveform: rounded bars, tallest in the middle. Two colours for two hosts.
heights = [120, 220, 320, 440, 540, 440, 640, 440, 540, 440, 320, 220, 120]
bar, gap = 44, 30
left = (SIZE - len(heights) * bar - (len(heights) - 1) * gap) // 2
for i, h in enumerate(heights):
    x = left + i * (bar + gap)
    colour = (255, 184, 77) if i % 2 == 0 else (120, 220, 200)
    draw.rounded_rectangle([x, 520 - h // 2, x + bar, 520 + h // 2], radius=bar // 2, fill=colour)

# Title and tagline, centred.
for text, size, y, colour in [
    ("Briefcast", 190, 1050, (255, 255, 255)),
    ("your private audio briefings", 62, 1270, (201, 195, 240)),
]:
    font = ImageFont.truetype(FONT, size)
    width = draw.textlength(text, font=font)
    draw.text(((SIZE - width) / 2, y), text, font=font, fill=colour, anchor="lm")

OUT.parent.mkdir(parents=True, exist_ok=True)
img.save(OUT, optimize=True)
print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB)")
