#!/usr/bin/env python3
"""Drive whispr-core over its frame protocol (test harness / reference client).

Protocol: stdin frames [1 byte type][uint32 LE length][payload]
  'S' start (payload: "auto"|"te"|"hi"|"en"), 'A' audio (s16le 16 kHz mono),
  'E' end, 'Q' quit.  stdout: one JSON object per line
  (ready / lang / partial / final / error).

Usage:
  drive_core.py --lang en speech.wav
  drive_core.py --lang auto speech.raw        # raw s16le 16 kHz mono
  drive_core.py --lang te --pace speech.wav   # feed in real time

Prints every event with a timestamp, then a JSON summary line with
model-load time (start -> lang event), end-to-final latency, audio
duration, real-time factor and the core's RSS.
"""
import argparse
import array
import json
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CORE = HERE.parent / "bin" / "whispr-core"
DEFAULT_MODELS = HERE.parent / "models"
CHUNK = 3200  # 100 ms of s16le 16 kHz mono


def frame(kind: bytes, payload: bytes = b"") -> bytes:
    return kind + struct.pack("<I", len(payload)) + payload


def load_pcm(path: Path) -> bytes:
    """Return s16le 16 kHz mono PCM from a .raw file or a 16-bit WAV."""
    if path.suffix.lower() != ".wav":
        return path.read_bytes()
    with wave.open(str(path), "rb") as w:
        nch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise SystemExit(f"only 16-bit WAV supported, got {width * 8}-bit")
    samples = array.array("h")
    samples.frombytes(raw)
    if nch > 1:  # downmix to mono
        samples = array.array("h", (
            int(sum(samples[i:i + nch]) / nch) for i in range(0, len(samples) - nch + 1, nch)))
    if rate != 16000:  # linear-interpolation resample
        out_len = int(len(samples) * 16000 / rate)
        out = array.array("h", bytes(2 * out_len))
        for i in range(out_len):
            pos = i * rate / 16000
            j = int(pos)
            frac = pos - j
            a = samples[j]
            b = samples[j + 1] if j + 1 < len(samples) else a
            out[i] = int(a + (b - a) * frac)
        samples = out
    return samples.tobytes()


class WhisprCore:
    def __init__(self, core=DEFAULT_CORE, models=DEFAULT_MODELS):
        self.t0 = time.monotonic()
        self.proc = subprocess.Popen(
            [str(core), "--models", str(models)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.events = []          # (t_rel_seconds, dict)
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                ev = {"type": "unparsed", "line": line.decode("utf-8", "replace")}
            with self._lock:
                self.events.append((time.monotonic() - self.t0, ev))

    def send(self, kind: bytes, payload: bytes = b""):
        self.proc.stdin.write(frame(kind, payload))
        self.proc.stdin.flush()

    def wait_for(self, kind, timeout=120, after=0):
        """Wait for an event of type `kind` at index >= after; return (index, t, ev)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for i in range(after, len(self.events)):
                    if self.events[i][1].get("type") == kind:
                        return i, self.events[i][0], self.events[i][1]
                    if self.events[i][1].get("type") == "error":
                        raise RuntimeError(f"whispr-core error: {self.events[i][1]}")
            if self.proc.poll() is not None:
                raise RuntimeError(f"whispr-core exited early rc={self.proc.returncode}: "
                                   + self.proc.stderr.read().decode("utf-8", "replace"))
            time.sleep(0.005)
        raise TimeoutError(f"no '{kind}' event within {timeout}s")

    def rss_kib(self):
        try:
            for line in Path(f"/proc/{self.proc.pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        except (FileNotFoundError, ValueError, IndexError):
            pass
        return None

    def transcribe(self, lang: str, pcm: bytes, pace: bool = False):
        """One utterance. Returns (events_slice, timings dict)."""
        with self._lock:
            mark = len(self.events)
        t_start = time.monotonic() - self.t0
        self.send(b"S", lang.encode())
        t_lang = None
        if lang != "auto":  # manual: lang event follows pack load + session start
            _, t_lang, _ = self.wait_for("lang", after=mark)
        for off in range(0, len(pcm), CHUNK):
            self.send(b"A", pcm[off:off + CHUNK])
            if pace:
                time.sleep(0.1)
        t_end_sent = time.monotonic() - self.t0
        self.send(b"E")
        _, t_final, final = self.wait_for("final", after=mark)
        with self._lock:
            events = list(self.events[mark:])
            if t_lang is None:  # auto: lang event arrived during/after feeding
                for t, ev in events:
                    if ev.get("type") == "lang":
                        t_lang = t
                        break
        timings = {
            "audio_s": round(len(pcm) / 2 / 16000, 3),
            "start_to_lang_s": None if t_lang is None else round(t_lang - t_start, 3),
            "feed_s": round(t_end_sent - t_start, 3),
            "end_to_final_s": round(t_final - t_end_sent, 3),
            "total_s": round(t_final - t_start, 3),
            "rtf_total": round((t_final - t_start) / (len(pcm) / 2 / 16000), 3) if pcm else None,
            "final": final.get("text", ""),
            "partials": sum(1 for _, e in events if e.get("type") == "partial"),
            "rss_kib": self.rss_kib(),
        }
        return events, timings

    def quit(self):
        try:
            self.send(b"Q")
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        return self.proc.returncode


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("audio", type=Path, help=".wav (16-bit) or raw s16le 16 kHz mono")
    ap.add_argument("--lang", default="auto", choices=["auto", "te", "hi", "en"])
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--models", type=Path, default=DEFAULT_MODELS)
    ap.add_argument("--pace", action="store_true", help="feed audio in real time")
    args = ap.parse_args()

    pcm = load_pcm(args.audio)
    core = WhisprCore(args.core, args.models)
    core.wait_for("ready")
    events, timings = core.transcribe(args.lang, pcm, pace=args.pace)
    for t, ev in events:
        print(f"[{t:7.3f}s] {json.dumps(ev, ensure_ascii=False)}")
    rc = core.quit()
    print(json.dumps({"summary": timings, "exit_code": rc}, ensure_ascii=False))
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
