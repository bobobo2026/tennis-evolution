from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from tennis_evolution.cut import ClipPlan
from tennis_evolution.highlights import Segment
from tennis_evolution.labels import (
    FontPair,
    LabelSpec,
    LabelStyle,
    discover_fonts,
    format_wall_clock,
    render_label,
    specs_for_plans,
    write_overlays,
)


def _fonts() -> FontPair:
    try:
        return discover_fonts()
    except SystemExit:  # pragma: no cover - depends on the machine
        pytest.skip("no CJK font installed")


def test_discover_fonts_points_to_existing_files() -> None:
    fonts = _fonts()
    from pathlib import Path

    assert Path(fonts.bold_path).exists()


def test_render_label_canvas_and_alpha() -> None:
    image = render_label(
        (1080, 1920),
        LabelSpec(place="宁波 ECHO Tennis", clock="2026-10-24 17:44", source_ts="27:14", hits=40),
        _fonts(),
    )
    assert image.size == (1080, 1920)
    assert image.mode == "RGBA"
    alpha = image.getchannel("A")
    assert alpha.getbbox() is not None, "label should paint something"
    # top band only: nothing is drawn over the action area
    assert alpha.crop((0, 400, 1080, 1920)).getbbox() is None


def test_render_label_scales_with_canvas() -> None:
    fonts = _fonts()
    small = render_label((540, 960), LabelSpec(place="宁波", hits=7), fonts)
    assert small.size == (540, 960)
    assert small.getchannel("A").getbbox() is not None


def test_label_content_differs_by_hits() -> None:
    fonts = _fonts()
    one = render_label((1080, 1920), LabelSpec(place="Echo", hits=24), fonts)
    two = render_label((1080, 1920), LabelSpec(place="Echo", hits=40), fonts)
    assert one.tobytes() != two.tobytes()


def test_render_label_without_hits_has_no_badge() -> None:
    fonts = _fonts()
    with_badge = render_label((1080, 1920), LabelSpec(place="Echo", hits=24), fonts)
    without = render_label((1080, 1920), LabelSpec(place="Echo"), fonts)
    assert with_badge.tobytes() != without.tobytes()


def test_format_wall_clock_respects_timezone() -> None:
    created = datetime(2026, 10, 24, 9, 16, 54, tzinfo=UTC)
    shanghai = timezone(timedelta(hours=8))
    assert format_wall_clock(created, 1634, shanghai) == "2026-10-24 17:44"
    assert format_wall_clock(created, 0, shanghai) == "2026-10-24 17:16"


def test_specs_for_plans_maps_each_segment() -> None:
    plans = [
        ClipPlan(index=1, segment=Segment(start=1634, end=1688, hits=40), start=1632.9, end=1689.5),
        ClipPlan(index=2, segment=Segment(start=135, end=172, hits=24), start=133.3, end=173.8),
    ]
    created = datetime(2026, 10, 24, 9, 16, 54, tzinfo=UTC)
    specs = specs_for_plans(
        plans, created_at=created, tz=timezone(timedelta(hours=8)), place="宁波 ECHO Tennis"
    )
    assert [spec.hits for spec in specs] == [40, 24]
    assert specs[0].clock == "2026-10-24 17:44"
    assert specs[0].source_ts == "27:14"
    assert specs[1].clock == "2026-10-24 17:19"


def test_write_overlays_creates_one_png_per_spec(tmp_path) -> None:
    fonts = _fonts()
    specs = [LabelSpec(place="Echo", hits=40), LabelSpec(place="Echo", hits=24)]
    paths = write_overlays((1080, 1920), specs, tmp_path, fonts)
    assert [path.name for path in paths] == ["label_01.png", "label_02.png"]
    assert all(path.exists() for path in paths)


def test_landscape_labels_use_short_side_scale() -> None:
    """1920x1080 must not get labels scaled for a 1920-wide portrait canvas."""
    fonts = _fonts()
    spec = LabelSpec(place="宁波老体", clock="2026-11-03 14:10", source_ts="8:10", hits=62)
    portrait = render_label((1080, 1920), spec, fonts)
    landscape = render_label((1920, 1080), spec, fonts)
    portrait_box = portrait.getchannel("A").getbbox()
    landscape_box = landscape.getchannel("A").getbbox()
    assert portrait_box and landscape_box
    portrait_h = portrait_box[3] - portrait_box[1]
    landscape_h = landscape_box[3] - landscape_box[1]
    # same design scale on both (min side = 1080), so painted heights are within 10%
    assert abs(landscape_h - portrait_h) / portrait_h < 0.1


def test_scale_multiplier_shrinks_labels() -> None:
    fonts = _fonts()
    spec = LabelSpec(place="宁波老体", hits=62)
    full = render_label((1920, 1080), spec, fonts)
    small = render_label((1920, 1080), spec, fonts, LabelStyle(scale_multiplier=0.8))
    full_box = full.getchannel("A").getbbox()
    small_box = small.getchannel("A").getbbox()
    assert full_box and small_box
    assert (small_box[3] - small_box[1]) < (full_box[3] - full_box[1])


def test_render_label_default_no_place_and_watermark() -> None:
    fonts = _fonts()
    no_place = LabelSpec(place=None, clock="2026-11-11 15:17", source_ts="13:12", hits=24)
    pro_img = render_label((1080, 1920), no_place, fonts, LabelStyle(watermark=None))
    free_img = render_label(
        (1080, 1920), no_place, fonts, LabelStyle(watermark="tennis-evolution · free")
    )
    assert pro_img.getchannel("A").getbbox() is not None
    # Watermark paints near bottom-right; pro image leaves lower half empty
    assert pro_img.getchannel("A").crop((0, 1200, 1080, 1920)).getbbox() is None
    assert free_img.getchannel("A").crop((0, 1200, 1080, 1920)).getbbox() is not None
    assert pro_img.tobytes() != free_img.tobytes()


def test_render_label_rejects_non_positive_scale() -> None:
    with pytest.raises(ValueError):
        render_label((1080, 1920), LabelSpec(hits=5), _fonts(), LabelStyle(scale_multiplier=0.0))


def test_discover_fonts_rejects_missing_explicit_font(tmp_path) -> None:
    with pytest.raises(SystemExit, match="font file not found"):
        discover_fonts(font=str(tmp_path / "missing.ttf"))
