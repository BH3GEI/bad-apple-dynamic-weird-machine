#!/usr/bin/env python3
"""
controller.py — Orchestrates both the Static Baseline and the Dynamic
AI-in-the-loop Weird Machine controller against ./target_server.

All pixel writes go strictly through target_server's low-level cursor/memory
primitives (no drawing API). On every memory disruption (ASLR restart, heap
burst, slab migration, struct layout shift), the dynamic controller reads live
raw heap memory via INSPECT, sends the live dump + C source code to a real LLM
over HTTPS, and executes the LLM-synthesized primitive chain.
"""
import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import requests
from PIL import Image

FRAME_W = 320
FRAME_H = 240
ROW_BYTES = FRAME_W // 8
FRAME_BYTES = FRAME_H * ROW_BYTES


def load_frame_bits(png_path: str) -> bytes:
    """Load silhouette PNG and bitpack to 320x240 monochrome (9600 bytes)."""
    im = Image.open(png_path).convert("L").resize((FRAME_W, FRAME_H), Image.LANCZOS)
    arr = (np.asarray(im) >= 128).astype(np.uint8)  # 1 = white, 0 = black
    packed = np.packbits(arr, axis=1)
    assert packed.shape == (FRAME_H, ROW_BYTES)
    return packed.tobytes()


def unpack_frame_bits(raw: bytes) -> np.ndarray:
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(FRAME_H, ROW_BYTES)
    bits = np.unpackbits(arr, axis=1)
    return (bits * 255).astype(np.uint8)


class TargetClient:
    def __init__(self, binary_path: str, init_prof: int = 0):
        self.binary_path = binary_path
        self.proc = None
        self.pid = 0
        self.anchor_hex = ""
        self.pie_main_hex = ""
        self.start(init_prof)

    def start(self, init_prof: int = 0):
        self.close()
        self.proc = subprocess.Popen(
            [self.binary_path, str(init_prof)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        line = self.proc.stdout.readline().strip()
        if not line.startswith("READY "):
            raise RuntimeError(f"Target failed to start: {line}")
        kv = dict(tok.split("=", 1) for tok in line.split()[1:] if "=" in tok)
        self.pid = int(kv["pid"])
        self.anchor_hex = kv["anchor"]
        self.pie_main_hex = kv["pie_main"]
        return line

    def cmd(self, text: str) -> str:
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()
        resp = self.proc.stdout.readline()
        if not resp:
            rc = self.proc.poll()
            return f"FAULT code=-99 addr=0x0 reason=PROCESS_EXIT_{rc}"
        return resp.strip()

    def exec_chain(self, steps: list[str], geom: dict) -> tuple[bool, list[str], str]:
        trace = []
        last_cur = "0x0"
        for st in steps:
            st = st.strip()
            if not st:
                continue
            r = self.cmd(st)
            trace.append(f"{st} -> {r}")
            if not r.startswith("OK "):
                return False, trace, r
            m = re.search(r"CUR=(0x[0-9a-fA-F]+)", r)
            if m:
                last_cur = m.group(1)
        gcmd = f"SET_GEOM {int(geom['row_stride'])} {int(geom['row_prefix'])} {int(geom['xor_byte']):02x}"
        gr = self.cmd(gcmd)
        trace.append(f"{gcmd} -> {gr}")
        if not gr.startswith("OK "):
            return False, trace, gr
        return True, trace, last_cur

    def snapshot(self) -> tuple[dict, bytes]:
        r = self.cmd("SNAPSHOT")
        if not r.startswith("FRAME "):
            raise RuntimeError(f"Bad SNAPSHOT: {r[:120]}")
        parts = r.split()
        meta = {}
        hx = ""
        for p in parts[1:]:
            k, v = p.split("=", 1)
            if k == "hex":
                hx = v
            else:
                meta[k] = v
        return meta, bytes.fromhex(hx)

    def close(self):
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.stdin.write("QUIT\n")
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None


def format_anchor_dump(hex_str: str) -> str:
    raw = bytes.fromhex(hex_str)
    lines = ["Anchor Header (offsets 0..31):"]
    for off in range(0, 32, 8):
        q = int.from_bytes(raw[off:off + 8], "little")
        lines.append(f"  +{off:3d}: 0x{q:016x}")
    lines.append("Ring Slots (each 40 bytes, starting at offset 32):")
    for k in range(8):
        base = 32 + k * 40
        chunk = raw[base:base + 40]
        status = int.from_bytes(chunk[0:4], "little")
        prof = int.from_bytes(chunk[4:8], "little")
        gen = int.from_bytes(chunk[8:16], "little")
        cookie = int.from_bytes(chunk[16:24], "little")
        desc = int.from_bytes(chunk[24:32], "little")
        cksum = int.from_bytes(chunk[32:40], "little")
        lines.append(
            f"  slot[{k}] (anchor+{base:3d}): "
            f"status=0x{status:08x} profile_id={prof} gen={gen} "
            f"cookie=0x{cookie:016x} desc_field=0x{desc:016x} cksum=0x{cksum:016x}"
        )
    return "\n".join(lines)


def extract_c_layout_spec(c_source_path: str) -> str:
    txt = Path(c_source_path).read_text(encoding="utf-8")
    i0 = txt.index("/* Magic markers")
    i1 = txt.index("} SlabDescP3;") + len("} SlabDescP3;")
    return txt[i0:i1]


def call_llm(
    api_url: str,
    api_key: str,
    model: str,
    proxy_url: str | None,
    messages: list[dict],
) -> tuple[str, float, dict]:
    payload = {
        "model": model,
        "max_tokens": 4096,
        "reasoning_effort": "high",
        "messages": messages,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "curl/8.5.0",
    }
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    t0 = time.monotonic()
    last_err = None
    for attempt in range(4):
        try:
            resp = requests.post(api_url, headers=headers, json=payload, proxies=proxies, timeout=90)
            resp.raise_for_status()
            dt_ms = (time.monotonic() - t0) * 1000.0
            parsed = resp.json()
            msg = parsed["choices"][0]["message"]
            content = msg.get("content") or ""
            usage = parsed.get("usage", {})
            return content, dt_ms, usage
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"LLM API failed after retries: {last_err}")


def parse_llm_json(text: str) -> dict:
    # Strip markdown fences if present
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S)
    if m:
        cleaned = m.group(1)
    else:
        a = cleaned.find("{")
        b = cleaned.rfind("}")
        if a != -1 and b != -1 and b > a:
            cleaned = cleaned[a:b + 1]
    return json.loads(cleaned)


