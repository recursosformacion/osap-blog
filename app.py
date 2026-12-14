"""Aplicativo de blog independiente de OSAP.

Usa su propia base de datos (`osap_blog`), su propio almacén de imágenes y solo delega la
autenticación en OSAP Auth. No comparte tablas con osap-api.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, tzinfo
from email.utils import format_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pymysql
import yaml
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError
from pymysql.cursors import DictCursor

from share_icons import share_targets

BASE_DIR = Path(__file__).resolve().parent
APP_VERSION = "1.5.1"


def _load_config() -> dict[str, Any]:
    path = Path(os.environ.get("OSAP_BLOG_CONFIG", BASE_DIR / "config.yaml"))
    if not path.exists():
        path = BASE_DIR / "config.example.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.setdefault("db", {})
    data.setdefault("server", {})
    data.setdefault("auth", {})
    data.setdefault("osap", {})
    data.setdefault("media", {})
    data.setdefault("editor", {})
    data["server"].setdefault("site_name", "Blog OSAP")
    data["server"].setdefault(
        "site_description",
        "Historias, análisis y novedades sobre el repertorio y la comunidad de OSAP.",
    )
    data["server"].setdefault("page_size", 9)
    data["db"]["password"] = os.environ.get(
        "OSAP_BLOG_DB_PASSWORD", data["db"].get("password", "")
    )
    data["server"]["public_url"] = os.environ.get(
        "OSAP_BLOG_PUBLIC_URL", data["server"].get("public_url", "http://localhost:8500")
    ).rstrip("/")
    data["auth"]["base_url"] = os.environ.get(
        "OSAP_BLOG_AUTH_URL", data["auth"].get("base_url", "http://127.0.0.1:8200")
    ).rstrip("/")
    data["osap"]["public_url"] = os.environ.get(
        "OSAP_PUBLIC_URL", data["osap"].get("public_url", "http://osap-app")
    ).rstrip("/")
    data["osap"]["api_url"] = os.environ.get(
        "OSAP_API_URL", data["osap"].get("api_url", "http://127.0.0.1:8001/api/v1")
    ).rstrip("/")
    data["media"]["root"] = os.environ.get(
        "OSAP_BLOG_MEDIA_ROOT", data["media"].get("root", "data/media")
    )
    return data


CONFIG = _load_config()
DB = CONFIG["db"]
AUTH_BASE = CONFIG["auth"]["base_url"]
PUBLIC_URL = CONFIG["server"]["public_url"]
OSAP_URL = CONFIG["osap"]["public_url"]
OSAP_API_BASE = str(CONFIG["osap"]["api_url"]).rstrip("/")
SITE_NAME = str(CONFIG["server"]["site_name"])
SITE_DESCRIPTION = str(CONFIG["server"]["site_description"])
try:
    PAGE_SIZE = max(1, min(50, int(CONFIG["server"]["page_size"])))
except (TypeError, ValueError):
    PAGE_SIZE = 9
MEDIA_ROOT = Path(CONFIG["media"]["root"])
if not MEDIA_ROOT.is_absolute():
    MEDIA_ROOT = BASE_DIR / MEDIA_ROOT
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
COOKIE = "osap_blog_token"
REFRESH_COOKIE = "osap_blog_refresh"
SESSION_COOKIE = "osap_blog_session"
SSO_COOKIE = "osap_sso"
_UNSET = object()
_configured_session_secret = (
    os.environ.get("OSAP_BLOG_SESSION_SECRET")
    or CONFIG["server"].get("session_secret")
    or ""
)
# In production a random per-process fallback invalidates signed sessions on every
# restart and breaks multi-worker consistency. Require a persistent secret explicitly.
if PUBLIC_URL.startswith("https://") and not _configured_session_secret:
    raise RuntimeError(
        "OSAP_BLOG_SESSION_SECRET is required when OSAP_BLOG_PUBLIC_URL uses HTTPS"
    )
SESSION_SECRET = _configured_session_secret or secrets.token_hex(32)
LOGGER = logging.getLogger("osap-blog")
MAX_UPLOAD = int(CONFIG["media"].get("max_bytes", 5 * 1024 * 1024))
IMAGE_MAX_DIMENSION = int(CONFIG["media"].get("max_dimension", 2000))
IMAGE_WEBP_QUALITY = int(CONFIG["media"].get("webp_quality", 88))
Image.MAX_IMAGE_PIXELS = 40_000_000
EDITOR_ROLES = list(CONFIG["editor"].get("roles", []))
COMMENT_MODERATION = bool(CONFIG["editor"].get("moderation", True))

ALLOWED_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s", "ul", "ol", "li",
    "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "a", "hr",
    "figure", "figcaption", "img", "div", "span", "details", "summary",
}
VOID_TAGS = {"br", "hr", "img"}
CLASSES = {
    "align-left", "align-right", "align-center", "media-wide",
    "media-25", "media-50", "media-75", "media-100",
}
ALLOWED_TAGS |= {"strike", "sub", "sup"}
# Etiquetas donde se admite `style`, filtrado por `safe_style` (solo color, tamaño y alineación).
STYLE_TAGS = {"p", "span", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "li"}
_COLOR_HEX_RE = re.compile(r"#(?:[0-9a-f]{3}|[0-9a-f]{6})")
_COLOR_RGB_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*[01]?(?:\.\d+)?\s*)?\)"
)
_NAMED_SIZES = {"x-small", "small", "medium", "large", "x-large", "xx-large", "xxx-large"}
_SIZE_RE = re.compile(r"(\d{1,3}(?:\.\d{1,2})?)(px|em|rem|%)")
_SIZE_LIMITS = {"px": (8.0, 72.0), "em": (0.5, 4.0), "rem": (0.5, 4.0), "%": (50.0, 300.0)}
_TEXT_ALIGNS = {"left", "right", "center", "justify"}


def _normalize_color(value: str) -> str | None:
    if _COLOR_HEX_RE.fullmatch(value):
        return value
    match = _COLOR_RGB_RE.fullmatch(value)
    if match:
        channels = [int(part) for part in match.groups()]
        if all(0 <= channel <= 255 for channel in channels):
            return "#{:02x}{:02x}{:02x}".format(*channels)
    return None


def _normalize_font_size(value: str) -> str | None:
    if value in _NAMED_SIZES:
        return value
    match = _SIZE_RE.fullmatch(value)
    if match:
        low, high = _SIZE_LIMITS[match.group(2)]
        if low <= float(match.group(1)) <= high:
            return f"{match.group(1)}{match.group(2)}"
    return None


def safe_style(value: str) -> str:
    """Filtra un atributo `style` dejando solo `color`, `font-size` y `text-align` válidos."""
    rules: list[str] = []
    for declaration in (value or "").split(";"):
        prop, separator, raw = declaration.partition(":")
        if not separator:
            continue
        prop = prop.strip().lower()
        raw = raw.replace("!important", "").strip().lower()
        if prop == "color":
            color = _normalize_color(raw)
            if color:
                rules.append(f"color:{color}")
        elif prop == "font-size":
            size = _normalize_font_size(raw)
            if size:
                rules.append(f"font-size:{size}")
        elif prop == "text-align" and raw in _TEXT_ALIGNS:
            rules.append(f"text-align:{raw}")
    return ";".join(rules)


class BlogSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "iframe", "object", "embed"}:
            self.skip += 1
            return
        if self.skip or tag not in ALLOWED_TAGS:
            return
        values = dict(attrs)
        safe: list[tuple[str, str]] = []
        cls = " ".join(
            token for token in str(values.get("class") or "").split() if token in CLASSES
        )
        if cls:
            safe.append(("class", cls))
        if tag in STYLE_TAGS:
            style = safe_style(str(values.get("style") or ""))
            if style:
                safe.append(("style", style))
        if tag == "a":
            href = str(values.get("href") or "")
            parsed = urlparse(href)
            if href.startswith("/") or parsed.scheme in {"http", "https", "mailto"}:
                safe.extend([("href", href), ("rel", "nofollow noopener")])
        elif tag == "img":
            src = str(values.get("src") or "")
            parsed_src = urlparse(src)
            if not (src.startswith("/media/") or parsed_src.scheme in {"http", "https"}):
                return
            safe.extend([("src", src), ("alt", str(values.get("alt") or "")), ("loading", "lazy")])
            for key in ("width", "height"):
                value = str(values.get(key) or "")
                if value.isdigit():
                    safe.append((key, value))
        suffix = "".join(f' {key}="{escape(value, quote=True)}"' for key, value in safe)
        if tag in VOID_TAGS:
            self.parts.append(f"<{tag}{suffix}>")
        else:
            self.parts.append(f"<{tag}{suffix}>")
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "iframe", "object", "embed"}:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        if tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(escape(data, quote=False))


def sanitize_html(value: str | None) -> str:
    parser = BlogSanitizer()
    parser.feed(value or "")
    parser.close()
    return "".join(parser.parts).strip()


class _FaqExtractor(HTMLParser):
    """Extract visible details/summary pairs for server-side FAQPage JSON-LD."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self.current: dict[str, list[str]] | None = None
        self.in_summary = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "details" and self.current is None:
            self.current = {"question": [], "answer": []}
        elif tag == "summary" and self.current is not None:
            self.in_summary = True
        elif self.current is not None and tag in {"p", "li", "blockquote", "br"}:
            self.current["answer"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "summary":
            self.in_summary = False
        elif tag == "details" and self.current is not None:
            question = re.sub(r"\s+", " ", " ".join(self.current["question"])).strip()
            answer = re.sub(r"\s+", " ", " ".join(self.current["answer"])).strip()
            if question and answer:
                self.items.append({"question": question, "answer": answer})
            self.current = None
            self.in_summary = False

    def handle_data(self, data: str) -> None:
        if self.current is None:
            return
        key = "question" if self.in_summary else "answer"
        self.current[key].append(data)


def faq_schema_json(body_html: str) -> str:
    parser = _FaqExtractor()
    parser.feed(body_html)
    parser.close()
    if not parser.items:
        return ""
    payload = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": item["question"],
                "acceptedAnswer": {"@type": "Answer", "text": item["answer"]},
            }
            for item in parser.items
        ],
    }
    # The JSON is inserted inside <script>; prevent a literal </script> from
    # closing the tag if an editor writes it in a question or answer.
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


