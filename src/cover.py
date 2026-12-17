#!/usr/bin/env python3
"""cover.py — Generate a crisp 1920x1080 Bilibili cover from a rendered 4K frame."""
import argparse
import os
import subprocess
from PIL import Image, ImageDraw, ImageFont


def load_zh_bold(size: int):
    for p in [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ]:
        if os.path.exists(p):
            if "Hiragino" in p:
                return ImageFont.truetype(p, size, index=1)
            for idx in range(10):
                try:
                    f = ImageFont.truetype(p, size, index=idx)
                    if "Mono" not in " ".join(f.getname()) and "SC" in " ".join(f.getname()):
                        return f
                except Exception:
                    break
            return ImageFont.truetype(p, size, index=0)
    raise FileNotFoundError("CJK bold font not found")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True)
    ap.add_argument("--frame", type=int, default=3608)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    tmp = "/tmp/_dwm_cover_raw.png"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", args.video,
         "-vf", f"select=eq(n\\,{args.frame})", "-frames:v", "1", tmp],
        stdin=subprocess.DEVNULL, check=True,
    )
    im = Image.open(tmp).convert("RGB").resize((1920, 1080), Image.LANCZOS)
    d = ImageDraw.Draw(im)

    # Clean dark mask over bottom footer area + crisp phone-readable cover callout
    d.rectangle([0, 1020, 1920, 1080], fill=(10, 11, 14))
    d.rectangle([30, 855, 1170, 1058], fill=(12, 14, 19), outline=(255, 174, 66), width=5)
    f_big = load_zh_bold(76)
    f_sub = load_zh_bold(42)
    d.text((58, 874), "动态怪异机器 · AI 在环自愈", font=f_big, fill=(255, 174, 66))
    d.text((62, 976), "静态脚本遇 ASLR 失效  vs  大模型读取内存重写指针链", font=f_sub, fill=(242, 244, 248))

    im.save(args.out, quality=93)
    print(f"[cover] saved {args.out}")


if __name__ == "__main__":
    main()
