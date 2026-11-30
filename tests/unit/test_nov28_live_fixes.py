"""Regression tests for the 28 Nov 2026 gridmaps.net sheet review (issues #11–#17)."""

from __future__ import annotations

import importlib.util
import math
import shutil
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from concurrent.futures import Future
from pathlib import Path

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, ContentStream, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from gridforge.config import ColorMode, DeclinationInfo, MGRSGridMeta, SheetSpec
from gridforge.export.kmz import _paper_bg_rgb as kmz_bg
from gridforge.export.kmz import _theme_export_label as kmz_theme_label
from gridforge.export.mbtiles import _paper_bg_rgb as mbtiles_bg
from gridforge.export.mbtiles import _theme_export_label as mbtiles_theme_label
from gridforge.geo.crs import compute_sheet_layout, utm_zone_label
from gridforge.geo.declination import render_declination_svg, render_grid_ref_box_svg
from gridforge.mcp.server import select_geocode_result, turnstile_guest_error
from gridforge.pipeline.runner import _report_pending_fetch
from gridforge.render.layout import (
    _RED_DARK_COLLAR_RULE,
    _RED_DARK_FOLD_MARK,
    _XOBJECT_DEPTH_CAP,
    _strip_orphan_closepaths,
    _strip_stream_orphan_closepaths,
)
from gridforge.render.styles import _THEME_PALETTE
from gridforge.web.auth import TURNSTILE_REQUIRED_DETAIL


def _rgb(hex_color: str) -> tuple[int, int, int]:
    raw = hex_color.lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _dist(a: str, b: str) -> float:
    ar, ag, ab = _rgb(a)
    br, bg, bb = _rgb(b)
    return math.sqrt((ar - br) ** 2 + (ag - bg) ** 2 + (ab - bb) ** 2)


def test_red_dark_qml_covers_the_same_layer_roles_as_color() -> None:
    color = {path.name for path in Path("assets/styles/color").glob("*.qml")}
    dark = {path.name for path in Path("assets/styles/red-dark").glob("*.qml")}
    assert color == dark

    for theme_dir in Path("assets/styles").iterdir():
        if not theme_dir.is_dir():
            continue
        for qml_file in theme_dir.glob("*.qml"):
            text = qml_file.read_text(encoding="utf-8")
            assert "/workspace/" not in text, f"Stale container path in {qml_file}"
            root = ET.fromstring(text)
            for opt in root.iter("Option"):
                value = opt.attrib.get("value", "")
                if not (value.endswith(".svg") or "assets/icons" in value):
                    continue
                assert value.startswith("/app/assets/icons/"), f"Icon href in {qml_file}: {value}"
        trails = (theme_dir / "au_state_trails.qml").read_text(encoding="utf-8")
        assert 'name="1"' in trails, theme_dir.name
        assert 'pass="11"' in trails and 'pass="12"' in trails, theme_dir.name
        assert 'pass="13"' in trails and 'pass="14"' in trails, theme_dir.name

    hillshade_qml = (Path("assets/styles/red-dark") / "hillshade.qml").read_text(encoding="utf-8")
    color_hillshade_qml = (Path("assets/styles/color") / "hillshade.qml").read_text(encoding="utf-8")
    assert "<blendMode>2</blendMode>" in hillshade_qml  # QPainter::CompositionMode_Screen
    assert "<blendMode>6</blendMode>" in color_hillshade_qml  # QPainter::CompositionMode_Multiply
    slope_qml = (Path("assets/styles/red-dark") / "slope_shading.qml").read_text(encoding="utf-8")
    assert 'colorizeOn="0"' in slope_qml

    for qml_file in sorted(Path("assets/styles/red-dark").glob("*.qml")):
        root = ET.fromstring(qml_file.read_text(encoding="utf-8"))
        for buf in root.findall(".//text-buffer"):
            if buf.attrib.get("bufferDraw") == "1":
                assert not buf.attrib.get("bufferColor", "").startswith("255,255,255,"), (
                    f"White text buffer in red-dark/{qml_file.name}"
                )
        for bg in root.findall(".//background"):
            if bg.attrib.get("shapeDraw") == "1":
                assert not bg.attrib.get("shapeFillColor", "").startswith("255,255,255,"), (
                    f"White label shield in red-dark/{qml_file.name}"
                )
        for opt in root.findall(".//renderer-v2//Option"):
            if opt.attrib.get("name") in ("color", "line_color", "outline_color"):
                val = opt.attrib.get("value", "")
                assert not val.startswith("255,255,255,"), (
                    f"White symbol paint in red-dark/{qml_file.name}: {opt.attrib}"
                )


