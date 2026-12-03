from __future__ import annotations

import math

import pytest

from tennis_evolution.detect import (
    DetectionError,
    Params,
    cluster_onsets,
    evaluate_detections,
    resolve_backend,
    transient_onsets,
)
from tennis_evolution.highlights import Segment


def test_cluster_onsets_groups_by_gap() -> None:
    times = [1.0, 2.1, 3.2, 4.3, 5.4, 6.5, 20.0, 21.1, 22.2, 23.3, 24.4, 25.5]
    rallies = cluster_onsets(times, Params(min_hits=4))
    assert len(rallies) == 2
    assert all(r.hits == 6 for r in rallies)
    first = min(rallies, key=lambda r: r.start)
    assert first.start == pytest.approx(1.0)
    assert first.end == pytest.approx(7.3)


def test_cluster_onsets_drops_short_clusters() -> None:
    times = [1.0, 2.1, 3.2]
    assert cluster_onsets(times, Params(min_hits=4)) == []


def test_cluster_onsets_drops_implausible_rate() -> None:
    # 12 hits inside 0.5 s = 24 hits/s, not a rally
    times = [0.5 * i / 11 for i in range(12)]
    assert cluster_onsets(times, Params(min_hits=4)) == []


def test_cluster_onsets_caps_duration() -> None:
    times = [i * 1.2 for i in range(167)]
    rallies = cluster_onsets(times, Params(min_hits=4, max_duration=60.0))
    assert rallies
    assert all(r.duration <= 61.5 for r in rallies)


def test_cluster_onsets_splits_overlong_at_natural_pause() -> None:
    # Two 20-hit rallies separated by a 2.8s pause (inside max_gap=3.5s) whose combined
    # length exceeds max_duration=30s -> must split at the 2.8s pause, not mid-rally.
    r1 = [1.0 + i * 1.0 for i in range(20)]  # 1.0 .. 20.0
    r2 = [22.8 + i * 1.0 for i in range(20)]  # 22.8 .. 41.8
    rallies = cluster_onsets(r1 + r2, Params(min_hits=6, max_gap=3.5, max_duration=30.0))
    rallies.sort(key=lambda s: s.start)
    assert len(rallies) == 2
    assert rallies[0].hits == 20 and rallies[1].hits == 20
    assert rallies[0].start == pytest.approx(1.0)
    assert rallies[1].start == pytest.approx(22.8)


def test_cluster_onsets_adaptive_gap_prevents_over_merge() -> None:
    # Regular hits every 0.8s; a 3.6s break between two points should separate when
    # adaptive_gap=True even if max_gap=4.5s.
    r1 = [1.0 + i * 0.8 for i in range(8)]
    r2 = [r1[-1] + 3.6 + i * 0.8 for i in range(8)]
    merged = cluster_onsets(r1 + r2, Params(min_hits=6, max_gap=4.5, adaptive_gap=False))
    split = cluster_onsets(r1 + r2, Params(min_hits=6, max_gap=4.5, adaptive_gap=True))
    assert len(merged) == 1
    assert len(split) == 2


def test_cluster_onsets_sorted_by_hits() -> None:
    times = [i * 1.2 for i in range(6)] + [i * 1.2 for i in range(100, 110)]
    rallies = cluster_onsets(times, Params(min_hits=4))
    assert [r.hits for r in rallies] == sorted([r.hits for r in rallies], reverse=True)


def test_cluster_onsets_empty() -> None:
    assert cluster_onsets([], Params()) == []
    try:
        import numpy as np
    except ImportError:
        return
    assert cluster_onsets(np.array([]), Params()) == []


