#!/usr/bin/env python3
"""verify.py — Independently verify dynamic weird-machine output against source silhouettes and report telemetry."""
import argparse
import json
import os
from pathlib import Path
import numpy as np
from PIL import Image

FW, FH = 320, 240
ROW_BYTES = FW // 8
FRAME_BYTES = FH * ROW_BYTES


def load_bits(path: str) -> bytes:
    im = Image.open(path).convert("L").resize((FW, FH), Image.LANCZOS)
    return np.packbits((np.asarray(im) >= 128).astype(np.uint8), axis=1).tobytes()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--dyn-bin", required=True)
    ap.add_argument("--sil-dir", default="")
    ap.add_argument("--sil-bin", default="")
    args = ap.parse_args()

    rep = json.loads(Path(args.report).read_text(encoding="utf-8"))
    raw = Path(args.dyn_bin).read_bytes()
    n = rep["count"]
    s0 = rep["start_frame"]
    assert len(raw) == n * FRAME_BYTES, f"Size mismatch: {len(raw)} vs {n * FRAME_BYTES}"

    sil_blob = Path(args.sil_bin).read_bytes() if args.sil_bin else None
    pat = "s_{:04d}.png"
    if not sil_blob:
        if os.path.exists(os.path.join(args.sil_dir, f"s_{s0:04d}.png")):
            pat = "s_{:04d}.png"
        elif os.path.exists(os.path.join(args.sil_dir, f"f_{s0:04d}.png")):
            pat = "f_{:04d}.png"
        else:
            pat = "{:04d}.png"
    mismatches = 0
    for k in range(n):
        fid = s0 + k
        expected = sil_blob[fid * FRAME_BYTES:(fid + 1) * FRAME_BYTES] if sil_blob else load_bits(os.path.join(args.sil_dir, pat.format(fid)))
        actual = raw[k * FRAME_BYTES:(k + 1) * FRAME_BYTES]
        if expected != actual:
            mismatches += 1

    heals = rep["heal_events"]
    pids = sorted({e["pid"] for e in heals})
    slabs = [e["resolved_slab_va"] for e in heals]
    sb = rep["static_baseline"]
    print(f"Frames verified: {n} (exact={n - mismatches}, mismatches={mismatches})")
    print(f"AI heals: {len(heals)} | distinct PIDs: {len(pids)} | distinct slab VAs: {len(set(slabs))}")
    print(f"Static baseline: ok={sb['ok_frames']}/{sb['total_frames']} crashed={sb['crashed']} error={sb.get('crash_info', {}).get('error')}")
    assert mismatches == 0, f"Found {mismatches} mismatched frames!"
    assert sb["crashed"] is True, "Expected static baseline to fail on disruption!"
    print("VERIFY_PASS")


if __name__ == "__main__":
    main()
