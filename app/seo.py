"""Server-side rendering for crawlers and social previews.

The UI is a JavaScript app, so without this module every ``/meme/<id>`` URL
returns the exact same empty HTML shell. Search engines then see thousands of
identical pages with no title, description or content and refuse to index them.
These helpers render the important parts (title, meta tags, meme data, tag hubs
and the homepage feed) directly into the HTML.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape as _xml_escape

SITE_NAME = "Meme Archive"
MAX_TITLE = 70
MAX_DESCRIPTION = 160
MAX_CARD_DESCRIPTION = 220
ROBOTS_INDEX = "index, follow, max-image-preview:large, max-snippet:-1"
ROBOTS_NOINDEX = "noindex, follow"


def _escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _truncate(value: str, limit: int) -> str:
    value = " ".join(value.split())
    if len(value) <= limit:
        return value
    cut = value[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:—-")
    return f"{cut}…" if cut else value[:limit]


def _first_line(record: dict[str, Any]) -> str:
    description = (record.get("description") or "").strip()
    if not description:
        return ""
    return description.split("\n", 1)[0]


def meme_title(record: dict[str, Any]) -> str:
    """Short, human-readable title derived from the AI description."""
    line = _first_line(record)
    if line:
        return _truncate(line, MAX_TITLE)
    return str(record.get("original_filename") or "Мем")


def meme_meta_description(record: dict[str, Any]) -> str:
    description = " ".join((record.get("description") or "").split())
    if description:
        return _truncate(description, MAX_DESCRIPTION)
    return "Мем из семантического архива Meme Archive."


def image_url(record: dict[str, Any], site_url: str) -> str:
    stored_name = record.get("stored_name") or ""
    return f"{site_url}/image/{quote(str(stored_name))}"


def preview_url(record: dict[str, Any]) -> str:
    """Relative URL of the small copy used by cards, feeds and related blocks.

    Absolute full-size URLs stay on the meme image, ``og:image`` and the sitemap,
    so image search keeps seeing the originals instead of previews.
    """
    stored_name = str(record.get("stored_name") or "")
    if not stored_name:
        return ""
    return f"/thumb/{quote(stored_name)}"


def meme_url(record: dict[str, Any], site_url: str) -> str:
    return f"{site_url}/meme/{quote(str(record.get('id') or ''))}"


# --- tag URLs -------------------------------------------------------------


def tag_slug(tag: str) -> str:
    """Stable ASCII-safe slug used both by links and by the tag routes."""
    slug = re.sub(r"[^\w]+", "-", str(tag).casefold(), flags=re.UNICODE).strip("-_")
    return slug or "tag"


def tag_url(tag: str) -> str:
    return f"/tag/{quote(tag_slug(tag))}"


def tag_page_url(tag: str, page: int) -> str:
    base = tag_url(tag)
    return base if page <= 1 else f"{base}/page/{page}"


def find_tag_by_slug(slug: str, tags: list[str]) -> str | None:
    wanted = str(slug).casefold()
    for tag in tags:
        if tag_slug(tag) == wanted:
            return tag
    return None


# --- shared head ----------------------------------------------------------


def _layout_head(
    title: str,
    description: str,
    page_url: str,
    *,
    json_ld: list[dict[str, Any]] | None = None,
    prev_url: str | None = None,
    next_url: str | None = None,
    og_type: str = "website",
    image: str | None = None,
    image_alt: str | None = None,
    robots: str = ROBOTS_INDEX,
    feed_url: str | None = None,
) -> str:
    full_title = f"{title} — {SITE_NAME}"
    lines = [
        f"    <title>{_escape(full_title)}</title>",
        f'    <meta name="description" content="{_escape(description)}">',
        f'    <meta name="robots" content="{robots}">',
        f'    <link rel="canonical" href="{_escape(page_url)}">',
    ]
    if feed_url:
        lines.append(
            f'    <link rel="alternate" type="application/rss+xml" '
            f'title="{_escape(SITE_NAME)}" href="{_escape(feed_url)}">'
        )
    lines.extend(
        [
            f'    <meta property="og:type" content="{_escape(og_type)}">',
            f'    <meta property="og:site_name" content="{_escape(SITE_NAME)}">',
            f'    <meta property="og:title" content="{_escape(full_title)}">',
            f'    <meta property="og:description" content="{_escape(description)}">',
            f'    <meta property="og:url" content="{_escape(page_url)}">',
            '    <meta property="og:locale" content="ru_RU">',
            '    <meta name="twitter:card" content="summary_large_image">',
            f'    <meta name="twitter:title" content="{_escape(full_title)}">',
            f'    <meta name="twitter:description" content="{_escape(description)}">',
            f'    <meta name="twitter:url" content="{_escape(page_url)}">',
        ]
    )
    if image:
        lines.extend(
            [
                f'    <meta property="og:image" content="{_escape(image)}">',
                f'    <meta property="og:image:alt" content="{_escape(image_alt or description)}">',
                f'    <meta name="twitter:image" content="{_escape(image)}">',
            ]
        )
    if prev_url:
        lines.append(f'    <link rel="prev" href="{_escape(prev_url)}">')
    if next_url:
        lines.append(f'    <link rel="next" href="{_escape(next_url)}">')
    for schema in json_ld or []:
        payload = json.dumps(schema, ensure_ascii=False).replace("<", "\\u003c")
        lines.append(f'    <script type="application/ld+json">{payload}</script>')
    return "\n".join(lines)


def _breadcrumbs(items: list[tuple[str, str | None]]) -> str:
    parts = ['<nav class="crumbs" aria-label="Навигация">']
    for index, (label, url) in enumerate(items):
        if index:
            parts.append('<span class="crumb-sep" aria-hidden="true">/</span>')
        if url:
            parts.append(f'<a href="{_escape(url)}">{_escape(label)}</a>')
        else:
            parts.append(f'<span aria-current="page">{_escape(label)}</span>')
    parts.append("</nav>")
    return "".join(parts)


def _breadcrumb_schema(items: list[tuple[str, str | None]], site_url: str) -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": position,
                "name": label,
                "item": (url if url.startswith("http") else f"{site_url}{url}"),
            }
            for position, (label, url) in enumerate(items, start=1)
            if url is not None
        ],
    }


def _head_tags(record: dict[str, Any], site_url: str) -> str:
    title = meme_title(record)
    description = meme_meta_description(record)
    page_url = meme_url(record, site_url)
    image = image_url(record, site_url)

    json_ld: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "ImageObject",
        "name": title,
        "description": description,
        "contentUrl": image,
        "url": page_url,
        "isPartOf": {
            "@type": "WebSite",
            "name": SITE_NAME,
            "url": f"{site_url}/",
        },
    }
    if record.get("created_at"):
        json_ld["datePublished"] = record["created_at"]
    if record.get("width") and record.get("height"):
        json_ld["width"] = record["width"]
        json_ld["height"] = record["height"]

    tags = record.get("tags") or []
    crumbs: list[tuple[str, str | None]] = [("Главная", "/"), ("Теги", "/tag")]
    if tags:
        crumbs.append((f"#{tags[0]}", tag_url(tags[0])))
    crumbs.append((title, None))

    return _layout_head(
        title,
        description,
        page_url,
        json_ld=[json_ld, _breadcrumb_schema(crumbs, site_url)],
        og_type="article",
        image=image,
        image_alt=description,
        feed_url=f"{site_url}/feed.xml",
    )


def _tags_html(tags: list[str]) -> str:
    if not tags:
        return ""
    return "".join(
        f'<a class="meme-tag" href="{_escape(tag_url(tag))}">#{_escape(tag)}</a>'
        for tag in tags
    )


def _meta_html(record: dict[str, Any]) -> str:
    rows = [
        ("Файл", record.get("original_filename")),
        (
            "Разрешение",
            (
                f"{record['width']} × {record['height']} px"
                if record.get("width") and record.get("height")
                else None
            ),
        ),
        ("Добавлен", record.get("created_at")),
    ]
    parts: list[str] = []
    for label, value in rows:
        if not value:
            continue
        parts.append(f"<dt>{_escape(label)}</dt><dd>{_escape(value)}</dd>")
    return "".join(parts)


def related_tags(
    records: list[dict[str, Any]], current: str, limit: int = 8
) -> list[str]:
    """Tags that co-occur with ``current`` on the given records."""
    current_cf = current.casefold()
    counts: dict[str, tuple[str, int]] = {}
    for record in records:
        for tag in record.get("tags") or []:
            key = str(tag).casefold()
            if key == current_cf:
                continue
            name, count = counts.get(key, (str(tag), 0))
            counts[key] = (name, count + 1)
    ordered = sorted(counts.values(), key=lambda item: (-item[1], item[0].casefold()))
    return [name for name, _ in ordered[:limit]]


def _related_block(records: list[dict[str, Any]], site_url: str) -> str:
    if not records:
        return ""
    cards = "".join(
        f'<a class="related-card" href="{_escape(meme_url(record, site_url))}">'
        f'<img src="{_escape(preview_url(record) or image_url(record, site_url))}"'
        f' alt="{_escape(meme_title(record))}" loading="lazy">'
        f'<span class="related-title">{_escape(meme_title(record))}</span>'
        "</a>"
        for record in records
    )
    return (
        '<section class="related"><h2>Похожие мемы</h2>'
        f'<div class="related-grid">{cards}</div></section>'
    )


def render_meme_content(
    record: dict[str, Any],
    site_url: str,
    related: list[dict[str, Any]] | None = None,
) -> str:
    """Markup for ``<main>`` on a meme page.

    It keeps the element ids expected by ``static/js/meme.js`` so the client
    can take over without re-fetching layout.
    """
    title = meme_title(record)
    description = record.get("description") or "Описание отсутствует."
    image = image_url(record, site_url)
    alt = meme_meta_description(record)
    size_attrs = ""
    if record.get("width") and record.get("height"):
        size_attrs = f' width="{int(record["width"])}" height="{int(record["height"])}"'

    tags = record.get("tags") or []
    tags_block = (
        f'<div id="tags" class="meme-tags">{_tags_html(tags)}</div>'
        if tags
        else '<div id="tags" class="meme-tags"></div>'
    )

    crumbs: list[tuple[str, str | None]] = [("Главная", "/"), ("Теги", "/tag")]
    if tags:
        crumbs.append((f"#{tags[0]}", tag_url(tags[0])))
    crumbs.append((title, None))

    return "".join(
        [
            _breadcrumbs(crumbs),
            '<div id="loading" class="state hidden">',
            '<div class="loader" aria-hidden="true"></div>',
            "<span>Загрузка мема...</span>",
            "</div>",
            '<div id="error" class="state error hidden"></div>',
            '<article id="meme" class="meme">',
            '<div class="image-panel">',
            f'<img id="memeImage" src="{_escape(image)}" alt="{_escape(alt)}"{size_attrs} fetchpriority="high">',
            "</div>",
            '<div class="info-panel">',
            f'<h1 id="title" class="meme-title">{_escape(title)}</h1>',
            '<div class="actions">',
            '<button id="copyBtn" type="button" class="btn">Копировать</button>',
            '<button id="downloadBtn" type="button" class="btn btn-primary">Скачать</button>',
            "</div>",
            f'<p id="description" class="meme-desc">{_escape(description)}</p>',
            tags_block,
            f'<dl id="meta" class="meta">{_meta_html(record)}</dl>',
            "</div>",
            "</article>",
            _related_block(related or [], site_url),
        ]
    )


def render_meme_page(
    template: str,
    record: dict[str, Any],
    site_url: str,
    related: list[dict[str, Any]] | None = None,
) -> str:
    return (
        template.replace("<!--SSR_HEAD-->", _head_tags(record, site_url), 1)
        .replace(
            "<!--SSR_CONTENT-->",
            render_meme_content(record, site_url, related),
            1,
        )
    )


def _card(record: dict[str, Any], site_url: str) -> str:
    url = meme_url(record, site_url)
    image = preview_url(record) or image_url(record, site_url)
    title = meme_title(record)
    description = _truncate(record.get("description") or "", MAX_CARD_DESCRIPTION)
    size_attrs = ""
    if record.get("width") and record.get("height"):
        size_attrs = f' width="{int(record["width"])}" height="{int(record["height"])}"'
    tags = "".join(
        f'<span class="meme-tag">#{_escape(tag)}</span>'
        for tag in (record.get("tags") or [])
    )
    tags_block = f'<div class="meme-tags">{tags}</div>' if tags else ""
    created = _escape((record.get("created_at") or "").split("T")[0])

    return "".join(
        [
            f'<a class="meme-card" href="{_escape(url)}">',
            (
                f'<img class="meme-image" src="{_escape(image)}"'
                f' alt="{_escape(description or title)}" loading="lazy"{size_attrs}>'
            ),
            '<div class="meme-content">',
            f"<h3 class=\"meme-title\">{_escape(title)}</h3>",
            f'<p class="meme-desc">{_escape(description)}</p>' if description else "",
            tags_block,
            f'<div class="meme-footer"><span class="date">{created}</span></div>',
            "</div>",
            "</a>",
        ]
    )


def render_feed(records: list[dict[str, Any]], site_url: str) -> str:
    return "".join(_card(record, site_url) for record in records)


# --- tag hubs -------------------------------------------------------------


def _collection_schema(
    title: str, description: str, page_url: str, count: int, site_url: str
) -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": page_url,
        "mainEntity": {
            "@type": "ItemList",
            "numberOfItems": count,
        },
        "isPartOf": {
            "@type": "WebSite",
            "name": SITE_NAME,
            "url": f"{site_url}/",
        },
    }


def render_tag_index(
    template: str,
    tags: list[tuple[str, int]],
    site_url: str,
) -> str:
    """Human-friendly tag directory linked from every meme page."""
    page_url = f"{site_url}/tag"
    preview = ", ".join(f"#{name}" for name, _ in tags[:6])
    description = _truncate(
        f"Все теги архива мемов: {preview}. Выбери категорию и смотри мемы по теме.",
        MAX_DESCRIPTION,
    )
    head = _layout_head(
        "Теги мемов",
        description,
        page_url,
        json_ld=[
            _collection_schema("Теги мемов", description, page_url, len(tags), site_url)
        ],
        feed_url=f"{site_url}/feed.xml",
    )

    if tags:
        cloud = "".join(
            f'<a class="tag-cloud-item" href="{_escape(tag_url(name))}">'
            f'<span>#{_escape(name)}</span>'
            f'<span class="count">{int(count)}</span></a>'
            for name, count in tags
        )
        body = f'<div class="tag-cloud">{cloud}</div>'
    else:
        body = '<p class="lead">Теги появятся здесь, когда в архиве будут описанные мемы.</p>'

    content = "".join(
        [
            _breadcrumbs([("Главная", "/"), ("Теги", None)]),
            '<section class="tag-hub">',
            "<h1>Теги мемов</h1>",
            (
                f'<p class="lead">Категории архива — {len(tags)}. Каждый тег ведёт '
                "на отдельную страницу с мемами и описаниями.</p>"
            ),
            body,
            "</section>",
        ]
    )
    return template.replace("<!--SSR_HEAD-->", head, 1).replace(
        "<!--SSR_CONTENT-->", content, 1
    )


def _pagination(tag: str, page: int, pages: int) -> str:
    if pages <= 1:
        return ""
    base = tag_url(tag)
    prev_path = base if page - 1 == 1 else f"{base}/page/{page - 1}"
    next_path = f"{base}/page/{page + 1}"
    prev = (
        f'<a class="page-link" href="{_escape(prev_path)}">← назад</a>'
        if page > 1
        else '<span class="page-link disabled">← назад</span>'
    )
    following = (
        f'<a class="page-link" href="{_escape(next_path)}">вперёд →</a>'
        if page < pages
        else '<span class="page-link disabled">вперёд →</span>'
    )
    return (
        f'<nav class="pagination" aria-label="Пагинация">{prev}'
        f'<span class="page-current">{page} / {pages}</span>{following}</nav>'
    )


def render_tag_page(
    template: str,
    *,
    tag: str,
    records: list[dict[str, Any]],
    total: int,
    page: int,
    pages: int,
    site_url: str,
    siblings: list[str] | None = None,
    indexable: bool = True,
) -> str:
    """A real page for a tag instead of ``/?query=...``.

    Tags with one or two memes are almost duplicates of those meme pages, so
    they stay crawlable (``follow``) but are kept out of the index.
    """
    page_url = f"{site_url}{tag_page_url(tag, page)}"
    suffix = "" if page == 1 else f", страница {page}"
    title = f"Мемы по тегу «{tag}»{suffix}"
    description = _truncate(
        f"{total} мемов с тегом «{tag}» в семантическом архиве: "
        "описания, теги и поиск по смыслу.",
        MAX_DESCRIPTION,
    )
    crumbs: list[tuple[str, str | None]] = [
        ("Главная", "/"),
        ("Теги", "/tag"),
        (f"#{tag}", None),
    ]
    prev_url = f"{site_url}{tag_page_url(tag, page - 1)}" if page > 1 else None
    next_url = f"{site_url}{tag_page_url(tag, page + 1)}" if page < pages else None
    head = _layout_head(
        title,
        description,
        page_url,
        json_ld=[
            _collection_schema(title, description, page_url, total, site_url),
            _breadcrumb_schema(crumbs, site_url),
        ],
        prev_url=prev_url,
        next_url=next_url,
        robots=ROBOTS_INDEX if indexable else ROBOTS_NOINDEX,
        feed_url=f"{site_url}/feed.xml",
    )

    siblings_block = ""
    if siblings:
        links = "".join(
            f'<a class="meme-tag" href="{_escape(tag_url(name))}">#{_escape(name)}</a>'
            for name in siblings
        )
        siblings_block = (
            '<div class="tag-siblings"><strong>Смежные теги:</strong>'
            f'<div class="meme-tags">{links}</div></div>'
        )

    grid = (
        f'<div class="memes-grid">{"".join(_card(record, site_url) for record in records)}</div>'
        if records
        else '<p class="lead">У этого тега пока нет мемов.</p>'
    )
    content = "".join(
        [
            _breadcrumbs(crumbs),
            '<section class="tag-page">',
            f"<h1>#{_escape(tag)}</h1>",
            (
                f'<p class="lead">Найдено {total} '
                f"{'мем' if total == 1 else 'мемов'} с этим тегом. "
                "Открой карточку, чтобы увидеть описание и похожие мемы.</p>"
            ),
            siblings_block,
            grid,
            _pagination(tag, page, pages),
            "</section>",
        ]
    )
    return template.replace("<!--SSR_HEAD-->", head, 1).replace(
        "<!--SSR_CONTENT-->", content, 1
    )


# --- RSS feed ---------------------------------------------------------------

FEED_DESCRIPTION = (
    "Семантический архив мемов: описания, теги и поиск по смыслу. "
    "Лента новых мемов Meme Archive."
)


def _rfc822(value: Any) -> str | None:
    """ISO-8601 timestamp -> RFC 822 for the RSS ``pubDate``; None if unusable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return format_datetime(parsed)


