#!/usr/bin/env python3
"""mux.py — Two-pass -14 LUFS loudnorm audio mux (+ optional 1080p <=18MB preview)."""
import json
import subprocess
import sys

v, aud, f0, out = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
tg = "--tg" in sys.argv
dur = float(subprocess.run(
    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", v],
    capture_output=True, text=True, check=True,
).stdout.strip())
af = f"atrim=start={f0 / 30.0}:duration={dur},asetpts=PTS-STARTPTS"
r = subprocess.run(
    ["ffmpeg", "-nostdin", "-hide_banner", "-i", aud, "-af", af + ",loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
    stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
)
m = json.loads(r.stderr[r.stderr.rindex("{"):r.stderr.rindex("}") + 1])
ln = (
    f"loudnorm=I=-14:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
    f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true"
)
vc = ["-c:v", "copy"] if not tg else [
    "-vf", "scale=1920:1080:flags=lanczos", "-c:v", "libx264", "-preset", "slow", "-crf", "23",
    "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
    "-color_trc", "bt709", "-color_range", "tv",
]
subprocess.run([
    "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", v, "-i", aud,
    "-filter_complex", f"[1:a]{af},{ln},aresample=48000[a]",
    "-map", "0:v", "-map", "[a]", *vc, "-c:a", "aac", "-b:a", "192k",
    "-shortest", "-movflags", "+faststart", out,
], stdin=subprocess.DEVNULL, check=True)
r2 = subprocess.run(
    ["ffmpeg", "-nostdin", "-hide_banner", "-i", out, "-map", "0:a", "-af", "ebur128=peak=true", "-f", "null", "-"],
    stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
)
print(r2.stderr[r2.stderr.rindex("Integrated loudness"):][:240])
