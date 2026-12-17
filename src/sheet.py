#!/usr/bin/env python3
"""sheet.py — 3x3 contact sheet of evenly spaced frames from an mp4."""
import subprocess
import sys
from PIL import Image

src, out = sys.argv[1], sys.argv[2]
n = int(subprocess.run(
    ["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
     "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", src],
    capture_output=True, text=True, check=True,
).stdout.strip())
tiles = []
for i in range(9):
    k = int((i + 0.5) * n / 9)
    p = f"/tmp/_dwm_sheet_{i}.png"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-vf", f"select=eq(n\\,{k})", "-frames:v", "1", p],
        stdin=subprocess.DEVNULL, check=True,
    )
    tiles.append(Image.open(p).convert("RGB").resize((1280, 720), Image.LANCZOS))
sheet = Image.new("RGB", (3840, 2160))
for i, t in enumerate(tiles):
    sheet.paste(t, ((i % 3) * 1280, (i // 3) * 720))
sheet.save(out, quality=84, optimize=True)
print(f"[sheet] saved {out} ({n} frames)")
