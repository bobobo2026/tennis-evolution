"""End-to-end tests against real ffmpeg, using a tiny synthetic recording."""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import wave

import pytest

from tennis_evolution.cli import main
from tennis_evolution.labels import discover_fonts
from tennis_evolution.media import probe
from tennis_evolution.verify import all_ok, verify_file

pytestmark = pytest.mark.integration

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@pytest.fixture(scope="module")
def synthetic_video(tmp_path_factory: pytest.TempPathFactory):
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    directory = tmp_path_factory.mktemp("media")
    path = directory / "synthetic.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=30:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=8",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "30",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
    )
    return path


def _highlights(tmp_path) -> str:
    path = tmp_path / "highlights.txt"
    path.write_text(
        "0:01 - 0:02  Rally (4 hits)\n0:04 - 0:06  Long rally (9 hits)\n", encoding="utf-8"
    )
    return str(path)


def _run_all(video, tmp_path, *extra: str) -> tuple[int, dict]:
    outdir = tmp_path / "out"
    code = main(
        [
            "all",
            str(video),
            "--highlights",
            _highlights(tmp_path),
            "--top",
            "2",
            "--outdir",
            str(outdir),
            "--codec",
            "x264",
            "--preset",
            "ultrafast",
            "--crf",
            "30",
            "--lead",
            "0.2",
            "--tail",
            "0.2",
            *extra,
        ]
    )
    manifest = json.loads((outdir / "manifest.json").read_text(encoding="utf-8"))
    return code, manifest


def test_all_without_labels(synthetic_video, tmp_path, capsys) -> None:
    code, manifest = _run_all(synthetic_video, tmp_path, "--no-labels")
    capsys.readouterr()
    assert code == 0
    assert manifest["ok"] is True
    clips = sorted((tmp_path / "out" / "clips").glob("*.mp4"))
    assert len(clips) == 2
    assert (tmp_path / "out" / "reel_plain.mp4").exists()
    assert not (tmp_path / "out" / "reel_labeled.mp4").exists()
    assert manifest["clips"][0]["segment"]["hits"] == 9  # ranked by hits

    expected = sum(clip["duration"] for clip in manifest["clips"])
    results = verify_file(tmp_path / "out" / "reel_plain.mp4", expected_duration=expected)
    assert all_ok(results), [result.line() for result in results]


def test_all_with_labels(synthetic_video, tmp_path, capsys) -> None:
    try:
        discover_fonts()
    except SystemExit:  # pragma: no cover - depends on the runner
        pytest.skip("no CJK font installed")
    code, manifest = _run_all(
        synthetic_video, tmp_path, "--place", "测试 ECHO Tennis", "--timezone", "Asia/Shanghai"
    )
    capsys.readouterr()
    assert code == 0
    assert manifest["ok"] is True
    labeled = tmp_path / "out" / "reel_labeled.mp4"
    assert labeled.exists()
    assert len(list((tmp_path / "out" / "labels").glob("label_*.png"))) == 2
    assert all_ok(verify_file(labeled))


def test_dry_run_does_not_create_clips(synthetic_video, tmp_path, capsys) -> None:
    outdir = tmp_path / "out"
    code = main(
        [
            "cut",
            str(synthetic_video),
            "--highlights",
            _highlights(tmp_path),
            "--top",
            "1",
            "--outdir",
            str(outdir),
            "--dry-run",
        ]
    )
    capsys.readouterr()
    assert code == 0
    assert not list((outdir).glob("*.mp4") if outdir.exists() else [])


def test_concat_escape_hatch_reports_warnings(synthetic_video, tmp_path, capsys) -> None:
    outdir = tmp_path / "out"
    main(
        [
            "cut",
            str(synthetic_video),
            "--highlights",
            _highlights(tmp_path),
            "--top",
            "2",
            "--outdir",
            str(outdir),
            "--lead",
            "0.2",
            "--tail",
            "0.2",
        ]
    )
    capsys.readouterr()
    clips = sorted(outdir.glob("*.mp4"))
    assert len(clips) == 2
    out = tmp_path / "concat.mp4"
    code = main(["concat", *[str(clip) for clip in clips], "--out", str(out)])
    stderr = capsys.readouterr().err
    assert out.exists()
    # either clean or it told us what is wrong - never silent corruption
    assert code in {0, 1}
    if code == 1:
        assert "Non-monotonic" in stderr or "offset" in stderr or "mismatch" in stderr