def test_night_red_id_stays_low_red_on_white_and_red_dark_is_red_on_dark() -> None:
    night = _THEME_PALETTE[ColorMode.NIGHT_RED]
    dark = _THEME_PALETTE[ColorMode.RED_DARK]
    assert set(night) == set(dark) == set(_THEME_PALETTE[ColorMode.COLOR])

    bg_r, bg_g, bg_b = _rgb(night["bg"])
    assert min(bg_r, bg_g, bg_b) >= 240

    critical = ("ink", "contour_idx", "contour_minor", "track", "trail", "grid_1km", "state_4wd", "river")
    for key in critical:
        assert _rgb(night[key])[0] <= 65, key
        red, green, blue = _rgb(dark[key])
        assert red > green and red > blue and red >= 140, key

    ground = _rgb(dark["bg"])
    assert max(ground) <= 30
    assert ground[0] >= ground[1] and ground[0] >= ground[2]
    assert kmz_bg(ColorMode.NIGHT_RED) == (28, 12, 12)
    assert mbtiles_bg(ColorMode.NIGHT_RED) == (28, 12, 12)
    assert kmz_bg(ColorMode.RED_DARK) == (20, 8, 11)
    assert kmz_theme_label(ColorMode.NIGHT_RED) == "RED-LIGHT"
    assert mbtiles_theme_label(ColorMode.NIGHT_RED) == "RED-LIGHT"
    assert kmz_theme_label(ColorMode.RED_DARK) == "RED-DARK"
    assert mbtiles_theme_label(ColorMode.COLOR) == "COLOR"


def test_4wd_palette_is_separated_from_index_contours() -> None:
    for mode in (ColorMode.COLOR, ColorMode.NIGHT_RED, ColorMode.ALPINE, ColorMode.RED_DARK):
        pal = _THEME_PALETTE[mode]
        assert _dist(pal["state_4wd"], pal["contour_idx"]) >= 35, mode


def test_utm_zone_label_is_not_an_mgrs_gzd() -> None:
    assert utm_zone_label(55, "S") == "UTM Zone 55 South"
    assert utm_zone_label(55, "N") == "UTM Zone 55 North"
    assert "55S" not in utm_zone_label(55, "S")