def test_transient_onsets_detects_bursts_and_ignores_silence_and_steady_tone() -> None:
    sr = 16000
    params = Params(transient_sr=sr, min_hits=4)
    # 1) Pure silence -> 0 onsets
    assert transient_onsets([0.0] * (sr * 3), params) == []

    # 2) Steady 2.5 kHz sine wave (above highpass) -> 0 onsets (adaptive floor rejects constant energy)
    steady = [0.2 * math.sin(2 * math.pi * 2500 * i / sr) for i in range(sr * 4)]
    assert transient_onsets(steady, params) == []

    # 3) Clean high-frequency bursts at known timestamps + low-frequency rumble + one loud outlier
    dur_s = 12
    samples = [0.01 * math.sin(2 * math.pi * 100 * i / sr) for i in range(sr * dur_s)]
    expected_hits = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    for t in expected_hits:
        idx = int(t * sr)
        for k in range(int(0.02 * sr)):
            samples[idx + k] += (
                0.35 * math.exp(-k / (0.005 * sr)) * math.sin(2 * math.pi * 2400 * k / sr)
            )
    # Single massive mic bump at t=10.5s should not suppress earlier hits (local floor, not global max)
    bump = int(10.5 * sr)
    for k in range(int(0.02 * sr)):
        samples[bump + k] = 0.99 * math.exp(-k / (0.005 * sr))

    peaks = transient_onsets(samples, params)
    rallies = cluster_onsets(peaks, params)
    assert len(rallies) == 1
    assert rallies[0].hits == len(expected_hits)
    assert rallies[0].start == pytest.approx(1.0, abs=0.1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"backend": "unknown"},
        {"min_hits": 0},
        {"max_gap": -1.0},
        {"max_duration": 0.0},
        {"min_duration": 20.0, "max_duration": 10.0},
        {"min_rate": 2.0, "max_rate": 1.0},
        {"threshold_k": 0.0},
        {"refractory_ms": -5.0},
        {"highpass_hz": -100.0},
        {"lead": -1.0},
    ],
)
def test_params_validate_rejects_bad_values(kwargs: dict) -> None:
    with pytest.raises(DetectionError):
        Params(**kwargs).validate()


def test_resolve_backend_auto_defaults_to_transient() -> None:
    assert resolve_backend("auto") == "transient"
    assert resolve_backend("transient") == "transient"
    with pytest.raises(DetectionError):
        resolve_backend("invalid")


def test_evaluate_detections_metrics_and_gate() -> None:
    refs = [
        Segment(start=10.0, end=20.0, hits=10),
        Segment(start=40.0, end=52.0, hits=12),
    ]
    exact = [
        Segment(start=10.2, end=19.8, hits=10),
        Segment(start=39.9, end=52.1, hits=11),
    ]
    report = evaluate_detections(exact, refs)
    assert report.recall == 1.0
    assert report.precision == 1.0
    assert report.f1 == 1.0
    assert report.passes_gate is True
    assert report.mae_hits == pytest.approx(0.5)

    # Extra false positives should drop precision below 80% gate
    noisy = exact + [
        Segment(start=70.0, end=80.0, hits=6),
        Segment(start=90.0, end=100.0, hits=6),
    ]
    noisy_report = evaluate_detections(noisy, refs)
    assert noisy_report.recall == 1.0
    assert noisy_report.precision == 0.5
    assert noisy_report.passes_gate is False


def test_detect_is_exposed_in_cli() -> None:
    from tennis_evolution.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(
        ["detect", "clip.mp4", "--top", "3", "--backend", "transient", "--adaptive-gap"]
    )
    assert args.command == "detect"
    assert args.top == 3
    assert args.backend == "transient"
    assert args.adaptive_gap is True


def test_highlights_and_detect_are_mutually_optional() -> None:
    from tennis_evolution.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(
        [
            "reel",
            "clip.mp4",
            "--detect",
            "--detect-backend",
            "transient",
            "--min-hits",
            "4",
            "--out",
            "x.mp4",
        ]
    )
    assert args.detect is True
    assert args.detect_backend == "transient"
    assert args.min_hits == 4
    assert args.highlights is None


def test_transient_ffmpeg_filter_uses_one_pole_highpass(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from tennis_evolution import detect
    from tennis_evolution.media import StreamInfo

    captured: list[list[str]] = []

    class FakeProc:
        def __init__(self, cmd: list[str]) -> None:
            captured.append(cmd)
            self.stdout = io.BytesIO(b"\x00\x00" * 160)
            self.stderr = io.BytesIO(b"")

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(detect.subprocess, "Popen", lambda cmd, **kw: FakeProc(cmd))
    track = StreamInfo(index=1, codec_type="audio", codec_name="aac")
    detect._extract_frame_peaks_ffmpeg("in.mov", track, Params())
    detect._extract_frame_peaks_ffmpeg("in.mov", track, Params(highpass_hz=0.0))

    assert "-af" in captured[0]
    assert "highpass=f=1500:p=1" in captured[0]
    assert "-af" not in captured[1]
    assert Params().threshold_k == pytest.approx(2.8)
    assert Params().floor_window_s == pytest.approx(1.2)
