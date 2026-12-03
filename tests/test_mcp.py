from __future__ import annotations

import importlib.util
import json
import math
import shutil
import struct
import subprocess
import sys
import time
import tomllib
import wave
from pathlib import Path

import pytest

from tennis_evolution import __version__
from tennis_evolution import license as lic
from tennis_evolution.mcp import TOOLS, handle

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
SAMPLE = "\n".join(f"0:{i:02d} - 0:{i + 1:02d}  Rally ({i} hits)" for i in range(1, 9)) + "\n"


def _call(name: str, arguments: dict) -> dict:
    reply = handle(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert reply is not None
    return reply["result"]


def test_initialize_negotiates_version() -> None:
    reply = handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert reply["result"]["serverInfo"]["name"] == "tennis-evolution"
    assert "tools" in reply["result"]["capabilities"]


def test_notifications_get_no_reply() -> None:
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_unknown_method_is_error() -> None:
    reply = handle({"jsonrpc": "2.0", "id": 2, "method": "nope"})
    assert reply["error"]["code"] == -32601


def test_tools_list_schema() -> None:
    reply = handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    names = {tool["name"] for tool in reply["result"]["tools"]}
    assert {
        "probe_video",
        "detect_rallies",
        "rank_highlights",
        "start_highlight_reel",
        "get_job",
        "verify_video",
        "license_status",
        "activate_license",
    } <= names
    for tool in TOOLS:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["description"]


def test_version_and_mcpb_manifest_consistency() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    server_json = json.loads((root / "server.json").read_text(encoding="utf-8"))
    plugin_json = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    mcpb_manifest = json.loads((root / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
    mcpb_pyproject = tomllib.loads((root / "mcpb" / "pyproject.toml").read_text(encoding="utf-8"))

    assert pyproject["project"]["version"] == __version__
    assert server_json["version"] == __version__
    assert server_json["packages"][0]["version"] == __version__
    assert len(server_json["description"]) <= 100
    assert plugin_json["version"] == __version__
    assert mcpb_manifest["version"] == __version__
    assert mcpb_pyproject["project"]["version"] == __version__
    assert f"tennis-evolution=={__version__}" in mcpb_pyproject["project"]["dependencies"]

    mcpb_tool_names = [t["name"] for t in mcpb_manifest["tools"]]
    live_tool_names = [t["name"] for t in TOOLS]
    assert mcpb_tool_names == live_tool_names


def test_mcpb_server_shim_env_handling(monkeypatch, tmp_path) -> None:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("mcpb_server", root / "mcpb" / "server.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("TE_LICENSE_KEY", "${user_config.license_key}")
    monkeypatch.delenv("TENNIS_EVOLUTION_LICENSE", raising=False)
    mod._set_license()
    assert "TENNIS_EVOLUTION_LICENSE" not in __import__("os").environ

    monkeypatch.setenv("TE_LICENSE_KEY", "te1.abc.def")
    mod._set_license()
    assert __import__("os").environ["TENNIS_EVOLUTION_LICENSE"] == "te1.abc.def"

    monkeypatch.setenv("TE_FFMPEG_DIR", str(tmp_path))
    mod._set_path()
    assert __import__("os").environ["PATH"].startswith(str(tmp_path))


def test_rank_highlights_free_cap(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("TENNIS_EVOLUTION_LICENSE", raising=False)
    result = _call("rank_highlights", {"highlights_text": SAMPLE, "top": 0})
    assert not result["isError"]
    data = result["structuredContent"]
    assert data["total"] == 8
    assert len(data["selected"]) == lic.FREE_MAX_RALLIES
    assert data["selected"][0]["hits"] == 8
    assert "note" in data


def test_tool_errors_are_reported_in_band(tmp_path) -> None:
    result = _call("probe_video", {"video": "/definitely/missing.mov"})
    assert result["isError"]
    assert _call("rank_highlights", {})["isError"]
    assert _call("no_such_tool", {})["isError"]
    assert _call("rank_highlights", {"highlights_text": SAMPLE, "top": "abc"})["isError"]
    assert _call("rank_highlights", {"highlights_text": SAMPLE, "top": -1})["isError"]
    assert _call("rank_highlights", {"highlights_text": SAMPLE, "sort": "bogus"})["isError"]
    assert _call("detect_rallies", {"video": "/definitely/missing.mov"})["isError"]
    assert _call("detect_rallies", {"video": str(tmp_path), "min_hits": 0})["isError"]

    # Non-object arguments must not crash the server
    bad = handle(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "license_status", "arguments": "bad"},
        }
    )
    assert bad is not None and bad["result"]["isError"]

    # start_highlight_reel rejects garbage highlights or conflicting detect+highlights before spawning
    dummy = tmp_path / "v.mp4"
    dummy.write_bytes(b"x")
    assert _call(
        "start_highlight_reel",
        {"video": str(dummy), "outdir": str(tmp_path / "out"), "highlights_text": "not valid"},
    )["isError"]
    assert _call(
        "start_highlight_reel",
        {
            "video": str(dummy),
            "outdir": str(tmp_path / "out"),
            "highlights_text": SAMPLE,
            "detect": True,
        },
    )["isError"]


@pytest.mark.integration
@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg is not installed")
def test_mcp_detect_and_start_end_to_end(tmp_path) -> None:
    sr = 16000
    dur = 14
    samples = [0.0] * (sr * dur)
    for t in [2.0, 3.0, 4.0, 5.0, 6.0, 7.0]:
        idx = int(t * sr)
        for k in range(int(0.02 * sr)):
            samples[idx + k] = (
                0.4 * math.exp(-k / (0.005 * sr)) * math.sin(2 * math.pi * 2400 * k / sr)
            )
    wav = tmp_path / "r.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(
            struct.pack(
                "<" + "h" * len(samples), *(int(max(-1, min(1, s)) * 32767) for s in samples)
            )
        )
    video = tmp_path / "r.mp4"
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

    det = _call("detect_rallies", {"video": str(video), "min_hits": 4, "top": 2})
    assert not det["isError"], det
    assert det["structuredContent"]["backend"] == "transient"
    assert det["structuredContent"]["total"] == 1
    assert det["structuredContent"]["highlights_text"]

    outdir = tmp_path / "mcp_out"
    started = _call(
        "start_highlight_reel",
        {
            "video": str(video),
            "outdir": str(outdir),
            "detect": True,
            "min_hits": 4,
            "codec": "x264",
            "labels": False,
            "lead": 0.2,
            "tail": 0.2,
        },
    )
    assert not started["isError"], started
    job_id = started["structuredContent"]["job_id"]
    deadline = time.monotonic() + 60
    final = None
    while time.monotonic() < deadline:
        polled = _call("get_job", {"job_id": job_id})
        assert not polled["isError"]
        final = polled["structuredContent"]
        if final["status"] != "running":
            break
        time.sleep(0.3)
    assert final is not None and final["status"] == "done", final
    assert final["ok"] is True

    ver = _call("verify_video", {"path": final["reels"]["plain"], "fast": True})
    assert not ver["isError"] and ver["structuredContent"]["ok"] is True


def test_stdio_roundtrip() -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "tennis_evolution", "mcp"],
        input="\n".join(json.dumps(m) for m in lines) + "\n",
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin"},
        timeout=30,
        check=True,
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[1]["result"]["tools"]
