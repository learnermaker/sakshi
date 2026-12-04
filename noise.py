"""Noisy copies of the test audio for the noise test (AT-12). Pure standard library, fixed seed, all noise made by us.

    python noise.py     reads runtime/audio, writes runtime/audio-<condition> for every entry of CONDITIONS

Noise = babble (the 5 neutral TTS lines B1..B5, overlapped at random offsets) plus brown-noise room hum 6 dB lower.
n15, n5: 15 and 5 dB SNR over the whole clip (silences included). a5, a0, am5: SNR over speech frames only, at 5, 0 and
-5 dB. p15, p5, pa5, pa0, pam5: the same mixes passed through a phone channel (300 to 3400 Hz band-pass, down to
8 kHz and back, linear)."""
import array
import json
import math
import random
import wave
from pathlib import Path

import sakshi

RUNTIME = Path(__file__).with_name("runtime")
SEED = 20261203
FRAME = 480  # 20 ms at 24 kHz
# (name, SNR dB, through phone channel, SNR over speech frames only). n and p are the first set, measured over the whole clip.
CONDITIONS = (("n15", 15, False, False), ("n5", 5, False, False), ("p15", 15, True, False), ("p5", 5, True, False),
              ("a5", 5, False, True), ("a0", 0, False, True), ("am5", -5, False, True),
              ("pa5", 5, True, True), ("pa0", 0, True, True), ("pam5", -5, True, True))


def read(path):
    with wave.open(str(path)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2, f"{path} is not 16-bit mono"
        return list(array.array("h", w.readframes(w.getnframes()))), w.getframerate()


def write(path, samples, rate):
    scale = min(1.0, 32767 / max(1, max(abs(s) for s in samples)))  # shrink everything together: SNR is kept
    data = array.array("h", (round(s * scale) for s in samples))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())


def rms(x):
    return math.sqrt(sum(s * s for s in x) / len(x)) or 1e-9


def unit(x):
    r = rms(x)
    return [s / r for s in x]


def babble(lines, n, rng):
    mix = [0.0] * n
    for line in lines:
        gain, line = rng.uniform(0.5, 1.0), unit(line)
        start = rng.randrange(len(line))
        for i in range(n):
            mix[i] += gain * line[(start + i) % len(line)]
    return unit(mix)


def brown(n, rng):
    x, out = 0.0, []
    for _ in range(n):
        x = 0.995 * x + rng.gauss(0, 1)  # leaky integral of white noise
        out.append(x)
    return unit(out)


def branch_noise(lines, n, rng):
    return [b + 0.5 * h for b, h in zip(babble(lines, n, rng), brown(n, rng))]


def active_rms(x):
    """RMS over the speech frames only: 20 ms frames (at 24 kHz) whose own RMS is above 10 % of the loudest frame."""
    frames = [x[i:i + FRAME] for i in range(0, len(x), FRAME)]
    levels = [rms(f) for f in frames]
    loud = [s for f, level in zip(frames, levels) if level > 0.1 * max(levels) for s in f]
    return rms(loud)


def mix(signal, noise, snr_db, active=True):
    """active: SNR over speech frames (what a listener hears while someone talks); otherwise over the whole clip."""
    k = (active_rms(signal) if active else rms(signal)) / rms(noise) / 10 ** (snr_db / 20)
    return [s + k * n for s, n in zip(signal, noise)]


def biquad(x, kind, f0, rate, q=0.7071):
    w = 2 * math.pi * f0 / rate
    alpha, c = math.sin(w) / (2 * q), math.cos(w)
    b0, b1 = ((1 - c) / 2, 1 - c) if kind == "low" else ((1 + c) / 2, -(1 + c))
    a0, a1, a2 = 1 + alpha, -2 * c, 1 - alpha
    out, x1, x2, y1, y2 = [], 0.0, 0.0, 0.0, 0.0
    for s in x:
        y = (b0 * s + b1 * x1 + b0 * x2 - a1 * y1 - a2 * y2) / a0
        out.append(y)
        x2, x1, y2, y1 = x1, s, y1, y
    return out


def phone(x, rate):
    assert rate % 8000 == 0, "phone channel needs a rate that is a multiple of 8 kHz"
    for kind, f0 in (("high", 300), ("high", 300), ("low", 3400), ("low", 3400)):
        x = biquad(x, kind, f0, rate)
    step = rate // 8000
    low = x[::step]
    out = []
    for i in range(len(x)):
        j, frac = divmod(i, step)
        a, b = low[min(j, len(low) - 1)], low[min(j + 1, len(low) - 1)]
        out.append(a + (b - a) * frac / step)
    return out


def looped(x, n, rng):
    start = rng.randrange(len(x))
    return [x[(start + i) % len(x)] for i in range(n)]


def room_bed(folder, bed, events, n, rng):
    """A noise bed from a folder of WAVs of any origin: the `bed` files loop for the whole clip, each `events` file
    plays once at a random offset (wrapping). Every part is levelled to the same RMS first. Rates must match the speech."""
    out = unit([sum(g) for g in zip(*(looped(unit(read(folder / f"{name}.wav")[0]), n, rng) for name in bed))])
    for name in events:
        sound = unit(read(folder / f"{name}.wav")[0])[:n]
        at = rng.randrange(n)
        for i, v in enumerate(sound):
            out[(at + i) % n] += 0.7 * v
    return out


def main(argv=None):
    """Default: the Gemini TTS set in runtime/audio with babble. With --speech-dir and --noise-dir: any folder of speech
    WAVs (named by case id) over a bed made from any folder of ambience WAVs, written to runtime/audio-<prefix>-<condition>."""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--speech-dir", type=Path, default=RUNTIME / "audio")
    ap.add_argument("--noise-dir", type=Path)
    ap.add_argument("--bed", default="", help="comma-separated names (no .wav) of the files that loop")
    ap.add_argument("--events", default="", help="comma-separated names of the files that play once")
    ap.add_argument("--prefix", default="", help="output folders are audio-<prefix>-<condition>")
    ap.add_argument("--conditions", default="", help="comma-separated subset of CONDITIONS")
    args = ap.parse_args(argv)
    audio = args.speech_dir
    cases = json.loads((sakshi.DATA / "claim-cases.json").read_text(encoding="utf-8"))["cases"]
    if args.noise_dir:
        bed, events = [n for n in args.bed.split(",") if n], [n for n in args.events.split(",") if n]
        assert bed, "give --bed"
    else:
        lines = [read(p)[0] for p in sorted((RUNTIME / "audio").glob("B?.wav"))]
        assert 4 <= len(lines) <= 6, "make the five babble clips B1..B5 first"
    chosen = [c for c in CONDITIONS if not args.conditions or c[0] in args.conditions.split(",")]
    for name, snr, through_phone, active in chosen:
        out = RUNTIME / (f"audio-{args.prefix}-{name}" if args.prefix else f"audio-{name}")
        out.mkdir(exist_ok=True)
        for case in cases:
            signal, rate = read(audio / f"{case['id']}.wav")
            rng = random.Random(f"{SEED}-{case['id']}")  # same noise for every condition of one case
            noise = room_bed(args.noise_dir, bed, events, len(signal), rng) if args.noise_dir                 else branch_noise(lines, len(signal), rng)
            noisy = mix(signal, noise, snr, active)
            write(out / f"{case['id']}.wav", phone(noisy, rate) if through_phone else noisy, rate)
        print("wrote", out)


if __name__ == "__main__":
    main()
