"""File selection and HTTP behavior of the public sample and Studio routes."""

from __future__ import annotations

import asyncio
import os

import pytest


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize(
    ("route", "name", "pathsend"),
    [
        ("/samples/{filename}", "demo.pdf", False),
        ("/{full_path:path}", "fonts/demo.woff2", True),
    ],
)
def test_response_keeps_the_selected_file(e2e_env, route, name, pathsend, disconnect):
    app = e2e_env.build_app(web_dist_with_index=True)
    root = e2e_env.samples_dir if route.startswith("/samples/") else e2e_env.web_dist_dir
    source = root / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"selected")

    # Separate endpoint dispatch from ASGI delivery to force a deterministic
    # replacement between them, without depending on thread scheduling.
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", None) == route)
    response = endpoint(name)
    replacement = e2e_env.root / "replacement"
    replacement.write_bytes(b"new version")
    replacement.replace(source)

    messages = []

    async def send(message):
        if disconnect and message["type"] == "http.response.body":
            raise ConnectionError("client disconnected")
        messages.append(message)

    async def receive():
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "method": "GET",
        "asgi": {"spec_version": "2.4"},
        "headers": [],
        "extensions": {"http.response.pathsend": {}} if pathsend else {},
    }
    if disconnect:
        with pytest.raises(ConnectionError, match="client disconnected"):
            asyncio.run(response(scope, receive, send))
        assert response._stream.closed
        return
    asyncio.run(response(scope, receive, send))
    assert response._stream.closed
    assert messages[0]["status"] == 200
    assert dict(messages[0]["headers"])[b"content-length"] == b"8"
    assert all(m["type"] == "http.response.body" for m in messages[1:])
    assert b"".join(m["body"] for m in messages[1:]) == b"selected"


def test_public_routes_do_not_follow_file_or_directory_links(e2e_env):
    app = e2e_env.build_app(web_dist_with_index=True)
    client = e2e_env.new_client(app)
    sample = e2e_env.samples_dir / "real.pdf"
    sample.write_bytes(b"sample")
    (e2e_env.samples_dir / "alias.pdf").symlink_to(sample)
    fonts = e2e_env.web_dist_dir / "fonts"
    fonts.mkdir()
    (fonts / "demo.woff2").write_bytes(b"font")
    (e2e_env.web_dist_dir / "alias").symlink_to(fonts, target_is_directory=True)

    assert client.get("/samples/alias.pdf").status_code == 404
    index = client.get("/").content
    assert client.get("/alias/demo.woff2").content == index
    assert client.get("/fonts/%2e%2e/fonts/demo.woff2").content == index
    assert client.get("/fonts/%00").content == index
    assert client.get("/fonts/demo.woff2").content == b"font"


def test_samples_only_serve_regular_files(e2e_env, monkeypatch):
    app = e2e_env.build_app()
    client = e2e_env.new_client(app)
    pipe = e2e_env.samples_dir / "pipe.pdf"
    os.mkfifo(pipe)
    # Keep the pipe open on both ends so a blocking reader cannot stall the test.
    fd = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
    try:
        real_open = os.open

        def check_open(path, *args, **kwargs):
            assert path != pipe.name, "Skip non-regular directory entries before opening them"
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", check_open)
        assert client.get("/samples/pipe.pdf").status_code == 404
    finally:
        os.close(fd)


def test_samples_root_can_appear_after_startup_but_cannot_be_redirected(e2e_env):
    root = e2e_env.samples_dir / "published"
    app = e2e_env.build_app(GRIDFORGE_SAMPLES_DIR=str(root))
    client = e2e_env.new_client(app)
    assert client.get("/samples/example.pdf").status_code == 404

    root.mkdir()
    (root / "example.pdf").write_bytes(b"example")
    assert client.get("/samples/example.pdf").content == b"example"
    moved = root.rename(root.with_name("old"))
    root.symlink_to(moved, target_is_directory=True)
    assert client.get("/samples/example.pdf").status_code == 404


def test_public_file_ranges_and_metadata(e2e_env):
    app = e2e_env.build_app(web_dist_with_index=True)
    client = e2e_env.new_client(app, headers={"Accept-Encoding": "identity"})
    body = bytes(range(256)) * 300
    for source, url, media_type in (
        (e2e_env.samples_dir / "map.PDF", "/samples/map.PDF", "application/pdf"),
        (e2e_env.web_dist_dir / "map.json", "/map.json", "application/json"),
    ):
        source.write_bytes(body)
        full = client.get(url)
        assert full.status_code == 200
        assert full.content == body
        assert full.headers["content-type"] == media_type
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["last-modified"]
        partial = client.get(
            url, headers={"Range": "bytes=65534-65537", "If-Range": full.headers["etag"]}
        )
        assert partial.status_code == 206
        assert partial.headers["content-range"] == "bytes 65534-65537/76800"
        assert partial.content == b"\xfe\xff\x00\x01"
        assert client.get(url, headers={"Range": "bytes=76800-"}).status_code == 416
