"""Fault-isolated local loopback event bridge for FreefallHUD (Module 4A).

Design principles:
- Loopback-only (127.0.0.1 ephemeral port) with per-session token passed via env var.
- Zero external dependencies (Python stdlib only).
- Bidirectional: Python/FocusBrain -> HUD events (state/mic/caption/notice/cursor/chime/draw/answer);
  HUD -> Python control commands (submit/stop/toggle_mic/set_mode/quit).
- Graceful degradation: HUD crash, disconnect, or absence never blocks or breaks voice/desktop execution.
"""
from __future__ import annotations

import array
import asyncio
import contextlib
import hmac
import json
import math
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Awaitable, Callable

HUD_EXE = Path(__file__).resolve().parent / "hud" / "FreefallHUD.exe"


def compute_mic_bars(pcm_bytes: bytes, prev: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)) -> list[float]:
    """Compute 4 lively normalized bar levels [0.0..1.0] from 16 kHz PCM16LE mono bytes without numpy."""
    n_bytes = len(pcm_bytes) // 2 * 2
    if n_bytes < 8:
        return [round(v * 0.6, 3) for v in prev]
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:n_bytes])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    # Split into 4 sub-windows and apply light spectral weighting (adjacent diff energy gives crisp speech feel)
    step = max(1, n // 4)
    raw = []
    for i in range(4):
        lo = i * step
        hi = n if i == 3 else min(n, (i + 1) * step)
        if hi <= lo:
            raw.append(0.0)
            continue
        acc = 0.0
        diff_acc = 0.0
        last = samples[lo]
        for s in samples[lo:hi]:
            acc += s * s
            d = s - last
            diff_acc += d * d
            last = s
        cnt = hi - lo
        rms = math.sqrt(acc / cnt) / 32768.0
        hf = math.sqrt(diff_acc / cnt) / 32768.0
        # Blend RMS and high-frequency delta slightly differently per bar so the 4 columns dance organically
        w_hf = (0.15, 0.35, 0.55, 0.30)[i]
        level = rms * (1.0 - w_hf) + hf * w_hf
        db = 20.0 * math.log10(max(level, 1e-6))
        norm = max(0.0, min(1.0, (db + 52.0) / 34.0))
        raw.append(norm)
    # Fast attack, smooth release
    out = []
    for r, p in zip(raw, prev):
        smoothed = (0.72 * r + 0.28 * p) if r >= p else (0.38 * r + 0.62 * p)
        out.append(round(max(0.0, min(1.0, smoothed)), 3))
    return out


# native Windows BlossomTiming + MicrophoneSpectrumWindows exact constants (calibrated):
#   - 6 speech bands @ 0x140c21d70: [90, 250, 500, 1000, 2000, 4000, 8000] Hz
#   - noiseFall / noiseRise / noiseRiseDuringSpeech @ 0x140aeddb8: 120 / 350 / 5000 ms
#   - meterAttack / meterRelease @ 0x1406469b0: 55 / 220 ms
#   - AGC @ 0x1406469b0: target RMS 0.05, [0, 24] dB, tau = 3000 ms
#   - Soft saturation @ 0x140645b20: x = max(0, 10^(agc/20)*env - 0.003)*11, y = x/(1+x)
#   - Harmonic flatness gate @ 0x1406475a0: geom_mean < 0.30 * arith_mean & peak spread > 2 bins
BLOSSOM_BAND_EDGES_HZ: tuple[float, ...] = (90.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0)
BLOSSOM_PRESETS: dict[str, dict[str, float]] = {
    "standard": {
        "meter_attack_ms": 55.0,
        "meter_release_ms": 220.0,
        "noise_fall_ms": 120.0,
        "noise_rise_ms": 350.0,
        "noise_rise_speech_ms": 5000.0,
        "speech_confirm_s": 0.035,
        "speech_cap_s": 0.120,
        "agc_tau_ms": 3000.0,
    },
    "fasterRelease": {
        "meter_attack_ms": 55.0,
        "meter_release_ms": 130.0,
        "noise_fall_ms": 120.0,
        "noise_rise_ms": 350.0,
        "noise_rise_speech_ms": 5000.0,
        "speech_confirm_s": 0.035,
        "speech_cap_s": 0.120,
        "agc_tau_ms": 3000.0,
    },
    "fasterReleaseAndFade": {
        "meter_attack_ms": 45.0,
        "meter_release_ms": 110.0,
        "noise_fall_ms": 120.0,
        "noise_rise_ms": 350.0,
        "noise_rise_speech_ms": 5000.0,
        "speech_confirm_s": 0.030,
        "speech_cap_s": 0.100,
        "agc_tau_ms": 2500.0,
    },
}


class BlossomAudioMeter:
    """Zero-dependency Skydive-aligned 6-band FFT adaptive noise floor + AGC + 4-bar speech meter."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        fft_size: int = 512,
        hop_size: int = 256,
        preset: str = "standard",
    ) -> None:
        if fft_size <= 0 or (fft_size & (fft_size - 1)) != 0:
            raise ValueError("fft_size must be a power of 2")
        self.sample_rate = int(sample_rate)
        self.fft_size = int(fft_size)
        self.hop_size = max(1, int(hop_size))
        self.hop_dt = self.hop_size / float(self.sample_rate)

        cfg = BLOSSOM_PRESETS.get(preset, BLOSSOM_PRESETS["standard"])
        self.meter_attack_ms = float(cfg["meter_attack_ms"])
        self.meter_release_ms = float(cfg["meter_release_ms"])
        self.noise_fall_ms = float(cfg["noise_fall_ms"])
        self.noise_rise_ms = float(cfg["noise_rise_ms"])
        self.noise_rise_speech_ms = float(cfg["noise_rise_speech_ms"])
        self.speech_confirm_s = float(cfg["speech_confirm_s"])
        self.speech_cap_s = max(float(cfg["speech_cap_s"]), 2.0 * self.speech_confirm_s)
        self.agc_tau_ms = float(cfg["agc_tau_ms"])

        # Precompute Hann window + Skydive power normalization 0.5 / (N * sum(w^2))
        n = self.fft_size
        two_pi_over_n = 2.0 * math.pi / n
        self._window = [0.5 - 0.5 * math.cos(i * two_pi_over_n) for i in range(n)]
        win_sq_sum = sum(w * w for w in self._window)
        self._power_norm = 0.5 / (n * win_sq_sum) if win_sq_sum > 0.0 else 1.0

        # Precompute bit-reversal & stage twiddle factors for iterative radix-2 FFT
        bits = n.bit_length() - 1
        self._bitrev = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(n)]
        self._stages: list[tuple[int, int, list[complex]]] = []
        size = 2
        while size <= n:
            half = size // 2
            ang = -2.0 * math.pi / size
            tw = [complex(math.cos(k * ang), math.sin(k * ang)) for k in range(half)]
            self._stages.append((size, half, tw))
            size <<= 1

        # Map 6 Skydive frequency bands [90, 250, 500, 1000, 2000, 4000, 8000] Hz to FFT bins
        nyq_bins = n // 2
        edges_bins = [
            max(1, min(nyq_bins, int(round(f * n / self.sample_rate))))
            for f in BLOSSOM_BAND_EDGES_HZ
        ]
        self._bands: list[tuple[int, int]] = []
        for idx in range(len(edges_bins) - 1):
            lo = edges_bins[idx]
            hi = max(lo + 1, edges_bins[idx + 1]) if idx < len(edges_bins) - 2 else min(nyq_bins, max(lo + 1, edges_bins[idx + 1]))
            hi = min(nyq_bins, hi)
            if lo >= hi:
                lo = max(1, hi - 1)
            self._bands.append((lo, hi))
        self._flatness_lo = self._bands[1][0]
        self._flatness_hi = self._bands[3][1]

        # Runtime state
        self._pcm_tail: list[float] = []
        self.noise_floor: list[float] = [0.0] * len(self._bands)
        self._noise_seeded: bool = False
        self._speech_hold_s: float = 0.0
        self._env: float = 0.0
        self.agc_db: float = 0.0
        self.is_speaking: bool = False
        self.level: float = 0.0
        self._bar_env: list[float] = [0.0, 0.0, 0.0, 0.0]

    def reset_envelope(self) -> None:
        """Zero dynamic speech bars/envelope on mute while preserving learned room noise floor."""
        self._pcm_tail.clear()
        self._speech_hold_s = 0.0
        self._env = 0.0
        self.is_speaking = False
        self.level = 0.0
        self._bar_env = [0.0, 0.0, 0.0, 0.0]

    def _fft_power(self, frame: list[float]) -> list[float]:
        n = self.fft_size
        w = self._window
        br = self._bitrev
        buf = [complex(frame[br[i]] * w[br[i]], 0.0) for i in range(n)]
        for size, half, tw in self._stages:
            for base in range(0, n, size):
                for k in range(half):
                    t = tw[k] * buf[base + k + half]
                    u = buf[base + k]
                    buf[base + k] = u + t
                    buf[base + k + half] = u - t
        half_n = n // 2
        # Matches AudioMeter_4: power[k] = 4 * (re^2 + im^2)
        return [4.0 * (c.real * c.real + c.imag * c.imag) for c in buf[:half_n]]

    def _passes_harmonic_gate(self, power: list[float], band_excess: list[float], total_excess: float) -> bool:
        """Exact Skydive AudioMeter_5 (0x1406475a0) anti-fan & anti-single-tone harmonic gate."""
        thresh = max(0.04 * total_excess, 1e-8)
        first_peak: int | None = None
        spread_ok = False
        for idx, (lo, hi) in enumerate(self._bands):
            if band_excess[idx] <= thresh or lo >= hi:
                continue
            peak_bin = lo
            peak_val = power[lo]
            for b in range(lo + 1, hi):
                pv = power[b]
                if pv > peak_val:
                    peak_val = pv
                    peak_bin = b
            if first_peak is None:
                first_peak = peak_bin
            elif (peak_bin - first_peak) > 2:
                spread_ok = True
                break
        if not spread_ok:
            return False
        flo, fhi = self._flatness_lo, self._flatness_hi
        cnt = fhi - flo
        if cnt <= 0:
            return False
        arith_sum = 0.0
        log_sum = 0.0
        for b in range(flo, fhi):
            v = power[b]
            if v < 1e-12:
                v = 1e-12
            arith_sum += v
            log_sum += math.log(v)
        geom = math.exp(log_sum / cnt)
        return geom < (0.30 * arith_sum / cnt)

    def _step_frame(self, frame: list[float]) -> None:
        power = self._fft_power(frame)
        norm = self._power_norm
        dt = self.hop_dt

        band_energy = [0.0] * len(self._bands)
        band_excess = [0.0] * len(self._bands)
        active_bands = 0
        low_mid_active = False
        total_excess = 0.0

        for idx, (lo, hi) in enumerate(self._bands):
            e = sum(power[lo:hi]) * norm
            band_energy[idx] = e
            nf = self.noise_floor[idx]
            if e > max(2.0 * nf, 1e-8):
                active_bands += 1
                if idx < 3:
                    low_mid_active = True
            ex = e - 1.35 * nf
            if ex > 0.0:
                band_excess[idx] = ex
                total_excess += ex

        frame_speech = (
            active_bands >= 2
            and low_mid_active
            and total_excess >= 1e-6
            and self._passes_harmonic_gate(power, band_excess, total_excess)
        )

        # Speech confirmation hold (35 ms confirm, 120 ms cap; exp(-4*dt) decay on non-speech)
        if frame_speech:
            self._speech_hold_s = min(self.speech_cap_s, self._speech_hold_s + dt)
            speech_rms = math.sqrt(total_excess) if self._speech_hold_s >= self.speech_confirm_s else 0.0
        else:
            self._speech_hold_s *= math.exp(-4.0 * dt)
            speech_rms = 0.0

        # Asymmetric attack (55 ms) / release (220 ms) envelope
        tau_ms = self.meter_attack_ms if speech_rms > self._env else self.meter_release_ms
        alpha_env = 1.0 - math.exp(-dt / (tau_ms / 1000.0))
        self._env += alpha_env * (speech_rms - self._env)

        # Slow AGC (3000 ms, [0, 24] dB targeting 0.05 RMS) only when speech is confirmed to cap
        if speech_rms > 0.0 and self._speech_hold_s >= self.speech_cap_s:
            desired_db = max(0.0, min(24.0, 20.0 * math.log10(0.05 / speech_rms)))
            alpha_agc = 1.0 - math.exp(-dt / (self.agc_tau_ms / 1000.0))
            self.agc_db += alpha_agc * (desired_db - self.agc_db)

        # Per-band adaptive noise floor tracking (120 ms fall / 350 ms idle rise / 5000 ms speech rise)
        for idx, e in enumerate(band_energy):
            nf = self.noise_floor[idx]
            if not self._noise_seeded and not frame_speech:
                self.noise_floor[idx] = e
            else:
                if e < nf:
                    ntau = self.noise_fall_ms
                elif frame_speech:
                    ntau = self.noise_rise_speech_ms
                else:
                    ntau = self.noise_rise_ms
                alpha_n = 1.0 - math.exp(-dt / (ntau / 1000.0))
                self.noise_floor[idx] = nf + alpha_n * (e - nf)
        if not frame_speech:
            self._noise_seeded = True

        # Skydive AudioMeter_1 soft saturation: x = max(0, 10^(agc/20)*env - 0.003) * 11; y = x / (1 + x)
        gain = 10.0 ** (self.agc_db / 20.0)
        x_lvl = max(0.0, gain * self._env - 0.003) * 11.0
        self.level = x_lvl / (1.0 + x_lvl)
        self.is_speaking = speech_rms > 0.0

        # Project 6 spectral excess bands -> 4 lively HUD bars bounded by soft-saturated overall level
        if self.level <= 0.004:
            target_bars = (0.0, 0.0, 0.0, 0.0)
        else:
            b0 = band_excess[0] + 0.35 * band_excess[1]
            b1 = 0.85 * band_excess[1] + 0.70 * band_excess[2]
            b2 = 0.65 * band_excess[2] + 0.90 * band_excess[3] + 0.45 * band_excess[4]
            b3 = 0.70 * band_excess[4] + 1.00 * band_excess[5]
            raw4 = (b0, b1, b2, b3)
            peak4 = max(raw4)
            if peak4 > 1e-12:
                # Preserve spectral shape across the 4 bars while anchoring peak height to Skydive level
                target_bars = tuple(
                    min(1.0, self.level * (0.32 + 0.88 * math.sqrt(v / peak4)))
                    for v in raw4
                )
            else:
                target_bars = (self.level * 0.75, self.level, self.level * 0.9, self.level * 0.65)

        for i in range(4):
            tb = target_bars[i]
            cur = self._bar_env[i]
            btau = self.meter_attack_ms if tb > cur else self.meter_release_ms
            ba = 1.0 - math.exp(-dt / (btau / 1000.0))
            val = cur + ba * (tb - cur)
            self._bar_env[i] = 0.0 if val < 0.003 else min(1.0, val)

    def process_pcm16(self, pcm_bytes: bytes) -> list[float]:
        """Consume 16 kHz PCM16LE mono bytes and return 4 normalized HUD bar levels [0.0..1.0]."""
        n_bytes = (len(pcm_bytes) // 2) * 2
        if n_bytes < 2:
            return [round(v, 3) for v in self._bar_env]
        samples = array.array("h")
        samples.frombytes(pcm_bytes[:n_bytes])
        if sys.byteorder != "little":
            samples.byteswap()
        inv = 1.0 / 32768.0
        buf = self._pcm_tail
        buf.extend(s * inv for s in samples)

        n = self.fft_size
        hop = self.hop_size
        pos = 0
        total = len(buf)
        while pos + n <= total:
            self._step_frame(buf[pos:pos + n])
            pos += hop
        if pos > 0:
            del buf[:pos]
        return [round(v, 3) for v in self._bar_env]


def _sanitize_json_val(v: Any) -> Any:
    if isinstance(v, float):
        return v if math.isfinite(v) else 0.0
    if isinstance(v, dict):
        return {str(k): _sanitize_json_val(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_sanitize_json_val(x) for x in v]
    return v


def _safe_json_line(payload: dict[str, Any]) -> bytes:
    try:
        txt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError):
        txt = json.dumps(_sanitize_json_val(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (txt + "\n").encode("utf-8")


class HudBridge:
    """Async loopback JSON-Lines hub connecting amphion_client, FocusBrain subprocesses, and FreefallHUD.exe."""

    def __init__(
        self,
        *,
        on_command: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        hud_exe: Path | None = None,
    ) -> None:
        self.token = secrets.token_hex(24)
        self.on_command = on_command
        self.hud_exe = Path(hud_exe) if hud_exe is not None else HUD_EXE
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self._hud_clients: set[asyncio.StreamWriter] = set()
        self._proc: subprocess.Popen | None = None
        self._last_state: dict[str, Any] | None = None
        self._hud_ready = asyncio.Event()
        self.hud_meta: dict[str, Any] = {}
        self._inspect_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._inspect_seq: int = 0
        self.commands: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._closed = False

    async def start(self, *, launch_hud: bool = True, demo: bool = False) -> bool:
        self.server = await asyncio.start_server(self._handle_client, host="127.0.0.1", port=0, limit=256 * 1024)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        if launch_hud and self.hud_exe.is_file():
            return self._spawn_hud(demo=demo)
        return False

    def _spawn_hud(self, *, demo: bool = False) -> bool:
        err_fp = None
        try:
            env = dict(os.environ, FF_HUD_TOKEN=self.token)
            cmd = [str(self.hud_exe), "--port", str(self.port)]
            if demo:
                cmd.append("--demo")
            try:
                runs_dir = self.hud_exe.resolve().parents[2] / "runs"
                runs_dir.mkdir(parents=True, exist_ok=True)
                err_fp = (runs_dir / "hud-stderr.log").open("ab")
            except OSError:
                err_fp = None
            self._proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fp if err_fp is not None else subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except OSError:
            self._proc = None
            return False
        finally:
            if err_fp is not None:
                with contextlib.suppress(OSError):
                    err_fp.close()

    def is_hud_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def restart_hud(self, timeout: float = 4.0) -> bool:
        if self._closed or not self.hud_exe.is_file():
            return False
        if self._proc is not None:
            if self._proc.poll() is None:
                with contextlib.suppress(OSError):
                    self._proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self._proc.wait, 1.0)
            self._proc = None
        self._hud_ready.clear()
        if not self._spawn_hud():
            return False
        ready = await self.wait_hud_ready(timeout=timeout)
        if ready and self._last_state is not None:
            await self.emit(self._last_state)
        return ready

    def child_env(self) -> dict[str, str]:
        if not self.port:
            return {}
        return {"TITAN_HUD_PORT": str(self.port), "TITAN_HUD_TOKEN": self.token}

    async def wait_hud_ready(self, timeout: float = 3.0) -> bool:
        try:
            await asyncio.wait_for(self._hud_ready.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        role = None
        try:
            first = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not first:
                return
            msg = json.loads(first.decode("utf-8", "replace"))
            if not isinstance(msg, dict):
                return
            tok = str(msg.get("token") or "")
            if not hmac.compare_digest(tok, self.token):
                return
            mtype = msg.get("type")
            if mtype == "hello" and msg.get("role") == "hud":
                role = "hud"
                self._hud_clients.add(writer)
                if self._last_state is not None:
                    await self._write_one(writer, self._last_state)
            elif mtype == "hello" and msg.get("role") == "pub":
                role = "pub"
            elif mtype == "pub" and isinstance(msg.get("event"), dict):
                role = "pub"
                await self.emit(msg["event"])
            else:
                return

            while not self._closed:
                line = await reader.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if role == "pub":
                    payload = ev.get("event") if ev.get("type") == "pub" and isinstance(ev.get("event"), dict) else ev
                    if isinstance(payload, dict) and payload.get("type"):
                        await self.emit(payload)
                elif role == "hud":
                    if ev.get("type") == "hud_ready":
                        self.hud_meta = ev
                        self._hud_ready.set()
                    elif ev.get("type") == "hud_inspect":
                        rid = str(ev.get("req_id") or "")
                        fut = self._inspect_waiters.pop(rid, None)
                        if fut is not None and not fut.done():
                            fut.set_result(ev)
                    elif ev.get("type") == "cmd":
                        act_name = str(ev.get("action") or "")
                        if self.commands.full() and act_name in ("quit", "stop"):
                            with contextlib.suppress(asyncio.QueueEmpty):
                                self.commands.get_nowait()
                        if not self.commands.full():
                            self.commands.put_nowait(ev)
                        if self.on_command is not None:
                            res = self.on_command(ev)
                            if asyncio.iscoroutine(res):
                                asyncio.create_task(res)
        except (OSError, asyncio.TimeoutError, ValueError, ConnectionError):
            pass
        finally:
            if role == "hud":
                self._hud_clients.discard(writer)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _write_one(self, writer: asyncio.StreamWriter, event: dict[str, Any]) -> bool:
        try:
            data = _safe_json_line(event)
            writer.write(data)
            await writer.drain()
            return True
        except (OSError, ConnectionError, ValueError, TypeError):
            return False

    async def emit(self, event: dict[str, Any]) -> None:
        if self._closed or not isinstance(event, dict):
            return
        if event.get("type") == "state":
            self._last_state = dict(event)
        if not self._hud_clients:
            return
        dead = []
        for w in list(self._hud_clients):
            ok = await self._write_one(w, event)
            if not ok:
                dead.append(w)
        for w in dead:
            self._hud_clients.discard(w)

    async def emit_state(
        self,
        phase: str,
        title: str,
        *,
        subtitle: str = "",
        mode: str = "preview",
        route: str = "",
        cached_pct: int | None = None,
        idle_paused: bool = False,
        mic_muted: bool = False,
    ) -> None:
        ev: dict[str, Any] = {
            "type": "state",
            "phase": phase,
            "title": title,
            "subtitle": subtitle,
            "mode": mode,
            "route": route,
            "idle_paused": bool(idle_paused),
            "mic_muted": bool(mic_muted),
        }
        if cached_pct is not None:
            ev["cached_pct"] = int(cached_pct)
        await self.emit(ev)

    async def inspect_hud(self, timeout: float = 2.0) -> dict[str, Any] | None:
        """Query live rendered spinner pixel sample & AnswerCard platter bounds from FreefallHUD.exe."""
        if self._closed or not self._hud_clients:
            return None
        loop = asyncio.get_running_loop()
        self._inspect_seq += 1
        rid = f"insp_{self._inspect_seq}"
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._inspect_waiters[rid] = fut
        try:
            await self.emit({"type": "inspect_hud", "req_id": rid})
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self._inspect_waiters.pop(rid, None)

    async def emit_notice(self, title: str, detail: str = "", *, level: str = "info", ttl_ms: int = 4200) -> None:
        await self.emit(
            {"type": "notice", "level": level, "title": title, "detail": detail, "ttl_ms": int(ttl_ms)}
        )

    async def emit_caption(self, text: str, *, final: bool = False) -> None:
        await self.emit({"type": "caption", "text": text, "final": bool(final)})

    async def emit_mic(self, bars: list[float]) -> None:
        await self.emit({"type": "mic", "bars": bars})

    async def emit_cursor(
        self, action: str, *, x: float | None = None, y: float | None = None, button: str = "left", label: str = ""
    ) -> None:
        ev: dict[str, Any] = {"type": "cursor", "action": action, "button": button, "label": label}
        if x is not None and y is not None:
            ev["x"] = round(float(x), 1)
            ev["y"] = round(float(y), 1)
        await self.emit(ev)

    async def emit_chime(self, kind: str) -> None:
        await self.emit({"type": "chime", "kind": kind})

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            for w in list(self._hud_clients):
                w.write(b'{"type":"shutdown"}\n')
                with contextlib.suppress(OSError):
                    await w.drain()
                w.close()
        self._hud_clients.clear()
        if self.server is not None:
            self.server.close()
            with contextlib.suppress(Exception):
                await self.server.wait_closed()
            self.server = None
        if self._proc is not None:
            if self._proc.poll() is None:
                try:
                    self._proc.wait(timeout=1.2)
                except subprocess.TimeoutExpired:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait()
            self._proc = None


class HudEventPublisher:
    """Non-blocking background publisher for child processes (FocusBrain / Dexter -> parent HudBridge)."""

    def __init__(self, port: int | None = None, token: str | None = None) -> None:
        env_port = os.environ.get("TITAN_HUD_PORT", "").strip()
        self.port = int(port) if port else (int(env_port) if env_port.isdigit() else 0)
        self.token = token if token is not None else os.environ.get("TITAN_HUD_TOKEN", "").strip()
        self.enabled = bool(self.port and self.token)
        self._q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=96)
        self._thread: threading.Thread | None = None
        if self.enabled:
            self._thread = threading.Thread(target=self._worker, name="hud-pub", daemon=True)
            self._thread.start()

    def publish(self, event: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(event, dict):
            return
        try:
            self._q.put_nowait(event)
        except queue.Full:
            # Drop oldest queued event (typically a cursor move) to keep telemetry fresh and non-blocking
            with contextlib.suppress(queue.Empty):
                self._q.get_nowait()
            with contextlib.suppress(queue.Full):
                self._q.put_nowait(event)

    def _worker(self) -> None:
        sock: socket.socket | None = None
        while True:
            item = self._q.get()
            if item is None:
                break
            if sock is None:
                try:
                    sock = socket.create_connection(("127.0.0.1", self.port), timeout=0.6)
                    sock.settimeout(0.8)
                    hello = json.dumps({"type": "hello", "role": "pub", "token": self.token}, separators=(",", ":")) + "\n"
                    sock.sendall(hello.encode("utf-8"))
                except OSError:
                    sock = None
                    continue
            try:
                sock.sendall(_safe_json_line({"type": "pub", "event": item}))
            except (OSError, ValueError, TypeError):
                with contextlib.suppress(OSError):
                    sock.close()
                sock = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()

    def close(self) -> None:
        if not self.enabled:
            return
        self.enabled = False
        try:
            self._q.put(None, timeout=0.5)
        except queue.Full:
            with contextlib.suppress(queue.Empty):
                self._q.get_nowait()
            with contextlib.suppress(queue.Full):
                self._q.put_nowait(None)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