_DATA_IMAGE_RE = re.compile(
    r"data:image/(png|jpeg|jpg|jfif|gif|webp|avif);base64,([^\"']+)",
    re.IGNORECASE,
)


class ImageProcessingError(ValueError):
    """The uploaded image could not be decoded or optimized."""


def optimize_image(data: bytes) -> tuple[bytes, str]:
    """Return a browser-friendly, size-bounded WebP image (or an animated original)."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            if getattr(source, "is_animated", False) and source.format == "GIF":
                return data, "image/gif"
            image = ImageOps.exif_transpose(source)
            if max(image.size) > IMAGE_MAX_DIMENSION:
                image.thumbnail(
                    (IMAGE_MAX_DIMENSION, IMAGE_MAX_DIMENSION),
                    Image.Resampling.LANCZOS,
                )
            has_alpha = image.mode in {"RGBA", "LA"} or "transparency" in image.info
            if has_alpha:
                image = image.convert("RGBA")
            else:
                image = image.convert("RGB")
            output = io.BytesIO()
            image.save(
                output,
                format="WEBP",
                quality=IMAGE_WEBP_QUALITY,
                method=6,
                lossless=has_alpha or source.format == "PNG",
            )
            return output.getvalue(), "image/webp"
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ImageProcessingError("La imagen no se pudo procesar") from exc


def materialize_inline_images(value: str, user_id: str) -> str:
    """Convierte imágenes pegadas como data URI en ficheros /media/."""

    def replace(match: re.Match[str]) -> str:
        payload = re.sub(r"\s+", "", match.group(2))
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            return match.group(0)
        if not data or len(data) > MAX_UPLOAD:
            return match.group(0)
        try:
            optimized, content_type = optimize_image(data)
        except ImageProcessingError:
            return match.group(0)
        extension = ".gif" if content_type == "image/gif" else ".webp"
        media_id = str(uuid.uuid4())
        path = MEDIA_ROOT / f"{media_id}{extension}"
        path.write_bytes(optimized)
        try:
            with db() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO media (id, filename, content_type, path, uploaded_by, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        media_id,
                        f"pasted-{media_id}{extension}",
                        content_type,
                        path.name,
                        user_id,
                        utcnow(),
                    ),
                )
                conn.commit()
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return f"/media/{media_id}"

    return _DATA_IMAGE_RE.sub(replace, value or "")


def slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", value)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
    return text[:160] or "articulo"


def unique_slug(title: str) -> str:
    base = slugify(title)
    candidate = base
    with db() as conn, conn.cursor() as cur:
        for index in range(2, 100):
            cur.execute("SELECT id FROM articles WHERE slug=%s", (candidate,))
            if cur.fetchone() is None:
                return candidate
            candidate = f"{base}-{index}"
    return f"{base}-{uuid.uuid4().hex[:8]}"


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _load_blog_timezone() -> tzinfo:
    name = os.environ.get("OSAP_BLOG_TIMEZONE", "Europe/Madrid")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


# Zona horaria en la que el editor escribe las fechas de programación (la BD guarda UTC).
BLOG_TZ: tzinfo = _load_blog_timezone()

# Un artículo es público solo si está publicado y su fecha de publicación ya ha llegado;
# así la programación no necesita ningún proceso en segundo plano.
LIVE_SQL = (
    "status='published' AND (published_at IS NULL OR published_at <= UTC_TIMESTAMP())"
)


def parse_publish_at(value: str | None) -> datetime | None:
    """Convierte un `datetime-local` (hora del blog) a UTC naive; None si no es válido."""
    raw = (value or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            local = datetime.strptime(raw[:16], fmt).replace(tzinfo=BLOG_TZ)
        except ValueError:
            continue
        return local.astimezone(UTC).replace(tzinfo=None)
    return None


def to_local(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC).astimezone(BLOG_TZ)


def local_input(value: datetime | None) -> str:
    local = to_local(value)
    return local.strftime("%Y-%m-%dT%H:%M") if local else ""


def local_label(value: datetime | None) -> str:
    local = to_local(value)
    return local.strftime("%d/%m/%Y %H:%M") if local else ""


def resolve_publication(
    mode: str,
    current_published_at: datetime | None,
    scheduled_at: datetime | None,
    now: datetime,
) -> tuple[str, datetime | None]:
    """Estado y fecha de publicación según el botón pulsado (draft | publish | schedule)."""
    if mode == "schedule":
        return "published", scheduled_at
    already_live = current_published_at is not None and current_published_at <= now
    if mode == "publish":
        return "published", current_published_at if already_live else now
    # Borrador: conserva la fecha original si ya se publicó alguna vez; cancela una programación.
    return "draft", current_published_at if already_live else None


def public_user(token: str) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        response = httpx.get(
            f"{AUTH_BASE}/auth/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data if data.get("user_id") else None


# Auth invalida todas las sesiones si detecta la reutilización de un refresh ya rotado.
# Esta caché hace que las peticiones concurrentes del único proceso Blog compartan
# el mismo resultado de rotación. No es un mecanismo distribuido: producción debe
# mantener una sola instancia/worker (véase deploy/osap-blog.service).
_REFRESH_CACHE_TTL_SECONDS = 60.0
_REFRESH_CACHE_MAX_ENTRIES = 1024
_REFRESH_LOCK = threading.Lock()
_REFRESH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _prune_refresh_cache(now: float) -> None:
    """Expira resultados antiguos y limita el crecimiento de la caché en memoria."""
    expired = [
        token for token, (expires_at, _) in _REFRESH_CACHE.items()
        if expires_at <= now
    ]
    for token in expired:
        _REFRESH_CACHE.pop(token, None)
    while len(_REFRESH_CACHE) > _REFRESH_CACHE_MAX_ENTRIES:
        _REFRESH_CACHE.pop(next(iter(_REFRESH_CACHE)))


def refresh_tokens(refresh_token: str) -> dict[str, Any] | None:
    """Renueva una vez por proceso y comparte brevemente el resultado rotado."""
    if not refresh_token:
        return None
    with _REFRESH_LOCK:
        # Read the clock only after acquiring the lock. A caller may have waited
        # behind another refresh long enough for an earlier cache entry to expire.
        now = time.monotonic()
        _prune_refresh_cache(now)
        cached = _REFRESH_CACHE.get(refresh_token)
        if cached and cached[0] > now:
            return cached[1]
        try:
            response = httpx.post(
                f"{AUTH_BASE}/auth/refresh",
                json={"refresh_token": refresh_token},
                timeout=8.0,
            )
        except httpx.HTTPError as exc:
            LOGGER.warning("No se pudo renovar la sesión del blog: %s", type(exc).__name__)
            return None
        if response.status_code != 200:
            LOGGER.warning("OSAP rechazó la renovación: HTTP %s", response.status_code)
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        if not data.get("access_token") or not data.get("refresh_token"):
            return None
        _REFRESH_CACHE[refresh_token] = (
            time.monotonic() + _REFRESH_CACHE_TTL_SECONDS,
            data,
        )
        _prune_refresh_cache(time.monotonic())
        return data


def can_edit(user: dict[str, Any] | None) -> bool:
    if not user:
        return False
    # Fail closed: an empty role allow-list must never grant editorial access.
    if not EDITOR_ROLES:
        return False
    roles = {str(role) for role in (user.get("roles") or [])}
    return bool(roles & set(EDITOR_ROLES))


def _login_redirect(next_path: str) -> RedirectResponse:
    """Manda a la página de acceso conservando el destino editorial."""
    return RedirectResponse(f"/login?next={quote(next_path)}", status_code=303)


def _safe_local_redirect(value: str, default: str) -> str:
    """Accept only an unambiguous same-origin path for browser redirects."""
    if (
        not value
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        return default
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return default
    return value

def _safe_logout_redirect(value: str, default: str = "/") -> str:
    """Allow local paths or the exact home URL of a configured OSAP origin."""
    local = _safe_local_redirect(value, default)
    if local != default or value == default:
        return local

    parsed = urlparse(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return default

    for configured_url in (OSAP_URL, PUBLIC_URL):
        configured = urlparse(configured_url)
        if (
            configured.scheme in {"http", "https"}
            and configured.netloc
            and parsed.scheme == configured.scheme
            and parsed.netloc == configured.netloc
        ):
            return f"{parsed.scheme}://{parsed.netloc}/"
    return default


def token_for(request: Request) -> str:
    return getattr(request.state, "blog_token", "") or request.cookies.get(COOKIE, "")


def set_cookie(
    response: Response,
    request: Request,
    token: str,
    refresh_token: str = "",
) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=3600,
        httponly=True,
        secure=PUBLIC_URL.startswith("https://"),
        samesite="lax",
        path="/",
    )
    if refresh_token:
        response.set_cookie(
            REFRESH_COOKIE,
            refresh_token,
            max_age=30 * 24 * 3600,
            httponly=True,
            secure=PUBLIC_URL.startswith("https://"),
            samesite="lax",
            path="/",
        )


def _session_payload(user: dict[str, Any]) -> str:
    data = {
        "user": {
            "user_id": user.get("user_id"),
            "roles": user.get("roles") or [],
            "name": user.get("name"),
            "email": user.get("email"),
        },
        "exp": int(time.time()) + 7 * 24 * 3600,
    }
    raw = base64.urlsafe_b64encode(
        json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    ).rstrip(b"=")
    signature = hmac.new(SESSION_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return f"{raw.decode()}.{signature}"


def sso_user(sso_cookie: str) -> dict[str, Any] | None:
    """Valida la cookie compartida `osap_sso` (24h) contra `osap-auth`."""
    if not sso_cookie:
        return None
    try:
        response = httpx.get(
            f"{AUTH_BASE}/auth/session",
            cookies={SSO_COOKIE: sso_cookie},
            timeout=5.0,
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("authenticated") is not True
        or not data.get("user_id")
    ):
        return None
    return {
        "user_id": str(data["user_id"]),
        "roles": list(data.get("roles") or []),
        "name": data.get("name"),
        "email": data.get("email"),
    }


def session_user(request: Request) -> dict[str, Any] | None:
    raw = request.cookies.get(SESSION_COOKIE, "")
    if not raw or "." not in raw:
        return None
    payload, signature = raw.rsplit(".", 1)
    expected = hmac.new(
        SESSION_SECRET.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or int(data.get("exp", 0)) < int(time.time()):
        return None
    user = data.get("user")
    if not isinstance(user, dict) or not user.get("user_id"):
        return None

    # The signed cookie is only a short-lived session hint, never an authority
    # for roles or account status. Revalidate the access token with Auth on
    # every request so role changes and revoked sessions take effect promptly.
    # If the 15-minute access token from an OSAP handoff expired, fall back to
    # validating the shared 24h `osap_sso` cookie with Auth (which still checks
    # DB revocation and fresh roles).
    fresh_user = public_user(token_for(request))
    if not fresh_user:
        sso_cookie = request.cookies.get(SSO_COOKIE, "")
        if sso_cookie:
            fresh_user = sso_user(sso_cookie)
    if not fresh_user or str(fresh_user.get("user_id")) != str(user["user_id"]):
        return None
    return fresh_user


def set_session(response: Response, user: dict[str, Any]) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        _session_payload(user),
        max_age=7 * 24 * 3600,
        httponly=True,
        secure=PUBLIC_URL.startswith("https://"),
        samesite="lax",
        path="/",
    )


def current_user(request: Request) -> dict[str, Any] | None:
    cached = getattr(request.state, "blog_current_user", _UNSET)
    if cached is not _UNSET:
        return cached
    user = (
        session_user(request)
        or public_user(token_for(request))
        or sso_user(request.cookies.get(SSO_COOKIE, ""))
    )
    request.state.blog_current_user = user
    return user


@contextmanager
def db() -> Iterator[pymysql.Connection]:
    conn = pymysql.connect(
        host=DB.get("host", "127.0.0.1"),
        port=int(DB.get("port", 3306)),
        user=DB.get("user"),
        password=DB.get("password", ""),
        database=DB.get("name", "osap_blog"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )
    try:
        yield conn
    finally:
        conn.close()


def init_schema() -> None:
    schema = (BASE_DIR / "schema.sql").read_text(encoding="utf-8")
    with db() as conn, conn.cursor() as cur:
        for statement in schema.split(";"):
            if statement.strip():
                cur.execute(statement)
        conn.commit()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_schema()
    yield


app = FastAPI(title="OSAP Blog", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["local_input"] = local_input
templates.env.filters["local_label"] = local_label
templates.env.globals["blog_timezone"] = str(BLOG_TZ)


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "favicon.ico")


@app.middleware("http")
async def renew_blog_session(request: Request, call_next):
    path = request.url.path
    if not (path == "/admin" or path.startswith(("/admin/", "/comments", "/auth/"))):
        return await call_next(request)
    if session_user(request):
        return await call_next(request)
    access = request.cookies.get(COOKIE, "")
    refresh = request.cookies.get(REFRESH_COOKIE, "")
    renewed: dict[str, Any] | None = None
    renewed_user: dict[str, Any] | None = None
    if access:
        renewed_user = public_user(access)
        if renewed_user:
            request.state.blog_token = access
    if refresh and not renewed_user:
        candidate = refresh_tokens(refresh)
        if candidate:
            renewed_user = public_user(str(candidate["access_token"]))
            if renewed_user:
                renewed = candidate
                request.state.blog_token = candidate["access_token"]
                request.state.blog_refresh = candidate["refresh_token"]
    if not renewed_user:
        sso_cookie = request.cookies.get(SSO_COOKIE, "")
        if sso_cookie:
            renewed_user = sso_user(sso_cookie)
            if renewed_user:
                request.state.blog_current_user = renewed_user
    response = await call_next(request)
    if renewed:
        set_cookie(
            response,
            request,
            str(renewed["access_token"]),
            str(renewed["refresh_token"]),
        )
    if renewed_user:
        set_session(response, renewed_user)
    return response


def render(
    request: Request,
    template: str,
    *,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    user = current_user(request)
    base = {
        "request": request,
        "version": APP_VERSION,
        "user": user,
        "user_name": str((user or {}).get("name") or (user or {}).get("email") or ""),
        "can_edit": can_edit(user),
        "osap_url": OSAP_URL,
        "public_url": PUBLIC_URL,
        "site_name": SITE_NAME,
        "site_description": SITE_DESCRIPTION,
        "canonical": f"{PUBLIC_URL}{request.url.path}",
        "feed_url": f"{PUBLIC_URL}/feed",
        "login_url": "/login",
        "sso_url": f"{OSAP_URL}/?auth=login&return_to=blog",
        "session_error": request.query_params.get("session") == "error",
    }
    base.update(context)
    return templates.TemplateResponse(request, template, base, status_code=status_code)


def rss_date(value: datetime | None) -> str:
    stamp = value or datetime.now(UTC).replace(tzinfo=None)
    return format_datetime(stamp.replace(tzinfo=UTC))


def reading_minutes(body_html: str) -> int:
    words = len(re.sub(r"<[^>]+>", " ", body_html).split())
    return max(1, round(words / 220))


@app.get("/health")
def health() -> dict[str, str]:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
        cur.fetchone()
    return {"status": "ok", "version": APP_VERSION}


@app.post("/ads/compose")
async def ads_compose(request: Request) -> Response:
    """Proxy público a ai_publicidad vía OSAP; el token interno no llega al navegador."""
    try:
        payload = await request.json()
        async with httpx.AsyncClient(timeout=4.0) as client:
            response = await client.post(f"{OSAP_API_BASE}/ads/compose", json=payload)
    except (httpx.HTTPError, ValueError):
        return Response(status_code=204)
    content_type = response.headers.get("content-type", "")
    if response.status_code != 200 or "text/html" not in content_type:
        return Response(status_code=204)
    return Response(content=response.text, media_type="text/html; charset=utf-8")


@app.get("/", response_class=HTMLResponse)
def home(request: Request, page: int = 1, q: str = "", month: str = "") -> HTMLResponse:
    query = q.strip()[:120]
    page = max(1, page)
    where = LIVE_SQL
    params: list[Any] = []
    if query:
        where += " AND (title LIKE %s OR summary LIKE %s OR body_html LIKE %s)"
        params.extend([f"%{query}%"] * 3)
    month_label = ""
    if re.fullmatch(r"\d{4}-\d{2}", month):
        year, month_number = month.split("-")
        where += " AND YEAR(published_at)=%s AND MONTH(published_at)=%s"
        params.extend([int(year), int(month_number)])
        month_label = f"{month_number}/{year}"
    with db() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS total FROM articles WHERE {where}", params)
        total = int(cur.fetchone()["total"])
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, total_pages)
        offset = (page - 1) * PAGE_SIZE
        cur.execute(
            "SELECT id, slug, title, summary, cover_url, author_name, published_at "
            f"FROM articles WHERE {where} "
            "ORDER BY published_at DESC, created_at DESC LIMIT %s OFFSET %s",
            [*params, PAGE_SIZE, offset],
        )
        articles = cur.fetchall()
        cur.execute(
            f"SELECT id, slug, title, published_at FROM articles WHERE {LIVE_SQL} "
            "ORDER BY published_at DESC, created_at DESC LIMIT 5"
        )
        recent = cur.fetchall()
    featured = articles[0] if page == 1 and not query and not month_label and articles else None
    listed = articles[1:] if featured else articles
    return render(
        request,
        "index.html",
        articles=listed,
        featured=featured,
        recent=recent,
        q=query,
        month=month,
        month_label=month_label,
        page=page,
        total=total,
        total_pages=total_pages,
        has_previous=page > 1,
        has_next=page < total_pages,
    )


@app.get("/buscar")
def search(q: str = "") -> RedirectResponse:
    target = f"/?q={quote(q.strip()[:120])}" if q.strip() else "/"
    return RedirectResponse(target, status_code=303)


@app.get("/archivo", response_class=HTMLResponse)
def archive(request: Request) -> HTMLResponse:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT YEAR(published_at) AS year, MONTH(published_at) AS month, "
            f"COUNT(*) AS total FROM articles WHERE {LIVE_SQL} "
            "GROUP BY year, month ORDER BY year DESC, month DESC"
        )
        months = cur.fetchall()
    return render(request, "archive.html", months=months, canonical=f"{PUBLIC_URL}/archivo")


@app.get("/feed")
def feed() -> Response:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT slug, title, summary, body_html, published_at FROM articles "
            f"WHERE {LIVE_SQL} ORDER BY published_at DESC, created_at DESC LIMIT 20"
        )
        articles = cur.fetchall()
    items = []
    for article in articles:
        link = f"{PUBLIC_URL}/blog/{quote(article['slug'])}"
        summary = article["summary"] or ""
        body = re.sub(r"<[^>]+>", " ", article["body_html"] or "")
        body = re.sub(r"\s+", " ", body).strip()[:800]
        items.append(
            "    <item>\n"
            f"      <title>{escape(article['title'])}</title>\n"
            f"      <link>{escape(link)}</link>\n"
            f"      <guid isPermaLink=\"true\">{escape(link)}</guid>\n"
            f"      <pubDate>{rss_date(article['published_at'])}</pubDate>\n"
            f"      <description>{escape(summary or body)}</description>\n"
            "    </item>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>\n'
        f"  <title>{escape(SITE_NAME)}</title>\n"
        f"  <link>{escape(PUBLIC_URL)}/</link>\n"
        f"  <description>{escape(SITE_DESCRIPTION)}</description>\n"
        "  <language>es</language>\n"
        f"  <lastBuildDate>{rss_date(datetime.now(UTC).replace(tzinfo=None))}</lastBuildDate>\n"
        + "\n".join(items)
        + "\n</channel></rss>\n"
    )
    return Response(xml, media_type="application/rss+xml; charset=utf-8")


@app.get("/sitemap.xml")
def sitemap() -> Response:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT slug, published_at FROM articles WHERE {LIVE_SQL} "
            "ORDER BY published_at DESC"
        )
        articles = cur.fetchall()
    urls = [
        f"  <url><loc>{escape(PUBLIC_URL)}/</loc></url>",
        f"  <url><loc>{escape(PUBLIC_URL)}/archivo</loc></url>",
    ]
    for article in articles:
        loc = f"{PUBLIC_URL}/blog/{quote(article['slug'])}"
        lastmod = (
            article["published_at"].strftime("%Y-%m-%d")
            if article["published_at"]
            else ""
        )
        suffix = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        urls.append(f"  <url><loc>{escape(loc)}</loc>{suffix}</url>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + "\n</urlset>\n"
    )
    return Response(xml, media_type="application/xml; charset=utf-8")


@app.get("/robots.txt")
def robots() -> PlainTextResponse:
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /auth/\n"
        f"Sitemap: {PUBLIC_URL}/sitemap.xml\n"
    )
    return PlainTextResponse(body)


@app.get("/blog/{slug}", response_class=HTMLResponse)
def article_page(request: Request, slug: str, comment_status: str = "") -> HTMLResponse:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM articles WHERE slug=%s AND {LIVE_SQL}",
            (slug,),
        )
        article = cur.fetchone()
        if article is None:
            return render(request, "not_found.html", status_code=404)
        cur.execute(
            "SELECT user_name, body, created_at FROM comments "
            "WHERE article_id=%s AND status='approved' ORDER BY created_at",
            (article["id"],),
        )
        comments = cur.fetchall()
        cur.execute(
            "SELECT id, slug, title, cover_url, published_at FROM articles "
            f"WHERE {LIVE_SQL} AND id<>%s "
            "ORDER BY published_at DESC, created_at DESC LIMIT 3",
            (article["id"],),
        )
        related = cur.fetchall()
    notice = {
        "pending": "Comentario recibido; quedará visible tras moderación.",
        "ok": "Comentario publicado.",
    }.get(comment_status, "")
    clean_body = sanitize_html(article["body_html"])
    return render(
        request,
        "article.html",
        article=article,
        body_html=clean_body,
        faq_json=faq_schema_json(clean_body),
        comments=comments,
        related=related,
        notice=notice,
        canonical=f"{PUBLIC_URL}/blog/{quote(article['slug'])}",
        share_url=f"{PUBLIC_URL}/blog/{quote(article['slug'])}",
        share=share_targets(
            f"{PUBLIC_URL}/blog/{quote(article['slug'])}",
            article["title"],
        ),
        reading_minutes=reading_minutes(article["body_html"]),
        published_rfc822=rss_date(article["published_at"]),
        description=article["summary"] or SITE_DESCRIPTION,
        og_type="article",
        og_image=(
            f"{PUBLIC_URL}{article['cover_url']}"
            if str(article["cover_url"] or "").startswith("/")
            else article["cover_url"]
        ),
    )


def _is_osap_handoff_origin(request: Request) -> bool:
    """Allow session handoff only from the configured public OSAP origin."""
    origin = request.headers.get("origin", "").strip()
    try:
        configured = urlparse(OSAP_URL)
        supplied = urlparse(origin)
        supplied_hostname = supplied.hostname
        configured_hostname = configured.hostname
        supplied_port = supplied.port
        configured_port = configured.port
    except ValueError:
        return False
    if (
        not origin
        or supplied.scheme not in {"http", "https"}
        or not supplied_hostname
        or supplied.username
        or supplied.password
        or supplied.path not in {"", "/"}
        or supplied.query
        or supplied.fragment
        or configured.scheme not in {"http", "https"}
        or not configured_hostname
        or configured.username
        or configured.password
    ):
        return False
    supplied_port = supplied_port or (443 if supplied.scheme == "https" else 80)
    configured_port = configured_port or (443 if configured.scheme == "https" else 80)
    return (
        supplied.scheme.lower() == configured.scheme.lower()
        and supplied.hostname.lower() == configured.hostname.lower()
        and supplied_port == configured_port
    )


@app.post("/auth/session")
def auth_session(
    request: Request,
    access_token: str = Form(default=""),
    refresh_token: str = Form(default=""),
    next: str = Form(default="/admin"),
) -> RedirectResponse:
    """Accept the OSAP session handoff in a POST body, never in a URL."""
    if not _is_osap_handoff_origin(request):
        raise HTTPException(status_code=403, detail="Origen de handoff no autorizado")
    target = _safe_local_redirect(next, "/admin")
    user = public_user(access_token) if access_token else None
    if access_token and user:
        response = RedirectResponse(target, status_code=303)
        set_cookie(response, request, access_token)
        # No conservar el refresh de OSAP: lo rota OSAP y compartirlo rompe
        # ambas sesiones. El blog vuelve a pedir handoff cuando caduque.
        response.delete_cookie(REFRESH_COOKIE, path="/")
        set_session(response, user)
        return response
    candidate = refresh_tokens(
        refresh_token
        or request.cookies.get(REFRESH_COOKIE, "")
        or getattr(request.state, "blog_refresh", "")
    )
    if candidate:
        user = public_user(str(candidate["access_token"]))
        if user:
            response = RedirectResponse(target, status_code=303)
            set_cookie(response, request, str(candidate["access_token"]))
            response.delete_cookie(REFRESH_COOKIE, path="/")
            set_session(response, user)
            return response
    if access_token:
        return RedirectResponse("/?session=error", status_code=303)
    return RedirectResponse("/login", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = "", next: str = "/admin") -> HTMLResponse:
    target = _safe_local_redirect(next, "/admin")
    return render(
        request,
        "login.html",
        error=error,
        email="",
        next_path=target,
        canonical=f"{PUBLIC_URL}/login",
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/admin"),
) -> HTMLResponse:
    target = _safe_local_redirect(next, "/admin")
    email = email.strip()

    def failure(code: str, status_code: int) -> HTMLResponse:
        return render(
            request,
            "login.html",
            error=code,
            email=email,
            next_path=target,
            canonical=f"{PUBLIC_URL}/login",
            status_code=status_code,
        )

    forwarded = request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else ""
    )
    headers = {"X-Forwarded-For": forwarded, "X-Real-IP": forwarded} if forwarded else {}
    try:
        response = httpx.post(
            f"{AUTH_BASE}/auth/login",
            json={"email": email, "password": password},
            headers=headers,
            timeout=8.0,
        )
    except httpx.HTTPError:
        return failure("auth", 502)
    if response.status_code == 429:
        return failure("rate", 429)
    if response.status_code in {400, 401, 403}:
        return failure("credentials", 401)
    if response.status_code != 200:
        return failure("account", 403)
    try:
        data = response.json()
    except ValueError:
        return failure("auth", 502)
    access_token = str(data.get("access_token") or "")
    refresh_token = str(data.get("refresh_token") or "")
    if not access_token or not refresh_token:
        return failure("account", 403)
    user = public_user(access_token)
    if not user:
        return failure("auth", 502)
    result = RedirectResponse(target, status_code=303)
    set_cookie(result, request, access_token, refresh_token)
    set_session(result, user)
    return result


@app.get("/logout")
def logout(request: Request, next: str = "/") -> RedirectResponse:
    target = _safe_logout_redirect(next, "/")
    response = RedirectResponse(target, status_code=303)
    response.delete_cookie(COOKIE, path="/")
    response.delete_cookie(REFRESH_COOKIE, path="/")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.post("/comments")
def create_comment(
    request: Request,
    article_id: str = Form(...),
    body: str = Form(...),
    slug: str = Form(""),
) -> RedirectResponse:
    user = current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    body = re.sub(r"\s+", " ", body).strip()[:4000]
    if body:
        status = "pending" if COMMENT_MODERATION else "approved"
        with db() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO comments (id, article_id, user_id, user_name, body, status, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    str(uuid.uuid4()),
                    article_id,
                    str(user["user_id"]),
                    str(user.get("name") or user.get("email") or "OSAP"),
                    body,
                    status,
                    utcnow(),
                ),
            )
            conn.commit()
    return RedirectResponse(
        f"/blog/{quote(slug)}?comment_status={'pending' if COMMENT_MODERATION else 'ok'}",
        status_code=303,
    )


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request) -> HTMLResponse:
    user = current_user(request)
    if not user:
        return _login_redirect("/admin")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM articles ORDER BY updated_at DESC")
        articles = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status='draft'), 0) AS drafts, "
            "COALESCE(SUM(status='published' AND (published_at IS NULL OR published_at <= UTC_TIMESTAMP())), 0) AS live, "
            "COALESCE(SUM(status='published' AND published_at > UTC_TIMESTAMP()), 0) AS scheduled "
            "FROM articles"
        )
        stats = dict(cur.fetchone())
        cur.execute(
            "SELECT COUNT(*) AS total FROM comments WHERE status='pending'"
        )
        stats["pending_comments"] = int(cur.fetchone()["total"])
        cur.execute(
            "SELECT c.*, a.title, a.slug FROM comments c JOIN articles a ON a.id=c.article_id "
            "WHERE c.status='pending' ORDER BY c.created_at DESC LIMIT 20"
        )
        comments = cur.fetchall()
    return render(
        request,
        "admin.html",
        articles=articles,
        comments=comments,
        stats=stats,
        now=utcnow(),
    )


@app.get("/admin/comments", response_class=HTMLResponse)
def admin_comments(request: Request, status: str = "all") -> HTMLResponse:
    user = current_user(request)
    if not user:
        return _login_redirect("/admin/comments")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    selected = status if status in {"pending", "approved", "rejected"} else "all"
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) AS total FROM comments GROUP BY status")
        counts = {"pending": 0, "approved": 0, "rejected": 0}
        for row in cur.fetchall():
            counts[str(row["status"])] = int(row["total"])
        where = "" if selected == "all" else "WHERE c.status=%s"
        params: list[Any] = [] if selected == "all" else [selected]
        cur.execute(
            "SELECT c.*, a.title, a.slug FROM comments c "
            "JOIN articles a ON a.id=c.article_id "
            f"{where} ORDER BY c.created_at DESC LIMIT 200",
            params,
        )
        comments = cur.fetchall()
    return render(
        request,
        "comments.html",
        comments=comments,
        counts=counts,
        selected=selected,
        total_comments=sum(counts.values()),
    )


@app.post("/admin/{article_id}/delete")
def delete_article(request: Request, article_id: str) -> RedirectResponse:
    user = current_user(request)
    if not user:
        return _login_redirect("/admin")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    with db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM articles WHERE id=%s", (article_id,))
        conn.commit()
    return RedirectResponse("/admin", status_code=303)


@app.get("/admin/new", response_class=HTMLResponse)
def new_article(request: Request) -> HTMLResponse:
    user = current_user(request)
    if not user:
        return _login_redirect("/admin/new")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    return render(
        request,
        "edit.html",
        article=None,
        body_html="",
        editing=False,
        publish_at_value="",
        blog_tz_label=str(BLOG_TZ),
        now=utcnow(),
    )


@app.get("/admin/{article_id}/edit", response_class=HTMLResponse)
def edit_article(request: Request, article_id: str) -> HTMLResponse:
    user = current_user(request)
    if not user:
        return _login_redirect(f"/admin/{article_id}/edit")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM articles WHERE id=%s", (article_id,))
        article = cur.fetchone()
    if article is None:
        return render(request, "not_found.html", status_code=404)
    return render(
        request,
        "edit.html",
        article=article,
        body_html=sanitize_html(article["body_html"]),
        editing=True,
        publish_at_value=local_input(article["published_at"]),
        blog_tz_label=str(BLOG_TZ),
        now=utcnow(),
    )


def save_article(
    request: Request,
    article_id: str | None,
    title: str,
    summary: str,
    body: str,
    cover_url: str,
    mode: str,
    publish_at_raw: str,
) -> RedirectResponse:
    user = current_user(request)
    if not user:
        return _login_redirect("/admin")
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    title = title.strip()
    if not title:
        return RedirectResponse("/admin", status_code=303)
    raw_body_len = len(body)
    body = materialize_inline_images(body, str(user["user_id"]))
    clean_body = sanitize_html(body)
    LOGGER.info(
        "save article id=%s title_len=%d body_len=%d clean_len=%d",
        article_id or "new",
        len(title),
        raw_body_len,
        len(clean_body),
    )
    if not re.sub(r"<[^>]+>", "", clean_body).strip() and "<img" not in clean_body:
        target = f"/admin/{article_id}/edit?error=empty" if article_id else "/admin/new?error=empty"
        return RedirectResponse(target, status_code=303)
    now = utcnow()
    scheduled_at = parse_publish_at(publish_at_raw)
    if mode not in {"0", "1", "schedule"}:
        mode = "0"
    if mode == "schedule":
        error = ""
        if scheduled_at is None:
            error = "schedule"
        elif scheduled_at <= now:
            error = "schedule-past"
        if error:
            target = (
                f"/admin/{article_id}/edit?error={error}"
                if article_id
                else f"/admin/new?error={error}"
            )
            return RedirectResponse(target, status_code=303)
    resolved_mode = {"0": "draft", "1": "publish", "schedule": "schedule"}[mode]
    with db() as conn, conn.cursor() as cur:
        if article_id:
            cur.execute(
                "SELECT id, body_html, published_at FROM articles WHERE id=%s", (article_id,)
            )
            current = cur.fetchone()
            if current is None:
                return RedirectResponse("/admin", status_code=303)
            cur.execute(
                "INSERT INTO article_revisions (id, article_id, body_html, author_id, created_at) "
                "VALUES (%s,%s,%s,%s,%s)",
                (str(uuid.uuid4()), article_id, current["body_html"], str(user["user_id"]), now),
            )
            status, published_at = resolve_publication(
                resolved_mode, current["published_at"], scheduled_at, now
            )
            cur.execute(
                "UPDATE articles SET title=%s, summary=%s, body_html=%s, cover_url=%s, "
                "status=%s, published_at=%s, updated_at=%s WHERE id=%s",
                (
                    title,
                    summary.strip() or None,
                    clean_body,
                    cover_url.strip() or None,
                    status,
                    published_at,
                    now,
                    article_id,
                ),
            )
        else:
            article_id = str(uuid.uuid4())
            status, published_at = resolve_publication(
                resolved_mode, None, scheduled_at, now
            )
            cur.execute(
                "INSERT INTO articles (id, slug, title, summary, body_html, cover_url, status, "
                "author_id, author_name, published_at, created_at, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    article_id,
                    unique_slug(title),
                    title,
                    summary.strip() or None,
                    clean_body,
                    cover_url.strip() or None,
                    status,
                    str(user["user_id"]),
                    str(user.get("name") or user.get("email") or "OSAP"),
                    published_at,
                    now,
                    now,
                ),
            )
        conn.commit()
    return RedirectResponse(f"/admin/{article_id}/edit?saved=1", status_code=303)


@app.post("/admin/new")
def create_article(
    request: Request,
    title: str = Form(...),
    summary: str = Form(""),
    body: str = Form(""),
    cover_url: str = Form(""),
    publish: str = Form("0"),
    publish_at: str = Form(""),
) -> RedirectResponse:
    return save_article(request, None, title, summary, body, cover_url, publish, publish_at)


@app.post("/admin/{article_id}/edit")
def update_article(
    request: Request,
    article_id: str,
    title: str = Form(...),
    summary: str = Form(""),
    body: str = Form(""),
    cover_url: str = Form(""),
    publish: str = Form("0"),
    publish_at: str = Form(""),
) -> RedirectResponse:
    return save_article(
        request, article_id, title, summary, body, cover_url, publish, publish_at
    )


@app.get("/admin/media")
def list_media(request: Request) -> JSONResponse:
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "Sesión requerida"}, status_code=401)
    if not can_edit(user):
        return JSONResponse({"error": "No autorizado"}, status_code=403)
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, filename, content_type, created_at FROM media "
            "WHERE content_type LIKE 'image/%' "
            "AND (uploaded_by=%s OR uploaded_by='legacy') "
            "ORDER BY created_at DESC LIMIT 100",
            (str(user["user_id"]),),
        )
        rows = cur.fetchall()
    return JSONResponse(
        {
            "items": [
                {
                    "id": row["id"],
                    "name": row["filename"],
                    "url": f"/media/{row['id']}",
                    "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                }
                for row in rows
            ]
        }
    )


@app.post("/admin/upload")
def upload_media(
    request: Request, image: UploadFile = File(...)  # noqa: B008
) -> JSONResponse:
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "Sesión requerida"}, status_code=401)
    if not can_edit(user):
        return JSONResponse({"error": "No autorizado"}, status_code=403)
    content_type = image.content_type or ""
    if not content_type.startswith("image/"):
        return JSONResponse({"error": "El archivo no es una imagen"}, status_code=400)
    data = image.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return JSONResponse({"error": "Imagen demasiado grande"}, status_code=413)
    try:
        optimized, output_type = optimize_image(data)
    except ImageProcessingError:
        return JSONResponse({"error": "No se pudo procesar la imagen"}, status_code=400)
    extension = ".gif" if output_type == "image/gif" else ".webp"
    media_id = str(uuid.uuid4())
    path = MEDIA_ROOT / f"{media_id}{extension}"
    path.write_bytes(optimized)
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO media (id, filename, content_type, path, uploaded_by, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (
                media_id,
                image.filename or path.name,
                output_type,
                path.name,
                str(user["user_id"]),
                utcnow(),
            ),
        )
        conn.commit()
    return JSONResponse({"url": f"/media/{media_id}", "id": media_id})


@app.get("/media/{media_id}")
def media(media_id: str) -> FileResponse:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT path, content_type FROM media WHERE id=%s", (media_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404)
    path = MEDIA_ROOT / row["path"]
    if not path.exists():
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type=row["content_type"])


@app.post("/admin/comments/{comment_id}/{decision}")
def moderate_comment(
    request: Request,
    comment_id: str,
    decision: str,
    next: str = Form("/admin"),
) -> RedirectResponse:
    user = current_user(request)
    target = _safe_local_redirect(next, "/admin")
    if not user:
        return _login_redirect(target)
    if not can_edit(user) or decision not in {"approved", "rejected"}:
        return RedirectResponse(target, status_code=303)
    with db() as conn, conn.cursor() as cur:
        cur.execute("UPDATE comments SET status=%s WHERE id=%s", (decision, comment_id))
        conn.commit()
    return RedirectResponse(target, status_code=303)


@app.post("/admin/comments/{comment_id}/delete")
def delete_comment(
    request: Request,
    comment_id: str,
    next: str = Form("/admin/comments"),
) -> RedirectResponse:
    user = current_user(request)
    target = _safe_local_redirect(next, "/admin/comments")
    if not user:
        return _login_redirect(target)
    if not can_edit(user):
        return render(request, "forbidden.html", status_code=403)
    with db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM comments WHERE id=%s", (comment_id,))
        conn.commit()
    return RedirectResponse(target, status_code=303)














