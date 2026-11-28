"""Build check: real speech through the real recognizer.

Usage: python tests/voice_check.py <folder of spoken .wav files>
Each file is named for what it says ("tracker_stop.wav", "noise_please_stop.wav").
Files starting "noise_" must give no command.  A clarinet-like tone plays
before each phrase, as in a take.  Prints ::notice/::error lines for the build log.
"""
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clarinet_tone import voice as VC  # noqa: E402

folder = Path(sys.argv[1])
bad = 0
for wav in sorted(folder.glob("*.wav")):
    x, sr = sf.read(str(wav), dtype="float32", always_2d=True)
    x = x[:, 0]
    t48 = np.arange(int(len(x) * 48000 / sr)) / 48000
    speech = np.interp(t48, np.arange(len(x)) / sr, x).astype(np.float32)
    k = np.arange(48000 * 2) / 48000
    tone = sum(0.3 / h * np.sin(2 * np.pi * 233.08 * h * k) for h in (1, 3, 5, 7)).astype(np.float32)
    quiet = np.zeros(48000, np.float32)
    audio = np.concatenate([tone, quiet[:24000], speech, quiet, quiet])
    got = []
    lst = VC.Listener(lambda w, h: got.append((w, h)))
    speech_at = len(tone) + len(quiet) // 2
    for i in range(0, len(audio), 1024):
        lst.feed(audio[i:i + 1024], 1_000_000 + i)
        time.sleep(0.002)
    deadline = time.time() + 20
    while not lst.q.empty() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)
    lst.stop()
    name = wav.stem
    want = None if name.startswith("noise_") else ("yes" if name == "yes" else name.split("_", 1)[1])
    words = [w for w, _ in got]
    ok = words == ([want] if want else [])
    if ok and want:
        off = (got[0][1] - 1_000_000 - speech_at) / 48000
        ok = -0.4 < off < 0.8          # the cut point lands where the speech starts
        print(f"::notice::{name}: heard {words}, start {off:+.2f} s from the speech")
    else:
        print(f"::{'notice' if ok else 'error'}::{name}: heard {words}, wanted {want}")
    bad += not ok
sys.exit(1 if bad else 0)
