"""Jimaku Studio: a same-origin local file workspace."""
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .routers.studio import router

HERE = Path(__file__).resolve().parent
app = FastAPI(title="Jimaku Studio", version="3.0.0")
app.include_router(router)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _loopback(host):
    if host in {"localhost", "testclient", "testserver"}:
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


@app.middleware("http")
async def same_origin(request: Request, call_next):
    # Loopback binding alone does not stop cross-site multipart form submissions.
    authority = request.headers.get("host", "").lower()
    try:
        host = urlsplit("//" + authority).hostname or ""
        lan = not _loopback(settings.host) and not _loopback(host) and bool(host) and ip_address(host).is_private
        origin = request.headers.get("origin")
        valid = (bool(host) and (_loopback(host) or lan)
                 and ("@" not in authority and "/" not in authority and "\\" not in authority)
                 and (not origin or origin.lower() == f"{request.url.scheme}://{authority}")
                 and request.headers.get("sec-fetch-site") not in {"cross-site", "same-site"})
    except ValueError:
        valid = False
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not settings.allow_remote_writes:
        if not request.client or not _loopback(request.client.host):
            return JSONResponse({"detail": "이 컴퓨터에서만 작업을 시작할 수 있습니다."}, status_code=403)
    if not valid:
        return JSONResponse({"detail": "다른 출처의 요청은 허용하지 않습니다."}, status_code=403)
    response = await call_next(request)
    response.headers.update({
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
    })
    return response


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/video")


@app.get("/video", include_in_schema=False)
def studio():
    return FileResponse(HERE / "templates/video_dashboard.html")


@app.get("/api/health")
def health():
    return {"status": "ok", "version": app.version}