def test_orphan_closepath_strip_keeps_a_compressed_stream_compressed(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.pages[0]
    repeated = b"10 10 m\n20 10 l\nh\nS\n" * 400
    content = b"q\n0.98 0.97 0.96 rg\nh\nf\nQ\n" + repeated
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    page.compress_content_streams()
    path = tmp_path / "compressed-orphan.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    compressed_size = path.stat().st_size

    _strip_orphan_closepaths(path)
    raw = path.read_bytes()
    # get_contents() returns a decoded stream, so the filter has to be read from the file.
    assert b"/FlateDecode" in raw
    assert path.stat().st_size < compressed_size * 2
    reader = PdfReader(str(path))
    contents = reader.pages[0].get_contents()
    assert contents is not None
    ops = [op for _operands, op in ContentStream(contents, reader).operations]
    assert ops.count(b"h") == 400


def test_orphan_closepath_is_removed_and_real_paths_stay(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.pages[0]
    content = b"q\nq\n0.98 0.97 0.96 rg\nh\nf\nQ\nQ\n10 10 m\n20 10 l\nh\nS\n"
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "orphan-closepath.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    _strip_orphan_closepaths(path)
    reader = PdfReader(str(path))
    ops = [op for _operands, op in ContentStream(reader.pages[0].get_contents(), reader).operations]
    assert ops.count(b"h") == 1
    assert ops.index(b"f") < ops.index(b"m") < ops.index(b"l") < ops.index(b"h") < ops.index(b"S")


def test_orphan_closepath_strips_form_xobjects_and_raises_dense_limit(tmp_path: Path) -> None:
    import pypdf
    from pypdf.generic import DictionaryObject, NumberObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)

    # Form XObject containing an orphan closepath and a valid closed path.
    form = DecodedStreamObject()
    form.set_data(b"q\nh\nf\nQ\n0 0 m\n10 0 l\nh\nS\n")
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = pypdf.generic.ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(20), NumberObject(20)]
    )
    form_ref = writer._add_object(form)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): form_ref})}
    )

    # Page stream with enough operations to exceed a tight outer work cap.
    page_stream = DecodedStreamObject()
    page_stream.set_data(b"h\nf\n" + (b"1 1 m\n2 2 l\nS\n" * 80) + b"/Fm0 Do\n")
    page[NameObject("/Contents")] = writer._add_object(page_stream)

    path = tmp_path / "xobject-dense.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    # Lower outer cap so parsing would fail unless _dense_pypdf_parse_context raises it.
    with pypdf.apply_configuration(stream_parsing_work_maximum_count=100):
        _strip_orphan_closepaths(path)
        assert pypdf.get_configuration().stream_parsing_work_maximum_count == 100

    reader = PdfReader(str(path))
    page_ops = [op for _operands, op in ContentStream(reader.pages[0].get_contents(), reader).operations]
    assert b"h" not in page_ops
    xobj = reader.pages[0]["/Resources"]["/XObject"]["/Fm0"].get_object()
    form_ops = [op for _operands, op in ContentStream(xobj, reader).operations]
    assert form_ops.count(b"h") == 1
    assert form_ops.index(b"f") < form_ops.index(b"m") < form_ops.index(b"h") < form_ops.index(b"S")


def _form_stream(data: bytes, *, compress: bool) -> object:
    form = DecodedStreamObject()
    form.set_data(data)
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(20), NumberObject(20)]
    )
    if compress:
        return form.flate_encode()
    return form


def _walk_form_ops(obj: object, reader: PdfReader) -> list[list[bytes]]:
    found: list[list[bytes]] = []
    ops = [op for _operands, op in ContentStream(obj, reader).operations]
    found.append(ops)
    resources = obj.get("/Resources") if hasattr(obj, "get") else None
    if resources is None:
        return found
    resources = resources.get_object() if hasattr(resources, "get_object") else resources
    xobjs = resources.get("/XObject") if hasattr(resources, "get") else None
    if xobjs is None:
        return found
    xobjs = xobjs.get_object() if hasattr(xobjs, "get_object") else xobjs
    nxt = xobjs.get("/Next")
    if nxt is not None:
        found.extend(_walk_form_ops(nxt.get_object(), reader))
    return found