def _xml_text(value: Any) -> str:
    return _xml_escape("" if value is None else str(value))


def _xml_attr(value: Any) -> str:
    return _xml_escape("" if value is None else str(value), {'"': "&quot;"})


def render_rss(
    records: list[dict[str, Any]], site_url: str, *, feed_url: str | None = None
) -> str:
    """RSS 2.0 channel with the newest memes, most recent first.

    Gives Google and feed readers a fast discovery channel for freshly added
    memes: every new upload bumps ``lastBuildDate`` and prepends an item, which
    is the freshness signal that keeps a small site moving in the crawl queue.
    """
    self_url = feed_url or f"{site_url}/feed.xml"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{_xml_text(SITE_NAME)}</title>",
        f"    <link>{_xml_text(site_url + '/')}</link>",
        f"    <description>{_xml_text(FEED_DESCRIPTION)}</description>",
        "    <language>ru</language>",
        f"    <lastBuildDate>{format_datetime(datetime.now(UTC))}</lastBuildDate>",
        f'    <atom:link rel="self" type="application/rss+xml" href="{_xml_attr(self_url)}"/>',
    ]
    for record in records:
        url = meme_url(record, site_url)
        image = image_url(record, site_url)
        mime = record.get("mime_type") or "image/jpeg"
        size = record.get("size")
        length = f' length="{int(size)}"' if isinstance(size, int) and size > 0 else ""
        published = _rfc822(record.get("created_at"))
        lines.append("    <item>")
        lines.append(f"      <title>{_xml_text(meme_title(record))}</title>")
        lines.append(f"      <link>{_xml_text(url)}</link>")
        lines.append(
            f"      <description>{_xml_text(meme_meta_description(record))}</description>"
        )
        if published:
            lines.append(f"      <pubDate>{published}</pubDate>")
        lines.append(f'      <guid isPermaLink="true">{_xml_text(url)}</guid>')
        for tag in record.get("tags") or []:
            lines.append(f"      <category>{_xml_text(tag)}</category>")
        lines.append(
            f'      <enclosure url="{_xml_attr(image)}" type="{_xml_text(mime)}"{length}/>'
        )
        lines.append("    </item>")
    lines.append("  </channel>")
    lines.append("</rss>")
    return "\n".join(lines) + "\n"
