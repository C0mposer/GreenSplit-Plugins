"""Optional system-audio capture and spectrum analysis for Music Display Plugin.

The capture backend is deliberately optional. SoundCard uses WASAPI loopback
on Windows and the default output's PulseAudio/PipeWire monitor on Linux.
NumPy keeps the FFT work off the plugin's render path.
"""

from __future__ import annotations

import math
import threading
from functools import lru_cache
from typing import Any

try:
    import numpy as np
except ImportError:  # pragma: no cover - depends on the host installation
    np = None  # type: ignore[assignment]

sc = None  # Loaded on the dedicated capture thread (WASAPI COM is thread-bound).


class SpectrumUnavailable(RuntimeError):
    """Raised when optional audio capture support is not installed or available."""


def _loopback_microphone(backend: Any, platform: str) -> Any:
    """Find the recording source attached to the current default output."""
    speaker = backend.default_speaker()
    speaker_id = str(getattr(speaker, "id", None) or getattr(speaker, "name", speaker))
    if not platform.startswith("linux"):
        microphone = backend.get_microphone(id=speaker_id, include_loopback=True)
        if not microphone.isloopback:
            raise SpectrumUnavailable("The default output has no system audio loopback.")
        return microphone

    # PulseAudio exposes each output as a sink and its recording monitor as a
    # separate source. The sink ID itself cannot be passed to get_microphone().
    sources = backend.all_microphones(include_loopback=True)
    monitors = [source for source in sources
                if str(getattr(source, "id", "")).endswith(".monitor") or
                getattr(source, "isloopback", False)]
    expected_id = speaker_id + ".monitor"
    match = next((source for source in monitors if str(source.id) == expected_id), None)
    if match is None:
        match = next((source for source in monitors
                      if str(source.id).startswith(speaker_id + ".")), None)
    if match is None:
        speaker_name = str(getattr(speaker, "name", "")).casefold()
        match = next((source for source in monitors
                      if speaker_name and speaker_name in
                      str(getattr(source, "name", "")).casefold()), None)
    if match is None and len(monitors) == 1:
        match = monitors[0]
    if match is None:
        raise SpectrumUnavailable(
            f"No PulseAudio/PipeWire monitor source matches the default output ({speaker_id})."
        )
    return match


@lru_cache(maxsize=8)
def _fft_plan(length: int, segments: int, sample_rate: int):
    """Reuse windows and bin ranges instead of building 64 masks per read."""
    window = np.hanning(length)
    window.flags.writeable = False
    frequencies = np.fft.rfftfreq(length, 1.0 / sample_rate)
    edges = np.geomspace(40.0, min(16_000.0, sample_rate / 2.0), segments + 1)
    ranges = []
    for low, high in zip(edges[:-1], edges[1:]):
        start, stop = np.searchsorted(frequencies, (low, high))
        center = math.sqrt(low * high)
        right = min(len(frequencies) - 1, int(np.searchsorted(frequencies, center)))
        left = max(0, right - 1)
        weight = ((center - frequencies[left]) / (frequencies[right] - frequencies[left])
                  if right != left else 0.0)
        ranges.append((start, stop, left, right, weight))
    return window, 2.0 / window.sum(), ranges


def _band_levels(samples: Any, segments: int, sample_rate: int = 48_000) -> list[float]:
    if np is None:
        raise SpectrumUnavailable("Install soundcard and numpy to enable the spectrum viewer.")
    values = np.asarray(samples, dtype=np.float32)
    if values.ndim == 1:
        values = values[:, None]
    if values.shape[0] < 64:
        return [0.0] * segments
    values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
    values = values - values.mean(axis=0)
    window, gain, ranges = _fft_plan(values.shape[0], segments, sample_rate)
    # Normalize the FFT by window gain. Combine channel power so opposite-phase
    # stereo cannot cancel itself out and ordinary audio doesn't pin every bar.
    transformed = np.fft.rfft(values * window[:, None], axis=0) * gain
    spectrum = np.sqrt(np.mean(np.abs(transformed) ** 2, axis=1))
    levels: list[float] = []
    for start, stop, left, right, weight in ranges:
        magnitude = (float(np.max(spectrum[start:stop])) if stop > start else
                     float(spectrum[left] * (1 - weight) + spectrum[right] * weight))
        decibels = 20.0 * math.log10(max(magnitude, 1e-9))
        levels.append(max(0.0, min(1.0, (decibels + 72.0) / 72.0)))
    return levels