def test_all_dry_run_creates_nothing(synthetic_video, tmp_path, capsys) -> None:
    outdir = tmp_path / "dry_out"
    code = main(
        [
            "all",
            str(synthetic_video),
            "--highlights",
            _highlights(tmp_path),
            "--top",
            "2",
            "--outdir",
            str(outdir),
            "--dry-run",
        ]
    )
    capsys.readouterr()
    assert code == 0
    assert not outdir.exists()


def test_landscape_hdr_hlg_and_default_no_place_labels(tmp_path, capsys) -> None:
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    try:
        discover_fonts()
    except SystemExit:
        pytest.skip("no CJK font installed")

    # Landscape 640x360 10-bit HLG HDR video
    src = tmp_path / "landscape_hlg.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30:duration=6",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=6",
            "-vf",
            "setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc",
            "-c:v",
            "libx265",
            "-pix_fmt",
            "yuv420p10le",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "30",
            "-tag:v",
            "hvc1",
            "-x265-params",
            "log-level=error",
            "-color_primaries",
            "bt2020",
            "-color_trc",
            "arib-std-b67",
            "-colorspace",
            "bt2020nc",
            "-c:a",
            "aac",
            "-shortest",
            str(src),
        ],
        check=True,
    )
    hl = tmp_path / "hl.txt"
    hl.write_text("0:01 - 0:04  Long rally (12 hits)\n", encoding="utf-8")
    outdir = tmp_path / "hdr_out"
    code = main(
        [
            "all",
            str(src),
            "--highlights",
            str(hl),
            "--top",
            "1",
            "--codec",
            "hevc",
            "--preset",
            "ultrafast",
            "--crf",
            "30",
            "--max-height",
            "1080",  # higher than source 360p -> must NOT upscale
            "--lead",
            "0.2",
            "--tail",
            "0.2",
            "--outdir",
            str(outdir),
        ]
    )
    capsys.readouterr()
    assert code == 0
    manifest = json.loads((outdir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["ok"] is True
    assert manifest["settings"]["place"] is None

    for key in ("plain", "labeled"):
        info = probe(manifest["reels"][key])
        assert info.hdr is True
        assert info.color_primaries == "bt2020"
        assert info.color_transfer == "arib-std-b67"
        assert info.color_space == "bt2020nc"
        assert (info.display_width, info.display_height) == (640, 360)


def test_no_audio_and_multi_audio_stream_selection(tmp_path, capsys) -> None:
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    hl = tmp_path / "hl.txt"
    hl.write_text("0:01 - 0:02  Rally (4 hits)\n0:03 - 0:05  Rally (8 hits)\n", encoding="utf-8")

    # 1) Video with no audio track
    no_audio = tmp_path / "no_audio.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=30:duration=6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            str(no_audio),
        ],
        check=True,
    )
    out_silent = tmp_path / "out_silent"
    code = main(
        [
            "all",
            str(no_audio),
            "--highlights",
            str(hl),
            "--top",
            "2",
            "--codec",
            "x264",
            "--preset",
            "ultrafast",
            "--crf",
            "32",
            "--lead",
            "0.2",
            "--tail",
            "0.2",
            "--no-labels",
            "--outdir",
            str(out_silent),
        ]
    )
    capsys.readouterr()
    assert code == 0
    assert json.loads((out_silent / "manifest.json").read_text(encoding="utf-8"))["ok"] is True

    # detect on no-audio video exits cleanly with clear message
    with pytest.raises(SystemExit, match="no audio stream"):
        main(["detect", str(no_audio)])

    # 2) Multi-audio video: track 1 = 4ch silent, track 2 = 2ch 440Hz
    multi = tmp_path / "multi_audio.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=30:duration=6",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=4.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=6",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:a",
            "-t",
            "6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-c:a:0",
            "aac",
            "-ac:0",
            "4",
            "-c:a:1",
            "aac",
            "-ac:1",
            "2",
            str(multi),
        ],
        check=True,
    )
    reel_out = tmp_path / "reel_multi.mp4"
    code = main(
        [
            "reel",
            str(multi),
            "--highlights",
            str(hl),
            "--audio-stream",
            "2",
            "--top",
            "2",
            "--codec",
            "x264",
            "--preset",
            "ultrafast",
            "--crf",
            "32",
            "--lead",
            "0.2",
            "--tail",
            "0.2",
            "--no-labels",
            "--out",
            str(reel_out),
        ]
    )
    capsys.readouterr()
    assert code == 0
    assert all_ok(verify_file(reel_out))


