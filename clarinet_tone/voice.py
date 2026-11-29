"""Voice commands: say "Tracker," then a command.

Listens to the same Snowball that records.  Speech recognition runs on this
PC (Vosk, small English model, about 40 MB, downloaded once); nothing goes to
the internet.  Only the listed phrases count, so a note on the clarinet or a
remark to someone in the room does not set off a button.
"""
import json
import os
import queue
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

WAKE = "tracker"
COMMANDS = ("record", "pause", "resume", "stop", "discard", "live", "close")
YES = "yes"
MIN_CONF = 0.5          # every word of a command must be heard at least this surely
RATE = 16000            # the recognizer's rate; the mic runs at 48000
MODEL_NAME = "vosk-model-small-en-us-0.15"
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"


def model_dir() -> Path:
    root = Path(os.environ.get("APPDATA", Path.home() / ".config"))
    return root / "ClarinetTone" / MODEL_NAME


def model_ready(d: Path | None = None) -> bool:
    d = d or model_dir()
    return (d / "am").is_dir() and (d / "conf").is_dir()


def download_model(progress=None, url: str = MODEL_URL, dest: Path | None = None) -> Path:
    """Download and unpack the speech model.  progress(done_bytes, total_bytes)."""
    dest = dest or model_dir()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / (MODEL_NAME + ".zip.part")
    req = urllib.request.Request(url, headers={"User-Agent": "ClarinetTone"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    unpack = dest.parent / (MODEL_NAME + ".unpack")
    shutil.rmtree(unpack, ignore_errors=True)
    with zipfile.ZipFile(tmp) as z:
        z.extractall(unpack)
    inner = next((p for p in unpack.rglob("am") if p.is_dir()), None)
    if inner is None:
        raise RuntimeError("The speech model download was not complete.")
    shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(inner.parent), str(dest))
    shutil.rmtree(unpack, ignore_errors=True)
    tmp.unlink(missing_ok=True)
    return dest


def grammar() -> list[str]:
    return [f"{WAKE} {c}" for c in COMMANDS] + [YES, "[unk]"]


def parse(result: dict) -> str | None:
    """A recognizer result -> "stop", "yes", ... or None.  Every word must be sure enough."""
    words = result.get("result") or []
    text = " ".join(w.get("word", "") for w in words) or result.get("text", "")
    if not words or any(w.get("conf", 0) < MIN_CONF for w in words):
        return None
    parts = text.split()
    if parts == [YES]:
        return YES
    if len(parts) == 2 and parts[0] == WAKE and parts[1] in COMMANDS:
        return parts[1]
    return None


class Decimator:
    """48000 -> 16000 Hz: low-pass below 7 kHz, then keep every third sample."""

    def __init__(self, factor: int = 3, taps: int = 63):
        self.f = factor
        n = np.arange(taps) - (taps - 1) / 2
        cutoff = 7000 / 48000
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
        self.h = (h / h.sum()).astype(np.float32)
        self.tail = np.zeros(taps - 1, np.float32)
        self.phase = 0

    def __call__(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate([self.tail, x.astype(np.float32)])
        y = np.convolve(buf, self.h, mode="valid")         # len(x) outputs
        self.tail = buf[-(len(self.h) - 1):]
        out = y[self.phase::self.f]
        self.phase = (self.phase - len(x)) % self.f
        return out


class Listener:
    """Feeds mic audio to the recognizer in its own thread.

    feed() is called from the audio callback with each block and the mic
    sample number where it starts.  on_command(word, heard_at) is called
    from the listening thread; heard_at is the mic sample number (48 kHz)
    where the spoken command began, so a take can be cut there.
    """

    def __init__(self, on_command, model_path: Path | None = None, recognizer=None):
        self.on_command = on_command
        if recognizer is None:
            from vosk import Model, KaldiRecognizer, SetLogLevel
            SetLogLevel(-1)
            self._model = Model(str(model_path or model_dir()))
            recognizer = KaldiRecognizer(self._model, RATE, json.dumps(grammar()))
            recognizer.SetWords(True)
        self.rec = recognizer
        self.q: queue.Queue = queue.Queue(maxsize=400)    # about 8 s of 1024-sample blocks
        self.dec = Decimator()
        self.fed = 0                 # 16 kHz samples given to the recognizer
        self.marks: list[tuple[int, int]] = []    # (fed, heard) at the start of each block
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def feed(self, block: np.ndarray, heard_at: int) -> None:
        try:
            self.q.put_nowait((heard_at, block))
        except queue.Full:
            pass

    def stop(self) -> None:
        self.running = False

    def heard_index(self, seconds: float) -> int:
        """Recognizer time (seconds since it started) -> mic sample number."""
        fed = int(seconds * RATE)
        best = None
        for f, h in self.marks:
            if f <= fed:
                best = (f, h)
            else:
                break
        if best is None:
            return self.marks[0][1] if self.marks else 0
        return best[1] + (fed - best[0]) * 3

    def _loop(self) -> None:
        while self.running:
            try:
                heard_at, block = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            y = self.dec(block)
            self.marks.append((self.fed, heard_at))
            if len(self.marks) > 2000:
                del self.marks[:1000]
            self.fed += len(y)
            pcm = (np.clip(y, -1, 1) * 32767).astype("<i2").tobytes()
            try:
                if self.rec.AcceptWaveform(pcm):
                    self._handle(json.loads(self.rec.Result()))
            except Exception:
                continue

    def _handle(self, result: dict) -> None:
        word = parse(result)
        if word:
            start = result["result"][0].get("start", 0.0)
            try:
                self.on_command(word, self.heard_index(start))
            except Exception:
                pass
