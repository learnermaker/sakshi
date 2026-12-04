import math
import random
import unittest

import noise


class Noise(unittest.TestCase):
    def test_mix_hits_the_requested_snr(self):
        rng = random.Random(1)
        signal, hum = [math.sin(i / 7) * 1000 for i in range(5000)], noise.brown(5000, rng)
        for snr in (15, 5):
            noisy = noise.mix(signal, hum, snr)
            added = [n - s for n, s in zip(noisy, signal)]
            self.assertAlmostEqual(20 * math.log10(noise.rms(signal) / noise.rms(added)), snr, places=3)

    def test_speech_active_snr_ignores_silence(self):
        rng = random.Random(2)
        speech = [math.sin(i / 7) * 1000 for i in range(4800)]
        signal = speech + [0.0] * 4800  # half silence
        hum = noise.brown(9600, rng)
        active = noise.mix(signal, hum, 5)
        whole = noise.mix(signal, hum, 5, active=False)
        added = [n - s for n, s in zip(active, signal)]
        self.assertAlmostEqual(20 * math.log10(noise.rms(speech) / noise.rms(added)), 5, places=3)
        self.assertGreater(noise.rms([n - s for n, s in zip(active, signal)]),
                           noise.rms([n - s for n, s in zip(whole, signal)]) * 1.3)  # about 3 dB louder noise

    def test_same_seed_same_noise(self):
        lines = [[math.sin(i / k) * 500 for i in range(900)] for k in (3, 5, 7, 11)]
        a, b = (noise.branch_noise(lines, 2000, random.Random(5)) for _ in range(2))
        self.assertEqual(a, b)

    def test_phone_keeps_speech_band_and_cuts_above_it(self):
        rate = 24000
        tone = lambda hz: [math.sin(2 * math.pi * hz * i / rate) for i in range(rate)]
        gain = lambda hz: noise.rms(noise.phone(tone(hz), rate)[2000:]) / noise.rms(tone(hz)[2000:])
        self.assertGreater(gain(1000), 0.7)   # within 3 dB
        self.assertLess(gain(6000), 0.18)     # at least 15 dB down
        self.assertLess(gain(50), 0.1)

    def test_room_bed_is_repeatable_and_has_the_clip_length(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            for name in ("a", "b", "c"):
                noise.write(Path(folder) / f"{name}.wav", [round(1000 * math.sin(i / (3 + len(name)))) for i in range(3000)], 16000)
            make = lambda: noise.room_bed(Path(folder), ["a", "b"], ["c"], 5000, random.Random(3))
            self.assertEqual(len(make()), 5000)
            self.assertEqual(make(), make())


if __name__ == "__main__":
    unittest.main()
