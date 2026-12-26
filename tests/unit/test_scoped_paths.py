"""Offline job and pack storage boundaries."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from gridforge.config import DemSourceKind
from gridforge.packs.builder import load_pack_manifest, resolve_pack_asset_path
from gridforge.packs.catalog import resolve_region
from gridforge.web import db, viewshed
from gridforge.web.app import create_app
from gridforge.web.pack_tasks import PackTaskManager


def test_job_storage_stays_in_the_selected_workspace(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    app = create_app(data_dir=jobs, packs_dir=tmp_path / "packs", web_dist_dir=tmp_path / "dist")
    with TestClient(app, base_url="http://localhost:8080") as client:
        response = client.post("/api/jobs", json={"center": "-33.732, 150.312"})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        job = jobs / job_id
        job.mkdir(exist_ok=True)
        other = jobs / "other_job"
        other.mkdir()
        (job / "artifacts").symlink_to(other, target_is_directory=True)
        (job / "thumbnail.png").symlink_to(other / "thumbnail.png")
        (other / "thumbnail.png").write_bytes(b"preview")
        url = f"/api/jobs/{job_id}"
        assert client.get(f"{url}/artifacts/thumbnail.png").status_code == 400
        assert client.get(f"{url}/pages").status_code == 400
        assert client.get(f"{url}/thumbnail.png").status_code == 400
        job.rename(jobs / "original")
        job.symlink_to(other, target_is_directory=True)
        assert client.delete(url).status_code == 400
        assert client.get(url).status_code == 200
        assert (other / "thumbnail.png").read_bytes() == b"preview"


def test_job_pdf_preserves_exact_filename(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    app = create_app(data_dir=jobs, packs_dir=tmp_path / "packs", web_dist_dir=tmp_path / "dist")
    with TestClient(app, base_url="http://localhost:8080") as client:
        response = client.post("/api/jobs", json={"center": "-33.732, 150.312"})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        filename = "North Ridge – Sheet 1.2.pdf"
        artifacts = jobs / job_id / "artifacts"
        url = f"/api/jobs/{job_id}"
        assert client.get(f"{url}/artifacts/{filename}").status_code == 404
        artifacts.mkdir(parents=True)
        pdf = artifacts / filename
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        with pdf.open("wb") as fp:
            writer.write(fp)
        writer.close()

        pages = client.get(f"{url}/pages")
        assert pages.status_code == 200
        assert pages.json()["page_count"] == 1
        previews = jobs / job_id / "pages"
        previews.mkdir()
        (previews / "page_1_480.png").write_bytes(b"cached")
        assert client.get(f"{url}/pages/001.png?width=0480").content == b"cached"
        assert client.get(f"{url}/pages/1.5.png?width=480").status_code == 422
        assert client.get(f"{url}/pages/1.png?width=0").status_code == 422
        assert client.get(f"{url}/artifacts/{filename}").content == pdf.read_bytes()
        assert client.get(f"{url}/artifacts/{filename.lower()}").status_code == 404
        with pytest.raises(ValueError):
            db.resolve_job_path(jobs, job_id, "artifacts", f"archive/{filename}")
        assert client.delete(url).status_code == 200
        assert not (jobs / job_id).exists()
        # A leftover file must not be served after the job record is gone.
        artifacts.mkdir(parents=True)
        pdf.write_bytes(b"old")
        assert client.get(f"{url}/artifacts/{filename}").status_code == 404


def test_page_cache_uses_only_direct_directories(tmp_path: Path) -> None:
    workspace = tmp_path / "page_job"
    workspace.mkdir()
    (workspace / "pages").symlink_to(workspace / "artifacts", target_is_directory=True)
    assert db.resolve_job_path(tmp_path, "page_job", "artifacts", "map.pdf") == (
        workspace.resolve() / "artifacts" / "map.pdf"
    )
    with pytest.raises(ValueError):
        db.resolve_job_path(tmp_path, "page_job", "pages", "page_1_480.png")


def test_pack_manifest_and_assets_stay_with_their_pack(tmp_path: Path) -> None:
    pack = tmp_path / "local"
    pack.mkdir()
    (pack / "pack.json").symlink_to(tmp_path / "pack.json")
    (tmp_path / "pack.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes pack directory"):
        load_pack_manifest(pack)
    with pytest.raises(ValueError):
        resolve_pack_asset_path(pack, ".")
    assert resolve_pack_asset_path(pack, "terrain/dem.tif") == pack.resolve() / "terrain/dem.tif"


def test_pack_build_name_cannot_alias_another_pack(tmp_path: Path) -> None:
    manager = PackTaskManager(tmp_path)
    preset = resolve_region("150.2,-33.8,150.4,-33.6")
    target = tmp_path / "target"
    target.mkdir()
    assert manager._resolve_target_dir(preset, "Target") == ("target", target.resolve())
    with pytest.raises(ValueError):
        manager._checked_pack_target("archive/target")
    (tmp_path / "alias").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        manager._resolve_target_dir(preset, "Alias")
    (tmp_path / "Maps").mkdir()
    with pytest.raises(ValueError):
        manager._resolve_target_dir(preset, "maps")
    (tmp_path / "occupied").touch()
    with pytest.raises(ValueError):
        manager._resolve_target_dir(preset, "occupied")


def test_preview_uses_installed_pack_id_without_online_fallback(tmp_path: Path) -> None:
    pack = tmp_path / "renamed"
    pack.mkdir()
    manifest = {
        "pack_id": "region",
        "name": "Local",
        "region": "AU",
        "bbox_wgs84": {"min_x": 150, "min_y": -34, "max_x": 151, "max_y": -33},
        "utm_zones": ["56H"],
        "created_at": "2026-01-01",
        "dem_path": "dem.tif",
    }
    (pack / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="no usable DEM"):
        viewshed._resolve_preview_elevation_source(
            DemSourceKind.AUTO, pack_id="region", packs_dir=tmp_path,
        )
    (pack / "dem.tif").touch()
    source = viewshed._resolve_preview_elevation_source(
        DemSourceKind.AUTO, pack_id="region", packs_dir=tmp_path,
    )
    assert source.path == pack.resolve() / "dem.tif"
    custom = viewshed._resolve_preview_elevation_source(
        DemSourceKind.AUTO, pack_id="region", packs_dir=tmp_path, pack_dir_finder=lambda _: pack,
    )
    assert custom.path == source.path
    with pytest.raises(ValueError, match="no usable DEM"):
        viewshed._resolve_preview_elevation_source(
            DemSourceKind.AUTO, pack_id="region", packs_dir=tmp_path / "other",
            pack_dir_finder=lambda _: pack,
        )
