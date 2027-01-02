"""Import publicly available photos from an Avito listing."""
import asyncio
import base64
import json
import re
from hashlib import sha256
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
LISTING_HOSTS = {"avito.ru", "www.avito.ru", "m.avito.ru"}
IMAGE_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:img|cdn)\.avito\.st", re.ASCII)
MAX_PHOTOS = 5


class ListingImportError(ValueError):
    def __init__(self, message, *, status_code=422, reason="invalid_listing"):
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


def allowed_url(value, *, listing):
    try:
        value = value.strip()
        if not listing and value.startswith("//"):
            value = "https:" + value
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.username is not None
                or parts.password is not None or parts.port not in (None, 443)
                or "\\" in value or any(ord(char) < 32 for char in value)):
            return None
        if listing:
            if host not in LISTING_HOSTS or not re.search(r"_\d+/?$", parts.path, re.ASCII):
                return None
        elif not IMAGE_HOST.fullmatch(host):
            return None
        return urlunsplit(("https", host, parts.path, "" if listing else parts.query, ""))
    except (ValueError, AttributeError):
        return None


class ListingPhotos(HTMLParser):
    def __init__(self):
        super().__init__()
        self.images = []
        self.gallery = []
        self.schema = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("property") in {"og:image", "og:image:url", "og:image:secure_url"}:
            self.images.append(attrs.get("content"))
        if tag == "meta" and attrs.get("itemprop") == "image":
            self.images.append(attrs.get("content"))
        if tag in {"img", "source"} and (
            attrs.get("itemprop") == "image"
            or any(marker in (attrs.get("data-marker") or "") for marker in ("gallery", "image-frame/"))
        ):
            candidates = []
            for srcset in (attrs.get("data-srcset"), attrs.get("srcset")):
                for candidate in (srcset or "").split(","):
                    fields = candidate.split()
                    if fields:
                        descriptor = fields[1] if len(fields) > 1 else ""
                        size = float(descriptor[:-1]) if re.fullmatch(r"\d+(?:\.\d+)?[wx]", descriptor) else 0
                        candidates.append((size, fields[0]))
            sources = [src for _, src in sorted(candidates, reverse=True)]
            sources.extend([attrs.get("data-src"), attrs.get("src")])
            self.gallery.append(sources)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.schema = []

    def handle_data(self, text):
        if self.schema is not None:
            self.schema.append(text)

    def handle_endtag(self, tag):
        if tag != "script" or self.schema is None:
            return
        raw = "".join(self.schema)
        self.schema = None
        try:
            pending = [json.loads(raw)]
        except (ValueError, RecursionError):
            return
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(reversed(item))
            elif isinstance(item, dict):
                for key in ("@graph", "mainEntity"):
                    if key in item:
                        pending.append(item[key])
                images = item.get("image", [])
                for image in images if isinstance(images, list) else [images]:
                    self.images.append((image.get("contentUrl") or image.get("url")) if isinstance(image, dict) else image)


async def download(client, url, *, listing, max_bytes):
    for _ in range(4):
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                target = response.headers.get("location")
                url = allowed_url(urljoin(url, target), listing=listing) if target else None
                if url is None:
                    break
                continue
            if listing and response.status_code in (401, 403, 429):
                raise ListingImportError(
                    "Авито ограничило доступ к объявлению с сервера CarScan. Загрузите фото вручную.",
                    status_code=502, reason=f"listing_http_{response.status_code}",
                )
            if listing and response.status_code in (404, 410):
                raise ListingImportError(
                    "Объявление недоступно. Проверьте, что оно ещё опубликовано.",
                    reason=f"listing_http_{response.status_code}",
                )
            response.raise_for_status()
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if mime not in ({"text/html", "application/xhtml+xml"} if listing else PHOTO_TYPES):
                raise ListingImportError("Неподдерживаемый формат ответа Авито")
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise ListingImportError("Ответ Авито превышает допустимый размер")
            return bytes(data), mime
    raise ListingImportError(
        "Авито перенаправило запрос за пределы объявления или галереи. Загрузите фото вручную.",
        status_code=502, reason="invalid_redirect",
    )


def is_photo(data, mime):
    return {
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }[mime]


async def import_listing_photos(value):
    url = allowed_url(value, listing=True)
    if url is None:
        raise ListingImportError("Вставьте прямую HTTPS-ссылку на объявление Авито")
    photos, seen = [], set()
    try:
        async with asyncio.timeout(20), httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
            html, _ = await download(client, url, listing=True, max_bytes=5 * 1024 * 1024)
            parser = ListingPhotos()
            parser.feed(html.decode("utf-8", errors="replace"))
            groups = parser.gallery + [[image] for image in parser.images]
            attempted_urls = set()
            for group in groups:
                for src in group:
                    if len(attempted_urls) >= 10:
                        break
                    image_url = allowed_url(src, listing=False) if isinstance(src, str) else None
                    if not image_url or image_url in attempted_urls:
                        continue
                    attempted_urls.add(image_url)
                    try:
                        data, mime = await download(client, image_url, listing=False, max_bytes=3 * 1024 * 1024)
                    except (httpx.HTTPError, ListingImportError):
                        continue
                    digest = sha256(data).digest()
                    if len(data) < 10 * 1024 or not is_photo(data, mime) or digest in seen:
                        continue
                    seen.add(digest)
                    photos.append({
                        "name": f"avito-{len(photos) + 1}.{PHOTO_TYPES[mime]}",
                        "mime": mime,
                        "base64": base64.b64encode(data).decode("ascii"),
                    })
                    break
                if len(photos) == MAX_PHOTOS or len(attempted_urls) >= 10:
                    break
    except (httpx.TimeoutException, TimeoutError) as exc:
        if not photos:
            raise ListingImportError(
                "Авито не ответило вовремя. Повторите попытку или загрузите фото вручную.",
                status_code=504, reason="timeout",
            ) from exc
    except httpx.HTTPError as exc:
        if not photos:
            reason = f"listing_http_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            raise ListingImportError(
                "Сервер CarScan не смог загрузить объявление с Авито. Попробуйте позже или загрузите фото вручную.",
                status_code=502, reason=reason,
            ) from exc
    if photos:
        return photos
    if attempted_urls:
        raise ListingImportError(
            "Объявление открылось, но получить фотографии не удалось. Загрузите фото вручную.",
            status_code=502, reason="gallery_download_failed",
        )
    raise ListingImportError(
        "На доступной серверу странице Авито не нашлось ссылок на фотографии объявления. Загрузите фото вручную.",
        reason="no_gallery_links",
    )
