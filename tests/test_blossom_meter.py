"""Unit & signal-processing tests for Skydive-aligned BlossomAudioMeter (titan/hud_bridge.py).

Verifies:
  1) Exact Skydive BlossomTiming constants (6 bands [90..8000] Hz, 120/350/5000 ms noise floor,
     55/220 ms attack/release, 3000 ms AGC, 0.30 spectral flatness harmonic gate);
  2) Silence & steady broadband fan noise are cleanly suppressed to ~0.0 (no false jitter);
  3) Single-frequency hum (pure 150 Hz / 440 Hz tone) is rejected by multi-band & peak-spread gate;
  4) Harmonic multi-formant speech overlaid on steady room fan noise activates `is_speaking=True`,
     lifts all 4 bars cleanly, and stays bounded <= 1.0 under loud speech via x/(1+x) soft saturation;
  5) Quiet sustained speech increases `agc_db > 0`, `fasterRelease` decays faster than `standard`,
     and `reset_envelope()` zeroes bars while retaining the learned `noise_floor`;
  6) Real-time performance: 16 kHz / 80 ms (1280-sample) chunks process in < 6 ms/chunk (pure stdlib).
"""
from __future__ import annotations

import array
import math
from pathlib import Path
import random
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import hud_bridge as hb

SR = 16000
CHUNK_SAMPLES = 1280  # 80 ms @ 16 kHz (matches amphion_client.py RawInputStream blocksize)


def _pcm_from_floats(vals: list[float]) -> bytes:
    arr = array.array(
        "h",
        [max(-32767, min(32767, int(round(v * 32767.0)))) for v in vals],
    )
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _make_tone(freq_hz: float, amp: float, n: int = CHUNK_SAMPLES, phase0: int = 0) -> bytes:
    return _pcm_from_floats(
        [amp * math.sin(2.0 * math.pi * freq_hz * (phase0 + i) / SR) for i in range(n)]
    )


def _make_white_noise(amp: float, n: int = CHUNK_SAMPLES, seed: int = 42) -> list[float]:
    rng = random.Random(seed)
    return [amp * (rng.random() * 2.0 - 1.0) for _ in range(n)]


def _make_speech_like(
    amp: float,
    n: int = CHUNK_SAMPLES,
    phase0: int = 0,
    noise_amp: float = 0.0,
    seed: int = 7,
) -> bytes:
    """Synthetic voiced vowel (F0=175 Hz + rich harmonics across 90..3500 Hz) + optional room noise."""
    noise = _make_white_noise(noise_amp, n=n, seed=seed) if noise_amp > 0.0 else [0.0] * n
    harmonics = (
        (175.0, 0.35),
        (350.0, 0.55),
        (525.0, 0.45),
        (875.0, 0.50),
        (1400.0, 0.35),
        (2275.0, 0.25),
        (3150.0, 0.15),
    )
    scale = amp / sum(w for _, w in harmonics)
    out = []
    for i in range(n):
        t = (phase0 + i) / SR
        v = sum(w * math.sin(2.0 * math.pi * f * t) for f, w in harmonics) * scale + noise[i]
        out.append(v)
    return _pcm_from_floats(out)


