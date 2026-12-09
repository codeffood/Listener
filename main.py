from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from pathlib import Path
import hashlib
from contextlib import asynccontextmanager

from api.files import router as files_router
from api.settings import router as settings_router
from api.webdav import router as webdav_router
from api.library import router as library_router
from api.archive import router as archive_router
from api.listening import router as listening_router
from api.jobs import router as jobs_router, queue
from api.segments import router as segments_router
from api.ai_review import router as ai_router
from api.compute import router as compute_router,cleanup_expired
from api.execution import router as execution_router
from api.translation import router as translation_router

@asynccontextmanager
async def lifespan(app):
    queue.start()
    import asyncio
    async def cleanup():
        while True:
            try:await asyncio.to_thread(cleanup_expired)
            except Exception:pass
            await asyncio.sleep(300)
    task=asyncio.create_task(cleanup())
    try:
        yield
    finally:
        task.cancel()
        from contextlib import suppress
        with suppress(asyncio.CancelledError):
            await task
        queue.stop()


app = FastAPI(title="Listener", lifespan=lifespan)


@app.middleware('http')
async def ai_response_safety(request, call_next):
    if request.url.path.startswith('/api/ai/'):
        # Do not cache key status, configuration or transcript previews. Reject
        # cross-site browser mutations; this is not a replacement for login/TLS.
        from urllib.parse import urlsplit
        origin = request.headers.get('origin')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ('http', 'https') or parsed.netloc != request.headers.get('host'):
                return JSONResponse(status_code=403, content={'detail': '拒绝跨站 AI 操作'}, headers={'Cache-Control': 'no-store'})
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response
    if request.url.path.startswith(('/api/execution/','/api/compute/')):
        from urllib.parse import urlsplit
        origin=request.headers.get('origin')
        if request.method not in ('GET','HEAD','OPTIONS') and origin and (urlsplit(origin).scheme not in ('http','https') or urlsplit(origin).netloc!=request.headers.get('host')):
            return JSONResponse(status_code=403,content={'detail':'拒绝跨站计算配置或任务写入'})
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        return response
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Pydantic normally echoes rejected input, including a submitted API key.
    if request.url.path.startswith('/api/ai/'):
        return JSONResponse(status_code=422, content={'detail': 'AI 请求字段或格式不合法，未处理'})
    from fastapi.exception_handlers import request_validation_exception_handler
    return await request_validation_exception_handler(request, exc)

app.include_router(files_router)
app.include_router(settings_router)
app.include_router(webdav_router)
app.include_router(library_router)
app.include_router(archive_router)
app.include_router(listening_router)
app.include_router(jobs_router)
app.include_router(segments_router)
app.include_router(ai_router)
app.include_router(compute_router)
app.include_router(execution_router)
app.include_router(translation_router)

app.mount("/static", StaticFiles(directory="frontend"), name="static")

Path("data/uploads").mkdir(parents=True, exist_ok=True)
Path("data/cache").mkdir(parents=True, exist_ok=True)
Path("data/archive").mkdir(parents=True, exist_ok=True)

# Bust stale mobile CSS/JS after every code update without touching user data.
_assets = ["style.css", "library-ui.js", "jobs-ui.js", "execution-ui.js", "normal-progress.js", "intensive.js", "text-editor.js", "ai-review.js", "translation-ui.js", "player.js"]
_asset_version = hashlib.sha256(b"".join((Path("frontend") / name).read_bytes() for name in _assets)).hexdigest()[:12]


@app.get("/")
def index():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    for name in _assets:
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={_asset_version}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
