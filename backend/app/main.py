import logging
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .db import create_all, get_db, File
from .seed import seed_admin
from .core.config import community_name
from .routers import auth, dms, email, families, files, invites, messages, notifications, push
from .summary import summary_scheduler
from .routers.upload_utils import (
    UPLOAD_DIR,
    BROKEN_IMAGE_SVG,
    content_type_for,
)
from .ws import hub, ws_endpoint

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("chat")

def _resolve_frontend_dir() -> Path:
    env = os.environ.get("FRONTEND_DIR")
    if env:
        return Path(env)
    # Docker image layout
    docker_dir = Path(__file__).resolve().parent.parent / "frontend_dist"
    if docker_dir.exists():
        return docker_dir
    # Local dev layout
    return Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


FRONTEND_DIR = _resolve_frontend_dir()


@asynccontextmanager
async def lifespan(app: FastAPI):
    seed_admin()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    await hub.start()
    summary_task = asyncio.create_task(summary_scheduler())
    logger.info("Server ready")
    yield
    summary_task.cancel()
    await hub.stop()


app = FastAPI(title="Community Chat", version="1.0.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/config")
async def public_config():
    """Public app metadata the SPA needs at runtime (no auth) — so branding
    changes with the COMMUNITY_NAME env var instead of a frontend rebuild."""
    return {"community_name": community_name()}


app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(invites.router, prefix="/api/invites", tags=["invites"])
app.include_router(families.router, prefix="/api/families", tags=["families"])
app.include_router(messages.router, prefix="/api/messages", tags=["messages"])
app.include_router(dms.router, prefix="/api/dms", tags=["dms"])
app.include_router(files.router, prefix="/api/files", tags=["files"])
app.include_router(push.router, prefix="/api/push", tags=["push"])
app.include_router(email.router, prefix="/api/email", tags=["email"])
app.include_router(notifications.router, prefix="/api/notifications", tags=["notifications"])


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str = ""):
    await ws_endpoint(ws, token)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/brand/undraw-family.png")
async def brand_image():
    """The brand illustration the email mastheads reference by URL. Public
    (recipients are not logged in) and cacheable — the file only changes on
    deploy. Mirrors /uploads' missing-file policy so no broken-image icon is
    ever rendered."""
    from .routers.email import BRAND_IMAGE

    if not BRAND_IMAGE.exists():
        return _broken_image_response()
    return FileResponse(
        BRAND_IMAGE,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _broken_image_response() -> Response:
    """Placeholder served (200) when a requested upload no longer exists.

    Returning 200 keeps the WAF from counting the hit as a 404 and spares the
    browser its default broken-image icon. Callers can detect the case via the
    X-File-Missing header if they ever need to.
    """
    return Response(
        content=BROKEN_IMAGE_SVG,
        status_code=200,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "X-File-Missing": "true",
        },
    )


@app.get("/uploads/{filename}")
async def serve_upload(
    filename: str,
    db=Depends(get_db),
):
    """Image/file proxy for stored uploads.

    If the file still exists on disk, it is served with the correct
    Content-Type and a long immutable cache (upload names are content-hashed
    and never reused). If the file is gone (deleted from the gallery,
    orphaned, or a path-traversal attempt), a 200 placeholder image is
    returned instead of a 404 so the WAF and the browser never see a
    missing-resource error.
    """
    upload_root = UPLOAD_DIR.resolve()
    path = (UPLOAD_DIR / filename).resolve()
    # Path-traversal guard: the resolved path must stay inside UPLOAD_DIR.
    if upload_root not in path.parents or not path.is_file():
        return _broken_image_response()

    # Prefer the authoritative content_type from the DB record (when present),
    # otherwise infer from the extension.
    record = db.execute(
        select(File.content_type).where(File.storage_name == filename)
    ).scalar_one_or_none()
    ctype = content_type_for(filename, record)
    return FileResponse(
        path,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


class ImmutableFiles(StaticFiles):
    """StaticFiles that serves hashed build assets with a long, immutable
    cache. Vite emits content-hashed filenames (e.g. index-<hash>.js), so a
    URL never changes — safe to cache forever."""

    def file_response(self, *args, **kwargs) -> Response:  # type: ignore[override]
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


# Headers for the app shell (index.html). It must never be cached: it is the
# one file that references the hashed bundles, so serving a stale copy would
# pin the user to an old JS/CSS build. `no-cache` forces a revalidation.
_SHELL_CACHE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}

# The service worker and manifest must never be cached either: iOS caches the
# SW script aggressively, so a stale copy keeps running an old push handler
# long after a deploy. Treat them like the shell.
_NO_CACHE_FILES = {"index.html", "sw.js", "manifest.webmanifest"}


_BRAND_PLACEHOLDER = "__COMMUNITY_NAME__"


def _branded_response(path: Path, media_type: str) -> Response:
    """Serve a no-cache text file with the brand placeholder substituted."""
    text = path.read_text(encoding="utf-8").replace(_BRAND_PLACEHOLDER, community_name())
    return Response(content=text, media_type=media_type, headers=_SHELL_CACHE_HEADERS)


def _shell_response() -> Response:
    return _branded_response(FRONTEND_DIR / "index.html", "text/html; charset=utf-8")


if FRONTEND_DIR.exists():
    app.mount("/assets", ImmutableFiles(directory=FRONTEND_DIR / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):
        if full_path.startswith(("api/", "ws")):
            return JSONResponse({"error": "not found"}, status_code=404)
        index = FRONTEND_DIR / "index.html"
        if full_path:
            candidate = (FRONTEND_DIR / full_path).resolve()
            if FRONTEND_DIR.resolve() in candidate.parents and candidate.is_file():
                # Static files the SPA references directly (e.g. manifest,
                # icons) — cacheable, but not forever. The shell, service
                # worker, and manifest are excluded: a stale SW pins devices
                # to an old push handler (especially on iOS).
                if candidate.name == "manifest.webmanifest":
                    # The PWA manifest carries the installed-app name.
                    return _branded_response(candidate, "application/manifest+json")
                headers = (
                    _SHELL_CACHE_HEADERS
                    if candidate.name in _NO_CACHE_FILES
                    else {"Cache-Control": "public, max-age=3600"}
                )
                return FileResponse(candidate, headers=headers)
        return _shell_response()
