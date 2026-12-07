import io
from datetime import UTC, datetime
from email.utils import format_datetime

from fastapi.testclient import TestClient
from PIL import Image

from app import ai, db, seo, service
from app.config import settings

SITE_URL = "https://memearchive.potatom.net"


def png_bytes(color: tuple[int, int, int] = (0, 128, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buffer, format="PNG")
    return buffer.getvalue()


def _setup(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "uploads_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(settings, "meme_in_dir", tmp_path / "memes")
    monkeypatch.setattr(settings, "stats_file", tmp_path / "stats.json")
    monkeypatch.setattr(settings, "embed_cache_file", tmp_path / "embed.db")
    monkeypatch.setattr(settings, "scan_interval", 0)
    db.get_collection.cache_clear()
    service._reset_tag_index()

    from app.main import app

    return app


def _record(image_id: str, stored_name: str, created_at: str | None) -> dict:
    return {
        "id": image_id,
        "stored_name": stored_name,
        "original_filename": stored_name,
        "description": "Кот & пёс <观察> в кавычках \"тест\"",
        "tags": ["кот", "пёс"],
        "created_at": created_at,
        "width": 100,
        "height": 100,
        "size": 12345,
        "mime_type": "image/png",
    }


def test_render_rss_structure():
    records = [_record("aaa", "cat.png", "2026-12-01T12:00:00+00:00")]
    xml = seo.render_rss(records, SITE_URL)

    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert '<rss version="2.0"' in xml
    assert 'xmlns:atom="http://www.w3.org/2005/Atom"' in xml
    assert "<channel>" in xml
    assert f"<title>{seo.SITE_NAME}</title>" in xml
    assert f"<link>{SITE_URL}/</link>" in xml
    assert "<language>ru</language>" in xml
    assert "<lastBuildDate>" in xml
    assert f'href="{SITE_URL}/feed.xml"' in xml  # atom:link rel=self

    assert "<item>" in xml
    assert f"<link>{SITE_URL}/meme/aaa</link>" in xml
    assert '<guid isPermaLink="true">' in xml
    expected = format_datetime(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    assert f"<pubDate>{expected}</pubDate>" in xml
    assert "<category>кот</category>" in xml
    assert "<category>пёс</category>" in xml
    assert f'<enclosure url="{SITE_URL}/image/cat.png"' in xml
    assert 'type="image/png"' in xml
    assert 'length="12345"' in xml

    # XML-экранирование: спецсимволы из описания не ломают документ.
    assert "&amp;" in xml
    assert "&lt;" in xml
    assert "&gt;" in xml


def test_render_rss_defaults_and_escaping():
    # Без mime_type — image/jpeg, без size — нет length, без тегов — нет category.
    record = _record("bbb", "dog.jpg", None)
    record.update({"mime_type": None, "size": None, "tags": []})
    xml = seo.render_rss([record], SITE_URL)
    assert 'type="image/jpeg"' in xml
    assert "length=" not in xml
    assert "<category>" not in xml
    assert "<pubDate>" not in xml
    assert "<item>" in xml

    # Кавычки в атрибутах экранируются как &quot;.
    assert seo._xml_attr('a"b') == "a&quot;b"
    assert seo._xml_text("a<b&c") == "a&lt;b&amp;c"


def test_rfc822_edge_cases():
    assert seo._rfc822(None) is None
    assert seo._rfc822("") is None
    assert seo._rfc822("мусор") is None
    # Наивные и Z-форматы приводятся к UTC.
    assert seo._rfc822("2026-12-01T12:00:00Z").endswith("+0000")
    assert seo._rfc822("2026-12-01T12:00:00").endswith("+0000")


def test_feed_endpoint_renders_and_caches(monkeypatch, tmp_path):
    app = _setup(monkeypatch, tmp_path)
    newest = _record("newest", "new.png", "2026-12-02T00:00:00+00:00")
    older = _record("older", "old.png", "2026-12-01T00:00:00+00:00")
    monkeypatch.setattr(
        service,
        "list_images",
        lambda **kwargs: {"results": [newest, older], "total": 2},
    )

    with TestClient(app) as client:
        response = client.get("/feed.xml")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/rss+xml")
        assert response.headers["cache-control"] == "public, max-age=300"
        xml = response.text
        assert xml.count("<item>") == 2
        # Порядок записей из list_images сохраняется: свежие выше.
        assert xml.index("/meme/newest") < xml.index("/meme/older")

        # Второй запрос отдаёт тот же документ из кэша.
        again = client.get("/feed.xml")
        assert again.status_code == 200
        assert again.text == xml

        # Googlebot стучится и HEAD-запросами.
        head = client.head("/feed.xml")
        assert head.status_code == 200
        assert head.content == b""


def test_feed_endpoint_survives_db_failure(monkeypatch, tmp_path):
    app = _setup(monkeypatch, tmp_path)

    def broken(**kwargs):
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(service, "list_images", broken)

    with TestClient(app) as client:
        response = client.get("/feed.xml")
        assert response.status_code == 200
        assert "<channel>" in response.text
        assert "<item>" not in response.text


def test_feed_empty_archive(monkeypatch, tmp_path):
    app = _setup(monkeypatch, tmp_path)

    with TestClient(app) as client:
        response = client.get("/feed.xml")
        assert response.status_code == 200
        assert "<channel>" in response.text
        assert "<item>" not in response.text


def test_feed_link_advertised_on_pages(monkeypatch, tmp_path):
    app = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(ai, "get_img_description", lambda path: "тестовый мем")
    monkeypatch.setattr(
        ai,
        "get_embedding",
        lambda text, task_type, bypass_delay=False: [1.0, 0.0, 0.0],
    )
    ai.reset_blocked()

    with TestClient(app) as client:
        record = client.post(
            "/add",
            files={"file": ("a.png", png_bytes((1, 2, 3)), "image/png")},
            data={"tags": "кот"},
        ).json()

        # Главная: статическая ссылка на фид в шапке.
        home = client.get("/")
        assert home.status_code == 200
        assert f'href="{SITE_URL}/feed.xml"' in home.text
        assert 'type="application/rss+xml"' in home.text

        # Страница мема: ссылка из SSR-шапки.
        page = client.get(f"/meme/{record['id']}")
        assert page.status_code == 200
        assert 'rel="alternate"' in page.text
        assert f'href="{SITE_URL}/feed.xml"' in page.text

        # Страница тега: тоже объявляет фид.
        tag_page = client.get(seo.tag_url("кот"))
        assert tag_page.status_code == 200
        assert f'href="{SITE_URL}/feed.xml"' in tag_page.text