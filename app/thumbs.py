"""Small preview versions of the memes used by feeds, tags and related blocks.

Full originals are often hundreds of kilobytes and sometimes several megabytes.
A feed of 24 of them costs Google's renderer megabytes of downloads and seconds
of waiting, which makes crawling of a 1.6K-page archive slow and expensive. Cards
only need a readable preview, so the first request for one builds a resized WebP
copy that stays on disk next to the original.

Meme pages themselves, ``og:image`` and the sitemap keep the full originals:
those are what image search should see.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import settings

logger = logging.getLogger(__name__)

THUMB_WIDTH = 720
THUMB_QUALITY = 82
THUMB_METHOD = 2
THUMB_PREFIX = "thumb_"
THUMB_SUFFIX = ".webp"

# A source bigger than this is not worth decoding on the fly.
_MAX_SOURCE_BYTES = 40_000_000
# An original already cheaper than a preview of it does not need a preview.
_SMALL_SOURCE_BYTES = 120_000

_build_lock = threading.Lock()
_no_preview: set[Path] = set()


def thumb_path_for(source: Path) -> Path:
    return settings.thumbs_dir / f"{THUMB_PREFIX}{source.stem}{THUMB_SUFFIX}"


def _animated(image: Image.Image) -> bool:
    return getattr(image, "n_frames", 1) > 1


def _needs_no_preview(image: Image.Image, size: int) -> bool:
    if size > _MAX_SOURCE_BYTES:
        return True
    if _animated(image):
        # An animated preview would mean re-encoding every frame for two gifs.
        return True
    # An original that is already cheaper than a preview of it is its own preview.
    return size <= _SMALL_SOURCE_BYTES


def build_thumb(source: Path) -> Path | None:
    """Return the cached preview for ``source``, or None when it has none.

    None means "serve the original": either the original is already small and
    cheap, or it cannot be previewed (animated, unreadable, huge).
    """
    thumb = thumb_path_for(source)
    if thumb.is_file():
        return thumb
    if source in _no_preview:
        return None

    with _build_lock:
        if thumb.is_file():
            return thumb
        try:
            if not source.is_file():
                return None
            size = source.stat().st_size
            with Image.open(source) as image:
                image.load()
                if _needs_no_preview(image, size):
                    _no_preview.add(source)
                    return None
                image = ImageOps.exif_transpose(image)
                # thumbnail() never upscales, so tall screenshots are scaled by height.
                image.thumbnail((THUMB_WIDTH, THUMB_WIDTH), Image.LANCZOS)
                keep_alpha = image.mode in {"RGBA", "LA", "P"} or "transparency" in image.info
                image = image.convert("RGBA" if keep_alpha else "RGB")
                settings.thumbs_dir.mkdir(parents=True, exist_ok=True)
                tmp = thumb.with_suffix(f"{THUMB_SUFFIX}.tmp")
                image.save(tmp, format="WEBP", quality=THUMB_QUALITY, method=THUMB_METHOD)
                tmp.replace(thumb)
        except (OSError, UnidentifiedImageError, ValueError):
            logger.warning("Не удалось сделать превью для %s", source, exc_info=True)
            _no_preview.add(source)
            return None

    return thumb if thumb.is_file() else None


def drop_thumb(source: Path) -> None:
    """Delete the preview that belongs to a removed original."""
    thumb_path_for(source).unlink(missing_ok=True)
    _no_preview.discard(source)