def test_detect_and_all_end_to_end_plus_free_tier_cap(tmp_path, monkeypatch, capsys) -> None:
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("TENNIS_EVOLUTION_LICENSE", raising=False)

    sr = 16000
    dur = 30
    samples = [0.005 * math.sin(2 * math.pi * 120 * i / sr) for i in range(sr * dur)]
    # Two synthetic rallies: t=2..8 (7 hits), t=16..23.2 (10 hits)
    hits = [2.0 + i * 1.0 for i in range(7)] + [16.0 + i * 0.8 for i in range(10)]
    for t in hits:
        idx = int(t * sr)
        for k in range(int(0.02 * sr)):
            samples[idx + k] += (
                0.4 * math.exp(-k / (0.005 * sr)) * math.sin(2 * math.pi * 2400 * k / sr)
            )
    wav = tmp_path / "rallies.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(
            struct.pack(
                "<" + "h" * len(samples), *(int(max(-1, min(1, s)) * 32767) for s in samples)
            )
        )
    video = tmp_path / "rallies.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=320x568:rate=30:duration={dur}",
            "-i",
            str(wav),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-c:a",
            "aac",
            "-shortest",
            str(video),
        ],
        check=True,
    )

    ref_file = tmp_path / "ref.txt"
    ref_file.write_text(
        "0:02 - 0:09  Rally (7 hits)\n0:16 - 0:24  Long rally (10 hits)\n", encoding="utf-8"
    )
    det_json = tmp_path / "det.json"
    code = main(
        [
            "detect",
            str(video),
            "--backend",
            "transient",
            "--min-hits",
            "5",
            "--top",
            "0",
            "--eval",
            str(ref_file),
            "--out",
            str(det_json),
        ]
    )
    out_text = capsys.readouterr().out
    assert code == 0
    assert "gate=PASS" in out_text
    assert len(json.loads(det_json.read_text(encoding="utf-8"))["segments"]) == 2

    # Optional librosa backend parity when installed
    try:
        import librosa  # noqa: F401
    except ImportError:
        pass
    else:
        code_lib = main(
            [
                "detect",
                str(video),
                "--backend",
                "librosa",
                "--min-hits",
                "5",
                "--top",
                "0",
                "--eval",
                str(ref_file),
            ]
        )
        lib_out = capsys.readouterr().out
        assert code_lib == 0
        assert "gate=PASS" in lib_out

    # Silent audio negative control returns exit 1 (0 rallies)
    silent_video = tmp_path / "silent_audio.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=30:duration=6",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            "6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-c:a",
            "aac",
            "-shortest",
            str(silent_video),
        ],
        check=True,
    )
    assert main(["detect", str(silent_video), "--backend", "transient", "--min-hits", "3"]) == 1
    capsys.readouterr()

    # End-to-end `all --detect` with --top 0 (free tier still works and marks tier=free)
    outdir = tmp_path / "det_all"
    code = main(
        [
            "all",
            str(video),
            "--detect",
            "--min-hits",
            "5",
            "--top",
            "0",
            "--codec",
            "x264",
            "--preset",
            "ultrafast",
            "--crf",
            "32",
            "--lead",
            "0.2",
            "--tail",
            "0.2",
            "--no-labels",
            "--outdir",
            str(outdir),
        ]
    )
    capsys.readouterr()
    assert code == 0
    manifest = json.loads((outdir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["ok"] is True
    assert manifest["settings"]["tier"] == "free"
    assert len(manifest["clips"]) == 2

    # Free-tier truncation on >5 rallies
    seven_hl = tmp_path / "seven.txt"
    seven_hl.write_text(
        "\n".join(f"0:{i * 3:02d} - 0:{i * 3 + 2:02d}  Rally ({i + 3} hits)" for i in range(1, 8)),
        encoding="utf-8",
    )
    out_cap = tmp_path / "free_cap"
    code = main(
        [
            "all",
            str(video),
            "--highlights",
            str(seven_hl),
            "--top",
            "0",
            "--codec",
            "x264",
            "--preset",
            "ultrafast",
            "--crf",
            "32",
            "--lead",
            "0.1",
            "--tail",
            "0.1",
            "--no-labels",
            "--outdir",
            str(out_cap),
        ]
    )
    capsys.readouterr()
    assert code == 0
    cap_manifest = json.loads((out_cap / "manifest.json").read_text(encoding="utf-8"))
    assert cap_manifest["ok"] is True
    assert len(cap_manifest["clips"]) == 5
    assert cap_manifest["settings"]["tier"] == "free"
