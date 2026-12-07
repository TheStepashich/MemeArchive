from fastapi.testclient import TestClient
from PIL import Image

from app import db, seo, thumbs
from app.config import settings

SITE_URL = "https://memearchive.potatom.net"


def _record(stored_name: str, image_id: str) -> dict:
    return {
        "id": image_id,
        "stored_name": stored_name,
        "original_filename": "cat.png",
        "description": "Кот в office",
        "tags": ["cat", "office"],
        "created_at": "2026-12-01T00:00:00+00:00",
        "width": 1400,
        "height": 1000,
    }


def _app(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "uploads_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(settings, "meme_in_dir", tmp_path / "memes")
    monkeypatch.setattr(settings, "stats_file", tmp_path / "stats.json")
    monkeypatch.setattr(settings, "embed_cache_file", tmp_path / "embed.db")
    monkeypatch.setattr(settings, "scan_interval", 0)
    db.get_collection.cache_clear()

    from app.main import app

    return app


def test_feed_and_related_cards_use_previews():
    records = [_record("abc123.png", "id-1")]

    feed = seo.render_feed(records, SITE_URL)
    assert 'src="/thumb/abc123.png"' in feed

    page = seo.render_meme_page(
        "<!--SSR_HEAD--><!--SSR_CONTENT-->",
        records[0],
        SITE_URL,
        related=records,
    )
    # Cards and related blocks get the small copy...
    assert 'src="/thumb/abc123.png"' in page
    # ...while the page image, og:image and the ImageObject keep the original.
    assert f'src="{SITE_URL}/image/abc123.png"' in page
    assert f'content="{SITE_URL}/image/abc123.png"' in page
    assert f'"contentUrl": "{SITE_URL}/image/abc123.png"' in page.replace("'", '"')


def test_preview_route_builds_and_reuses_webp(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)
    uploads = settings.uploads_dir
    uploads.mkdir(parents=True, exist_ok=True)
    source = uploads / "big.png"
    Image.new("RGB", (1400, 1000), color=(10, 120, 200)).save(source, format="PNG")

    with TestClient(app) as client:
        first = client.get("/thumb/big.png")
        assert first.status_code == 200
        assert first.headers["content-type"] == "image/webp"
        assert first.headers["cache-control"].startswith("public, max-age")

        preview = thumbs.thumb_path_for(source)
        assert preview.is_file()
        with Image.open(preview) as image:
            assert image.width <= thumbs.THUMB_WIDTH
        assert preview.stat().st_size < source.stat().st_size

        # The cached copy is served instead of being rebuilt on every request.
        cached = client.get("/thumb/big.png")
        assert cached.status_code == 200
        assert cached.content == first.content

        head = client.head("/thumb/big.png")
        assert head.status_code == 200
        assert head.content == b""

        # The original is still available at its own address.
        original = client.get("/image/big.png")
        assert original.status_code == 200
        assert original.headers["content-type"] == "image/png"

        assert client.get("/thumb/..%2Fsecret").status_code == 404
        assert client.get("/thumb/missing.png").status_code == 404


def test_previews_skip_cheap_and_animated_originals(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "uploads_dir", tmp_path / "uploads")
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)

    cheap = settings.uploads_dir / "small.png"
    Image.new("RGB", (40, 40), color=(5, 5, 5)).save(cheap, format="PNG")
    animated = settings.uploads_dir / "anim.gif"
    frames = [Image.new("P", (30, 30), color=index) for index in range(3)]
    frames[0].save(
        animated,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=80,
        loop=0,
    )

    assert thumbs.build_thumb(cheap) is None
    assert thumbs.build_thumb(animated) is None
    assert not thumbs.thumb_path_for(animated).exists()

    thumbs.drop_thumb(animated)
    thumbs.drop_thumb(cheap)
