from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Any
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app import ai, captcha, db, moderation, pending, seo, service, stats, thumbs
from app.config import STATIC_DIR, settings
from app.errors import AppError, CaptchaError, NotFoundError, UpstreamAIError
from app.images import safe_upload_path
from app.scheduler import periodic_ingest
from app.schemas import (
    AdminStatsResponse,
    BotSearchResponse,
    BotSearchResult,
    FavoriteRequest,
    HealthResponse,
    ImageListResponse,
    ImageRecord,
    PendingItem,
    PendingListResponse,
    PublicConfigResponse,
    SearchRequest,
    SearchResponse,
    StatsResponse,
)

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Некоторые slim-образы Python не знают webp/avif, и FileResponse отдаёт их
# как application/octet-stream. Telegram и браузеры ждут image/*.
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")

SITE_URL = "https://memearchive.potatom.net"
SITEMAP_PAGE_SIZE = 100
TAG_PAGE_SIZE = 24
# Теги с одним-двумя мемами почти дублируют сами мемы: оставляем их для
# навигации, но не пускаем в индекс и в sitemap.
TAG_INDEX_MIN = 3
SITEMAP_CACHE_TTL = 300
_sitemap_cache: tuple[float, str, list[str], str] | None = None
_sitemap_lock = Lock()

# RSS-фид: те же 5 минут кэша, что и у sitemap — Googlebot читает его часто,
# а пересобирать 50 записей на каждый запрос незачем.
FEED_LIMIT = 50
FEED_CACHE_TTL = 300
_feed_cache: tuple[float, str] | None = None
_feed_lock = Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    _ = settings.i2t_prompt
    logger.info(
        "Starting Meme Archive: uploads=%s chroma=%s memes=%s scan_interval=%ss",
        settings.uploads_dir,
        settings.chroma_dir,
        settings.meme_in_dir,
        settings.scan_interval,
    )

    try:
        migrated = db.migrate_pending_flag()
        if migrated:
            logger.info("Обновлены записи без флага модерации: %d", migrated)
    except Exception:
        logger.exception("Не удалось обновить флаг модерации в ChromaDB")

    stop = asyncio.Event()
    tasks = [asyncio.create_task(periodic_ingest(stop), name="periodic-ingest")]
    if settings.pending_enabled:
        tasks.append(
            asyncio.create_task(moderation.auto_approve_loop(stop), name="auto-approve")
        )
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            try:
                await asyncio.wait_for(task, timeout=30)
            except TimeoutError:
                task.cancel()
                logger.warning("Фоновая задача %s не завершилась за 30 секунд, отменена", task.get_name())