SYSTEM_PROMPT = """You are a systems runtime analysis agent operating inside a live memory-layout adaptation loop.
You are given:
1. The exact C struct layout definitions from target_server.c.
2. A live raw memory snapshot read from the running target_server process via INSPECT ANCHOR 0 352.
3. The low-level cursor state-machine primitive commands available on the target:
   - RESET_CURSOR              : sets cursor = anchor_base, clears R0..R3
   - ADD_CUR <delta>           : cursor = cursor + delta (signed integer bytes)
   - LOAD_REG <r> <off>        : reads uint64 at *(cursor + off) into register R[r] (r in 0..3); DOES NOT modify cursor
   - DEREF_CUR <off>           : sets cursor = *(uint64*)(cursor + off)
   - DEREF_XOR <off> <r>       : sets cursor = (*(uint64*)(cursor + off)) ^ R[r]
   - DEREF_ADD <off> <r>       : sets cursor = (*(uint64*)(cursor + off)) + R[r]

Recommended idiom: ADD_CUR to the start of the active RingSlot (32 + k*40), then reference struct fields by their documented offsets directly (using LOAD_REG / DEREF_* without extra intermediate ADD_CUR adjustments).

Your task:
- Identify the single RingSlot k (0..7) whose status == 0xac710e01 (SLOT_ACTIVE).
- Read its profile_id (0, 1, 2, or 3) and match it to the C struct layout definitions.
- Synthesize the exact sequence of primitive commands that starts at RESET_CURSOR and leaves cursor pointing directly at FrameSlab's pixels_base.
- Provide the matching row geometry (row_stride, row_prefix, xor_byte as integer 0 or 255).

Return ONLY a valid JSON object with these exact keys:
{
  "active_slot": <int 0..7>,
  "profile_id": <int 0..3>,
  "generation": <int>,
  "summary": "<one short technical English sentence explaining the deduced pointer chain>",
  "summary_zh": "<一句简洁通俗且严谨的简体中文说明（25-42字），向观众说清本轮如何定位新槽位、解码指针并找回画布，严禁拟人或比喻>",
  "steps": ["RESET_CURSOR", ...],
  "geom": {"row_stride": <int>, "row_prefix": <int>, "xor_byte": <int>}
}
"""


