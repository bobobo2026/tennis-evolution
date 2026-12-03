"""Audio-only rally detection with pluggable backends and evaluation metrics.

The editing pipeline elsewhere is deliberately detector-agnostic: any tool that
produces ``start``/``end`` pairs works. This module provides built-in local audio
detection so ``tennis-evolution`` can run end-to-end without external services:

* ``transient`` backend (default, zero extra dependencies beyond ffmpeg + stdlib;
  uses numpy automatically when available):
  1. select the best decodable audio track (skipping iPhone ``apac`` spatial audio);
  2. stream-decode mono PCM through ffmpeg with a 1.5 kHz high-pass filter;
  3. peak-hold envelope (45 ms exponential release) over 10 ms frames;
  4. local sliding-median noise floor (±1 s) + refractory peak picking (immune to
     global peak outliers and silent/steady-tone recordings);
  5. gap clustering with optional adaptive gap and natural-pause splitting of
     over-long sequences.
* ``librosa`` backend (optional extra: ``pip install "tennis-evolution[detect]"``):
  spectral-flux ``librosa.onset.onset_strength`` + ``onset_detect`` on the selected
  audio track, with silence protection and identical clustering.

Note on accuracy: audio-only detection cannot reliably separate adjacent-court hits
on every venue, and hit counts are approximate. Use :func:`evaluate_detections` to
benchmark against ground-truth rally lists (project gate: recall >= 90%,
precision >= 80%).
"""

from __future__ import annotations

import array
import math
import statistics
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from .highlights import Segment
from .media import UNDECODABLE_AUDIO_CODECS, StreamInfo, ffmpeg_bin, first_audio_stream, probe

__all__ = [
    "BACKENDS",
    "DEFAULT_SR",
    "DEFAULT_TRANSIENT_SR",
    "DetectionError",
    "EvalReport",
    "EvalRow",
    "Params",
    "cluster_onsets",
    "detect_rallies",
    "evaluate_detections",
    "load_mono",
    "onset_times",
    "resolve_backend",
    "transient_onsets",
]

Backend = Literal["auto", "transient", "librosa"]
BACKENDS: tuple[str, ...] = ("auto", "transient", "librosa")

DEFAULT_SR = 22050
DEFAULT_TRANSIENT_SR = 16000


class DetectionError(ValueError):
    """Raised when audio detection cannot run due to bad inputs, audio or params."""


@dataclass
class Params:
    """Detection knobs; defaults tuned for indoor/outdoor hard courts."""

    backend: str = "auto"
    sr: int = DEFAULT_SR
    hop_length: int = 256
    # librosa onset parameters
    delta: float = 0.12  # on the 0..1 normalised envelope
    wait: int = 5
    strength_pct: float = 0.0  # 0 = keep every onset librosa reports
    # transient envelope parameters (absorbed from research/rallytics, calibrated on real iPhone MOVs)
    transient_sr: int = DEFAULT_TRANSIENT_SR
    highpass_hz: float = 1500.0
    frame_ms: float = 10.0
    release_ms: float = 45.0
    floor_window_s: float = 1.2
    threshold_k: float = 2.8
    min_level: float = 0.002
    refractory_ms: float = 150.0
    # clustering & filtering parameters
    min_hits: int = 6
    max_gap: float = 3.0
    adaptive_gap: bool = False
    adaptive_gap_factor: float = 2.8
    min_adaptive_gap: float = 1.8
    min_duration: float = 0.0
    max_duration: float = 100.0
    min_rate: float = 0.25
    max_rate: float = 1.6  # fast exchanges can be ~1.5 hits/s
    lead: float = 0.0
    tail: float = 0.8

    def validate(self) -> None:
        if self.backend not in BACKENDS:
            raise DetectionError(
                f"unknown detect backend {self.backend!r}; expected one of {', '.join(BACKENDS)}"
            )
        if self.sr <= 0 or self.transient_sr <= 0:
            raise DetectionError("sample rate must be > 0")
        if self.hop_length <= 0:
            raise DetectionError("hop_length must be > 0")
        if not (0.0 <= self.delta <= 1.0):
            raise DetectionError(f"delta must be in [0, 1], got {self.delta}")
        if self.wait < 0:
            raise DetectionError(f"wait must be >= 0, got {self.wait}")
        if not (0.0 <= self.strength_pct < 100.0):
            raise DetectionError(f"strength_pct must be in [0, 100), got {self.strength_pct}")
        if self.highpass_hz < 0:
            raise DetectionError(f"highpass_hz must be >= 0, got {self.highpass_hz}")
        if self.frame_ms <= 0 or self.release_ms <= 0:
            raise DetectionError("frame_ms and release_ms must be > 0")
        if self.floor_window_s <= 0:
            raise DetectionError(f"floor_window_s must be > 0, got {self.floor_window_s}")
        if self.threshold_k <= 0:
            raise DetectionError(f"threshold_k must be > 0, got {self.threshold_k}")
        if self.min_level < 0:
            raise DetectionError(f"min_level must be >= 0, got {self.min_level}")
        if self.refractory_ms < 0:
            raise DetectionError(f"refractory_ms must be >= 0, got {self.refractory_ms}")
        if self.min_hits <= 0:
            raise DetectionError(f"min_hits must be >= 1, got {self.min_hits}")
        if self.max_gap <= 0:
            raise DetectionError(f"max_gap must be > 0, got {self.max_gap}")
        if self.adaptive_gap_factor <= 0 or self.min_adaptive_gap <= 0:
            raise DetectionError("adaptive_gap_factor and min_adaptive_gap must be > 0")
        if self.min_duration < 0:
            raise DetectionError(f"min_duration must be >= 0, got {self.min_duration}")
        if self.max_duration <= 0:
            raise DetectionError(f"max_duration must be > 0, got {self.max_duration}")
        if self.min_duration > self.max_duration:
            raise DetectionError(
                f"min_duration ({self.min_duration}) cannot exceed max_duration ({self.max_duration})"
            )
        if self.min_rate < 0 or self.max_rate <= 0 or self.min_rate > self.max_rate:
            raise DetectionError(
                f"invalid hit rate bounds: min_rate={self.min_rate}, max_rate={self.max_rate}"
            )
        if self.lead < 0 or self.tail < 0:
            raise DetectionError("lead and tail must be >= 0")


