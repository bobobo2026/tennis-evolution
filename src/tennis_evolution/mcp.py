"""Model Context Protocol server (stdio, newline-delimited JSON-RPC 2.0).

Lets any MCP-capable agent (Claude Code/Desktop, Cursor, Codex, ...) drive the pipeline:

    {"mcpServers": {"tennis-evolution": {"command": "uvx", "args": ["tennis-evolution", "mcp"]}}}

Implemented on the standard library only. Rendering runs in a child process so the CLI's
progress output can never corrupt the JSON-RPC stream on stdout, and long renders are
exposed as background jobs the agent polls.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .detect import BACKENDS, DetectionError, detect_rallies, resolve_backend
from .detect import Params as DetectParams
from .highlights import load as load_highlights
from .highlights import save as save_highlights
from .highlights import select_top
from .license import FREE_MAX_RALLIES, PRICING_URL, LicenseError, activate, current
from .util import format_duration, format_timecode

__all__ = ["serve_stdio", "handle", "TOOLS"]

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_SORT_CHOICES = ("hits", "duration", "start")
_CODEC_CHOICES = ("hevc", "x264")

INSTRUCTIONS = (
    "tennis-evolution turns a long tennis recording into a highlight reel with hit count, "
    "wall clock and source timestamp (and optional venue) burned in. Everything runs locally. "
    "Typical flow: probe_video -> rank_highlights (or detect_rallies when the user has no rally "
    "list) -> start_highlight_reel -> poll get_job until done -> check ok == true. "
    "The rally list comes from the user (sliceapp export, notes, JSON, or detect_rallies); "
    "lines look like '27:14 - 28:08 40 hits'. Venue (place) is omitted by default unless the "
    "user asks for one. Free version keeps the 5 best rallies and adds a small watermark; "
    f"Pro removes both ({PRICING_URL})."
)

_HIGHLIGHT_PROPS: dict[str, Any] = {
    "highlights_path": {
        "type": "string",
        "description": "Path to a rally list (.txt from sliceapp or .json).",
    },
    "highlights_text": {
        "type": "string",
        "description": (
            "Rally list pasted inline, one rally per line, e.g. '27:14 - 28:08 40 hits'. "
            "Use either this or highlights_path."
        ),
    },
    "top": {
        "type": "integer",
        "minimum": 0,
        "description": f"Keep the N best rallies (0 = all; free version caps at {FREE_MAX_RALLIES}).",
        "default": 5,
    },
    "sort": {
        "type": "string",
        "enum": list(_SORT_CHOICES),
        "default": "hits",
        "description": "Ranking: longest rally first (hits), longest clip, or chronological.",
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "probe_video",
        "title": "Inspect a tennis recording",
        "description": (
            "Read duration, resolution, rotation, HDR/colour, audio tracks and recording time of a "
            "local video file. Run this first to confirm the file is readable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"video": {"type": "string", "description": "Local video path."}},
            "required": ["video"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "detect_rallies",
        "title": "Detect rallies from local audio",
        "description": (
            "Find rallies locally from the video's audio track (default transient backend needs no "
            "extra Python packages; optional librosa backend via [detect]). Returns ranked rally "
            "segments plus highlights_text ready for start_highlight_reel. Hit counts are approximate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video": {"type": "string", "description": "Local video path."},
                "backend": {
                    "type": "string",
                    "enum": list(BACKENDS),
                    "default": "auto",
                    "description": "Detection backend: auto/transient (zero extra deps) or librosa.",
                },
                "top": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 5,
                    "description": "Return top N longest rallies (0 = all detected).",
                },
                "min_hits": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 6,
                    "description": "Minimum detected hits per rally.",
                },
                "max_gap": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 3.0,
                    "description": "Maximum seconds between consecutive hits inside one rally.",
                },
                "adaptive_gap": {
                    "type": "boolean",
                    "default": False,
                    "description": "Tighten max_gap from the in-rally rhythm to reduce over-merging.",
                },
                "max_duration": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 100.0,
                    "description": "Split detected rallies longer than this at their widest gap.",
                },
                "audio_stream": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional ffprobe audio stream index.",
                },
                "out": {
                    "type": "string",
                    "description": "Optional path to save detected segments as JSON.",
                },
            },
            "required": ["video"],
        },
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "rank_highlights",
        "title": "Parse and rank a rally list",
        "description": (
            "Parse a rally list and show which rallies would be kept, so the user can confirm "
            "before rendering."
        ),
        "inputSchema": {"type": "object", "properties": _HIGHLIGHT_PROPS},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "start_highlight_reel",
        "title": "Render a labeled tennis highlight reel",
        "description": (
            "Start the full pipeline in the background: lossless keyframe-aligned clips, a plain "
            "reel, a labeled reel (hit count / wall clock / source timestamp / optional venue) and "
            "manifest.json with self-check results. Supply highlights_path, highlights_text, or "
            "detect=true. Returns a job_id; poll get_job. A 47-minute iPhone HDR recording with 5 "
            "rallies takes 3-5 minutes on an M-series Mac."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video": {"type": "string", "description": "Local source recording."},
                "outdir": {"type": "string", "description": "Output directory (created)."},
                **_HIGHLIGHT_PROPS,
                "detect": {
                    "type": "boolean",
                    "default": False,
                    "description": "Detect rallies from local audio instead of passing a list.",
                },
                "detect_backend": {
                    "type": "string",
                    "enum": list(BACKENDS),
                    "default": "auto",
                    "description": "Backend when detect=true (auto/transient/librosa).",
                },
                "min_hits": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 6,
                    "description": "Minimum hits per rally when detect=true.",
                },
                "max_gap": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 3.0,
                    "description": "Max gap between hits (seconds) when detect=true.",
                },
                "adaptive_gap": {
                    "type": "boolean",
                    "default": False,
                    "description": "Adapt clustering gap to rally rhythm when detect=true.",
                },
                "place": {
                    "type": "string",
                    "description": "Optional venue text for the label (omitted by default).",
                },
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone for the wall clock, e.g. Asia/Shanghai.",
                },
                "unit": {"type": "string", "description": "Hit counter unit (default 拍; 'hits')."},
                "source_label": {
                    "type": "string",
                    "description": "Prefix for the source timestamp (default 片源; 'Source').",
                },
                "labels": {"type": "boolean", "default": True},
                "label_scale": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 1.0,
                    "description": "Scale multiplier for corner labels (e.g. 0.8).",
                },
                "lead": {"type": "number", "minimum": 0, "default": 1.0},
                "tail": {"type": "number", "minimum": 0, "default": 1.5},
                "max_height": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional maximum reel height (e.g. 1080).",
                },
                "fps": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Optional reel frame-rate cap (e.g. 30).",
                },
                "audio_stream": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional ffprobe audio stream index.",
                },
                "keep_rotation": {"type": "boolean", "default": False},
                "codec": {"type": "string", "enum": list(_CODEC_CHOICES), "default": "hevc"},
            },
            "required": ["video", "outdir"],
        },
    },
    {
        "name": "get_job",
        "title": "Check a render job",
        "description": (
            "Status of a job from start_highlight_reel: running/done/failed, the last log "
            "lines, and once done the manifest (outputs and verification)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "verify_video",
        "title": "Self-check a finished video",
        "description": (
            "Clean decode, zero start offset, A/V duration match, non-black first/last frame, "
            "non-silent audio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "fast": {"type": "boolean", "default": False},
                "allow_no_audio": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow videos that intentionally have no audio track.",
                },
                "expected_duration": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Optional expected duration in seconds.",
                },
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "license_status",
        "title": "Show free/Pro status",
        "description": "Whether a Pro licence is active, the free-tier limits and the pricing URL.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "activate_license",
        "title": "Activate a Pro licence key",
        "description": "Verify a te1.… key offline and store it for future renders.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
]


class ToolError(Exception):
    """Reported to the agent as ``isError: true`` instead of a protocol error."""


@dataclass
class Job:
    job_id: str
    outdir: Path
    log_path: Path
    process: subprocess.Popen[bytes]
    started: float = field(default_factory=time.time)
    cleanup: list[Path] = field(default_factory=list)


_JOBS: dict[str, Job] = {}
_LOCK = threading.Lock()


def _cli(*args: str) -> list[str]:
    return [sys.executable, "-m", "tennis_evolution", *args]


def _req_str(arguments: dict[str, Any], key: str) -> str:
    if key not in arguments:
        raise ToolError(f"missing required argument: {key}")
    value = arguments[key]
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"argument '{key}' must be a non-empty string")
    return value.strip()


def _opt_int(
    arguments: dict[str, Any],
    key: str,
    default: int | None = None,
    *,
    minimum: int | None = None,
) -> int | None:
    if key not in arguments or arguments[key] is None:
        return default
    raw = arguments[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ToolError(f"argument '{key}' must be an integer")
    if minimum is not None and raw < minimum:
        raise ToolError(f"argument '{key}' must be >= {minimum}, got {raw}")
    return raw


def _opt_float(
    arguments: dict[str, Any],
    key: str,
    default: float | None = None,
    *,
    minimum: float | None = None,
    strictly_positive: bool = False,
) -> float | None:
    if key not in arguments or arguments[key] is None:
        return default
    raw = arguments[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"argument '{key}' must be a number")
    val = float(raw)
    if not math.isfinite(val):
        raise ToolError(f"argument '{key}' must be finite")
    if strictly_positive and val <= 0:
        raise ToolError(f"argument '{key}' must be > 0, got {val}")
    if minimum is not None and val < minimum:
        raise ToolError(f"argument '{key}' must be >= {minimum}, got {val}")
    return val


def _opt_bool(arguments: dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    raw = arguments[key]
    if not isinstance(raw, bool):
        raise ToolError(f"argument '{key}' must be a boolean")
    return raw


def _opt_enum(
    arguments: dict[str, Any],
    key: str,
    choices: tuple[str, ...],
    default: str,
) -> str:
    if key not in arguments or arguments[key] is None:
        return default
    raw = arguments[key]
    if not isinstance(raw, str) or raw not in choices:
        raise ToolError(f"argument '{key}' must be one of {', '.join(choices)}; got {raw!r}")
    return raw


def _highlights_file(arguments: dict[str, Any]) -> tuple[Path, Path | None]:
    path = arguments.get("highlights_path")
    text = arguments.get("highlights_text")
    if path is not None and path != "":
        if not isinstance(path, str):
            raise ToolError("argument 'highlights_path' must be a string")
        resolved = Path(path).expanduser()
        if not resolved.exists():
            raise ToolError(f"highlights file not found: {resolved}")
        if not resolved.is_file():
            raise ToolError(f"highlights_path is not a file: {resolved}")
        return resolved, None
    if text is not None and str(text).strip():
        if not isinstance(text, str):
            raise ToolError("argument 'highlights_text' must be a string")
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".txt", prefix="te-highlights-", delete=False, encoding="utf-8"
        )
        with handle:
            handle.write(text)
        tmp = Path(handle.name)
        return tmp, tmp
    raise ToolError("give highlights_path or highlights_text (one rally per line)")


def _run_cli(*args: str, timeout: float = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(_cli(*args), capture_output=True, text=True, timeout=timeout, check=False)


def _tool_probe(arguments: dict[str, Any]) -> dict[str, Any]:
    video = Path(_req_str(arguments, "video")).expanduser()
    if not video.exists():
        raise ToolError(f"video not found: {video}")
    if not video.is_file():
        raise ToolError(f"video path is not a file: {video}")
    proc = _run_cli("probe", str(video))
    if proc.returncode != 0:
        raise ToolError(proc.stderr.strip()[-2000:] or "probe failed")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ToolError(f"probe returned invalid JSON: {exc}") from exc


def _tool_detect(arguments: dict[str, Any]) -> dict[str, Any]:
    video = Path(_req_str(arguments, "video")).expanduser()
    if not video.exists():
        raise ToolError(f"video not found: {video}")
    if not video.is_file():
        raise ToolError(f"video path is not a file: {video}")
    backend = _opt_enum(arguments, "backend", BACKENDS, "auto")
    top = _opt_int(arguments, "top", 5, minimum=0)
    assert top is not None
    min_hits = _opt_int(arguments, "min_hits", 6, minimum=1)
    assert min_hits is not None
    max_gap = _opt_float(arguments, "max_gap", 3.0, strictly_positive=True)
    assert max_gap is not None
    adaptive_gap = _opt_bool(arguments, "adaptive_gap", False)
    max_duration = _opt_float(arguments, "max_duration", 100.0, strictly_positive=True)
    assert max_duration is not None
    audio_stream = _opt_int(arguments, "audio_stream", None, minimum=0)
    out_raw = arguments.get("out")
    if out_raw is not None and not isinstance(out_raw, str):
        raise ToolError("argument 'out' must be a string path")

    params = DetectParams(
        backend=backend,
        min_hits=min_hits,
        max_gap=max_gap,
        adaptive_gap=adaptive_gap,
        max_duration=max_duration,
    )
    try:
        params.validate()
        resolved_backend = resolve_backend(params.backend)
        segments = detect_rallies(str(video), params, top=None, audio_stream=audio_stream)
    except DetectionError as exc:
        raise ToolError(f"audio detection failed: {exc}") from exc

    chosen = segments[:top] if top > 0 else segments
    lines = [
        f"{format_timecode(s.start)} - {format_timecode(s.end)}  Rally ({s.hits} hits)"
        for s in chosen
    ]
    saved_path: str | None = None
    if out_raw and out_raw.strip():
        saved = save_highlights(chosen, Path(out_raw).expanduser())
        saved_path = str(saved)
    result: dict[str, Any] = {
        "backend": resolved_backend,
        "total": len(segments),
        "selected": [
            {
                "rank": i,
                "start": format_timecode(s.start),
                "end": format_timecode(s.end),
                "hits": s.hits,
                "seconds": round(s.duration, 2),
                "duration": format_duration(s.duration),
            }
            for i, s in enumerate(chosen, 1)
        ],
        "highlights_text": "\n".join(lines),
    }
    if saved_path:
        result["out"] = saved_path
    if not segments:
        result["note"] = "no rallies detected; try lowering min_hits or supplying a rally list"
    return result


def _tool_rank(arguments: dict[str, Any]) -> dict[str, Any]:
    top = _opt_int(arguments, "top", 5, minimum=0)
    assert top is not None
    sort = _opt_enum(arguments, "sort", _SORT_CHOICES, "hits")
    path, tmp = _highlights_file(arguments)
    try:
        segments = load_highlights(path)
    except (ValueError, SystemExit) as exc:
        raise ToolError(f"could not parse the rally list: {exc}") from exc
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
    pro = current() is not None
    effective = top if pro or 0 < top <= FREE_MAX_RALLIES else FREE_MAX_RALLIES
    chosen = select_top(segments, effective, sort)  # type: ignore[arg-type]
    result: dict[str, Any] = {
        "total": len(segments),
        "selected": [
            {
                "rank": i,
                "start": format_timecode(s.start),
                "end": format_timecode(s.end),
                "hits": s.hits,
                "label": s.label,
                "seconds": round(s.duration, 2),
            }
            for i, s in enumerate(chosen, 1)
        ],
        "tier": "pro" if pro else "free",
    }
    if effective != top:
        result["note"] = (
            f"free version keeps {FREE_MAX_RALLIES} rallies; Pro unlocks all: {PRICING_URL}"
        )
    return result


def _tool_start(arguments: dict[str, Any]) -> dict[str, Any]:
    video = Path(_req_str(arguments, "video")).expanduser()
    if not video.exists():
        raise ToolError(f"video not found: {video}")
    if not video.is_file():
        raise ToolError(f"video path is not a file: {video}")
    outdir = Path(_req_str(arguments, "outdir")).expanduser()

    top = _opt_int(arguments, "top", 5, minimum=0)
    assert top is not None
    sort = _opt_enum(arguments, "sort", _SORT_CHOICES, "hits")
    codec = _opt_enum(arguments, "codec", _CODEC_CHOICES, "hevc")
    use_detect = _opt_bool(arguments, "detect", False)
    detect_backend = _opt_enum(arguments, "detect_backend", BACKENDS, "auto")
    min_hits = _opt_int(arguments, "min_hits", 6, minimum=1)
    assert min_hits is not None
    max_gap = _opt_float(arguments, "max_gap", 3.0, strictly_positive=True)
    assert max_gap is not None
    adaptive_gap = _opt_bool(arguments, "adaptive_gap", False)
    labels = _opt_bool(arguments, "labels", True)
    label_scale = _opt_float(arguments, "label_scale", 1.0, strictly_positive=True)
    lead = _opt_float(arguments, "lead", 1.0, minimum=0.0)
    tail = _opt_float(arguments, "tail", 1.5, minimum=0.0)
    max_height = _opt_int(arguments, "max_height", None, minimum=1)
    fps = _opt_float(arguments, "fps", None, strictly_positive=True)
    audio_stream = _opt_int(arguments, "audio_stream", None, minimum=0)
    keep_rotation = _opt_bool(arguments, "keep_rotation", False)

    has_highlights = bool(arguments.get("highlights_path") or arguments.get("highlights_text"))
    if use_detect and has_highlights:
        raise ToolError("pass either detect=true or highlights_path/highlights_text, not both")

    tmp: Path | None = None
    argv = [
        "all",
        str(video),
        "--top",
        str(top),
        "--sort",
        sort,
        "--outdir",
        str(outdir),
        "--codec",
        codec,
        "--lead",
        f"{lead:g}",
        "--tail",
        f"{tail:g}",
    ]
    if use_detect:
        try:
            resolve_backend(detect_backend)
        except DetectionError as exc:
            raise ToolError(str(exc)) from exc
        argv += [
            "--detect",
            "--detect-backend",
            detect_backend,
            "--min-hits",
            str(min_hits),
            "--max-gap",
            f"{max_gap:g}",
        ]
        if adaptive_gap:
            argv.append("--adaptive-gap")
    else:
        if not has_highlights:
            raise ToolError("give highlights_path, highlights_text, or detect=true")
        highlights, tmp = _highlights_file(arguments)
        # Fail fast before spawning a background process if the list is unparseable.
        try:
            load_highlights(highlights)
        except (ValueError, SystemExit) as exc:
            if tmp:
                tmp.unlink(missing_ok=True)
            raise ToolError(f"could not parse the rally list: {exc}") from exc
        argv += ["--highlights", str(highlights)]

    for key, flag in (
        ("place", "--place"),
        ("timezone", "--timezone"),
        ("unit", "--unit"),
        ("source_label", "--source-label"),
    ):
        raw_val = arguments.get(key)
        if raw_val is not None:
            if not isinstance(raw_val, str):
                if tmp:
                    tmp.unlink(missing_ok=True)
                raise ToolError(f"argument '{key}' must be a string")
            if raw_val.strip():
                argv += [flag, raw_val.strip()]
    if not labels:
        argv.append("--no-labels")
    elif label_scale is not None and label_scale != 1.0:
        argv += ["--label-scale", f"{label_scale:g}"]
    if max_height is not None:
        argv += ["--max-height", str(max_height)]
    if fps is not None:
        argv += ["--fps", f"{fps:g}"]
    if audio_stream is not None:
        argv += ["--audio-stream", str(audio_stream)]
    if keep_rotation:
        argv.append("--keep-rotation")

    outdir.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex[:12]
    log_path = outdir / f"job-{job_id}.log"
    log = log_path.open("wb")
    try:
        process = subprocess.Popen(_cli(*argv), stdout=log, stderr=subprocess.STDOUT)
    except OSError as exc:
        log.close()
        if tmp:
            tmp.unlink(missing_ok=True)
        raise ToolError(f"failed to start render subprocess: {exc}") from exc
    log.close()
    job = Job(job_id, outdir, log_path, process, cleanup=[tmp] if tmp else [])
    with _LOCK:
        _JOBS[job_id] = job
    return {
        "job_id": job_id,
        "status": "running",
        "outdir": str(outdir),
        "log": str(log_path),
        "hint": "poll get_job every 20-30 seconds",
    }


def _tail(path: Path, lines: int = 15) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def _tool_job(arguments: dict[str, Any]) -> dict[str, Any]:
    job_id = _req_str(arguments, "job_id")
    with _LOCK:
        job = _JOBS.get(job_id)
    if job is None:
        raise ToolError("unknown job_id (jobs live as long as this MCP server process)")
    code = job.process.poll()
    tail = _tail(job.log_path)
    result: dict[str, Any] = {
        "job_id": job.job_id,
        "elapsed_seconds": round(time.time() - job.started, 1),
        "log_tail": tail,
    }
    if code is None:
        result["status"] = "running"
        return result
    for path in list(job.cleanup):
        path.unlink(missing_ok=True)
    job.cleanup.clear()
    manifest_path = job.outdir / "manifest.json"
    result["status"] = "done" if code == 0 else "failed"
    result["exit_code"] = code
    if code != 0:
        non_empty = [line for line in tail if line.strip()]
        result["error"] = non_empty[-1] if non_empty else f"render exited with code {code}"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result["manifest_error"] = str(exc)
        else:
            result["manifest_path"] = str(manifest_path)
            result["ok"] = manifest.get("ok")
            result["reels"] = manifest.get("reels")
            result["clips"] = [c.get("path") for c in manifest.get("clips", [])]
            result["tier"] = manifest.get("settings", {}).get("tier")
    return result


def _tool_verify(arguments: dict[str, Any]) -> dict[str, Any]:
    path = Path(_req_str(arguments, "path")).expanduser()
    if not path.exists():
        raise ToolError(f"file not found: {path}")
    if not path.is_file():
        raise ToolError(f"path is not a file: {path}")
    fast = _opt_bool(arguments, "fast", False)
    allow_no_audio = _opt_bool(arguments, "allow_no_audio", False)
    expected_duration = _opt_float(arguments, "expected_duration", None, strictly_positive=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "verify.json"
        args = ["verify", str(path), "--json", str(report)]
        if fast:
            args.append("--fast")
        if allow_no_audio:
            args.append("--allow-no-audio")
        if expected_duration is not None:
            args += ["--expected-duration", f"{expected_duration:g}"]
        proc = _run_cli(*args, timeout=1800)
        if not report.exists() and proc.returncode != 0:
            raise ToolError(
                proc.stderr.strip()[-2000:] or f"verify failed (exit {proc.returncode})"
            )
        checks = (
            json.loads(report.read_text(encoding="utf-8")).get("file", [])
            if report.exists()
            else []
        )
    return {"ok": proc.returncode == 0, "checks": checks}


def _tool_license(_arguments: dict[str, Any]) -> dict[str, Any]:
    lic = current()
    return {
        "tier": "pro" if lic else "free",
        "license": lic.to_dict() if lic else None,
        "free_limits": {"max_rallies": FREE_MAX_RALLIES, "watermark": True},
        "pricing": PRICING_URL,
    }


def _tool_activate(arguments: dict[str, Any]) -> dict[str, Any]:
    key = _req_str(arguments, "key")
    try:
        lic = activate(key)
    except LicenseError as exc:
        raise ToolError(str(exc)) from exc
    return {"tier": "pro", "license": lic.to_dict()}


_HANDLERS = {
    "probe_video": _tool_probe,
    "detect_rallies": _tool_detect,
    "rank_highlights": _tool_rank,
    "start_highlight_reel": _tool_start,
    "get_job": _tool_job,
    "verify_video": _tool_verify,
    "license_status": _tool_license,
    "activate_license": _tool_activate,
}


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {"content": [{"type": "text", "text": "params must be an object"}], "isError": True}
    name = params.get("name")
    handler = _HANDLERS.get(str(name))
    if handler is None:
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return {
            "content": [{"type": "text", "text": "tool arguments must be a JSON object"}],
            "isError": True,
        }
    try:
        data = handler(arguments)
    except (ToolError, KeyError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
        message = f"missing argument: {exc}" if isinstance(exc, KeyError) else str(exc)
        return {"content": [{"type": "text", "text": message}], "isError": True}
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "structuredContent": data,
        "isError": False,
    }


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """Answer one JSON-RPC message; ``None`` for notifications."""
    method = message.get("method")
    msg_id = message.get("id")
    if msg_id is None:
        return None
    params = message.get("params") or {}
    if method == "initialize":
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": "tennis-evolution",
                "title": "Tennis Evolution",
                "version": __version__,
            },
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = _call_tool(params)
    else:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve_stdio() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }
        else:
            reply = handle(message) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
