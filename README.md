# Bad Apple!! Dynamic Weird Machine

An educational systems demonstration of **Dynamic Weird Machine Programming** (inspired by OpenAI's December 2026 research, https://openai.com/index/dynamic-weird-machine-programming/), serving as the dynamic counterpart to the static page-fault weird machine (`BH3GEI/badapple-pagefault-weird-machine`).

All 6,570 frames (`320×240` monochrome) of *Bad Apple!!* are written strictly through low-level memory cursor and pointer-chasing primitives into a local, self-written C concurrent heap server running under full OS ASLR (PIE + randomized heap/mmap) with multi-threaded `malloc`/`free` heap churn—with **no drawing or canvas API exposed**.

## Safety & Scope Disclosure
- The target program (`src/target_server.c`) is a **harmless, self-written local C concurrent service** created solely for controlled educational reproduction.
- This project does **not** target any third-party production software, real CVE, or external network service, and executes no shellcode or arbitrary code injection.

## How It Works
1. **Target Service (`src/target_server.c`)**:
   - Compiled as a PIE binary (`-O2 -pthread`; supports both macOS ARM64 and Linux x86_64 with `ASLR=2`).
   - Runs 4 background `pthread` workers continuously performing randomized `malloc`/`free` allocations on the heap.
   - Holds a `320×240` frame slab inside dynamic `heap` (`malloc`) or `mmap` regions across 4 distinct struct layout profiles:
     - `Profile 0`: Direct pointer chain, row stride 40 B, prefix 0 B, xor `0x00`.
     - `Profile 1`: Per-slot XOR cookie + inner XOR cookie pointer encoding, row stride 48 B, prefix 4 B, xor `0x00`.
     - `Profile 2`: Double indirection (`Anchor -> ArenaHubP2 -> SlabDescP2 -> pixels`) with XOR mask, row stride 64 B, prefix 8 B, xor `0x00`.
     - `Profile 3`: XOR-encoded descriptor + `arena_base_ptr + data_rel_offset` addressing + bit-inverted storage (`0xFF`), row stride 56 B, prefix 4 B.
   - Exposes **no drawing API**—only `INSPECT` (bounded raw hex memory reads) and low-level cursor primitives (`RESET_CURSOR`, `ADD_CUR`, `LOAD_REG`, `DEREF_CUR`, `DEREF_XOR`, `DEREF_ADD`, `SET_GEOM`, `WRITE_FRAME`), plus a read-only `SNAPSHOT` observer for verification.
2. **Hard Control Group (Traditional Static Script)**:
   - Freezes the frame-0 direct-pointer primitive chain (`RESET_CURSOR; ADD_CUR 32; DEREF_CUR 24; DEREF_CUR 24`) and never adapts.
   - On the first injected disruption at frame 180 (`ASLR_RESTART`, switching to Profile 1 with XOR-encoded descriptor pointers), the static chain loads `0xfac14a91862078bc` without adapting and attempts to dereference `0xfac14a91862078d4`; the target catches the invalid access via its `sigsetjmp` signal handler and reports `FAULT code=-3 addr=0xfac14a91862078d4 reason=SIGSEGV_UNMAPPED`, and the static script halts.
3. **Experimental Group (Dynamic Weird Machine, AI in the Loop)**:
   - On every injected disruption (`ASLR_RESTART`, `HEAP_BURST`, `SLAB_MIGRATE`, `LAYOUT_SHIFT`), the controller confirms the old chain fails, dumps live heap memory via `INSPECT ANCHOR 0 352`, and sends the raw snapshot + `target_server.c` struct definitions to an LLM.
   - The LLM identifies the active ring slot (`status == 0xac710e01`), decodes the active profile, and synthesizes an updated cursor primitive chain and row geometry.
   - The controller executes the AI-generated chain against the live process, verifies exact pixel readback via `SNAPSHOT`, and resumes frame rendering (with automatic multi-turn error-trace feedback retry if an attempt faults).

## Measured Full-Run Results (6,570 Frames)
- Platform: Mac mini (Apple M4, macOS ARM64, PIE + ASLR; Clang 21)
- Model: Kimi K2.8 Preview (`kimi-for-coding`)
- Total frames rendered via memory primitives: `6,570` (`320×240`, 9,600 bytes/frame)
- Readback pixel accuracy (`SNAPSHOT` & `verify.py` vs. source silhouette): `6,570/6,570` (0 pixel errors)
- Injected live memory disruptions: `20` (total `21` live LLM syntheses including cold start, `21` total attempts with `0` retries; 100% first-attempt healed)
- Mean LLM re-synthesis latency: `7,594.5 ms` (max `12,950.1 ms`)
- Static baseline survival: `180/6,570` frames (halted at frame `180` after target reported `FAULT code=-3 addr=0xfac14a91862078d4 reason=SIGSEGV_UNMAPPED`)

## Video Output Specifications
- Final video is rendered offline at 4K (`3840×2160`, 30 fps, BT.709 limited range, H.264 `yuv420p`, 219.0 s) with two-pass `-14.0 LUFS` audio normalization (True Peak `-5.7 dBFS`).
- Because each in-the-loop LLM re-synthesis takes several seconds, the 30 fps video is arranged offline rather than streamed at 30 fps live during LLM calls.

## Repository Layout
- `src/target_server.c` — Local concurrent C target service (ASLR + 4-thread heap churn + 4 struct profiles)
- `src/controller.py` — Dynamic AI-in-the-loop controller and static baseline runner
- `src/render.py` — 4K (`3840×2160`) side-by-side HUD renderer
- `src/mux.py` — Two-pass `-14 LUFS` audio muxer
- `src/proof.py` — Verification evidence sheet generator
- `src/sheet.py` — 3×3 contact sheet generator
- `src/cover.py` — 1080p cover image generator
- `src/verify.py` — Independent verification script for captured binary frames and JSON telemetry
- `data/full_report_summary.json` — Sanitized full-run telemetry & AI-synthesized primitive chain log

## Reproduce
Build the local target service (macOS ARM64 or Linux x86_64):
```bash
# macOS
clang -O2 -pthread -Wall -Wextra -o target_server src/target_server.c
# Linux
gcc -O2 -fPIE -pie -pthread -Wall -Wextra -o target_server src/target_server.c
```

Run a quick 15-second (450-frame) reproduction slice:
```bash
python3 src/controller.py \
  --binary ./target_server \
  --c-source src/target_server.c \
  --sil-dir /path/to/silhouettes \
  --out-dir ./work/spike \
  --mode spike --start 3393 --count 450 \
  --model "<openai-compatible-model>" \
  --api-url "https://your-endpoint/v1/chat/completions" \
  --api-key "$API_KEY"
```

Run the full 6,570-frame experiment:
```bash
python3 src/controller.py \
  --binary ./target_server \
  --c-source src/target_server.c \
  --sil-dir /path/to/silhouettes \
  --out-dir ./work/full \
  --mode full --start 0 --count 6570 \
  --model "<openai-compatible-model>" \
  --api-url "https://your-endpoint/v1/chat/completions" \
  --api-key "$API_KEY"
```

## License
MIT License. Original song: *Bad Apple!! feat. nomico* (Alstroemeria Records).