def _has_librosa() -> bool:
    try:
        import librosa  # noqa: F401
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def resolve_backend(backend: str = "auto") -> Literal["transient", "librosa"]:
    """Resolve ``auto`` to a concrete backend name and validate availability."""
    if backend not in BACKENDS:
        raise DetectionError(
            f"unknown detect backend {backend!r}; expected one of {', '.join(BACKENDS)}"
        )
    if backend in {"auto", "transient"}:
        return "transient"
    if not _has_librosa():
        raise DetectionError(
            'librosa backend requires the optional detect extra: pip install "tennis-evolution[detect]" '
            "(or use --backend transient)"
        )
    return "librosa"


def _resolve_audio_track(path: str, audio_stream: int | None = None) -> tuple[StreamInfo, float]:
    """Probe ``path`` and return ``(selected_audio_stream, duration)``."""
    try:
        info = probe(path)
    except SystemExit as exc:
        raise DetectionError(str(exc)) from exc
    if audio_stream is not None:
        selected = next((s for s in info.audio_streams if s.index == audio_stream), None)
        if selected is None:
            available = [s.index for s in info.audio_streams]
            raise DetectionError(
                f"audio stream {audio_stream} not found in {info.path.name}; available: {available}"
            )
        if selected.codec_name.lower() in UNDECODABLE_AUDIO_CODECS:
            raise DetectionError(
                f"audio stream {selected.index} ({selected.codec_name}) cannot be decoded by ffmpeg"
            )
        return selected, info.duration
    selected = first_audio_stream(info)
    if selected is None:
        if info.audio_streams:
            codecs = ", ".join(s.codec_name for s in info.audio_streams)
            raise DetectionError(
                f"no decodable audio stream in {info.path.name} (found undecodable: {codecs})"
            )
        raise DetectionError(f"no audio stream in {info.path.name}")
    return selected, info.duration