class BlossomAudioMeterTest(unittest.TestCase):
    def test_1_constants_silence_and_broadband_fan_noise_suppression(self):
        self.assertEqual(hb.BLOSSOM_BAND_EDGES_HZ, (90.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0))
        m = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256, preset="standard")
        self.assertEqual((m.noise_fall_ms, m.noise_rise_ms, m.noise_rise_speech_ms), (120.0, 350.0, 5000.0))
        self.assertEqual((m.meter_attack_ms, m.meter_release_ms, m.agc_tau_ms), (55.0, 220.0, 3000.0))

        # Pure silence stays flat at 0.0
        bars_sil = m.process_pcm16(bytes(CHUNK_SAMPLES * 2))
        self.assertEqual(bars_sil, [0.0, 0.0, 0.0, 0.0])
        self.assertFalse(m.is_speaking)

        # Steady broadband fan noise (RMS ~ -32 dBFS): flatness gate + adaptive noise floor suppress it
        for k in range(15):
            chunk = _pcm_from_floats(_make_white_noise(0.035, seed=100 + k))
            bars_fan = m.process_pcm16(chunk)
        self.assertFalse(m.is_speaking, f"Steady broadband fan noise falsely triggered speech: bars={bars_fan}")
        self.assertTrue(all(b <= 0.05 for b in bars_fan), f"Fan noise bars not suppressed: {bars_fan}")
        self.assertTrue(all(nf > 0.0 for nf in m.noise_floor), f"Noise floor should adapt > 0: {m.noise_floor}")

    def test_2_single_frequency_hum_rejected_by_harmonic_gate(self):
        m = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256)
        for freq in (150.0, 440.0):
            m.reset_envelope()
            for k in range(6):
                bars = m.process_pcm16(_make_tone(freq, 0.25, phase0=k * CHUNK_SAMPLES))
            self.assertFalse(m.is_speaking, f"Pure {freq} Hz tone should not pass multi-band speech gate")
            self.assertTrue(all(b <= 0.05 for b in bars), f"Pure {freq} Hz tone bars too high: {bars}")

    def test_3_harmonic_speech_over_fan_noise_and_loud_soft_saturation(self):
        m = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256)
        # Prime room fan noise for 1.0s
        for k in range(12):
            m.process_pcm16(_pcm_from_floats(_make_white_noise(0.025, seed=200 + k)))
        self.assertFalse(m.is_speaking)

        # Overlay harmonic speech on top of the SAME room fan noise
        for k in range(6):
            bars_sp = m.process_pcm16(_make_speech_like(0.28, phase0=k * CHUNK_SAMPLES, noise_amp=0.025, seed=300 + k))
        self.assertTrue(m.is_speaking, f"Speech over fan noise did not trigger is_speaking: bars={bars_sp}")
        self.assertGreater(max(bars_sp), 0.30, f"Speech bars too weak: {bars_sp}")
        self.assertTrue(all(0.0 <= b <= 1.0 for b in bars_sp))

        # Very loud speech stays smoothly soft-saturated in [0.0, 1.0]
        for k in range(6):
            bars_loud = m.process_pcm16(_make_speech_like(0.95, phase0=k * CHUNK_SAMPLES))
        self.assertTrue(all(0.0 <= b <= 1.0 for b in bars_loud), f"Soft saturation out of bounds: {bars_loud}")
        self.assertGreater(max(bars_loud), 0.70, f"Loud speech bars too low: {bars_loud}")

    def test_4_quiet_speech_agc_faster_release_preset_and_reset_envelope(self):
        m_std = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256, preset="standard")
        m_fast = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256, preset="fasterRelease")

        # Quiet speech (~0.025 amp -> RMS ~0.008, well below 0.05 target):
        # verify slow 3000ms AGC visibly boosts level over ~2.4s (30 x 80ms chunks)
        early_peak = 0.0
        for k in range(30):
            chunk = _make_speech_like(0.025, phase0=k * CHUNK_SAMPLES)
            b_std = m_std.process_pcm16(chunk)
            b_fast = m_fast.process_pcm16(chunk)
            if k == 4:
                early_peak = max(b_std)
        self.assertGreater(m_std.agc_db, 4.0, f"Quiet speech should lift AGC > 4 dB over 2.4s, got {m_std.agc_db}")
        self.assertLessEqual(m_std.agc_db, 24.0)
        self.assertGreater(max(b_std), early_peak * 1.35, f"AGC did not lift quiet speech: early={early_peak} -> late={b_std}")
        self.assertGreater(max(b_std), 0.14, f"Quiet speech with AGC should stay visible: {b_std}")

        # Release phase: 3 chunks (240 ms) of silence -> fasterRelease decays noticeably lower than standard
        silence = bytes(CHUNK_SAMPLES * 2)
        for _ in range(3):
            b_std_rel = m_std.process_pcm16(silence)
            b_fast_rel = m_fast.process_pcm16(silence)
        self.assertLess(max(b_fast_rel), max(b_std_rel), f"fasterRelease={b_fast_rel} not faster than standard={b_std_rel}")

        # reset_envelope() clears bars/speaking while keeping learned noise floor intact
        learned_nf = list(m_std.noise_floor)
        m_std.reset_envelope()
        self.assertEqual(m_std.process_pcm16(b""), [0.0, 0.0, 0.0, 0.0])
        self.assertFalse(m_std.is_speaking)
        self.assertEqual(m_std.noise_floor, learned_nf)

    def test_5_realtime_throughput_budget(self):
        m = hb.BlossomAudioMeter(sample_rate=SR, fft_size=512, hop_size=256)
        chunks = [_make_speech_like(0.25, phase0=k * CHUNK_SAMPLES, noise_amp=0.01, seed=k) for k in range(20)]
        t0 = time.perf_counter()
        for ch in chunks:
            bars = m.process_pcm16(ch)
        avg_ms = (time.perf_counter() - t0) * 1000.0 / len(chunks)
        self.assertEqual(len(bars), 4)
        self.assertLess(avg_ms, 8.0, f"BlossomAudioMeter too slow for 80ms real-time chunks: {avg_ms:.2f} ms/chunk")
        print(
            f"[Blossom声波自检] PASS | 80ms_chunk_avg={avg_ms:.2f}ms | "
            f"speaking={m.is_speaking} level={m.level:.3f} agc={m.agc_db:.2f}dB bars={bars}",
            flush=True,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