def test_precompressed_form_xobject_is_not_double_flated(tmp_path: Path) -> None:
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm is None:
        pytest.skip("pdftoppm is required to confirm poppler can parse the form")

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    form_ref = writer._add_object(
        _form_stream(b"q\nh\nf\nQ\n0 0 m\n10 0 l\nh\nS\n", compress=True)
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): form_ref})}
    )
    page_stream = DecodedStreamObject()
    page_stream.set_data(b"/Fm0 Do\n")
    page[NameObject("/Contents")] = writer._add_object(page_stream)
    path = tmp_path / "precompressed-form.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    _strip_orphan_closepaths(path)
    reader = PdfReader(str(path))
    xobj = reader.pages[0]["/Resources"]["/XObject"]["/Fm0"].get_object()
    form_ops = [op for _operands, op in ContentStream(xobj, reader).operations]
    assert form_ops.count(b"h") == 1

    proc = subprocess.run(
        [pdftoppm, "-png", "-r", "36", "-singlefile", str(path), str(tmp_path / "page")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Unknown operator" not in proc.stderr


def test_form_xobject_cycle_does_not_recurse_forever(tmp_path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    form = _form_stream(b"q\nh\nf\nQ\n0 0 m\n10 0 l\nh\nS\n", compress=False)
    form_ref = writer._add_object(form)
    form[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Self"): form_ref})}
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): form_ref})}
    )
    page_stream = DecodedStreamObject()
    page_stream.set_data(b"/Fm0 Do\n")
    page[NameObject("/Contents")] = writer._add_object(page_stream)
    path = tmp_path / "cycle-form.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    _strip_orphan_closepaths(path)
    reader = PdfReader(str(path))
    ops = _walk_form_ops(reader.pages[0]["/Resources"]["/XObject"]["/Fm0"].get_object(), reader)
    assert len(ops) == 1
    assert ops[0].count(b"h") == 1


def test_form_xobject_deeper_than_the_cap_is_left_alone(tmp_path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    count = _XOBJECT_DEPTH_CAP + 8
    refs = []
    forms = []
    for _ in range(count):
        form = _form_stream(b"h\nf\n", compress=False)
        forms.append(form)
        refs.append(writer._add_object(form))
    for index in range(count - 1):
        forms[index][NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/Next"): refs[index + 1]})}
        )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): refs[0]})}
    )
    page_stream = DecodedStreamObject()
    page_stream.set_data(b"/Fm0 Do\n")
    page[NameObject("/Contents")] = writer._add_object(page_stream)
    path = tmp_path / "deep-forms.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    original = path.read_bytes()
    _strip_orphan_closepaths(path)
    assert path.read_bytes() == original


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(value: int) -> float:
        scaled = value / 255
        if scaled <= 0.04045:
            return scaled / 12.92
        return ((scaled + 0.055) / 1.055) ** 2.4

    red, green, blue = rgb
    return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)


def _contrast_ratio(left: str, right: str) -> float:
    lighter = max(_relative_luminance(_rgb(left)), _relative_luminance(_rgb(right)))
    darker = min(_relative_luminance(_rgb(left)), _relative_luminance(_rgb(right)))
    return (lighter + 0.05) / (darker + 0.05)


def test_red_dark_collar_rule_and_fold_mark_clear_3_to_1() -> None:
    assert _contrast_ratio(_RED_DARK_COLLAR_RULE, "#14080B") >= 3
    assert _contrast_ratio(_RED_DARK_FOLD_MARK, "#14080B") >= 3
    layout_src = Path("src/gridforge/render/layout.py").read_text(encoding="utf-8")
    assert "#7A2A32" not in layout_src
    for marker in (
        "key_rule = _RED_DARK_COLLAR_RULE",
        "key_meta_rule = _RED_DARK_COLLAR_RULE",
        "stroke_hex=_RED_DARK_COLLAR_RULE if dark else \"#444444\"",
    ):
        assert marker in layout_src


def test_declared_length_over_budget_is_not_decoded() -> None:
    writer = PdfWriter()
    stream = DecodedStreamObject()
    stream.set_data(b"h\nf\n")
    stream[NameObject("/Length")] = NumberObject(10**9)
    calls = {"n": 0}
    original = stream.get_data

    def counting_get_data() -> bytes:
        calls["n"] += 1
        return original()

    stream.get_data = counting_get_data  # type: ignore[method-assign]
    rewritten, changed = _strip_stream_orphan_closepaths(stream, writer, [100])
    assert rewritten is None
    assert changed is False
    assert calls["n"] == 0