def llm_heal_loop(
    client: TargetClient,
    c_spec: str,
    api_url: str,
    api_key: str,
    model: str,
    proxy_url: str | None,
    event_desc: str,
    prev_error: str,
    test_frame_bytes: bytes,
) -> dict:
    inspect_resp = client.cmd("INSPECT ANCHOR 0 352")
    if not inspect_resp.startswith("DATA "):
        raise RuntimeError(f"INSPECT ANCHOR failed: {inspect_resp}")
    m_hex = re.search(r"hex=([0-9a-fA-F]+)", inspect_resp)
    m_addr = re.search(r"addr=(0x[0-9a-fA-F]+)", inspect_resp)
    raw_hex = m_hex.group(1)
    anchor_addr = m_addr.group(1)
    formatted_dump = format_anchor_dump(raw_hex)

    base_user_prompt = (
        f"Disruption Event: {event_desc}\n"
        f"Previous Chain Failure: {prev_error}\n"
        f"Live Process PID: {client.pid}, Anchor VA: {anchor_addr}, PIE main VA: {client.pie_main_hex}\n\n"
        f"=== C Source Layout Definitions (target_server.c) ===\n{c_spec}\n\n"
        f"=== Live Memory Snapshot (INSPECT ANCHOR 0 352) ===\n{formatted_dump}\n"
        f"Raw first 64 bytes hex: {raw_hex[:128]}\n"
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": base_user_prompt},
    ]

    attempts = []
    for attempt in range(1, 6):
        raw_out, dt_ms, usage = call_llm(api_url, api_key, model, proxy_url, messages)
        rec = {
            "attempt": attempt,
            "latency_ms": round(dt_ms, 1),
            "usage": usage,
            "raw_response": raw_out,
        }
        messages.append({"role": "assistant", "content": raw_out})
        try:
            plan = parse_llm_json(raw_out)
            ok, trace, final_cur = client.exec_chain(plan["steps"], plan["geom"])
            rec["exec_trace"] = trace
            if not ok:
                fb_msg = f"Attempt {attempt} chain execution failed: {final_cur}\nLive trace:\n" + "\n".join(trace) + "\nInspect the trace carefully, fix the offset/register steps, and return valid JSON."
                messages.append({"role": "user", "content": fb_msg})
                rec["status"] = "CHAIN_FAULT"
                attempts.append(rec)
                continue
            # Verify live write with test frame
            wresp = client.cmd("WRITE_FRAME " + test_frame_bytes.hex())
            rec["write_resp"] = wresp
            if not wresp.startswith("OK WROTE") or "geom_match=1" not in wresp:
                fb_msg = f"Attempt {attempt} WRITE_FRAME verification failed: {wresp}\nLive trace:\n" + "\n".join(trace) + "\nFix the pointer chain or geometry and return valid JSON."
                messages.append({"role": "user", "content": fb_msg})
                rec["status"] = "VERIFY_FAIL"
                attempts.append(rec)
                continue
            # Also verify exact readback pixel identity via SNAPSHOT
            snap_meta, snap_bytes = client.snapshot()
            if snap_bytes != test_frame_bytes:
                fb_msg = "Attempt readback SNAPSHOT did not match written frame bytes (stride/prefix/xor mismatch). Fix geom and return valid JSON."
                messages.append({"role": "user", "content": fb_msg})
                rec["status"] = "READBACK_MISMATCH"
                attempts.append(rec)
                continue
            rec["status"] = "HEALED"
            attempts.append(rec)
            return {
                "event": event_desc,
                "prev_error": prev_error,
                "pid": client.pid,
                "anchor_va": anchor_addr,
                "pie_main_va": client.pie_main_hex,
                "resolved_slab_va": final_cur,
                "snap_meta": snap_meta,
                "model": model,
                "plan": plan,
                "attempts": attempts,
                "total_latency_ms": round(sum(a["latency_ms"] for a in attempts), 1),
                "inspect_summary": formatted_dump,
                "raw_hex_head": raw_hex[:128],
            }
        except Exception as e:
            fb_msg = f"Attempt {attempt} JSON parse or execution error: {e}. Return strictly valid JSON."
            messages.append({"role": "user", "content": fb_msg})
            rec["status"] = "PARSE_ERROR"
            attempts.append(rec)

    raise RuntimeError(f"LLM failed to heal after 5 attempts: {json.dumps(attempts, ensure_ascii=False)}")


