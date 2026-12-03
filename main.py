from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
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

@asynccontextmanager
async def lifespan(app):
    queue.start()
    yield
    queue.stop()


app = FastAPI(title="Listener", lifespan=lifespan)

app.include_router(files_router)
app.include_router(settings_router)
app.include_router(webdav_router)
app.include_router(library_router)
app.include_router(archive_router)
app.include_router(listening_router)
app.include_router(jobs_router)

app.mount("/static", StaticFiles(directory="frontend"), name="static")

Path("data/uploads").mkdir(parents=True, exist_ok=True)
Path("data/cache").mkdir(parents=True, exist_ok=True)
Path("data/archive").mkdir(parents=True, exist_ok=True)

# Bust stale mobile CSS/JS after every code update without touching user data.
_assets = ["style.css", "library-ui.js", "jobs-ui.js", "normal-progress.js", "intensive.js", "player.js"]
_asset_version = hashlib.sha256(b"".join((Path("frontend") / name).read_bytes() for name in _assets)).hexdigest()[:12]


@app.get("/")
def index():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    for name in _assets:
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={_asset_version}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