class HeadBodyMiddleware:
    """Drop response bodies for HEAD so crawlers get headers only."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] != "HEAD":
            await self.app(scope, receive, send)
            return

        async def send_without_body(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                message = {**message, "body": b"", "more_body": False}
            await send(message)

        await self.app(scope, receive, send_without_body)


app = FastAPI(title="Meme Archive", version="2.0.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(HeadBodyMiddleware)
app.mount(
    "/static",
    StaticFiles(directory=STATIC_DIR),
    name="static",
)


@app.exception_handler(AppError)
async def app_error_handler(_request, exc: AppError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(Exception)
async def unhandled_error_handler(_request, exc: Exception) -> JSONResponse:
    logger.exception("Необработанная ошибка", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Внутренняя ошибка сервера."},
    )


def _extract_token(x_api_key: str | None, authorization: str | None) -> str | None:
    token = x_api_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    return token


def require_bot_token(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.bot_api_token
    if not expected:
        return

    token = _extract_token(x_api_key, authorization)
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=401,
            detail="Неверный или отсутствующий API-ключ.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_admin_token(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.admin_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="ADMIN_TOKEN не задан на сервере.",
        )

    token = _extract_token(x_api_key, authorization)
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=401,
            detail="Неверный или отсутствующий токен администратора.",
            headers={"WWW-Authenticate": "Bearer"},
        )


@app.get("/config", response_model=PublicConfigResponse)
def public_config() -> PublicConfigResponse:
    return PublicConfigResponse(
        captcha_enabled=settings.captcha_enabled,
        captcha_ttl_seconds=settings.captcha_ttl_seconds,
        pending_enabled=settings.pending_enabled,
        pending_ttl_seconds=settings.pending_ttl_seconds,
    )


@app.get("/captcha", name="captcha_image")
def captcha_image() -> JSONResponse:
    if not settings.captcha_enabled:
        raise NotFoundError("Капча отключена.")
    challenge_id, image = captcha.new_challenge()
    encoded = base64.b64encode(image).decode("ascii")
    return JSONResponse(
        {
            "id": challenge_id,
            "image": f"data:image/png;base64,{encoded}",
            "expires_in": settings.captcha_ttl_seconds,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/add", response_model=ImageRecord)
async def add_image(
    request: Request,
    response: Response,
    file: Annotated[UploadFile, File()],
    tags: Annotated[str, Form()] = "",
    favorite: Annotated[bool, Form()] = False,
    captcha_id: Annotated[str, Form()] = "",
    captcha_answer: Annotated[str, Form()] = "",
) -> ImageRecord:
    if settings.captcha_enabled and not captcha.verify(captcha_id, captcha_answer):
        stats.incr("captcha_failures")
        raise CaptchaError("Неверный код с картинки. Попробуйте ещё раз.")

    data = await file.read()
    try:
        if settings.pending_enabled:
            admin_url = str(request.base_url).rstrip("/") + "/admin"
            record = await run_in_threadpool(
                moderation.submit_upload,
                data,
                file.filename,
                tags,
                admin_url,
            )
            if record.get("pending"):
                response.status_code = 202
        else:
            record = await run_in_threadpool(
                service.add_image,
                data,
                file.filename,
                tags,
                favorite,
            )
    except AppError:
        raise
    except Exception:
        logger.exception("Ошибка добавления изображения")
        raise HTTPException(status_code=500, detail="Не удалось добавить изображение.")

    logger.info(
        "Image %s %s (%s)",
        record["id"],
        "pending" if record.get("pending") else ("already exists" if record["duplicate"] else "added"),
        record["original_filename"],
    )
    return ImageRecord(**record)


def _run_search(request: SearchRequest) -> SearchResponse:
    try:
        result = service.search(
            query=request.query,
            n_results=request.n_results,
            offset=request.offset,
            tags=request.tags,
            favorite=request.favorite,
        )
    except AppError:
        raise
    except Exception:
        logger.exception("Ошибка поиска")
        raise HTTPException(status_code=500, detail="Не удалось выполнить поиск.")

    return SearchResponse(**result)


@app.post("/search", response_model=SearchResponse)
def search_images(request: SearchRequest) -> SearchResponse:
    return _run_search(request)


@app.get("/search", response_model=SearchResponse)
def search_images_get(
    query: Annotated[str, Query(min_length=1, max_length=1000)],
    n_results: Annotated[int, Query(ge=1, le=50)] = 5,
    offset: Annotated[int, Query(ge=0)] = 0,
    tags: Annotated[list[str] | None, Query()] = None,
    favorite: Annotated[bool | None, Query()] = None,
) -> SearchResponse:
    return _run_search(
        SearchRequest(
            query=query,
            n_results=n_results,
            offset=offset,
            tags=tags or [],
            favorite=favorite,
        )
    )


def _bot_search_response(request: Request, result: SearchResponse) -> BotSearchResponse:
    return BotSearchResponse(
        query=result.query,
        results=[
            BotSearchResult(
                id=item.id,
                description=item.description,
                tags=item.tags,
                favorite=item.favorite,
                image_url=str(request.url_for("bot_image", image_id=item.id)),
                page_url=str(request.url_for("meme_page", image_id=item.id)),
                width=item.width,
                height=item.height,
                mime_type=item.mime_type,
                distance=item.distance,
            )
            for item in result.results
        ],
        total=result.total,
        limit=result.n_results,
        offset=result.offset,
    )


@app.get(
    "/api/v1/search",
    response_model=BotSearchResponse,
    dependencies=[Depends(require_bot_token)],
)
def bot_search(
    request: Request,
    query: Annotated[str, Query(min_length=1, max_length=1000)],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    offset: Annotated[int, Query(ge=0)] = 0,
    tags: Annotated[list[str] | None, Query()] = None,
    favorite: Annotated[bool | None, Query()] = None,
) -> BotSearchResponse:
    result = _run_search(
        SearchRequest(
            query=query,
            n_results=limit,
            offset=offset,
            tags=tags or [],
            favorite=favorite,
        )
    )
    return _bot_search_response(request, result)


@app.get(
    "/api/v1/memes/{image_id}/image",
    name="bot_image",
    dependencies=[Depends(require_bot_token)],
)
def bot_image(image_id: str) -> FileResponse:
    record = service.get_image(image_id)
    path = safe_upload_path(record["stored_name"])
    if not path.is_file():
        raise NotFoundError("Изображение не найдено.")

    media_type = record.get("mime_type") or mimetypes.guess_type(path.name)[0]
    return FileResponse(path, media_type=media_type or "application/octet-stream")


@app.get(
    "/api/v1/random",
    response_model=BotSearchResponse,
    dependencies=[Depends(require_bot_token)],
)
def bot_random(request: Request) -> BotSearchResponse:
    record = service.get_random_image()
    return _bot_search_response(
        request,
        SearchResponse(query="", results=[ImageRecord(**record)], total=1, n_results=1, offset=0),
    )


@app.get(
    "/api/v1/memes/{image_id}/similar",
    response_model=BotSearchResponse,
    dependencies=[Depends(require_bot_token)],
)
def bot_similar(
    request: Request,
    image_id: str,
    limit: Annotated[int, Query(ge=1, le=50)] = 5,
) -> BotSearchResponse:
    result = service.get_similar_images(image_id, n_results=limit)
    records = result["results"]
    return _bot_search_response(
        request,
        SearchResponse(
            query="similar",
            results=[ImageRecord(**record) for record in records],
            total=len(records),
            n_results=limit,
            offset=0,
        ),
    )


def _stats_payload() -> StatsResponse:
    payload = stats.snapshot()
    payload["cache_size"] = ai.embed_cache_size()
    return StatsResponse(**payload)


@app.get(
    "/api/v1/stats",
    response_model=StatsResponse,
    dependencies=[Depends(require_bot_token)],
)
def bot_stats() -> StatsResponse:
    return _stats_payload()


@app.get("/images", response_model=ImageListResponse)
def list_images(
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Annotated[int, Query(ge=0)] = 0,
    order: Annotated[str, Query(pattern="^(new|old|top|random)$")] = "new",
    tags: Annotated[list[str] | None, Query()] = None,
) -> ImageListResponse:
    return ImageListResponse(**service.list_images(limit=limit, offset=offset, order=order, tags=tags))


@app.get("/images/{image_id}", response_model=ImageRecord)
def get_image(image_id: str) -> ImageRecord:
    return ImageRecord(**service.get_image(image_id))


@app.delete("/images/{image_id}", dependencies=[Depends(require_admin_token)])
def delete_image(image_id: str) -> dict[str, bool]:
    service.delete_image(image_id)
    return {"deleted": True}


@app.patch(
    "/images/{image_id}/favorite",
    response_model=ImageRecord,
    dependencies=[Depends(require_admin_token)],
)
def set_favorite(image_id: str, request: FavoriteRequest) -> ImageRecord:
    return ImageRecord(**service.set_favorite(image_id, request.favorite))


@app.get("/tags", response_model=list[str])
def get_tags(
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> list[str]:
    return service.list_tags(limit=limit)


def _image_response(path: Path) -> FileResponse:
    media_type, _ = mimetypes.guess_type(path.name)
    return FileResponse(
        path,
        media_type=media_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.api_route("/image/{filename}", methods=["GET", "HEAD"])
def get_image_file(filename: str) -> FileResponse:
    path = safe_upload_path(filename)
    if not path.is_file():
        raise NotFoundError("Изображение не найдено.")
    return _image_response(path)


@app.api_route("/thumb/{filename}", methods=["GET", "HEAD"])
def get_thumb_file(filename: str) -> FileResponse:
    """Preview for cards and related blocks: resized instead of full size."""
    path = safe_upload_path(filename)
    if not path.is_file():
        raise NotFoundError("Изображение не найдено.")
    return _image_response(thumbs.build_thumb(path) or path)


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    try:
        images = db.db_count()
    except Exception:
        logger.exception("Healthcheck: ChromaDB недоступна")
        raise HTTPException(status_code=503, detail="ChromaDB недоступна.")

    return HealthResponse(
        status="ok",
        images=images,
        uploads_dir=str(settings.uploads_dir),
        meme_in_dir=str(settings.meme_in_dir),
        meme_in_dir_available=settings.meme_in_dir.is_dir(),
        pending=pending.count(),
        upstream_blocked_for=ai.upstream_blocked_seconds(),
    )


@app.get("/stats", response_model=StatsResponse)
def get_stats() -> StatsResponse:
    return _stats_payload()


@app.get(
    "/api/v1/admin/stats",
    response_model=AdminStatsResponse,
    dependencies=[Depends(require_admin_token)],
)
def admin_stats() -> AdminStatsResponse:
    payload = _stats_payload().model_dump()
    payload["images"] = db.db_count()
    payload["pending_count"] = pending.count()
    payload["upstream_blocked_for"] = ai.upstream_blocked_seconds()
    return AdminStatsResponse(**payload)


@app.get(
    "/api/v1/admin/pending",
    response_model=PendingListResponse,
    dependencies=[Depends(require_admin_token)],
)
def admin_pending(request: Request) -> PendingListResponse:
    now = time.time()
    items = []
    for record in pending.list_items():
        expires_at = float(record.get("expires_at") or 0)
        items.append(
            PendingItem(
                id=str(record["id"]),
                original_filename=record.get("original_filename"),
                tags=list(record.get("tags") or []),
                size=record.get("size"),
                width=record.get("width"),
                height=record.get("height"),
                mime_type=record.get("mime_type"),
                created_at=record.get("created_at"),
                expires_at=datetime.fromtimestamp(expires_at, UTC).isoformat(timespec="seconds")
                if expires_at
                else None,
                seconds_left=max(0, int(expires_at - now)),
                image_url=str(
                    request.url_for("admin_pending_image", item_id=str(record["id"]))
                ),
            )
        )
    return PendingListResponse(
        items=items,
        total=len(items),
        max_items=settings.max_pending_items,
    )


@app.get(
    "/api/v1/admin/pending/{item_id}/image",
    name="admin_pending_image",
    dependencies=[Depends(require_admin_token)],
)
def admin_pending_image(item_id: str) -> FileResponse:
    record = pending.get(item_id)
    if record is None:
        raise NotFoundError("Мем не найден в очереди модерации.")
    path = pending.image_path(record)
    if not path.is_file():
        raise NotFoundError("Файл ожидает модерации.")
    return FileResponse(
        path,
        media_type=str(record.get("mime_type") or "application/octet-stream"),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/api/v1/admin/pending/{item_id}/approve",
    response_model=ImageRecord,
    dependencies=[Depends(require_admin_token)],
)
def admin_approve(item_id: str) -> ImageRecord:
    record = pending.get(item_id)
    if record is None:
        raise NotFoundError("Мем не найден в очереди модерации.")
    try:
        result = moderation.approve(record, manual=True)
    except UpstreamAIError as exc:
        logger.warning("Не удалось опубликовать %s: %s", item_id, exc.message)
        raise HTTPException(
            status_code=502,
            detail=f"Gemini недоступен, мем останется в очереди. {exc.message}",
        ) from exc
    return ImageRecord(**result)


@app.post(
    "/api/v1/admin/pending/{item_id}/reject",
    dependencies=[Depends(require_admin_token)],
)
def admin_reject(item_id: str) -> dict[str, bool]:
    record = pending.get(item_id)
    if record is None:
        raise NotFoundError("Мем не найден в очереди модерации.")
    moderation.reject(record)
    return {"rejected": True}


@app.delete(
    "/api/v1/admin/memes/{image_id}",
    dependencies=[Depends(require_admin_token)],
)
def admin_delete_meme(image_id: str) -> dict[str, bool]:
    service.delete_image(image_id)
    return {"deleted": True}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    index_file = Path(STATIC_DIR) / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=500, detail="index.html не найден.")
    template = index_file.read_text(encoding="utf-8")
    try:
        records = service.list_images(limit=TAG_PAGE_SIZE, order="new")["results"]
    except Exception:
        logger.exception("Не удалось подготовить серверную ленту для главной")
        records = []
    html = template.replace("<!--SSR_FEED-->", seo.render_feed(records, SITE_URL), 1)

    # ?query=... и прочие параметры — это фильтры живого UI, а не отдельные
    # страницы. Google уже успел проиндексировать такие дубли, поэтому явно
    # помечаем их noindex (но оставляем follow), а не закрываем в robots.txt.
    headers: dict[str, str] = {}
    robots = seo.ROBOTS_NOINDEX if request.query_params else seo.ROBOTS_INDEX
    if request.query_params:
        headers["X-Robots-Tag"] = seo.ROBOTS_NOINDEX
    html = html.replace("<!--SSR_ROBOTS-->", robots, 1)
    return HTMLResponse(html, headers=headers)


@app.api_route(
    "/admin",
    methods=["GET", "HEAD"],
    response_class=FileResponse,
    include_in_schema=False,
)
def admin_page() -> FileResponse:
    page = Path(STATIC_DIR) / "admin.html"
    if not page.is_file():
        raise HTTPException(status_code=500, detail="admin.html не найден.")
    return FileResponse(page, media_type="text/html")


@app.api_route("/robots.txt", methods=["GET", "HEAD"])
def robots_txt() -> FileResponse:
    return FileResponse(
        Path(STATIC_DIR) / "robots.txt",
        media_type="text/plain",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
def favicon() -> FileResponse:
    icon = Path(STATIC_DIR) / "plogo_nbg_64.png"
    if not icon.is_file():
        raise NotFoundError("Иконка не найдена.")
    return FileResponse(
        icon,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _render_sitemap_urlset(
    entries: list[service.SitemapEntry],
    *,
    include_home: bool,
    home_lastmod: str | None = None,
) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"',
        '        xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">',
    ]
    if include_home:
        lines.append("  <url>")
        lines.append(f"    <loc>{SITE_URL}/</loc>")
        if home_lastmod:
            lines.append(f"    <lastmod>{xml_escape(home_lastmod)}</lastmod>")
        lines.extend(
            [
                "    <changefreq>daily</changefreq>",
                "    <priority>1.0</priority>",
                "  </url>",
            ]
        )
    for entry in entries:
        page_url = f"{SITE_URL}/meme/{quote(entry.image_id)}"
        lines.append("  <url>")
        lines.append(f"    <loc>{xml_escape(page_url)}</loc>")
        if entry.created_at:
            lines.append(f"    <lastmod>{xml_escape(entry.created_at.split('T')[0])}</lastmod>")
        lines.append("    <changefreq>monthly</changefreq>")
        if entry.stored_name:
            image_loc = f"{SITE_URL}/image/{quote(entry.stored_name)}"
            record = {
                "description": entry.description,
                "original_filename": entry.original_filename,
            }
            lines.append("    <image:image>")
            lines.append(f"      <image:loc>{xml_escape(image_loc)}</image:loc>")
            lines.append(f"      <image:title>{xml_escape(seo.meme_title(record))}</image:title>")
            if entry.description:
                lines.append(
                    f"      <image:caption>{xml_escape(seo.meme_meta_description(record))}</image:caption>"
                )
            lines.append("    </image:image>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def _render_tags_sitemap(tags: list[tuple[str, int]], lastmod: str) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        "  <url>",
        f"    <loc>{SITE_URL}/tag</loc>",
        f"    <lastmod>{lastmod}</lastmod>",
        "    <changefreq>weekly</changefreq>",
        "    <priority>0.8</priority>",
        "  </url>",
    ]
    for tag, count in tags:
        if count < TAG_INDEX_MIN:
            continue
        lines.extend(
            [
                "  <url>",
                f"    <loc>{SITE_URL}{xml_escape(seo.tag_url(tag))}</loc>",
                f"    <lastmod>{lastmod}</lastmod>",
                "    <changefreq>weekly</changefreq>",
                "    <priority>0.6</priority>",
                "  </url>",
            ]
        )
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def _build_sitemaps() -> tuple[str, list[str], str]:
    entries = service.sitemap_entries()
    lastmod = max(
        (created_at.split("T")[0] for _, created_at, *_ in entries if created_at),
        default=datetime.now(UTC).strftime("%Y-%m-%d"),
    )
    chunks = [
        entries[start:start + SITEMAP_PAGE_SIZE]
        for start in range(0, len(entries), SITEMAP_PAGE_SIZE)
    ] or [[]]
    pages = [
        _render_sitemap_urlset(chunk, include_home=index == 0, home_lastmod=lastmod)
        for index, chunk in enumerate(chunks)
    ]
    tags_sitemap = _render_tags_sitemap(service.tag_stats(), lastmod)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for index in range(1, len(pages) + 1):
        lines.extend(
            [
                "  <sitemap>",
                f"    <loc>{SITE_URL}/sitemap-{index}.xml</loc>",
                f"    <lastmod>{lastmod}</lastmod>",
                "  </sitemap>",
            ]
        )
    lines.extend(
        [
            "  <sitemap>",
            f"    <loc>{SITE_URL}/sitemap-tags.xml</loc>",
            f"    <lastmod>{lastmod}</lastmod>",
            "  </sitemap>",
            "</sitemapindex>",
        ]
    )
    return "\n".join(lines) + "\n", pages, tags_sitemap


def _get_sitemaps() -> tuple[str, list[str], str]:
    global _sitemap_cache
    now = time.monotonic()
    cached = _sitemap_cache
    if cached is not None and now - cached[0] < SITEMAP_CACHE_TTL:
        return cached[1], cached[2], cached[3]

    with _sitemap_lock:
        cached = _sitemap_cache
        if cached is not None and time.monotonic() - cached[0] < SITEMAP_CACHE_TTL:
            return cached[1], cached[2], cached[3]
        index, pages, tags = _build_sitemaps()
        _sitemap_cache = (time.monotonic(), index, pages, tags)
        return index, pages, tags


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
def sitemap_index() -> Response:
    index, _, _ = _get_sitemaps()
    return Response(
        index,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.api_route("/sitemap-tags.xml", methods=["GET", "HEAD"])
def sitemap_tags() -> Response:
    _, _, tags = _get_sitemaps()
    return Response(
        tags,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.api_route("/sitemap-{page}.xml", methods=["GET", "HEAD"])
def sitemap_page(page: int) -> Response:
    _, pages, _ = _get_sitemaps()
    if page < 1 or page > len(pages):
        raise NotFoundError("Sitemap не найден.")
    return Response(
        pages[page - 1],
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=300"},
    )


def _build_feed() -> str:
    try:
        records = service.list_images(limit=FEED_LIMIT, order="new")["results"]
    except Exception:
        logger.exception("Не удалось собрать RSS-фид")
        records = []
    return seo.render_rss(records, SITE_URL)


def _get_feed() -> str:
    global _feed_cache
    now = time.monotonic()
    cached = _feed_cache
    if cached is not None and now - cached[0] < FEED_CACHE_TTL:
        return cached[1]

    with _feed_lock:
        cached = _feed_cache
        if cached is not None and time.monotonic() - cached[0] < FEED_CACHE_TTL:
            return cached[1]
        xml = _build_feed()
        _feed_cache = (time.monotonic(), xml)
        return xml


@app.api_route("/feed.xml", methods=["GET", "HEAD"])
def feed() -> Response:
    return Response(
        _get_feed(),
        media_type="application/rss+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=300"},
    )


def _tag_not_found(message: str) -> HTMLResponse:
    return HTMLResponse(
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        f"<title>{message} — Meme Archive</title>"
        '<meta name="robots" content="noindex">'
        '<link rel="stylesheet" href="/static/css/acid.css">'
        "</head><body><main class=\"main\"><h1>" + message + "</h1>"
        '<p><a class="btn" href="/tag">Все теги</a></p></main></body></html>',
        status_code=404,
    )


def _render_tag_page(slug: str, page: int) -> HTMLResponse:
    template_file = Path(STATIC_DIR) / "tag.html"
    if not template_file.is_file():
        raise HTTPException(status_code=500, detail="tag.html не найден.")
    template = template_file.read_text(encoding="utf-8")

    tag = seo.find_tag_by_slug(slug, service.list_tags())
    if tag is None:
        return _tag_not_found("Тег не найден")
    if page < 1:
        return _tag_not_found("Страница не найдена")

    try:
        listing = service.list_images(
            limit=TAG_PAGE_SIZE,
            offset=(page - 1) * TAG_PAGE_SIZE,
            order="new",
            tags=[tag],
        )
    except Exception:
        logger.exception("Не удалось подготовить страницу тега %s", tag)
        listing = {"results": [], "total": 0}

    total = listing["total"]
    pages = max(1, (total + TAG_PAGE_SIZE - 1) // TAG_PAGE_SIZE)
    if page > pages:
        return _tag_not_found("Страница не найдена")

    indexable = total >= TAG_INDEX_MIN
    return HTMLResponse(
        seo.render_tag_page(
            template,
            tag=tag,
            records=listing["results"],
            total=total,
            page=page,
            pages=pages,
            site_url=SITE_URL,
            siblings=seo.related_tags(listing["results"], tag),
            indexable=indexable,
        ),
        headers=None if indexable else {"X-Robots-Tag": seo.ROBOTS_NOINDEX},
    )


@app.api_route("/tag", methods=["GET", "HEAD"], response_class=HTMLResponse)
def tag_index() -> HTMLResponse:
    template_file = Path(STATIC_DIR) / "tag.html"
    if not template_file.is_file():
        raise HTTPException(status_code=500, detail="tag.html не найден.")
    template = template_file.read_text(encoding="utf-8")
    return HTMLResponse(seo.render_tag_index(template, service.tag_stats(), SITE_URL))


@app.api_route("/tag/{slug}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def tag_page(slug: str) -> HTMLResponse:
    return _render_tag_page(slug, 1)


@app.api_route(
    "/tag/{slug}/page/{page}",
    methods=["GET", "HEAD"],
    response_class=HTMLResponse,
)
def tag_page_number(slug: str, page: int) -> HTMLResponse:
    return _render_tag_page(slug, page)


@app.api_route("/meme/{image_id}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def meme_page(image_id: str) -> HTMLResponse:
    page = Path(STATIC_DIR) / "meme.html"
    if not page.is_file():
        raise HTTPException(status_code=500, detail="meme.html не найден.")
    template = page.read_text(encoding="utf-8")
    try:
        record = service.get_image(image_id)
    except NotFoundError:
        return HTMLResponse(
            "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
            "<title>Мем не найден — Meme Archive</title>"
            '<meta name="robots" content="noindex">'
            "</head><body><h1>Мем не найден</h1>"
            '<p><a href="/">Вернуться к ленте</a></p></body></html>',
            status_code=404,
        )
    related: list[dict[str, Any]] = []
    try:
        tags = record.get("tags") or []
        if tags:
            related = [
                item
                for item in service.list_images(limit=7, order="new", tags=[tags[0]])["results"]
                if item["id"] != image_id
            ][:6]
        if not related:
            related = [
                item
                for item in service.list_images(limit=7, order="new")["results"]
                if item["id"] != image_id
            ][:6]
    except Exception:
        logger.exception("Не удалось подобрать похожие мемы для %s", image_id)

    return HTMLResponse(seo.render_meme_page(template, record, SITE_URL, related))