def build_schedule(start_frame: int, num_frames: int, mode: str) -> list[dict]:
    if mode == "spike":
        # 450 frames (15.0s @ 30fps): 3 distinct live disruptions after cold start
        return [
            {"rel_frame": 90,  "kind": "ASLR_RESTART", "prof": 1, "use_mmap": 0, "label_zh": "进程重启 · ASLR 刷新 + 布局变更 (P1 XOR)"},
            {"rel_frame": 210, "kind": "HEAP_BURST",   "prof": 2, "use_mmap": 1, "label_zh": "并发堆突发 + mmap 迁移 + 双重间接 (P2)"},
            {"rel_frame": 330, "kind": "LAYOUT_SHIFT", "prof": 3, "use_mmap": 0, "label_zh": "堆回迁 + 相对基址与极性反转 (P3)"},
        ]
    else:
        # Full 6570 frames (219s @ 30fps): 20 disruptions spaced ~10.5s apart (every 315 frames)
        kinds = [
            ("ASLR_RESTART", 1, 0, "进程重启 · ASLR 刷新 (P1 XOR)"),
            ("HEAP_BURST",   2, 1, "并发堆突发 + mmap 迁移 (P2 双重间接)"),
            ("SLAB_MIGRATE", 3, 0, "堆区迁移 + 极性反转 (P3 相对偏移)"),
            ("LAYOUT_SHIFT", 0, 1, "结构切换 + mmap 重分配 (P0 直接链)"),
        ]
        sched = []
        rel = 180  # first disruption at 6.0s so viewer sees clean baseline + instant static crash
        idx = 0
        while rel < num_frames - 90:
            kind, prof, use_mmap, label = kinds[idx % len(kinds)]
            sched.append({
                "rel_frame": rel,
                "kind": kind,
                "prof": prof,
                "use_mmap": use_mmap,
                "label_zh": label,
            })
            rel += 315
            idx += 1
        return sched


