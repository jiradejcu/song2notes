"""Record this machine's audio output (what you hear) to WAV files.

Uses WASAPI loopback on Windows (via the `soundcard` package), so it must be
run with native Windows Python, not inside WSL.

Examples:
    python record_output.py                       # record until Ctrl+C
    python record_output.py -d 30                 # record 30 seconds
    python record_output.py --wait --stop-after-silence 3 -n my_song
        # start when sound begins (press play in Spotify), stop after 3 s of silence
    python record_output.py --split-on-track-change --wait
        # one file per Spotify episode/track, named after its title
"""
from __future__ import annotations

import argparse
import faulthandler
import queue
import re
import sys
import time
import warnings
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np
import soundcard as sc
import soundfile as sf

DEFAULT_DIR = Path(__file__).resolve().parent / "input"

# A crash inside a native library (soundcard/winrt/libsndfile) otherwise exits
# silently; this prints the Python stack of every thread instead.
faulthandler.enable(all_threads=True)
MAX_KEPT_GAP = 5.0  # seconds of silence kept inside a file when trimming is on
SFC_SET_UPDATE_HEADER_AUTO = 0x1061  # libsndfile command id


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


def safe_filename(name: str, max_len: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    return name[:max_len].rstrip(". ") or "untitled"


def unique_path(directory: Path, stem: str) -> Path:
    path = directory / f"{stem}.wav"
    n = 2
    while path.exists():
        path = directory / f"{stem} ({n}).wav"
        n += 1
    return path


class Take:
    """One output WAV file. Optionally holds back silence so it can be trimmed."""

    def __init__(self, path: Path, sr: int, trim: bool):
        self.path, self.sr, self.trim = path, sr, trim
        self.file = sf.SoundFile(path, "w", samplerate=sr, channels=2, subtype="PCM_16")
        # Rewrite the WAV header's length fields after every write, so the file
        # is playable while still recording and survives the process being killed.
        sf._snd.sf_command(self.file._file, SFC_SET_UPDATE_HEADER_AUTO, sf._ffi.NULL, 1)
        self.written = 0
        self.pending: list[np.ndarray] = []  # silent chunks not yet written
        self.pending_frames = 0

    def add(self, data: np.ndarray, loud: bool) -> None:
        if not self.trim:
            self._write(data)
            return
        if loud:
            for chunk in self.pending:
                self._write(chunk)
            self.pending, self.pending_frames = [], 0
            self._write(data)
        else:
            self.pending.append(data)
            self.pending_frames += len(data)
            # Long gaps (pauses, waiting between episodes) are not kept in full.
            while self.pending_frames > MAX_KEPT_GAP * self.sr:
                self.pending_frames -= len(self.pending.pop(0))

    def _write(self, data: np.ndarray) -> None:
        self.file.write(data)
        self.written += len(data)

    def close(self) -> None:
        if self.trim and self.written:
            # Keep up to half a second of the trailing silence.
            tail = np.concatenate(self.pending)[: self.sr // 2] if self.pending else None
            if tail is not None:
                self._write(tail)
        elif self.pending:
            for chunk in self.pending:
                self._write(chunk)
        self.file.close()
        if self.written == 0:
            self.path.unlink(missing_ok=True)
            print(f"\n  (nothing recorded, removed {self.path.name})")
        else:
            print(f"\n  Saved {self.written / self.sr:.1f} s -> {self.path}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Record system audio output to WAV files.")
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_DIR,
                   help=f"Folder to write to (default: {DEFAULT_DIR}).")
    p.add_argument("-n", "--name", help="File name without extension (default: timestamp).")
    p.add_argument("-d", "--duration", type=float, help="Stop after this many seconds in total.")
    p.add_argument("--wait", action="store_true",
                   help="Don't start writing a file until sound is detected.")
    p.add_argument("--stop-after-silence", type=float, metavar="SEC",
                   help="Stop after SEC seconds of continuous silence (once sound has started).")
    p.add_argument("--threshold-db", type=float, default=-50.0,
                   help="Level below which audio counts as silence (default: -50 dBFS).")
    p.add_argument("--split-on-track-change", action="store_true",
                   help="Start a new file, named after the episode/track title, whenever "
                        "the media player switches tracks.")
    p.add_argument("--media-app", default="spotify",
                   help="With --split-on-track-change: which app's media session to follow "
                        "(substring of its app id; use 'chrome' or 'msedge' for the web "
                        "player). Default: spotify.")
    p.add_argument("--skip-current", action="store_true",
                   help="With --split-on-track-change: don't record the track already playing "
                        "at start (it would be partial); begin at the next one.")
    p.add_argument("--pre-roll", type=float, default=5.0, metavar="SEC",
                   help="With --split-on-track-change: write audio SEC seconds late so the "
                        "start of each new track, played before the change is reported, "
                        "goes into its file (default: 5).")
    p.add_argument("--samplerate", type=int, default=48000)
    p.add_argument("--device", help="Record a specific output device (substring of its name).")
    p.add_argument("--list", action="store_true", help="List output devices and exit.")
    args = p.parse_args(argv)

    if args.list:
        list_devices()
        return 0

    speaker, loopback = find_loopback(args.device)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    split = args.split_on_track_change

    sr = args.samplerate
    block = sr // 10  # 100 ms chunks
    threshold = 10 ** (args.threshold_db / 20)
    max_frames = int(args.duration * sr) if args.duration else None
    silence_limit = int(args.stop_after_silence * sr) if args.stop_after_silence else None
    trim = bool(args.wait or silence_limit or split)

    watcher = None
    if split:
        from media_watch import MediaWatcher
        watcher = MediaWatcher(args.media_app).start()

    print(f"Capturing: {speaker.name}")
    if split:
        print(f"Following media session of '{args.media_app}' - one file per track.")
        print("Waiting for a track to play..." if not args.skip_current
              else "Skipping the current track; recording starts at the next one.")

    take: Take | None = None
    total = 0
    silent_run = 0
    started = not args.wait
    first_track = True
    stop = False
    # Audio is written `delay` frames late. When the track changes, the
    # buffered audio is split at the silent gap between tracks, so the start of
    # the new track (played before the change was reported) lands in its file.
    delay = int(args.pre_roll * sr) if split else 0
    buffer: deque[tuple[np.ndarray, bool]] = deque()
    buffered = 0

    def open_take(stem: str) -> Take:
        path = (unique_path(args.output_dir, safe_filename(stem)) if split
                else args.output_dir / f"{stem}.wav")
        if not split and path.exists():
            sys.exit(f"{path} already exists; choose another --name.")
        print(f"\nWriting:   {path}")
        print("Waiting for sound..." if not started else "Recording... (Ctrl+C to stop)")
        return Take(path, sr, trim)

    def process(data: np.ndarray, loud: bool) -> None:
        nonlocal started, total, silent_run, stop
        if take is None or stop:
            return
        if not started:
            if not loud:
                return
            started = True
            print("\nSound detected, recording... (Ctrl+C to stop)")
        if max_frames is not None:
            data = data[: max_frames - total]
        take.add(data, loud)
        total += len(data)
        silent_run = 0 if loud else silent_run + len(data)
        if silence_limit and silent_run >= silence_limit:
            print("\nSilence detected, stopping.")
            stop = True
        if max_frames is not None and total >= max_frames:
            stop = True

    def split_point() -> int:
        """Index in `buffer` where the new track starts: the end of the last
        silent run of >= 0.5 s (else of any silence). len(buffer) if none."""
        flags = [loud for _, loud in buffer]
        best_any = best_long = None
        i = len(flags)
        while i > 0:
            if flags[i - 1]:
                i -= 1
                continue
            run_end = i
            while i > 0 and not flags[i - 1]:
                i -= 1
            if best_any is None:
                best_any = run_end
            if (run_end - i) * block >= sr // 2:
                best_long = run_end
                break
        cut = best_long if best_long is not None else best_any
        return len(flags) if cut is None else cut

    def drain(n: int) -> None:
        nonlocal buffered
        for _ in range(n):
            data, loud = buffer.popleft()
            buffered -= len(data)
            process(data, loud)

    if not split:
        take = open_take(args.name or datetime.now().strftime("recording_%Y%m%d_%H%M%S"))

    # soundcard warns about discontinuities when nothing is playing; that's expected.
    warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)
    try:
        with loopback.recorder(samplerate=sr, channels=2, blocksize=block) as rec:
            while not stop:
                data = rec.record(numframes=block)
                peak = float(np.max(np.abs(data))) if data.size else 0.0
                buffer.append((data, peak >= threshold))
                buffered += len(data)

                if watcher is not None:
                    track = None
                    try:
                        while True:  # take only the latest change
                            track = watcher.changes.get_nowait()
                    except queue.Empty:
                        pass
                    if track is not None:
                        print(f"\nNow playing: {track.label()}")
                        if take is not None:
                            drain(split_point())  # the old track's remaining audio
                            take.close()
                            take = None
                        else:
                            drain(split_point())  # discard: nothing being recorded
                        if first_track and args.skip_current:
                            print("  (skipped: already playing at start)")
                        else:
                            started = not args.wait
                            silent_run = 0
                            take = open_take(track.title)
                        first_track = False

                while buffered > delay and buffer:
                    drain(1)
                if take is not None:
                    print(f"\r  {take.written / sr:7.1f} s  level {20 * np.log10(peak + 1e-9):6.1f} dB",
                          end="", flush=True)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if not stop:
            drain(len(buffer))
        if take is not None:
            take.close()
        if watcher is not None:
            watcher.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