def test_form_rewrite_drops_decode_parms(tmp_path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    form = _form_stream(b"q\nh\nf\nQ\n0 0 m\n10 0 l\nh\nS\n", compress=True)
    form[NameObject("/DecodeParms")] = DictionaryObject({NameObject("/Predictor"): NumberObject(1)})
    form_ref = writer._add_object(form)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): form_ref})}
    )
    page_stream = DecodedStreamObject()
    page_stream.set_data(b"/Fm0 Do\n")
    page[NameObject("/Contents")] = writer._add_object(page_stream)
    path = tmp_path / "decode-parms.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    _strip_orphan_closepaths(path)
    reader = PdfReader(str(path))
    xobj = reader.pages[0]["/Resources"]["/XObject"]["/Fm0"].get_object()
    assert xobj.get("/DecodeParms") is None
    form_ops = [op for _operands, op in ContentStream(xobj, reader).operations]
    assert form_ops.count(b"h") == 1


def test_red_dark_missing_icon_outline_uses_the_halo(tmp_path: Path) -> None:
    if importlib.util.find_spec("qgis") is None:
        pytest.skip("qgis is not installed")
    script = textwrap.dedent(
        f"""
        import os
        from pathlib import Path
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from qgis.core import QgsApplication
        QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX_PATH", "/usr"), True)
        qgs = QgsApplication([], False)
        qgs.initQgis()
        try:
            from gridforge.config import ColorMode
            from gridforge.render.styles import _svg_marker_symbol, _pal
            missing = Path({str(tmp_path)!r}) / "missing"
            dark = _svg_marker_symbol("not-a-real-icon", 2.0, icons_root=missing, color_mode=ColorMode.RED_DARK)
            light = _svg_marker_symbol("not-a-real-icon", 2.0, icons_root=missing, color_mode=ColorMode.NIGHT_RED)
            assert dark.symbolLayer(0).strokeColor().name().lower() == _pal(ColorMode.RED_DARK, "halo").lower()
            assert light.symbolLayer(0).strokeColor().name().lower() == "#ffffff"
        finally:
            qgs.exitQgis()
        """
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_dark_declination_and_grid_ref_svgs(tmp_path: Path) -> None:
    decl = DeclinationInfo(
        decimal_year=2026.9,
        magnetic_declination_deg=11.8,
        annual_change_deg=0.02,
        grid_convergence_deg=0.4,
        gm_angle_deg=11.4,
        gm_angle_mils=203.0,
        grid_convergence_mils=7.1,
    )
    light_decl = render_declination_svg(decl, tmp_path / "decl-light.svg", dark=False).read_text(encoding="utf-8")
    dark_decl = render_declination_svg(decl, tmp_path / "decl-dark.svg", dark=True).read_text(encoding="utf-8")
    assert "#FFFFFF" in light_decl
    assert "#1A0B0E" in dark_decl and "#FFD2D2" in dark_decl
    assert "#A04048" in dark_decl and "#7A2A32" not in dark_decl

    layout = compute_sheet_layout(SheetSpec(center_lat=-37.45, center_lon=147.05, scale=25000))
    mgrs_meta = MGRSGridMeta(
        gzd="55H",
        square_ids_100km=["EU"],
        center_mgrs_10m="55H EU 0482 5444",
        grid_spacing_mm=40.0,
        crosses_100km_boundary=False,
        crosses_utm_zone_boundary=False,
        ticks=[],
    )
    light_box = render_grid_ref_box_svg(mgrs_meta, layout, tmp_path / "box-light.svg", dark=False).read_text(encoding="utf-8")
    dark_box = render_grid_ref_box_svg(mgrs_meta, layout, tmp_path / "box-dark.svg", dark=True).read_text(encoding="utf-8")
    assert "#FFFFFF" in light_box
    assert "#1A0B0E" in dark_box and "#4A121A" in dark_box and "#FFD2D2" in dark_box
    assert "#A04048" in dark_box and "#7A2A32" not in dark_box


def _finished() -> Future[None]:
    fut: Future[None] = Future()
    fut.set_result(None)
    return fut


def test_fetch_substage_percent_is_monotonic_in_every_order() -> None:
    def _events(fut_dem: Future[None], fut_osm: Future[None]) -> list[tuple[str, int]]:
        events: list[tuple[str, int]] = [("fetching_data", 15)]
        _report_pending_fetch(lambda stage, pct: events.append((stage, pct)), fut_dem, fut_osm)
        events.append(("normalizing_osm", 24))
        pcts = [pct for _stage, pct in events]
        assert pcts == sorted(pcts)
        assert len(pcts) == len(set(pcts))
        return events

    dem_first = _events(_finished(), Future())
    osm_first = _events(Future(), _finished())
    both_done = _events(_finished(), _finished())
    assert ("fetching_osm", 19) in dem_first
    assert ("fetching_dem", 19) not in dem_first
    assert ("fetching_dem", 19) in osm_first
    assert ("fetching_osm", 19) not in osm_first
    assert [pct for _stage, pct in both_done] == [15, 24]


def test_fetch_substage_does_not_advance_when_completed_future_failed() -> None:
    failed: Future[None] = Future()
    failed.set_exception(RuntimeError("upstream failure"))
    events: list[tuple[str, int]] = []
    _report_pending_fetch(lambda stage, pct: events.append((stage, pct)), failed, Future())
    assert events == []


def test_mcp_refuses_distant_same_name_without_a_near_bias() -> None:
    results = [
        {"short_name": "Talbotville", "lat": 42.80, "lon": -81.25, "display_name": "Ontario", "importance": 0.35},
        {"short_name": "Talbotville", "lat": -37.45, "lon": 147.05, "display_name": "Victoria", "importance": 0.33},
    ]
    with pytest.raises(ValueError, match="distant"):
        select_geocode_result(results, None, "Talbotville")
    chosen = select_geocode_result(results, (-37.42, 147.06), "Talbotville")
    assert chosen["lat"] == -37.45

    # Missing importance on distant results still requires disambiguation.
    no_imp = [
        {"short_name": "Talbotville", "lat": 42.80, "lon": -81.25, "display_name": "Ontario"},
        {"short_name": "Talbotville", "lat": -37.45, "lon": 147.05, "display_name": "Victoria"},
    ]
    with pytest.raises(ValueError, match="distant"):
        select_geocode_result(no_imp, None, "Talbotville")

    # Clearly dominant global city succeeds without `near`.
    melbourne = [
        {"short_name": "Melbourne", "lat": -37.8136, "lon": 144.9631, "display_name": "Melbourne, Victoria, Australia", "importance": 0.83},
        {"short_name": "Melbourne", "lat": 28.0836, "lon": -80.6081, "display_name": "Melbourne, Florida, USA", "importance": 0.52},
    ]
    dominant = select_geocode_result(melbourne, None, "Melbourne")
    assert dominant["lat"] == pytest.approx(-37.8136)


def test_turnstile_guest_error_names_a_personal_access_token() -> None:
    assert "Bearer gf_" in TURNSTILE_REQUIRED_DETAIL
    assert TURNSTILE_REQUIRED_DETAIL.startswith("Human verification (Turnstile) is required.")
    message = turnstile_guest_error(403, TURNSTILE_REQUIRED_DETAIL, has_auth=False)
    assert message is not None
    assert "Bearer gf_" in message
    assert turnstile_guest_error(403, TURNSTILE_REQUIRED_DETAIL, has_auth=True) is None
    assert turnstile_guest_error(401, "nope", has_auth=False) is None


def test_geocode_near_bias_retry_and_provider_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gridforge.web import app as app_mod
    from gridforge.web.app import create_app

    app_mod._geocode_cache.clear()
    monkeypatch.setenv("GRIDFORGE_AUTH_MODE", "none")
    app = create_app(data_dir=tmp_path / "jobs", packs_dir=tmp_path / "packs")
    seen: list[dict[str, str]] = []

    def provider(url, *, params, **kwargs):
        seen.append(dict(params))
        query = params["q"]
        if query == "down":
            raise httpx.ConnectError("upstream down")
        if query == "Pinnacles Lookout Alpine National Park":
            body: list[dict[str, str]] = []
        elif query == "Pinnacles Lookout":
            body = [
                {
                    "name": "Pinnacles Lookout",
                    "display_name": "Pinnacles Lookout, Victoria, Australia",
                    "lat": "-37.4603",
                    "lon": "147.0553",
                    "type": "viewpoint",
                }
            ]
        elif query == "Talbotville":
            body = [
                {
                    "name": "Talbotville",
                    "display_name": "Talbotville, Ontario, Canada",
                    "lat": "42.8032",
                    "lon": "-81.2531",
                    "type": "hamlet",
                },
                {
                    "name": "Talbotville",
                    "display_name": "Talbotville, Victoria, Australia",
                    "lat": "-37.4500",
                    "lon": "147.0500",
                    "type": "hamlet",
                },
            ]
        else:
            body = []
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(app_mod, "_nominatim_http_get", provider)
    from fastapi.testclient import TestClient

    client = TestClient(app, base_url="http://localhost:8080")
    long_name = client.get(
        "/api/geocode",
        params={"q": "Pinnacles Lookout Alpine National Park", "near": "-37.42,147.06"},
    )
    assert long_name.status_code == 200
    assert long_name.json()["results"][0]["short_name"] == "Pinnacles Lookout"
    assert seen[0]["bounded"] == "0"
    assert "viewbox" in seen[0]
    assert seen[1]["q"] == "Pinnacles Lookout"

    biased = client.get("/api/geocode", params={"q": "Talbotville", "near": "-37.42,147.06"})
    assert biased.status_code == 200
    assert biased.json()["results"][0]["lat"] == pytest.approx(-37.45)

    # Distinct `near` region must not collide with cached Victorian ranking.
    ontario = client.get("/api/geocode", params={"q": "Talbotville", "near": "42.80,-81.25"})
    assert ontario.status_code == 200
    assert ontario.json()["results"][0]["lat"] == pytest.approx(42.8032)

    # Invalid `near` returns HTTP 400.
    bad_near = client.get("/api/geocode", params={"q": "Talbotville", "near": "not-a-coord"})
    assert bad_near.status_code == 400

    # Antimeridian viewbox stays clamped to [-180, 180] x [-90, 90].
    seen.clear()
    client.get("/api/geocode", params={"q": "Fiji Peak", "near": "-18.0,179.8"})
    west, north, east, south = [float(v) for v in seen[0]["viewbox"].split(",")]
    assert -180.0 <= west <= east <= 180.0
    assert -90.0 <= south <= north <= 90.0

    # Shortened 2-word retry checks cache first and accounts for upstream cache misses.
    app_mod._geocode_cache.clear()
    misses: list[int] = []
    app_mod._search_nominatim(
        "Pinnacles Lookout Alpine National Park",
        5,
        near=(-37.42, 147.06),
        on_cache_miss=lambda: misses.append(1),
    )
    assert len(misses) == 2
    misses.clear()
    # Second distinct 3+-word query sharing the now-cached 2-word prefix only hits upstream once.
    app_mod._search_nominatim(
        "Pinnacles Lookout Victoria Reserve",
        5,
        near=(-37.42, 147.06),
        on_cache_miss=lambda: misses.append(1),
    )
    assert len(misses) == 1

    failed = client.get("/api/geocode", params={"q": "down"})
    assert failed.status_code == 502
    assert failed.json()["detail"] != "No results found"
    assert "unavailable" in failed.json()["detail"].lower()