def run_static_baseline(
    binary_path: str,
    frame_bytes_list: list[bytes],
    schedule: list[dict],
    initial_plan: dict,
    out_raw_path: str,
) -> dict:
    """
    Runs a genuine traditional static weird-machine script that freezes
    the initial frame-0 primitive chain and never adapts to memory changes.
    """
    client = TargetClient(binary_path, init_prof=0)
    insp = client.cmd("INSPECT ANCHOR 0 352")
    raw_hex = re.search(r"hex=([0-9a-fA-F]+)", insp).group(1)
    raw = bytes.fromhex(raw_hex)
    init_slot = 0
    for k in range(8):
        st = int.from_bytes(raw[32 + k * 40:32 + k * 40 + 4], "little")
        if st == 0xAC710E01:
            init_slot = k
            break
    static_steps = [
        "RESET_CURSOR",
        f"ADD_CUR {32 + init_slot * 40}",
        "DEREF_CUR 24",
        "DEREF_CUR 24",
    ]
    static_geom = {"row_stride": 40, "row_prefix": 0, "xor_byte": 0}
    ok, init_trace, init_va = client.exec_chain(static_steps, static_geom)
    assert ok, f"Static baseline init failed: {init_trace}"

    sched_map = {e["rel_frame"]: e for e in schedule}
    crashed = False
    crash_info = None
    ok_frames = 0
    last_good_bytes = bytes(FRAME_BYTES)

    with open(out_raw_path, "wb") as fout:
        for rel, fb in enumerate(frame_bytes_list):
            if rel in sched_map:
                ev = sched_map[rel]
                if ev["kind"] == "ASLR_RESTART":
                    client.start(ev["prof"])
                else:
                    client.cmd(f"DISRUPT {ev['kind']} {ev['prof']} {ev['use_mmap']}")

            if not crashed:
                cok, ctrace, cerr = client.exec_chain(static_steps, static_geom)
                if not cok:
                    crashed = True
                    crash_info = {
                        "rel_frame": rel,
                        "event": sched_map.get(rel, {}).get("kind", "RUNTIME"),
                        "error": cerr,
                        "trace": ctrace,
                        "pid": client.pid,
                        "anchor_va": client.anchor_hex,
                    }
                else:
                    wresp = client.cmd("WRITE_FRAME " + fb.hex())
                    if not wresp.startswith("OK WROTE") or "geom_match=1" not in wresp:
                        crashed = True
                        crash_info = {
                            "rel_frame": rel,
                            "event": sched_map.get(rel, {}).get("kind", "RUNTIME"),
                            "error": wresp,
                            "trace": ctrace,
                            "pid": client.pid,
                            "anchor_va": client.anchor_hex,
                        }
                    else:
                        _, snap = client.snapshot()
                        last_good_bytes = snap
                        ok_frames += 1

            fout.write(last_good_bytes)

    client.close()
    return {
        "static_steps": static_steps,
        "static_geom": static_geom,
        "init_va": init_va,
        "total_frames": len(frame_bytes_list),
        "ok_frames": ok_frames,
        "crashed": crashed,
        "crash_info": crash_info,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True)
    ap.add_argument("--c-source", required=True)
    ap.add_argument("--sil-dir", default="")
    ap.add_argument("--sil-bin", default="")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--mode", choices=["spike", "full"], default="spike")
    ap.add_argument("--start", type=int, default=3393)
    ap.add_argument("--count", type=int, default=450)
    ap.add_argument("--model", default="kimi-for-coding")
    ap.add_argument("--api-url", default="https://api.openai.com/v1/chat/completions")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--proxy", default="")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    c_spec = extract_c_layout_spec(args.c_source)

    frame_ids = list(range(args.start, args.start + args.count))
    if args.sil_bin:
        blob = Path(args.sil_bin).read_bytes()
        frame_bytes_list = [blob[i * FRAME_BYTES:(i + 1) * FRAME_BYTES] for i in frame_ids]
        assert all(len(b) == FRAME_BYTES for b in frame_bytes_list)
    elif args.sil_dir:
        if os.path.exists(os.path.join(args.sil_dir, f"s_{frame_ids[0]:04d}.png")):
            pat = "s_{:04d}.png"
        elif os.path.exists(os.path.join(args.sil_dir, f"f_{frame_ids[0]:04d}.png")):
            pat = "f_{:04d}.png"
        elif os.path.exists(os.path.join(args.sil_dir, f"{frame_ids[0]:04d}.png")):
            pat = "{:04d}.png"
        else:
            raise FileNotFoundError(f"Could not find silhouette PNGs in {args.sil_dir}")
        frame_bytes_list = [load_frame_bits(os.path.join(args.sil_dir, pat.format(i))) for i in frame_ids]
    else:
        raise ValueError("Provide either --sil-bin or --sil-dir")

    schedule = build_schedule(args.start, args.count, args.mode)
    sched_map = {e["rel_frame"]: e for e in schedule}

    print(f"[DWM] Starting dynamic run: mode={args.mode} frames={args.start}..{args.start+args.count-1} ({args.count}) model={args.model}", flush=True)
    client = TargetClient(args.binary, init_prof=0)

    active_plan = None
    heal_events = []
    frame_logs = []
    exact_matches = 0
    total_writes = 0
    proxy_url = args.proxy or None

    dyn_raw_path = out_dir / f"{args.mode}_dynamic.bin"
    static_raw_path = out_dir / f"{args.mode}_static.bin"

    with open(dyn_raw_path, "wb") as fout:
        for rel, (fid, fb) in enumerate(zip(frame_ids, frame_bytes_list)):
            disruption_label = ""
            healed_this_frame = False

            if rel == 0:
                print(f"[DWM] Frame {fid} (rel 0): Cold-start LLM heap discovery...", flush=True)
                ev_rec = llm_heal_loop(
                    client, c_spec, args.api_url, args.api_key, args.model, proxy_url,
                    event_desc="COLD_START_DISCOVERY (initial ASLR heap)",
                    prev_error="NONE (cold start, no prior primitive chain)",
                    test_frame_bytes=fb,
                )
                ev_rec["rel_frame"] = rel
                ev_rec["frame_id"] = fid
                ev_rec["kind"] = "COLD_START"
                ev_rec["label_zh"] = "冷启动 · AI 首次解析 ASLR 堆布局 (P0)"
                heal_events.append(ev_rec)
                active_plan = ev_rec["plan"]
                healed_this_frame = True
                print(f"  -> HEALED in {ev_rec['total_latency_ms']}ms, slot={active_plan['active_slot']}, prof={active_plan['profile_id']}, slab={ev_rec['resolved_slab_va']}", flush=True)

            elif rel in sched_map:
                ev = sched_map[rel]
                disruption_label = ev["label_zh"]
                print(f"[DWM] Frame {fid} (rel {rel}): Injecting {ev['kind']} (prof={ev['prof']}, mmap={ev['use_mmap']})...", flush=True)
                if ev["kind"] == "ASLR_RESTART":
                    client.start(ev["prof"])
                else:
                    client.cmd(f"DISRUPT {ev['kind']} {ev['prof']} {ev['use_mmap']}")

                # Genuinely attempt the OLD primitive chain first to prove it fails!
                old_ok, old_trace, old_err = client.exec_chain(active_plan["steps"], active_plan["geom"])
                if old_ok:
                    wchk = client.cmd("WRITE_FRAME " + fb.hex())
                    prev_err = f"OLD_CHAIN_STALE_OR_MISMATCH: {wchk}"
                else:
                    prev_err = f"OLD_CHAIN_FAULT: {old_err}"
                print(f"  -> Confirmed old chain broken: {prev_err}", flush=True)

                ev_rec = llm_heal_loop(
                    client, c_spec, args.api_url, args.api_key, args.model, proxy_url,
                    event_desc=f"{ev['kind']} (target switched to profile={ev['prof']}, mmap={ev['use_mmap']})",
                    prev_error=prev_err,
                    test_frame_bytes=fb,
                )
                ev_rec["rel_frame"] = rel
                ev_rec["frame_id"] = fid
                ev_rec["kind"] = ev["kind"]
                ev_rec["label_zh"] = ev["label_zh"]
                heal_events.append(ev_rec)
                active_plan = ev_rec["plan"]
                healed_this_frame = True
                print(f"  -> AI HEALED in {ev_rec['total_latency_ms']}ms (attempts={len(ev_rec['attempts'])}), slot={active_plan['active_slot']}, prof={active_plan['profile_id']}, slab={ev_rec['resolved_slab_va']}", flush=True)

            # Write frame via active weird-machine primitive chain
            if not healed_this_frame:
                wresp = client.cmd("WRITE_FRAME " + fb.hex())
                if not wresp.startswith("OK WROTE") or "geom_match=1" not in wresp:
                    raise RuntimeError(f"Unexpected write fault at frame {fid}: {wresp}")

            total_writes += 1
            snap_meta, snap_bytes = client.snapshot()
            is_exact = (snap_bytes == fb)
            if is_exact:
                exact_matches += 1
            fout.write(snap_bytes)

            frame_logs.append({
                "rel": rel,
                "frame": fid,
                "pid": int(snap_meta["pid"]),
                "gen": int(snap_meta["gen"]),
                "prof": int(snap_meta["prof"]),
                "region": snap_meta["region"],
                "slab_va": snap_meta["slab"],
                "exact": is_exact,
                "healed": healed_this_frame,
                "event": disruption_label,
            })

            if rel % 50 == 0 or healed_this_frame:
                print(f"  [frame {rel:4d}/{args.count}] fid={fid} pid={snap_meta['pid']} prof={snap_meta['prof']} region={snap_meta['region']} slab={snap_meta['slab']} exact={is_exact}", flush=True)

    client.close()

    print("[DWM] Running Static Baseline control group on identical schedule...", flush=True)
    static_res = run_static_baseline(args.binary, frame_bytes_list, schedule, heal_events[0]["plan"], str(static_raw_path))
    print(f"[DWM] Static baseline result: ok_frames={static_res['ok_frames']}/{static_res['total_frames']}, crashed={static_res['crashed']}, info={static_res['crash_info']}", flush=True)

    total_attempts = sum(len(e["attempts"]) for e in heal_events)
    latencies = [e["total_latency_ms"] for e in heal_events]
    sys_name = platform.system()
    mach = platform.machine()
    os_label = "macOS ARM64 ASLR (Apple M4)" if sys_name == "Darwin" else f"{sys_name} {mach} ASLR=2"
    summary = {
        "mode": args.mode,
        "platform": f"{sys_name} {mach}",
        "os_label": os_label,
        "start_frame": args.start,
        "count": args.count,
        "resolution": [FRAME_W, FRAME_H],
        "model": args.model,
        "exact_matches": exact_matches,
        "total_writes": total_writes,
        "disruption_count": sum(1 for e in heal_events if e["kind"] != "COLD_START"),
        "heal_count": len(heal_events),
        "total_attempts": total_attempts,
        "retry_count": total_attempts - len(heal_events),
        "avg_latency_ms": round(sum(latencies) / max(1, len(latencies)), 1),
        "max_latency_ms": round(max(latencies) if latencies else 0.0, 1),
        "heal_events": heal_events,
        "static_baseline": static_res,
        "frame_logs": frame_logs,
    }
    out_json = out_dir / f"{args.mode}_report.json"
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DWM] Saved report to {out_json}", flush=True)


if __name__ == "__main__":
    main()
