"""Command line interface."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .cut import ClipPlan, cache_path, cut_clips, plan_clips
from .highlights import Segment, select_top
from .highlights import load as load_highlights
from .highlights import save as save_highlights
from .labels import LabelStyle, discover_fonts, specs_for_plans, write_overlays
from .license import (
    FREE_MAX_RALLIES,
    PRICING_URL,
    WATERMARK_TEXT,
    LicenseError,
    activate,
    current,
    deactivate,
    license_path,
)
from .media import (
    UNDECODABLE_AUDIO_CODECS,
    MediaInfo,
    StreamInfo,
    ensure_tools,
    first_audio_stream,
    keyframes,
    probe,
)
from .reel import concat_lossless, planned_size, render_reel
from .util import format_duration, format_timecode, note, warn
from .verify import CheckResult, all_ok, verify_file

__all__ = ["main", "build_parser"]

SORT_CHOICES = ("hits", "duration", "start")


def _add_source_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("video", help="source recording (MOV/MP4/MKV)")
    parser.add_argument(
        "--highlights", default=None, help="highlight list (.txt from sliceapp or .json)"
    )
    parser.add_argument(
        "--detect",
        action="store_true",
        help="detect rallies from audio locally instead of reading a highlight list",
    )
    parser.add_argument(
        "--detect-backend",
        choices=("auto", "transient", "librosa"),
        default="auto",
        help="audio detector backend when using --detect (default: auto -> transient)",
    )
    parser.add_argument(
        "--min-hits",
        type=int,
        default=6,
        help="minimum hits per rally when using --detect (default: 6)",
    )
    parser.add_argument(
        "--max-gap",
        type=float,
        default=3.0,
        help="max seconds between hits in one rally when using --detect (default: 3.0)",
    )
    parser.add_argument(
        "--adaptive-gap",
        action="store_true",
        help="tighten --max-gap from the in-rally hit rhythm when using --detect",
    )
    parser.add_argument(
        "--top", type=int, default=5, help="keep the N best rallies (default: 5, 0 = all)"
    )
    parser.add_argument(
        "--sort",
        choices=SORT_CHOICES,
        default="hits",
        help="ranking: hits (longest rally first), duration, start (default: hits)",
    )
    parser.add_argument(
        "--lead", type=float, default=1.0, help="seconds of padding before the rally (default: 1.0)"
    )
    parser.add_argument(
        "--tail", type=float, default=1.5, help="seconds of padding after the rally (default: 1.5)"
    )
    parser.add_argument(
        "--audio-stream",
        type=int,
        default=None,
        help="ffprobe index of the audio stream to keep (default: best stereo track)",
    )
    parser.add_argument(
        "--crf", type=float, default=19.0, help="x265/x264 quality, lower is better (default: 19)"
    )
    parser.add_argument(
        "--preset", default="fast", help="encoder preset (default: fast; slow = smaller file)"
    )
    parser.add_argument(
        "--codec",
        choices=("hevc", "x264"),
        default="hevc",
        help="reel codec (default: hevc, keeps 10-bit HDR)",
    )
    parser.add_argument(
        "--keep-rotation",
        action="store_true",
        help="keep rotation metadata instead of baking portrait orientation",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=None,
        help="downscale the reel to this height (e.g. 1080); labels are laid out for the output size",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="cap the reel frame rate (e.g. 30); useful for 4K/60 action-cam sources",
    )
    parser.add_argument(
        "--no-verify", action="store_true", help="skip the self checks (not recommended)"
    )


def _add_label_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-labels", action="store_true", help="skip the burned-in corner labels")
    parser.add_argument("--place", default=None, help='venue text, e.g. "宁波 ECHO Tennis"')
    parser.add_argument("--unit", default="拍", help='hit counter unit (default: "拍")')
    parser.add_argument(
        "--source-label", default="片源", help='prefix for the source timestamp (default: "片源")'
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help="timezone for the wall clock, e.g. Asia/Shanghai (default: system local)",
    )
    parser.add_argument(
        "--label-scale",
        type=float,
        default=1.0,
        help="multiply the corner-label size (default 1.0; try 0.8 for smaller badges)",
    )
    parser.add_argument(
        "--font", default=None, help="font file for secondary text, optionally /path/font.ttc:index"
    )
    parser.add_argument("--font-bold", default=None, help="font file for headings and hit count")


def _resolve_audio(info: MediaInfo, index: int | None) -> StreamInfo | None:
    if index is None:
        return None
    for stream in info.audio_streams:
        if stream.index == index:
            if stream.codec_name.lower() in UNDECODABLE_AUDIO_CODECS:
                raise SystemExit(
                    f"audio stream {index} ({stream.codec_name}) cannot be decoded by ffmpeg; "
                    f"available decodable: {[s.index for s in info.decodable_audio_streams]}"
                )
            return stream
    raise SystemExit(
        f"audio stream {index} not found; available: {[s.index for s in info.audio_streams]}"
    )


def _validate_source_args(args: argparse.Namespace) -> None:
    if args.top < 0:
        raise SystemExit("--top must be >= 0 (0 = all)")
    if args.lead < 0 or args.tail < 0:
        raise SystemExit("--lead and --tail must be >= 0")
    if args.crf < 0:
        raise SystemExit("--crf must be >= 0")
    if args.max_height is not None and args.max_height <= 0:
        raise SystemExit("--max-height must be > 0")
    if args.fps is not None and args.fps <= 0:
        raise SystemExit("--fps must be > 0")
    if getattr(args, "label_scale", 1.0) <= 0:
        raise SystemExit("--label-scale must be > 0")
    if getattr(args, "detect", False) and args.highlights:
        raise SystemExit("pass either --highlights LIST or --detect, not both")


def _tz(name: str | None):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise SystemExit(f"unknown timezone: {name}") from exc


def _print_plan(plans: list[ClipPlan]) -> None:
    for plan in plans:
        print("  " + plan.describe())
        for entry in plan.notes:
            print(f"      note: {entry}")


def _print_checks(results: list[CheckResult], prefix: str = "") -> bool:
    ok = all_ok(results)
    for result in results:
        print(f"{prefix}{result.line()}")
    return ok


def _check_block(
    paths: list[tuple[str, Path]],
    *,
    expected_duration: float | None = None,
    require_audio: bool = True,
) -> tuple[dict[str, list[CheckResult]], bool]:
    report: dict[str, list[CheckResult]] = {}
    ok = True
    for name, path in paths:
        results = verify_file(
            path,
            expected_duration=expected_duration,
            require_audio=require_audio,
        )
        report[name] = results
        ok = _print_checks(results, prefix=f"  {name}: ") and ok
    return report, ok


def _verification_json(report: dict[str, list[CheckResult]]) -> dict[str, list[dict[str, object]]]:
    return {
        name: [{"name": r.name, "ok": r.ok, "detail": r.detail} for r in results]
        for name, results in report.items()
    }


def _cmd_probe(args: argparse.Namespace) -> int:
    info = probe(args.video)
    payload = {
        "path": str(info.path),
        "duration": info.duration,
        "duration_human": format_duration(info.duration),
        "size": info.size,
        "format": info.format_name,
        "created_at": info.created_at.isoformat() if info.created_at else None,
        "created_at_raw": info.created_at_raw,
        "rotation": info.rotation,
        "display_size": [info.display_width, info.display_height],
        "hdr": info.hdr,
        "color": {
            "primaries": info.color_primaries,
            "transfer": info.color_transfer,
            "space": info.color_space,
        },
        "streams": [
            {
                "index": s.index,
                "type": s.codec_type,
                "codec": s.codec_name,
                "width": s.width,
                "height": s.height,
                "fps": s.fps,
                "pix_fmt": s.pix_fmt,
                "channels": s.channels,
                "sample_rate": s.sample_rate,
                "duration": s.duration,
                "bit_rate": s.bit_rate,
            }
            for s in info.streams
        ],
    }
    if args.json:
        Path(args.json).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        note(f"wrote {args.json}")
    if args.quiet and args.json:
        return 0
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_keyframes(args: argparse.Namespace) -> int:
    info = probe(args.video)
    kfs = keyframes(info.path)
    if args.json:
        Path(args.json).write_text(
            json.dumps({"keyframes": kfs}, indent=2) + "\n", encoding="utf-8"
        )
        note(f"wrote {args.json}")
    gaps = [b - a for a, b in zip(kfs, kfs[1:], strict=False) if 0 < b - a < 30]
    avg = sum(gaps) / len(gaps) if gaps else 0.0
    print(f"{len(kfs)} keyframes, average GOP {avg:.2f}s, first {kfs[0] if kfs else '-'}")
    return 0


def _cmd_highlights(args: argparse.Namespace) -> int:
    if args.top < 0:
        raise SystemExit("--top must be >= 0 (0 = all)")
    segments = load_highlights(args.highlights)
    chosen = select_top(segments, args.top, args.sort)
    print(f"{len(segments)} highlights, showing {len(chosen)} (sort={args.sort})")
    for index, segment in enumerate(chosen, 1):
        print(
            f"  {index:02d}. {format_timecode(segment.start)}-{format_timecode(segment.end)}"
            f"  {segment.label:<12} {format_duration(segment.duration)}"
        )
    if args.out:
        save_highlights(chosen, args.out)
        note(f"wrote {args.out}")
    return 0


def free_tier_top(top: int, *, pro: bool) -> int:
    """Clamp ``--top`` to the free-tier limit unless a Pro licence is active."""
    if pro or 0 < top <= FREE_MAX_RALLIES:
        return top
    warn(
        f"free version keeps at most {FREE_MAX_RALLIES} rallies (asked for "
        f"{'all' if top == 0 else top}); unlock unlimited rallies and drop the watermark "
        f"with Pro: {PRICING_URL}"
    )
    return FREE_MAX_RALLIES


def _prepare(
    args: argparse.Namespace,
) -> tuple[MediaInfo, list[Segment], list[ClipPlan]]:
    _validate_source_args(args)
    info = probe(args.video)
    if info.video is None:
        raise SystemExit(f"no video stream in {info.path}")
    if getattr(args, "detect", False):
        from .detect import DetectionError, Params, detect_rallies, resolve_backend

        try:
            params = Params(
                backend=getattr(args, "detect_backend", "auto"),
                min_hits=getattr(args, "min_hits", 6),
                max_gap=getattr(args, "max_gap", 3.0),
                adaptive_gap=getattr(args, "adaptive_gap", False),
            )
            backend = resolve_backend(params.backend)
            note(f"detecting rallies from audio ({backend}) ...")
            segments = detect_rallies(
                str(info.path),
                params,
                top=None,
                audio_stream=args.audio_stream,
            )
        except DetectionError as exc:
            raise SystemExit(f"audio detection failed: {exc}") from exc
        if not segments:
            raise SystemExit("no rallies detected; lower --min-hits or pass --highlights")
    elif args.highlights:
        segments = load_highlights(args.highlights)
    else:
        raise SystemExit("pass --highlights LIST or --detect")
    args.top = free_tier_top(args.top, pro=current() is not None)
    chosen = select_top(segments, args.top, args.sort)
    if not chosen:
        raise SystemExit("no highlights selected")
    note(f"scanning keyframes in {info.path.name} ...")
    kfs = keyframes(info.path)
    plans = plan_clips(info, chosen, lead=args.lead, tail=args.tail, keyframe_list=kfs)
    print(
        f"source: {info.path.name}  {format_duration(info.duration)}  "
        f"{info.display_width}x{info.display_height}  {info.video.codec_name if info.video else '?'}"
        f"{'  HDR' if info.hdr else ''}"
    )
    if info.created_at:
        print(f"recorded at: {info.created_at.isoformat()}")
    print(f"selected {len(plans)} highlight(s), sort={args.sort}:")
    _print_plan(plans)
    return info, chosen, plans


def _cmd_cut(args: argparse.Namespace) -> int:
    info, _segments, plans = _prepare(args)
    if args.dry_run:
        return 0
    Path(args.outdir).mkdir(parents=True, exist_ok=True)
    audio = _resolve_audio(info, args.audio_stream)
    effective_audio = audio if audio is not None else first_audio_stream(info)
    size = info.size
    note(f"cutting {len(plans)} clip(s) from {size / 1e9:.2f} GB with stream copy (bit exact) ...")
    cut_clips(info, plans, args.outdir, audio=audio, overwrite=not args.no_overwrite)
    for plan in plans:
        print(f"  wrote {plan.path}")
    cache = cache_path(args.outdir)
    cache.write_text(
        json.dumps(
            {"source": str(info.path), "clips": [p.to_dict() for p in plans]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    note(f"wrote {cache}")
    if not args.no_verify:
        _report, ok = _check_block(
            [(Path(p.path).name, Path(p.path)) for p in plans if p.path],
            require_audio=effective_audio is not None,
        )
        return 0 if ok else 1
    return 0


def _render(
    args: argparse.Namespace,
    info: MediaInfo,
    plans: list[ClipPlan],
    out: Path,
    *,
    with_labels: bool,
) -> Path:
    audio = _resolve_audio(info, args.audio_stream)
    overlays = None
    if with_labels:
        tz = _tz(args.timezone)
        created = info.created_at or datetime.fromtimestamp(info.path.stat().st_mtime, tz=UTC)
        if info.created_at is None:
            warn(
                "no creation_time in the source, using the file modification time for the wall clock"
            )
        specs = specs_for_plans(
            plans,
            created_at=created,
            tz=tz,
            place=args.place,
            unit=args.unit,
            source_label=args.source_label,
        )
        fonts = discover_fonts(args.font, args.font_bold)
        style = LabelStyle(
            watermark=None if current() else WATERMARK_TEXT,
            scale_multiplier=args.label_scale,
        )
        overlays = write_overlays(
            planned_size(info, args.max_height, keep_rotation=args.keep_rotation),
            specs,
            Path(args.outdir) / "labels",
            fonts,
            style,
        )
        note(f"rendered {len(overlays)} label overlay(s)")
    note(f"encoding {out.name} from the source in one pass (this is the slow step) ...")
    return render_reel(
        info,
        plans,
        out,
        overlays=overlays,
        crf=args.crf,
        preset=args.preset,
        codec=args.codec,
        audio=audio,
        keep_rotation=args.keep_rotation,
        max_height=args.max_height,
        fps=args.fps,
        dry_run=args.dry_run,
    )


def _cmd_reel(args: argparse.Namespace) -> int:
    info, _segments, plans = _prepare(args)
    if args.dry_run:
        return 0
    out = Path(args.out)
    with_labels = not args.no_labels
    if with_labels:
        Path(args.outdir).mkdir(parents=True, exist_ok=True)
    audio = _resolve_audio(info, args.audio_stream)
    effective_audio = audio if audio is not None else first_audio_stream(info)
    reel = _render(args, info, plans, out, with_labels=with_labels)
    print(f"reel: {reel} ({format_duration(probe(reel).duration)})")
    if not args.no_verify:
        expected_duration = sum(plan.duration for plan in plans)
        _report, ok = _check_block(
            [(reel.name, reel)],
            expected_duration=expected_duration,
            require_audio=effective_audio is not None,
        )
        return 0 if ok else 1
    return 0


def _cmd_all(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    clips_dir = outdir / "clips"
    args.outdir = str(outdir)
    info, chosen, plans = _prepare(args)
    if args.dry_run:
        note("dry run: no clips, reels or manifest written")
        return 0
    outdir.mkdir(parents=True, exist_ok=True)
    normalized = save_highlights(chosen, outdir / "highlights.normalized.json")
    note(f"wrote {normalized}")

    audio = _resolve_audio(info, args.audio_stream)
    effective_audio = audio if audio is not None else first_audio_stream(info)
    require_audio = effective_audio is not None
    expected_reel_duration = sum(plan.duration for plan in plans)

    verification: dict[str, list[CheckResult]] = {}
    ok = True
    cut_clips(
        info,
        plans,
        clips_dir,
        audio=audio,
        overwrite=not args.no_overwrite,
    )
    for plan in plans:
        print(f"  clip {plan.path}")
    if not args.no_verify:
        report, ok = _check_block(
            [(Path(p.path).name, Path(p.path)) for p in plans if p.path],
            require_audio=require_audio,
        )
        verification.update(report)

    reels: dict[str, str] = {}
    plain = outdir / "reel_plain.mp4"
    _render(args, info, plans, plain, with_labels=False)
    reels["plain"] = str(plain)
    if not args.no_verify:
        report, passed = _check_block(
            [(plain.name, plain)],
            expected_duration=expected_reel_duration,
            require_audio=require_audio,
        )
        verification.update(report)
        ok = ok and passed

    labeled: Path | None = None
    if not args.no_labels:
        labeled = outdir / "reel_labeled.mp4"
        _render(args, info, plans, labeled, with_labels=True)
        reels["labeled"] = str(labeled)
        if not args.no_verify:
            report, passed = _check_block(
                [(labeled.name, labeled)],
                expected_duration=expected_reel_duration,
                require_audio=require_audio,
            )
            verification.update(report)
            ok = ok and passed

    manifest = {
        "tool": f"tennis-evolution {__version__}",
        "source": {
            "path": str(info.path),
            "duration": round(info.duration, 3),
            "size": info.size,
            "rotation": info.rotation,
            "hdr": info.hdr,
            "color_transfer": info.color_transfer,
            "created_at": info.created_at.isoformat() if info.created_at else None,
        },
        "settings": {
            "top": args.top,
            "sort": args.sort,
            "lead": args.lead,
            "tail": args.tail,
            "crf": args.crf,
            "preset": args.preset,
            "codec": args.codec,
            "place": args.place,
            "timezone": args.timezone,
            "labels": not args.no_labels,
            "tier": "pro" if current() else "free",
        },
        "clips": [plan.to_dict() for plan in plans],
        "reels": reels,
        "verification": _verification_json(verification),
        "ok": ok,
    }
    manifest_path = outdir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    note(f"wrote {manifest_path}")
    print("\nsummary")
    for key, value in reels.items():
        print(f"  {key:<8} {value}")
    print(f"  verify   {'PASS' if ok else 'FAIL'}  (details in {manifest_path})")
    return 0 if ok else 1


def _cmd_detect(args: argparse.Namespace) -> int:
    from .detect import DetectionError, Params, detect_rallies, evaluate_detections, resolve_backend

    if args.top < 0:
        raise SystemExit("--top must be >= 0 (0 = all)")
    params = Params(
        backend=args.backend,
        min_hits=args.min_hits,
        max_gap=args.max_gap,
        adaptive_gap=args.adaptive_gap,
        min_duration=args.min_duration,
        max_duration=args.max_duration,
        threshold_k=args.threshold_k,
        refractory_ms=args.refractory_ms,
        highpass_hz=args.highpass_hz,
    )
    try:
        params.validate()
        backend = resolve_backend(params.backend)
    except DetectionError as exc:
        raise SystemExit(f"invalid detect configuration: {exc}") from exc

    info = probe(args.video)
    note(f"detecting rallies in {info.path.name} ({backend}, audio only) ...")
    try:
        segments = detect_rallies(
            str(info.path),
            params,
            top=None,
            audio_stream=args.audio_stream,
        )
    except DetectionError as exc:
        raise SystemExit(f"audio detection failed: {exc}") from exc

    if args.eval:
        refs = load_highlights(args.eval)
        report = evaluate_detections(segments, refs)
        print(
            f"eval vs {args.eval}: recall={report.recall} precision={report.precision} "
            f"f1={report.f1} ({report.matched}/{report.reference_count} refs, "
            f"{report.detected_count} detected, gate={'PASS' if report.passes_gate else 'FAIL'})"
        )

    if not segments:
        print("no rallies detected")
        return 1
    chosen = segments[: args.top] if args.top and args.top > 0 else segments
    print(f"{len(segments)} rallies detected, showing {len(chosen)}:")
    for index, segment in enumerate(chosen, 1):
        print(
            f"  {index:02d}. {format_timecode(segment.start)}-{format_timecode(segment.end)}"
            f"  {segment.hits} hits  {format_duration(segment.duration)}"
        )
    if args.out:
        save_highlights(chosen, args.out)
        note(f"wrote {args.out}")
    return 0


def _cmd_concat(args: argparse.Namespace) -> int:
    _out, warnings = concat_lossless(args.clips, args.out)
    print(f"wrote {args.out}")
    if warnings:
        print("this lossless concat has problems; prefer `tennis-evolution reel`:", file=sys.stderr)
        for entry in warnings:
            print(f"  - {entry}", file=sys.stderr)
        return 1
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    expected = args.expected_duration
    results = verify_file(
        args.file,
        expected_duration=expected,
        require_audio=not args.allow_no_audio,
        deep_decode=not args.fast,
        check_frames=not args.fast,
    )
    ok = _print_checks(results)
    if args.json:
        Path(args.json).write_text(
            json.dumps(_verification_json({"file": results}), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        note(f"wrote {args.json}")
    return 0 if ok else 1


def _cmd_license(args: argparse.Namespace) -> int:
    if args.action == "activate":
        if not args.key:
            raise SystemExit("usage: tennis-evolution license activate <KEY>")
        try:
            lic = activate(args.key)
        except LicenseError as exc:
            print(f"licence rejected: {exc}", file=sys.stderr)
            return 1
        print(f"Pro activated ({lic.license_id}), stored in {license_path()}")
        return 0
    if args.action == "deactivate":
        print("licence removed" if deactivate() else "no stored licence")
        return 0
    lic = current()
    payload = {
        "tier": "pro" if lic else "free",
        "license": lic.to_dict() if lic else None,
        "free_max_rallies": FREE_MAX_RALLIES,
        "pricing": PRICING_URL,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp import serve_stdio

    return serve_stdio()


def _cmd_web(args: argparse.Namespace) -> int:
    from .webapp import serve_forever

    serve_forever(
        host=args.host,
        port=args.port,
        runs_root=args.runs_root,
        demo_dir=args.demo_dir,
        open_browser=args.open,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tennis-evolution",
        description="Turn a long tennis recording into label-burned highlight reels.",
        epilog=(
            "typical run:\n"
            "  tennis-evolution all IMG_5155.MOV --highlights highlights.txt --top 5 \\\n"
            '      --place "宁波 ECHO Tennis" --outdir out'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"tennis-evolution {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("probe", help="inspect a recording (streams, HDR, rotation, creation time)")
    p.add_argument("video")
    p.add_argument("--json", help="write the probe result to a JSON file")
    p.add_argument("--quiet", action="store_true", help="only write the --json file")
    p.set_defaults(func=_cmd_probe)

    p = sub.add_parser("keyframes", help="list key frames and the average GOP length")
    p.add_argument("video")
    p.add_argument("--json", help="write the keyframe list to a JSON file")
    p.set_defaults(func=_cmd_keyframes)

    p = sub.add_parser("highlights", help="inspect or normalize a highlight list")
    p.add_argument("highlights")
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--sort", choices=SORT_CHOICES, default="hits")
    p.add_argument("--out", help="write the selected segments as JSON")
    p.set_defaults(func=_cmd_highlights)

    p = sub.add_parser("cut", help="cut top-N highlights with keyframe-accurate stream copy")
    _add_source_args(p)
    p.add_argument("--outdir", required=True, help="directory for the lossless clips")
    p.add_argument("--dry-run", action="store_true", help="print the plan without touching ffmpeg")
    p.add_argument("--no-overwrite", action="store_true")
    p.set_defaults(func=_cmd_cut)

    p = sub.add_parser("reel", help="render one reel (optionally labeled) without keeping clips")
    _add_source_args(p)
    _add_label_args(p)
    p.add_argument("--out", required=True, help="output reel path")
    p.add_argument(
        "--outdir", default="out", help="working directory for label PNGs (default: out)"
    )
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=_cmd_reel)

    p = sub.add_parser("all", help="clips + plain reel + labeled reel + manifest, with self checks")
    _add_source_args(p)
    _add_label_args(p)
    p.add_argument("--outdir", required=True, help="output directory")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-overwrite", action="store_true")
    p.set_defaults(func=_cmd_all)

    p = sub.add_parser("detect", help="find rallies from audio locally and print/save a list")
    p.add_argument("video")
    p.add_argument(
        "--backend",
        choices=("auto", "transient", "librosa"),
        default="auto",
        help="detection backend: auto/transient (zero extra deps) or librosa ([detect] extra)",
    )
    p.add_argument("--top", type=int, default=5, help="keep the N longest rallies (0 = all)")
    p.add_argument("--min-hits", type=int, default=6)
    p.add_argument("--max-gap", type=float, default=3.0)
    p.add_argument(
        "--adaptive-gap",
        action="store_true",
        help="tighten --max-gap from the in-rally hit rhythm to reduce over-merging",
    )
    p.add_argument("--min-duration", type=float, default=0.0)
    p.add_argument("--max-duration", type=float, default=100.0)
    p.add_argument(
        "--threshold-k",
        type=float,
        default=4.0,
        help="transient peak multiplier above sliding-median noise floor (default: 4.0)",
    )
    p.add_argument(
        "--refractory-ms",
        type=float,
        default=150.0,
        help="minimum milliseconds between detected transients (default: 150)",
    )
    p.add_argument(
        "--highpass-hz",
        type=float,
        default=1500.0,
        help="high-pass cutoff in Hz for transient detection (default: 1500, 0 = off)",
    )
    p.add_argument(
        "--audio-stream",
        type=int,
        default=None,
        help="ffprobe index of the audio stream to analyse (default: best decodable track)",
    )
    p.add_argument(
        "--eval",
        default=None,
        help="optional ground-truth highlight list (.txt/.json) to compute recall/precision/F1",
    )
    p.add_argument("--out", help="write the result as JSON for cut/reel/all")
    p.set_defaults(func=_cmd_detect)

    p = sub.add_parser("concat", help="lossless concat escape hatch (reports timestamp problems)")
    p.add_argument("clips", nargs="+")
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_concat)

    p = sub.add_parser("verify", help="run the self checks on a finished file")
    p.add_argument("file")
    p.add_argument("--expected-duration", type=float, default=None)
    p.add_argument("--fast", action="store_true", help="skip the full decode and frame checks")
    p.add_argument(
        "--allow-no-audio",
        action="store_true",
        help="pass verification when the file intentionally has no audio stream",
    )
    p.add_argument("--json")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("web", help="serve the local web UI (single page, no extra dependencies)")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=8787, help="port (default: 8787)")
    p.add_argument("--runs-root", default=None, help="where job artifacts are written")
    p.add_argument("--demo-dir", default=None, help="pre-rendered demo artifacts (e.g. demo_run)")
    p.add_argument("--open", action="store_true", help="open the browser once the server is up")
    p.set_defaults(func=_cmd_web)

    p = sub.add_parser("license", help="show, activate or remove the Pro licence")
    p.add_argument(
        "action", nargs="?", choices=("status", "activate", "deactivate"), default="status"
    )
    p.add_argument("key", nargs="?", help="licence key (te1....) for `activate`")
    p.set_defaults(func=_cmd_license)

    p = sub.add_parser("mcp", help="run the Model Context Protocol server on stdio (for AI agents)")
    p.set_defaults(func=_cmd_mcp)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in {
        "cut",
        "reel",
        "all",
        "probe",
        "keyframes",
        "detect",
        "verify",
        "concat",
        "web",
    }:
        ensure_tools()
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