class SystemSpectrum:
    """Synchronous loopback reader owned entirely by the capture thread."""

    def __init__(self, sample_rate: int = 48_000, frames: int = 1024) -> None:
        self.sample_rate = sample_rate
        self.frames = frames
        self._recorder = None
        self._history = None
        self._com = None

    def _open(self) -> None:
        global sc
        if np is None:
            raise SpectrumUnavailable("Install soundcard and numpy to enable the spectrum viewer.")
        try:
            if sc is None:
                import soundcard as backend
                sc = backend
            import sys
            if sys.platform == "win32":
                import ctypes
                library = ctypes.windll.ole32
                if library.CoInitializeEx(None, 0) >= 0:
                    self._com = library
            microphone = _loopback_microphone(sc, sys.platform)
            # Set the server's recording fragment, not just a client read size.
            # Leaving this unspecified lets PulseAudio deliver large bursts.
            self._recorder = microphone.recorder(samplerate=self.sample_rate,
                                                 blocksize=self.frames)
            self._recorder.__enter__()
        except SpectrumUnavailable:
            self.close()
            raise
        except Exception as error:
            self.close()
            detail = str(error).strip() or type(error).__name__
            raise SpectrumUnavailable(f"System audio capture could not start: {detail}") from error

    def read(self, segments: int) -> list[float]:
        if self._recorder is None:
            self._open()
        try:
            # Consume a complete backend chunk. Fixed-size reads can replay a
            # large chunk as many stale frames before reaching current audio.
            samples = self._recorder.record(numframes=None)
            if len(samples) == 0:
                self._history = None
                return [0.0] * segments
            samples = samples[-8192:]
            self._history = (samples.copy() if self._history is None or len(samples) >= 8192
                             else np.concatenate((self._history, samples))[-8192:])
            return _band_levels(self._history, segments, self.sample_rate)
        except SpectrumUnavailable:
            raise
        except Exception as error:
            self.close()
            raise SpectrumUnavailable("System audio loopback stopped responding.") from error

    def close(self) -> None:
        recorder, self._recorder = self._recorder, None
        if recorder is not None:
            try:
                recorder.__exit__(None, None, None)
            except Exception:
                pass
        self._history = None
        if self._com is not None:
            self._com.CoUninitialize()
            self._com = None


class SpectrumCapture:
    """Continuously drain audio into one replaceable result, never a queue.

    Opening, reading, retrying and closing all happen on the same thread.
    The UI can stop consuming results without stopping audio consumption.
    """

    def __init__(self, reader_factory=SystemSpectrum, segments=64, retry_delay=3.0):
        self._reader_factory = reader_factory
        self._segments = segments
        self._retry_delay = retry_delay
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest = (0, (0.0,) * segments, "")
        # A backend may block indefinitely when a device disappears. Shutdown
        # signals this thread; never close its recorder from another thread.
        self._thread = threading.Thread(target=self._run, name="SystemMediaLoopback", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    @property
    def is_alive(self):
        return self._thread.is_alive()

    def snapshot(self):
        with self._lock:
            return self._latest

    def _publish(self, levels, error=""):
        with self._lock:
            self._latest = (self._latest[0] + 1, tuple(levels), error)

    def _run(self):
        while not self._stop.is_set():
            reader = None
            try:
                reader = self._reader_factory()
                while not self._stop.is_set():
                    levels = reader.read(self._segments)
                    if not self._stop.is_set():
                        self._publish(levels)
            except Exception as error:
                if not self._stop.is_set():
                    detail = str(error).strip() or type(error).__name__
                    self._publish([0.0] * self._segments, detail)
            finally:
                if reader is not None:
                    reader.close()
            # Interruptible error backoff only; successful reads never sleep
            # behind the audio clock or depend on the Python UI event loop.
            self._stop.wait(self._retry_delay)


class SpectrumMotion:
    """Independent, time-based attack/release and peak hold for each component."""

    def __init__(self) -> None:
        self.levels: list[float] = []
        self.peaks: list[float] = []
        self.holds: list[float] = []

    def update(self, source: list[float], count: int, sensitivity: int,
               smoothing: int, dt: float) -> None:
        if len(self.levels) != count:
            self.levels, self.peaks, self.holds = [0.0] * count, [0.0] * count, [0.0] * count
        dt = max(0.001, min(0.25, dt))
        gain = 20 * math.log10(max(0.01, sensitivity / 100.0)) / 72.0
        for index in range(count):
            start = int(index * len(source) / count)
            end = max(start + 1, math.ceil((index + 1) * len(source) / count))
            raw = max(source[start:end], default=0.0)
            target = max(0.0, min(1.0, raw + gain)) if raw > 0.0 else 0.0
            # Zero is a true bypass.  Square the control before mapping it to
            # time constants so the lower half stays responsive while the
            # upper end still provides visibly calm movement.
            amount = max(0.0, min(0.95, smoothing / 100.0))
            if amount == 0.0:
                self.levels[index] = target
            else:
                shaped = amount * amount
                tau = (0.004 + shaped * 0.025) if target > self.levels[index] \
                    else (0.004 + shaped * 0.62)
                self.levels[index] += (target - self.levels[index]) * (1.0 - math.exp(-dt / tau))
            if self.levels[index] < 0.002:
                self.levels[index] = 0.0
            if self.levels[index] >= self.peaks[index]:
                self.peaks[index], self.holds[index] = self.levels[index], 0.25
            else:
                self.holds[index] = max(0.0, self.holds[index] - dt)
                if self.holds[index] == 0:
                    self.peaks[index] = max(self.levels[index], self.peaks[index] - dt * 0.65)