def load_mono(path: str, sr: int = DEFAULT_SR, *, audio_stream: int | None = None) -> Any:
    """Decode the selected audio stream to mono float32 numpy array at ``sr``."""
    try:
        import numpy as np
    except ImportError as exc:
        raise DetectionError(
            'numpy is required for load_mono/librosa backend: pip install "tennis-evolution[detect]"'
        ) from exc
    if sr <= 0:
        raise DetectionError(f"sample rate must be > 0, got {sr}")
    track, _duration = _resolve_audio_track(path, audio_stream)
    result = subprocess.run(  # noqa: S603 - argv is built from trusted values
        [
            ffmpeg_bin(),
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            f"0:{track.index}",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sr),
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
        tail = detail[-1] if detail else f"exit code {result.returncode}"
        raise DetectionError(f"ffmpeg failed to decode audio from {path}: {tail}")
    return np.frombuffer(result.stdout, dtype=np.float32)


def _extract_frame_peaks_ffmpeg(
    path: str,
    track: StreamInfo,
    params: Params,
) -> list[float]:
    """Stream-decode high-passed mono PCM and return per-frame peak amplitudes in [0, 1]."""
    sr = params.transient_sr
    hop_samples = max(1, int(round(sr * params.frame_ms / 1000.0)))
    cmd = [
        ffmpeg_bin(),
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        f"0:{track.index}",
        "-vn",
    ]
    if params.highpass_hz > 0:
        # 1-pole high-pass matches the 1st-order RC filter in transient_onsets() and keeps
        # far-side racket impact body (800-1500 Hz) from being over-attenuated.
        cmd += ["-af", f"highpass=f={params.highpass_hz:g}:p=1"]
    cmd += ["-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]

    proc = subprocess.Popen(  # noqa: S603 - trusted argv
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        import numpy as np
    except ImportError:
        np = None

    frame_bytes = hop_samples * 2
    chunk_bytes = frame_bytes * 200  # 2 seconds of audio per read
    peaks: list[float] = []
    carry = b""

    try:
        while True:
            chunk = proc.stdout.read(chunk_bytes)
            if not chunk:
                break
            data = carry + chunk
            usable = (len(data) // frame_bytes) * frame_bytes
            carry = data[usable:]
            if not usable:
                continue
            block = data[:usable]
            if np is not None:
                arr = np.frombuffer(block, dtype="<i2").reshape(-1, hop_samples)
                # Cast before abs so -32768 does not overflow int16.
                frame_max = np.abs(arr.astype(np.int32)).max(axis=1) * (1.0 / 32768.0)
                peaks.extend(frame_max.tolist())
            else:
                samples = array.array("h")
                samples.frombytes(block)
                if sys.byteorder != "little":
                    samples.byteswap()
                inv = 1.0 / 32768.0
                for start in range(0, len(samples), hop_samples):
                    sl = samples[start : start + hop_samples]
                    lo = min(sl)
                    hi = max(sl)
                    peaks.append(max(-lo, hi) * inv)
        if len(carry) >= 2:
            usable_tail = (len(carry) // 2) * 2
            samples = array.array("h")
            samples.frombytes(carry[:usable_tail])
            if sys.byteorder != "little":
                samples.byteswap()
            peaks.append(max(-min(samples), max(samples)) / 32768.0)
        stderr_bytes = proc.stderr.read()
    finally:
        proc.stdout.close()
        proc.stderr.close()
        returncode = proc.wait()

    if returncode != 0:
        detail = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
        tail = detail[-1] if detail else f"exit code {returncode}"
        raise DetectionError(f"ffmpeg failed to decode audio from {path}: {tail}")
    return peaks


def _sliding_median(values: list[float], half_window: int, stride: int = 5) -> list[float]:
    """Compute a fast approximate sliding median over ``values[i-W : i+W+1]``."""
    n = len(values)
    if n == 0:
        return []
    out = [0.0] * n
    step = max(1, stride)
    for center in range(0, n, step):
        lo = max(0, center - half_window)
        hi = min(n, center + half_window + 1)
        window = sorted(values[lo:hi])
        med = window[len(window) >> 1]
        end = min(n, center + step)
        for j in range(center, end):
            out[j] = med
    return out


def _pick_transient_peaks(frame_peaks: list[float], params: Params) -> list[float]:
    """Peak-hold release envelope + sliding-median adaptive floor + refractory peak picker."""
    n = len(frame_peaks)
    if n < 3:
        return []
    if max(frame_peaks) < params.min_level:
        return []

    frame_s = params.frame_ms / 1000.0
    decay = math.exp(-params.frame_ms / params.release_ms)
    env = [0.0] * n
    level = 0.0
    for i, value in enumerate(frame_peaks):
        level = value if value > level else level * decay
        env[i] = level

    half_win = max(1, int(round(params.floor_window_s / frame_s)))
    floor = _sliding_median(env, half_win, stride=5)
    refractory_frames = params.refractory_ms / params.frame_ms

    peaks: list[float] = []
    last_frame = -1e9
    k = params.threshold_k
    min_level = params.min_level
    for i in range(1, n - 1):
        cur = env[i]
        prev = env[i - 1]
        nxt = env[i + 1]
        # Require a genuine local peak (not a flat plateau on a constant signal).
        if cur < prev or cur < nxt or (cur == prev and cur == nxt):
            continue
        if cur > k * floor[i] + min_level and (i - last_frame) >= refractory_frames:
            peaks.append(i * frame_s)
            last_frame = float(i)
    return peaks


def transient_onsets(samples: Sequence[float] | Any, params: Params | None = None) -> list[float]:
    """Detect transient hit timestamps (seconds) from mono PCM samples in [-1, 1].

    Uses a 1st-order high-pass filter, 10 ms frame peak-hold envelope with exponential
    release, local sliding-median noise floor, and refractory peak picking.
    """
    params = params or Params()
    params.validate()
    sr = params.transient_sr
    n = len(samples)
    if n == 0:
        return []

    # 1st-order RC high-pass filter matching research/rallytics/src/local-api.js
    if params.highpass_hz > 0:
        alpha = 1.0 / (1.0 + (2.0 * math.pi * params.highpass_hz) / sr)
        filtered = [0.0] * n
        prev_x = 0.0
        prev_y = 0.0
        for i in range(n):
            xi = float(samples[i])
            yi = alpha * (prev_y + xi - prev_x)
            filtered[i] = abs(yi)
            prev_x = xi
            prev_y = yi
    else:
        filtered = [abs(float(samples[i])) for i in range(n)]

    hop_samples = max(1, int(round(sr * params.frame_ms / 1000.0)))
    frame_peaks = [max(filtered[i : i + hop_samples]) for i in range(0, n, hop_samples) if i < n]
    return _pick_transient_peaks(frame_peaks, params)


def _split_long_group(group: list[float], max_duration: float, min_hits: int) -> list[list[float]]:
    """Split an over-long onset group at its widest internal gap (natural pause)."""
    if len(group) < 2 or (group[-1] - group[0]) <= max_duration:
        return [group]

    n = len(group)
    # Prefer gaps that leave both halves viable (>= min_hits); tie-break toward the midpoint
    # so uniform trains split cleanly into balanced sub-rallies.
    mid = n / 2.0
    best_idx = -1
    best_key: tuple[int, float, float] = (-1, -1.0, -1e9)
    for i in range(1, n):
        gap = group[i] - group[i - 1]
        viable = 1 if (i >= min_hits and (n - i) >= min_hits) else 0
        key = (viable, round(gap, 6), -abs(i - mid))
        if key > best_key:
            best_key = key
            best_idx = i

    if best_idx <= 0 or best_idx >= n:
        return [group]
    left = group[:best_idx]
    right = group[best_idx:]
    return _split_long_group(left, max_duration, min_hits) + _split_long_group(
        right, max_duration, min_hits
    )


def _effective_max_gap(sorted_times: list[float], params: Params) -> float:
    if not params.adaptive_gap or len(sorted_times) < 2:
        return params.max_gap
    in_rally_gaps = [
        b - a
        for a, b in zip(sorted_times, sorted_times[1:], strict=False)
        if 0.0 < (b - a) <= params.max_gap
    ]
    if len(in_rally_gaps) < max(3, params.min_hits - 1):
        return params.max_gap
    median_gap = statistics.median(in_rally_gaps)
    return min(
        params.max_gap, max(params.min_adaptive_gap, params.adaptive_gap_factor * median_gap)
    )


def cluster_onsets(
    times: Sequence[float] | Any,
    params: Params | None = None,
    *,
    duration: float | None = None,
) -> list[Segment]:
    """Group onset times into rallies, split over-long runs at widest gaps, and filter."""
    params = params or Params()
    params.validate()
    cleaned = sorted(float(t) for t in times if math.isfinite(float(t)) and float(t) >= 0.0)
    if not cleaned:
        return []

    eff_gap = _effective_max_gap(cleaned, params)
    raw_groups: list[list[float]] = []
    current: list[float] = [cleaned[0]]
    for t in cleaned[1:]:
        if t - current[-1] <= eff_gap:
            current.append(t)
        else:
            raw_groups.append(current)
            current = [t]
    raw_groups.append(current)

    groups: list[list[float]] = []
    for group in raw_groups:
        groups.extend(_split_long_group(group, params.max_duration, params.min_hits))

    segments: list[Segment] = []
    for group in groups:
        if len(group) < params.min_hits:
            continue
        active_duration = group[-1] - group[0] + params.tail
        rate = len(group) / max(active_duration, 1e-6)
        if not (params.min_rate <= rate <= params.max_rate):
            continue
        start = max(0.0, group[0] - params.lead)
        end = group[-1] + params.tail
        if duration is not None and duration > 0:
            end = min(end, duration)
        if end <= start or (end - start) < params.min_duration:
            continue
        segments.append(
            Segment(
                start=start,
                end=end,
                hits=len(group),
                kind="Rally",
            )
        )
    segments.sort(key=lambda s: (s.hits or 0, s.duration, -s.start), reverse=True)
    return segments


def onset_times(y: Any, params: Params | None = None) -> Any:
    """Transient times in seconds via librosa spectral-flux onset detection."""
    params = params or Params()
    params.validate()
    try:
        import librosa  # imported lazily so the core install stays dependency free
        import numpy as np
    except ImportError as exc:
        raise DetectionError(
            'librosa backend requires the optional detect extra: pip install "tennis-evolution[detect]" '
            "(or use --backend transient)"
        ) from exc

    arr = np.asarray(y, dtype=np.float32)
    if arr.size == 0 or float(np.max(np.abs(arr))) < 1e-4:
        return np.array([], dtype=float)

    raw_env = librosa.onset.onset_strength(y=arr, sr=params.sr, hop_length=params.hop_length)
    if raw_env.size == 0 or float(np.max(raw_env)) <= 1e-6:
        return np.array([], dtype=float)
    envelope = librosa.util.normalize(raw_env)
    frames = librosa.onset.onset_detect(
        onset_envelope=envelope,
        sr=params.sr,
        hop_length=params.hop_length,
        delta=params.delta,
        wait=params.wait,
        units="frames",
        backtrack=False,
    )
    if len(frames) == 0:
        return np.array([], dtype=float)
    if params.strength_pct > 0 and np.any(envelope > 0):
        threshold = np.percentile(envelope[envelope > 0], params.strength_pct)
        frames = frames[envelope[frames] >= threshold]
    return librosa.frames_to_time(frames, sr=params.sr, hop_length=params.hop_length)


def detect_rallies(
    path: str,
    params: Params | None = None,
    top: int | None = None,
    *,
    audio_stream: int | None = None,
) -> list[Segment]:
    """Detect rallies in ``path``; ``top`` keeps only the longest N."""
    params = params or Params()
    params.validate()
    backend = resolve_backend(params.backend)
    track, duration = _resolve_audio_track(path, audio_stream)

    if backend == "transient":
        frame_peaks = _extract_frame_peaks_ffmpeg(path, track, params)
        peaks = _pick_transient_peaks(frame_peaks, params)
    else:
        y = load_mono(path, params.sr, audio_stream=track.index)
        peaks = onset_times(y, params).tolist()

    segments = cluster_onsets(peaks, params, duration=duration if duration > 0 else None)
    if top and top > 0:
        return segments[:top]
    return segments


# --------------------------------------------------------------------------- #
# Reusable evaluation benchmark against reference rally lists
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EvalRow:
    ref: str
    matched: bool
    detected: str | None
    overlap_ratio: float
    iou: float
    start_err_s: float | None
    end_err_s: float | None
    hits_err: int | None
    ref_hits: int | None


@dataclass
class EvalReport:
    recall: float | None
    precision: float | None
    f1: float | None
    matched: int
    detected_count: int
    reference_count: int
    mae_start_s: float | None
    mae_end_s: float | None
    mae_hits: float | None
    mean_rel_hits_err: float | None
    min_recall_gate: float = 0.90
    min_precision_gate: float = 0.80
    rows: list[EvalRow] = field(default_factory=list)

    @property
    def passes_gate(self) -> bool:
        return (
            self.recall is not None
            and self.precision is not None
            and self.recall >= self.min_recall_gate
            and self.precision >= self.min_precision_gate
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["passes_gate"] = self.passes_gate
        return payload


def _overlap(a: Segment, b: Segment) -> float:
    return max(0.0, min(a.end, b.end) - max(a.start, b.start))


def evaluate_detections(
    detected: Sequence[Segment],
    reference: Sequence[Segment],
    *,
    overlap_threshold: float = 0.5,
    min_recall_gate: float = 0.90,
    min_precision_gate: float = 0.80,
) -> EvalReport:
    """Evaluate detected rallies against a ground-truth reference list (1-to-1 greedy match)."""
    if not (0.0 < overlap_threshold <= 1.0):
        raise ValueError(f"overlap_threshold must be in (0, 1], got {overlap_threshold}")

    det_list = list(detected)
    ref_list = list(reference)

    # Build candidate pairs with non-zero overlap and match greedily 1-to-1.
    candidates: list[tuple[float, float, int, int]] = []
    for ri, ref in enumerate(ref_list):
        for di, det in enumerate(det_list):
            ov = _overlap(det, ref)
            if ov <= 0:
                continue
            ov_ratio = ov / max(ref.duration, 1e-9)
            union = max(det.end, ref.end) - min(det.start, ref.start)
            iou = ov / max(union, 1e-9)
            if ov_ratio >= overlap_threshold:
                candidates.append((ov_ratio, iou, ri, di))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    matched_ref: dict[int, tuple[int, float, float]] = {}
    used_det: set[int] = set()
    for ov_ratio, iou, ri, di in candidates:
        if ri in matched_ref or di in used_det:
            continue
        matched_ref[ri] = (di, ov_ratio, iou)
        used_det.add(di)

    rows: list[EvalRow] = []
    start_errs: list[float] = []
    end_errs: list[float] = []
    hits_errs: list[int] = []
    rel_hits_errs: list[float] = []

    for ri, ref in enumerate(ref_list):
        if ri in matched_ref:
            di, ov_ratio, iou = matched_ref[ri]
            det = det_list[di]
            se = round(det.start - ref.start, 2)
            ee = round(det.end - ref.end, 2)
            start_errs.append(abs(se))
            end_errs.append(abs(ee))
            he: int | None = None
            if det.hits is not None and ref.hits is not None and ref.hits > 0:
                he = det.hits - ref.hits
                hits_errs.append(abs(he))
                rel_hits_errs.append(abs(he) / ref.hits)
            rows.append(
                EvalRow(
                    ref=ref.describe(),
                    matched=True,
                    detected=det.describe(),
                    overlap_ratio=round(ov_ratio, 3),
                    iou=round(iou, 3),
                    start_err_s=se,
                    end_err_s=ee,
                    hits_err=he,
                    ref_hits=ref.hits,
                )
            )
        else:
            best_ov = 0.0
            best_iou = 0.0
            best_det: Segment | None = None
            for det in det_list:
                ov = _overlap(det, ref)
                if ov > best_ov:
                    best_ov = ov
                    best_det = det
                    union = max(det.end, ref.end) - min(det.start, ref.start)
                    best_iou = ov / max(union, 1e-9)
            rows.append(
                EvalRow(
                    ref=ref.describe(),
                    matched=False,
                    detected=best_det.describe() if best_det is not None else None,
                    overlap_ratio=round(best_ov / max(ref.duration, 1e-9), 3),
                    iou=round(best_iou, 3),
                    start_err_s=None,
                    end_err_s=None,
                    hits_err=None,
                    ref_hits=ref.hits,
                )
            )

    matched_count = len(matched_ref)
    recall = round(matched_count / len(ref_list), 4) if ref_list else None
    precision = (
        round(matched_count / len(det_list), 4) if det_list else (1.0 if not ref_list else 0.0)
    )
    f1: float | None = None
    if recall is not None and precision is not None:
        denom = recall + precision
        f1 = round((2 * recall * precision / denom) if denom > 0 else 0.0, 4)

    return EvalReport(
        recall=recall,
        precision=precision,
        f1=f1,
        matched=matched_count,
        detected_count=len(det_list),
        reference_count=len(ref_list),
        mae_start_s=round(sum(start_errs) / len(start_errs), 2) if start_errs else None,
        mae_end_s=round(sum(end_errs) / len(end_errs), 2) if end_errs else None,
        mae_hits=round(sum(hits_errs) / len(hits_errs), 2) if hits_errs else None,
        mean_rel_hits_err=round(sum(rel_hits_errs) / len(rel_hits_errs), 3)
        if rel_hits_errs
        else None,
        min_recall_gate=min_recall_gate,
        min_precision_gate=min_precision_gate,
        rows=rows,
    )
