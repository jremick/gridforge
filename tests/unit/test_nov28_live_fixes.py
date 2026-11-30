"""Regression tests for the 28 Nov 2026 gridmaps.net sheet review (issues #11–#17)."""

from __future__ import annotations

import math
from concurrent.futures import Future
from pathlib import Path

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream, DecodedStreamObject, NameObject

from gridforge.config import ColorMode
from gridforge.export.kmz import _paper_bg_rgb as kmz_bg
from gridforge.geo.crs import utm_zone_label
from gridforge.mcp.server import select_geocode_result, turnstile_guest_error
from gridforge.pipeline.runner import _report_pending_fetch
from gridforge.render.layout import _strip_orphan_closepaths
from gridforge.render.styles import _THEME_PALETTE
from gridforge.web.auth import TURNSTILE_REQUIRED_DETAIL


def _rgb(hex_color: str) -> tuple[int, int, int]:
    raw = hex_color.lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _dist(a: str, b: str) -> float:
    ar, ag, ab = _rgb(a)
    br, bg, bb = _rgb(b)
    return math.sqrt((ar - br) ** 2 + (ag - bg) ** 2 + (ab - bb) ** 2)


def test_style_qml_files_do_not_embed_a_host_workspace_path() -> None:
    offenders = [
        str(path.relative_to(Path("assets/styles")))
        for path in Path("assets/styles").rglob("*.qml")
        if "/workspace" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


def test_red_dark_qml_covers_the_same_layer_roles_as_color() -> None:
    color = {path.name for path in Path("assets/styles/color").glob("*.qml")}
    dark = {path.name for path in Path("assets/styles/red-dark").glob("*.qml")}
    assert color == dark
    trails = (Path("assets/styles/red-dark") / "au_state_trails.qml").read_text(encoding="utf-8")
    assert 'name="1"' in trails
    assert 'pass="12"' in trails and 'pass="13"' in trails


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
    assert kmz_bg(ColorMode.RED_DARK) == (20, 8, 11)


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
    page[NameObject("/Contents")] = stream
    path = tmp_path / "orphan-closepath.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    _strip_orphan_closepaths(path)
    reader = PdfReader(str(path))
    ops = [op for _operands, op in ContentStream(reader.pages[0].get_contents(), reader).operations]
    assert ops.count(b"h") == 1
    assert b"m" in ops and b"S" in ops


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


def test_mcp_refuses_distant_same_name_without_a_near_bias() -> None:
    results = [
        {"short_name": "Talbotville", "lat": 42.80, "lon": -81.25, "display_name": "Ontario"},
        {"short_name": "Talbotville", "lat": -37.45, "lon": 147.05, "display_name": "Victoria"},
    ]
    with pytest.raises(ValueError, match="distant"):
        select_geocode_result(results, None, "Talbotville")
    chosen = select_geocode_result(results, (-37.42, 147.06), "Talbotville")
    assert chosen["lat"] == -37.45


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

    failed = client.get("/api/geocode", params={"q": "down"})
    assert failed.status_code == 502
    assert failed.json()["detail"] != "No results found"
    assert "unavailable" in failed.json()["detail"].lower()
