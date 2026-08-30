#!/usr/bin/env python3
"""Run an identical workload on each cloned fork and dump comparable
profile + refresh-timing summaries.

Workflow per fork:
    1. flash <fork>/.pio/build/dev_harness/firmware.bin
    2. wait for boot, ping-probe
    3. press down x N (default 8) — generic refresh-triggering nav
    4. capture sample profile during workload
    5. write profile.svg + refresh-timing summary into measurements/profiles/

Run from the workspace root:
    python3 tools/host-harness/cross_fork_profile.py \
        --forks crosspoint-reader papyrix-reader snapix
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKSPACE / "tools" / "host-harness"))
from xtenia_harness import Device, symbolicate, flamegraph_svg, write_frame, make_video  # type: ignore
import datetime  # noqa: E402  (side import after path mod)


def flash(fork_dir: Path, port: str) -> bool:
    print(f"\n>> flashing {fork_dir.name}")
    proc = subprocess.run(
        ["pio", "run", "-e", "dev_harness", "-t", "upload",
         "--upload-port", port],
        cwd=fork_dir,
        capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        print(f"   flash FAILED:\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}")
        return False
    return True


def profile_fork(fork_dir: Path, port: str, presses: int,
                 hz: int, log_dir: Path) -> dict:
    """Connects, drives N press-down events, captures profile.
    Returns a summary dict; also writes the SVG flamegraph."""
    elf = fork_dir / ".pio" / "build" / "dev_harness" / "firmware.elf"
    if not elf.exists():
        raise SystemExit(f"missing {elf}; build dev_harness first")

    # Wait for the device to enumerate after the post-flash reset.
    deadline = time.time() + 8
    while time.time() < deadline:
        if Path(port).exists():
            break
        time.sleep(0.2)
    time.sleep(2.5)  # extra settle for boot

    print(f">> connecting to {port}")
    dev = Device(port, 921600, log_dir=log_dir)
    time.sleep(0.5); dev.send("ping"); time.sleep(0.4)

    # Capture initial state
    n0_refresh = len(dev.refreshes)
    n0_frames = len(dev.frames)

    # Per-fork frames go to a dedicated subdir so cross-fork montage can
    # tell them apart even though they share filename templates.
    ts_slug = datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    frame_dir = WORKSPACE / "measurements" / "frames" / f"{fork_dir.name}__cross-fork-down{presses}__{ts_slug}"
    frame_dir.mkdir(parents=True, exist_ok=True)

    # Workload: a generic button sequence that exercises home-screen UIs
    # across all three forks. Each fork has different navigation semantics:
    # crosspoint (list nav), papyrix (carousel), snapix (tile dashboard).
    # The mixed sequence ensures at least some presses trigger refreshes.
    button_sequence = ["confirm", "back", "down", "down", "up", "right", "left", "page_forward"]

    print(f">> auto-dump on, profile + buttons: {button_sequence}")
    dev.send("dump auto on")
    time.sleep(0.2)
    dev.send(f"profile sample on {hz}")
    time.sleep(0.4)
    # Always dump the current state first so the video has at least one
    # frame even if no navigation triggers a refresh.
    dev.send("dump fb")
    time.sleep(0.6)
    for btn in button_sequence:
        dev.send(f"press {btn}")
        time.sleep(1.05)
    dev.send("profile sample off")
    dev.send("dump auto off")
    time.sleep(1.0)

    refreshes = list(dev.refreshes)[n0_refresh:]
    captured_frames = list(dev.frames)[n0_frames:]
    n_samples = len(dev.samples)
    syms = symbolicate(elf, dev.samples)
    dev.close()

    # Save each captured frame to disk with -ts<ms> suffix for realtime video.
    for idx, (meta, data) in enumerate(captured_frames):
        path = frame_dir / f"frame-{idx:03d}-ts{meta.ts_ms}.png"
        write_frame(meta, data, path)  # default rotation 90 CW

    # Compute summary
    refresh_ms = [r.refresh_ms for r in refreshes]
    if refresh_ms:
        rms_sorted = sorted(refresh_ms)
        median = rms_sorted[len(rms_sorted) // 2]
        p95 = rms_sorted[int(len(rms_sorted) * 0.95)] if len(rms_sorted) > 1 else rms_sorted[0]
    else:
        median = p95 = 0

    nonidle_total = sum(c for c, sym in syms if "esp_cpu_wait_for_intr" not in sym)
    summary = {
        "fork": fork_dir.name,
        "presses": presses,
        "refreshes_emitted": len(refreshes),
        "refresh_ms_median": median,
        "refresh_ms_p95": p95,
        "samples_total": n_samples,
        "samples_active": nonidle_total,
        "active_pct": (100.0 * nonidle_total / n_samples) if n_samples else 0,
        "top10_active_symbols": [
            {"count": c, "pct_total": round(100 * c / max(1, n_samples), 2),
             "pct_active": round(100 * c / max(1, nonidle_total), 2),
             "symbol": sym}
            for c, sym in syms if "esp_cpu_wait_for_intr" not in sym
        ][:10],
    }

    out_dir = WORKSPACE / "measurements" / "profiles"
    out_dir.mkdir(parents=True, exist_ok=True)
    svg = out_dir / f"{fork_dir.name}__cross-fork-down{presses}__gptimer.svg"
    flamegraph_svg(syms, svg)

    json_path = out_dir / f"{fork_dir.name}__cross-fork-down{presses}.json"
    summary["frame_dir"] = str(frame_dir)
    summary["frames_captured"] = len(captured_frames)
    json_path.write_text(json.dumps(summary, indent=2))

    # Assemble video into .videos/raw/ with the standard naming. Always
    # produce *something*, even if only the baseline frame was captured —
    # in that case ffmpeg still produces a 2 s video showing the home screen
    # (single frame held). Realtime when we have multiple frames.
    video_path = (WORKSPACE / ".videos" / "raw" /
                  f"{fork_dir.name}__cross-fork-buttons__balanced__{ts_slug}.mp4")
    video_path.parent.mkdir(parents=True, exist_ok=True)
    if len(captured_frames) >= 2:
        try:
            make_video(frame_dir, video_path, fps=1.0, realtime=True, last_hold_s=1.0)
            summary["video"] = str(video_path)
        except Exception as e:
            summary["video_error"] = str(e)
            print(f"   video assembly failed: {e}")
    elif len(captured_frames) == 1:
        # Single frame: hold for 2 s. ffmpeg can build a video from one image.
        try:
            single = next(frame_dir.glob("*.png"))
            subprocess.run(
                ["ffmpeg", "-y", "-loop", "1", "-i", str(single),
                 "-t", "2", "-pix_fmt", "yuv420p", "-r", "1", str(video_path)],
                check=True, capture_output=True)
            summary["video"] = str(video_path)
            summary["video_note"] = "single-frame (no refresh during workload)"
        except Exception as e:
            summary["video_error"] = f"single-frame ffmpeg failed: {e}"
    else:
        summary["video_error"] = "no frames captured at all"

    print(f"   wrote {svg}")
    print(f"   wrote {json_path}")
    print(f"   wrote {len(captured_frames)} frames -> {frame_dir}")
    if "video" in summary:
        print(f"   wrote video {summary['video']}")
    print(f"   refreshes={len(refreshes)} median={median}ms active={nonidle_total}/{n_samples} ({summary['active_pct']:.1f}%)")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="/dev/xteink")
    ap.add_argument("--forks", nargs="+",
                    default=["crosspoint-reader", "papyrix-reader", "snapix"])
    ap.add_argument("--presses", type=int, default=8)
    ap.add_argument("--hz", type=int, default=1000)
    ap.add_argument("--no-flash", action="store_true",
                    help="skip flashing; assumes the right firmware is already on")
    args = ap.parse_args()

    log_dir = WORKSPACE / "measurements" / "logs"
    summaries = []
    for fork_name in args.forks:
        fork_dir = WORKSPACE / fork_name
        if not fork_dir.exists():
            print(f"SKIP: {fork_dir} not found")
            continue
        if not args.no_flash:
            if not flash(fork_dir, args.port):
                continue
        time.sleep(2)  # let device fully reset
        s = profile_fork(fork_dir, args.port, args.presses, args.hz, log_dir)
        summaries.append(s)

    print("\n" + "=" * 64)
    print("CROSS-FORK SUMMARY")
    print("=" * 64)
    print(f"{'fork':<22} {'rfsh#':>5} {'p50ms':>6} {'p95ms':>6} {'sampN':>6} {'actN':>5} {'act%':>6}")
    for s in summaries:
        print(f"{s['fork']:<22} {s['refreshes_emitted']:>5} "
              f"{s['refresh_ms_median']:>6} {s['refresh_ms_p95']:>6} "
              f"{s['samples_total']:>6} {s['samples_active']:>5} "
              f"{s['active_pct']:>5.1f}%")

    out = WORKSPACE / "measurements" / "profiles" / "cross-fork-summary.json"
    out.write_text(json.dumps(summaries, indent=2))
    print(f"\nfull summary: {out}")


if __name__ == "__main__":
    main()
