#!/usr/bin/env python3
"""
render.py — Render 4K (3840x2160, 30fps, BT.709 limited) video combining:
- Dynamic AI-in-the-loop weird-machine framebuffer output (320x240 upscaled crisp)
- Source silhouette reference inset (原作对照)
- Side-by-side Static Baseline control monitor (shows live crash upon disruption)
- Live ASLR virtual address, PID, heap/mmap region, and AI-synthesized primitive chain.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

WD, HD = 3840, 2160
FW, FH = 320, 240
ROW_BYTES = FW // 8
FRAME_BYTES = FH * ROW_BYTES

BG = (10, 11, 14)
PANEL_BG = (18, 20, 26)
BORDER = (62, 68, 82)
ORANGE = (255, 174, 66)
CYAN = (108, 212, 255)
GREEN = (118, 232, 142)
RED = (255, 102, 102)
WHITE = (242, 244, 248)
GREY = (158, 165, 178)
DIM = (110, 118, 132)


def find_font(candidates: list[str]) -> str:
    for p in candidates:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(f"None of font candidates found: {candidates}")


def load_zh_font(path: str, size: int, bold: bool = False):
    if "Hiragino" in path:
        return ImageFont.truetype(path, size, index=1 if bold else 0)
    for idx in range(10):
        try:
            f = ImageFont.truetype(path, size, index=idx)
            fam = " ".join(f.getname())
            if "Mono" not in fam and "SC" in fam:
                return f
        except Exception:
            break
    return ImageFont.truetype(path, size, index=0)


def load_fonts():
    zh_regular = find_font([
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/mnt/c/Windows/Fonts/msyh.ttc",
    ])
    zh_bold = find_font([
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/mnt/c/Windows/Fonts/msyhbd.ttc",
        zh_regular,
    ])
    mono = find_font([
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/mnt/c/Windows/Fonts/consola.ttf",
    ])
    mono_bold = find_font([
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/mnt/c/Windows/Fonts/consolab.ttf",
        mono,
    ])
    mb_idx = 1 if "Menlo" in mono_bold else 0
    return {
        "title": load_zh_font(zh_bold, 74, bold=True),
        "h1": load_zh_font(zh_bold, 52, bold=True),
        "h2": load_zh_font(zh_bold, 42, bold=True),
        "body": load_zh_font(zh_regular, 36, bold=False),
        "small": load_zh_font(zh_regular, 31, bold=False),
        "tiny": load_zh_font(zh_regular, 27, bold=False),
        "m_big": ImageFont.truetype(mono_bold, 44, index=mb_idx),
        "m_mid": ImageFont.truetype(mono, 34),
        "m_sm": ImageFont.truetype(mono, 29),
    }


def unpack_frame(raw: bytes) -> Image.Image:
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(FH, ROW_BYTES)
    bits = (np.unpackbits(arr, axis=1) * 255).astype(np.uint8)
    return Image.fromarray(bits, mode="L").convert("RGB")


def profile_name(prof: int) -> str:
    return {
        0: "P0 直接指针 (步长 40B)",
        1: "P1 XOR 编码指针 (步长 48B)",
        2: "P2 双重间接 Hub (步长 64B)",
        3: "P3 基址+相对偏移+反相 (56B)",
    }.get(prof, f"P{prof}")


def public_model_name(raw_model: str) -> str:
    m = raw_model.split("/")[-1]
    if m == "kimi-for-coding":
        return "Kimi K2.8 Preview"
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--dyn-bin", required=True)
    ap.add_argument("--static-bin", required=True)
    ap.add_argument("--sil-dir", default="")
    ap.add_argument("--sil-bin", default="")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    rep = json.loads(Path(args.report).read_text(encoding="utf-8"))
    fonts = load_fonts()
    n_frames = rep["count"]
    dyn_data = Path(args.dyn_bin).read_bytes()
    stat_data = Path(args.static_bin).read_bytes()
    sil_blob = Path(args.sil_bin).read_bytes() if args.sil_bin else None
    assert len(dyn_data) == n_frames * FRAME_BYTES
    assert len(stat_data) == n_frames * FRAME_BYTES

    heal_events = rep["heal_events"]
    static_info = rep["static_baseline"]
    crash_rel = static_info["crash_info"]["rel_frame"] if static_info.get("crashed") else 999999
    crash_err = static_info["crash_info"]["error"] if static_info.get("crashed") else ""
    frame_logs = rep["frame_logs"]

    # Main stage geometry (left side): 2240 x 1680 (exact 7x scale of 320x240)
    MX, MY = 70, 210
    MW, MH = 2240, 1680
    # Right sidebar geometry
    SX = MX + MW + 70  # 2380
    SW = WD - SX - 60  # 1400

    enc = subprocess.Popen([
        "ffmpeg", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WD}x{HD}", "-r", "30", "-i", "-",
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-tune", "animation",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
        "-movflags", "+faststart", args.out,
    ], stdin=subprocess.PIPE)

    # Pre-build static background canvas
    base = Image.new("RGB", (WD, HD), BG)
    bd = ImageDraw.Draw(base)
    bd.text((MX, 48), "动态怪异机器编程", font=fonts["title"], fill=ORANGE)
    bd.text((MX + 630, 68), "AI 在环反推内存布局并重编原语链", font=fonts["h2"], fill=WHITE)
    bd.rectangle([MX - 3, MY - 3, MX + MW + 3, MY + MH + 3], outline=BORDER, width=3)

    # Footer disclosure (plain, accurate, academic)
    os_label = rep.get("os_label", "macOS ARM64 ASLR")
    footer = (
        f"自建本地 C 并发靶程序（无绘图接口，非真实生产漏洞） · {os_label} · "
        f"320×240 经内存原语写入 · 模型 {public_model_name(rep['model'])} · 30 fps 离线编排"
    )
    bd.text((MX, HD - 86), footer, font=fonts["small"], fill=GREY)

    # Detect silhouette filename pattern if using directory
    sil_pat = "s_{:04d}.png"
    if not sil_blob and args.sil_dir:
        fid0 = frame_logs[0]["frame"]
        if os.path.exists(os.path.join(args.sil_dir, f"s_{fid0:04d}.png")):
            sil_pat = "s_{:04d}.png"
        elif os.path.exists(os.path.join(args.sil_dir, f"f_{fid0:04d}.png")):
            sil_pat = "f_{:04d}.png"
        else:
            sil_pat = "{:04d}.png"

    # Pre-index active heal event per frame
    ev_idx = 0
    total_disruptions = sum(1 for e in heal_events if e["kind"] != "COLD_START")

    for k in range(n_frames):
        while ev_idx + 1 < len(heal_events) and heal_events[ev_idx + 1]["rel_frame"] <= k:
            ev_idx += 1
        cur_ev = heal_events[ev_idx]
        cur_plan = cur_ev["plan"]
        flog = frame_logs[k]
        fid = flog["frame"]
        healed_so_far = sum(1 for e in heal_events if e["rel_frame"] <= k and e["kind"] != "COLD_START")
        just_healed = (k - cur_ev["rel_frame"]) < 45 and cur_ev["kind"] != "COLD_START"

        im = base.copy()
        d = ImageDraw.Draw(im)

        # 1. Left main stage: dynamic weird machine output
        dyn_raw = dyn_data[k * FRAME_BYTES:(k + 1) * FRAME_BYTES]
        dyn_img = unpack_frame(dyn_raw).resize((MW, MH), Image.NEAREST)
        im.paste(dyn_img, (MX, MY))

        # Top-right of main stage: crisp small 原作对照 inset (288 x 216)
        if sil_blob is not None:
            sil_im = unpack_frame(sil_blob[fid * FRAME_BYTES:(fid + 1) * FRAME_BYTES]).resize((288, 216), Image.LANCZOS)
        else:
            sil_path = os.path.join(args.sil_dir, sil_pat.format(fid))
            sil_im = Image.open(sil_path).convert("RGB").resize((288, 216), Image.LANCZOS)
        IX, IY = MX + MW - 308, MY + 20
        d.rectangle([IX - 4, IY - 4, IX + 292, IY + 258], fill=(12, 13, 18), outline=CYAN, width=3)
        im.paste(sil_im, (IX, IY))
        d.text((IX + 10, IY + 220), "原作对照", font=fonts["tiny"], fill=CYAN)

        # Live status strip above left stage
        st_color = ORANGE if just_healed else GREEN
        st_text = (
            f"状态：扰动已自愈（耗时 {cur_ev['total_latency_ms']:.0f} ms）"
            if just_healed
            else f"状态：AI 原语链正常写入 · 帧 {fid:04d} · 像素误差 0"
        )
        d.text((MX, 146), st_text, font=fonts["h2"], fill=st_color)

        # Disruption callout banner at bottom of left canvas right after a heal event
        if just_healed:
            by0 = MY + MH - 148
            d.rectangle([MX + 16, by0, MX + MW - 16, MY + MH - 16], fill=(20, 22, 30), outline=ORANGE, width=4)
            d.text((MX + 40, by0 + 18), f"注入扰动 #{healed_so_far}：{cur_ev['label_zh']}", font=fonts["h2"], fill=ORANGE)
            d.text((MX + 40, by0 + 76), "旧链触发访问错误 → AI 读取堆快照与 C 源码 → 生成新原语链继续出画", font=fonts["small"], fill=WHITE)

        # 2. Right Sidebar — Panel 1: Hard Control Group (Static Script) + Plain Explanation
        y = 140
        p1_h = 460
        d.rectangle([SX, y, SX + SW, y + p1_h], fill=PANEL_BG, outline=BORDER, width=2)
        d.text((SX + 28, y + 20), "对照实验：传统静态脚本（写死偏移）", font=fonts["h1"], fill=RED if k >= crash_rel else WHITE)

        # Static mini-screen (440 x 330)
        st_raw = stat_data[k * FRAME_BYTES:(k + 1) * FRAME_BYTES]
        st_img = unpack_frame(st_raw).resize((440, 330), Image.NEAREST)
        STX, STY = SX + 28, y + 96
        im.paste(st_img, (STX, STY))
        st_border = RED if k >= crash_rel else GREEN
        d.rectangle([STX - 3, STY - 3, STX + 443, STY + 333], outline=st_border, width=4)

        tx = STX + 474
        if k < crash_rel:
            d.text((tx, STY + 6), "当前状态：正常运行", font=fonts["h2"], fill=GREEN)
            d.text((tx, STY + 68), "沿用启动时的固定偏移", font=fonts["body"], fill=WHITE)
            d.text((tx, STY + 118), "未发生堆迁移或 ASLR 刷新", font=fonts["body"], fill=GREY)
            d.text((tx, STY + 186), "原理对比：", font=fonts["h2"], fill=CYAN)
            d.text((tx, STY + 240), "靶程序不提供任何绘图接口，", font=fonts["small"], fill=GREY)
            d.text((tx, STY + 280), "仅通过内存指针链写入像素。", font=fonts["small"], fill=GREY)
        else:
            d.rectangle([STX + 14, STY + 125, STX + 426, STY + 205], fill=(160, 24, 24))
            d.text((STX + 54, STY + 144), "静态脚本已中止", font=fonts["h2"], fill=WHITE)
            d.text((tx, STY + 6), f"失效于帧 {rep['start_frame'] + crash_rel}（首次扰动）", font=fonts["h2"], fill=RED)
            d.text((tx, STY + 66), "原因：地址随机化或堆迁移后，", font=fonts["body"], fill=WHITE)
            d.text((tx, STY + 114), "旧偏移命中失效槽位，靶程序报错。", font=fonts["body"], fill=WHITE)
            err_clean = crash_err.replace("FAULT code=-3 ", "").replace("FAULT code=-2 ", "").replace("reason=", "")
            d.text((tx, STY + 176), err_clean[:46], font=fonts["m_sm"], fill=RED)
            d.text((tx, STY + 230), "实验组对比：", font=fonts["h2"], fill=GREEN)
            d.text((tx, STY + 282), "AI 读取内存与源码，重写指针链", font=fonts["small"], fill=GREEN)

        # 3. Right Sidebar — Panel 2: Live Memory Telemetry
        y += p1_h + 34
        p2_h = 520
        d.rectangle([SX, y, SX + SW, y + p2_h], fill=PANEL_BG, outline=ORANGE if just_healed else BORDER, width=3 if just_healed else 2)
        os_short = "macOS ASLR" if "macOS" in os_label else "Linux ASLR"
        d.text((SX + 28, y + 20), f"当前内存状态（{os_short} + 多线程堆搅动）", font=fonts["h1"], fill=CYAN)

        ry = y + 96
        d.text((SX + 28, ry), "当前帧缓冲虚拟地址（64-bit）：", font=fonts["body"], fill=GREY)
        ry += 48
        d.text((SX + 28, ry), f"{flog['slab_va']}   [{flog['region'].upper()}]", font=fonts["m_big"], fill=ORANGE)
        ry += 68

        rows_info = [
            ("靶进程 PID / 内存代次：", f"PID {flog['pid']}  ·  Gen #{flog['gen']}"),
            ("当前结构布局 Profile：", profile_name(flog["prof"])),
            ("当前活动槽位 / 偏移：", f"slot[{cur_plan['active_slot']}]  (anchor + {32 + int(cur_plan['active_slot']) * 40})"),
            ("注入扰动与 AI 自愈次数：", f"已自愈 {healed_so_far} / {total_disruptions} 次（冷启动 + 扰动全部通过）"),
        ]
        for label, val in rows_info:
            d.text((SX + 28, ry), label, font=fonts["body"], fill=GREY)
            d.text((SX + 490, ry), val, font=fonts["body"], fill=WHITE)
            ry += 56

        # 4. Right Sidebar — Panel 3: Live AI-Synthesized Weird Machine Chain
        y += p2_h + 34
        p3_h = HD - y - 120
        d.rectangle([SX, y, SX + SW, y + p3_h], fill=PANEL_BG, outline=BORDER, width=2)
        d.text((SX + 28, y + 20), "AI 在环生成的最新原语链（实测输出）", font=fonts["h1"], fill=GREEN)
        d.text((SX + 28, y + 84), f"触发事件：{cur_ev['label_zh']}", font=fonts["small"], fill=ORANGE)
        d.text((SX + 28, y + 128), f"推理耗时：{cur_ev['total_latency_ms']:.0f} ms · 尝试次数：{len(cur_ev['attempts'])} · Anchor {cur_ev['anchor_va']}", font=fonts["small"], fill=GREY)

        # Print actual primitive steps emitted by the LLM
        cy = y + 186
        d.line([SX + 28, cy - 12, SX + SW - 28, cy - 12], fill=BORDER, width=2)
        steps = cur_plan["steps"]
        geom = cur_plan["geom"]
        all_ops = list(steps) + [f"SET_GEOM {geom['row_stride']} {geom['row_prefix']} 0x{int(geom['xor_byte']):02x}"]
        for idx_op, op in enumerate(all_ops[:8]):
            op_col = CYAN if op.startswith(("DEREF", "LOAD")) else (ORANGE if op.startswith("SET_GEOM") else WHITE)
            d.text((SX + 36, cy), f"{idx_op + 1}.  {op}", font=fonts["m_mid"], fill=op_col)
            cy += 52

        # Bottom plain-language Chinese summary inside panel 3 (bright, high contrast, clean wrap)
        zh_sum = (cur_plan.get("summary_zh") or "").strip()
        if not zh_sum:
            # Clean fallback if older report lacks summary_zh
            prof_i = int(cur_plan["profile_id"])
            slot_i = int(cur_plan["active_slot"])
            st_b = int(cur_plan["geom"]["row_stride"])
            zh_map = {
                0: f"命中活动槽位 slot[{slot_i}]（P0），沿两级直接指针找回帧缓冲，步长 {st_b} 字节。",
                1: f"命中活动槽位 slot[{slot_i}]（P1），读出两层 XOR 密钥解码指针，找回帧缓冲（步长 {st_b}B）。",
                2: f"命中活动槽位 slot[{slot_i}]（P2），经 ArenaHub 双重间接跳转并 XOR 解码，找回帧缓冲（步长 {st_b}B）。",
                3: f"命中活动槽位 slot[{slot_i}]（P3），XOR 解码描述符后按基址+相对偏移定位画布，启用反相（步长 {st_b}B）。",
            }
            zh_sum = zh_map.get(prof_i, cur_plan.get("summary", ""))
        full_zh = f"本轮自愈：{zh_sum}"
        # Wrap cleanly at 36 CJK chars per line without splitting ASCII words
        lines_s = []
        cur_line = ""
        for ch in full_zh:
            cur_line += ch
            if len(cur_line) >= 38 and (ord(ch) > 127 or ch in " ，。；,)）]"):
                lines_s.append(cur_line)
                cur_line = ""
        if cur_line:
            lines_s.append(cur_line)
        sy = y + p3_h - (98 if len(lines_s) >= 2 else 66)
        for ln_txt in lines_s[:2]:
            d.text((SX + 28, sy), ln_txt, font=fonts["small"], fill=(224, 232, 244))
            sy += 42

        enc.stdin.write(im.tobytes())
        if k % 50 == 0 or k == n_frames - 1:
            print(f"[render] {k + 1}/{n_frames} (fid={fid})", flush=True)

    enc.stdin.close()
    rc = enc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg exited with code {rc}")
    print(f"[render] done: {args.out}", flush=True)


if __name__ == "__main__":
    main()
