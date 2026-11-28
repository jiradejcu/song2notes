"""Record this machine's audio output (what you hear) to a WAV file.

Uses WASAPI loopback on Windows (via the `soundcard` package), so it must be
run with native Windows Python, not inside WSL.

Examples:
    python record_output.py                       # record until Ctrl+C
    python record_output.py -d 30                 # record 30 seconds
    python record_output.py --wait --stop-after-silence 3 -n my_song
        # start when sound begins (press play in Spotify), stop after 3 s of silence
"""
from __future__ import annotations

import argparse
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import soundcard as sc
import soundfile as sf

DEFAULT_DIR = Path(__file__).resolve().parent / "input"


def list_devices() -> None:
    default = sc.default_speaker()
    print("Output devices (use --device with part of the name):")
    for spk in sc.all_speakers():
        mark = "*" if spk.id == default.id else " "
        print(f" {mark} {spk.name}")


def find_loopback(device: str | None):
    speaker = sc.default_speaker()
    if device:
        matches = [s for s in sc.all_speakers() if device.lower() in s.name.lower()]
        if not matches:
            sys.exit(f"No output device matching {device!r}. Use --list to see devices.")
        speaker = matches[0]
    return speaker, sc.get_microphone(id=str(speaker.id), include_loopback=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Record system audio output to a WAV file.")
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_DIR,
                   help=f"Folder to write to (default: {DEFAULT_DIR}).")
    p.add_argument("-n", "--name", help="File name without extension (default: timestamp).")
    p.add_argument("-d", "--duration", type=float, help="Stop after this many seconds.")
    p.add_argument("--wait", action="store_true",
                   help="Don't start writing until sound is detected.")
    p.add_argument("--stop-after-silence", type=float, metavar="SEC",
                   help="Stop after SEC seconds of continuous silence (once sound has started).")
    p.add_argument("--threshold-db", type=float, default=-50.0,
                   help="Level below which audio counts as silence (default: -50 dBFS).")
    p.add_argument("--samplerate", type=int, default=48000)
    p.add_argument("--device", help="Record a specific output device (substring of its name).")
    p.add_argument("--list", action="store_true", help="List output devices and exit.")
    args = p.parse_args(argv)

    if args.list:
        list_devices()
        return 0

    speaker, loopback = find_loopback(args.device)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    name = args.name or datetime.now().strftime("recording_%Y%m%d_%H%M%S")
    path = args.output_dir / f"{name}.wav"
    if path.exists():
        sys.exit(f"{path} already exists; choose another --name.")

    sr = args.samplerate
    block = sr // 10  # 100 ms chunks
    threshold = 10 ** (args.threshold_db / 20)
    max_frames = int(args.duration * sr) if args.duration else None
    silence_limit = int(args.stop_after_silence * sr) if args.stop_after_silence else None

    print(f"Capturing: {speaker.name}")
    print(f"Writing:   {path}")
    print("Waiting for sound..." if args.wait else "Recording... (Ctrl+C to stop)")

    written = 0
    silent_run = 0
    started = not args.wait
    t0 = time.monotonic()
    # soundcard warns about discontinuities when nothing is playing; that's expected.
    warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)
    try:
        with loopback.recorder(samplerate=sr, channels=2, blocksize=block) as rec, \
                sf.SoundFile(path, "w", samplerate=sr, channels=2, subtype="PCM_16") as out:
            while True:
                data = rec.record(numframes=block)
                peak = float(np.max(np.abs(data))) if data.size else 0.0
                loud = peak >= threshold

                if not started:
                    if not loud:
                        continue
                    started = True
                    print("Sound detected, recording... (Ctrl+C to stop)")

                if max_frames is not None:
                    data = data[: max_frames - written]
                out.write(data)
                written += len(data)

                silent_run = 0 if loud else silent_run + len(data)
                if silence_limit and silent_run >= silence_limit:
                    print("\nSilence detected, stopping.")
                    break
                if max_frames is not None and written >= max_frames:
                    break
                print(f"\r  {written / sr:7.1f} s  level {20 * np.log10(peak + 1e-9):6.1f} dB",
                      end="", flush=True)
    except KeyboardInterrupt:
        print("\nStopped.")

    if written == 0:
        path.unlink(missing_ok=True)
        print("Nothing recorded.")
        return 1

    # Trim the trailing silence that triggered the auto-stop.
    if silence_limit and silent_run >= silence_limit:
        keep = max(written - silent_run + sr // 2, 1)
        audio, _ = sf.read(path)
        sf.write(path, audio[:keep], sr, subtype="PCM_16")
        written = keep

    print(f"Saved {written / sr:.1f} s to {path} ({time.monotonic() - t0:.0f} s elapsed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
