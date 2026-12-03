import json
from pathlib import Path
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from core.storage import LIBRARY_LOCK, write_json
from core.nas_cache import legacy_cache

router = APIRouter(prefix="/api/library", tags=["library"])

LIBRARY_PATH = Path("data/library.json")
FOLDERS_PATH = Path("data/library-folders.json")
UPLOAD_DIR = Path("data/uploads")
NAS_CACHE_DIR = Path("data/cache/nas")
ARCHIVE_DIR = Path("data/archive")


def _nas_cache_path(nas_idx: int, remote_path: str) -> Path:
    stem = Path(remote_path).stem
    return NAS_CACHE_DIR / str(nas_idx) / f"{stem}.json"


def _local_cache_path(name: str) -> Path:
    return UPLOAD_DIR / (Path(name).stem + ".json")


def _load() -> list:
    if LIBRARY_PATH.exists():
        with open(LIBRARY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def _save(entries: list):
    write_json(LIBRARY_PATH, entries)


def _enrich(entry: dict) -> dict:
    """Add live transcribed status without storing it."""
    e = dict(entry)
    if e["type"] == "nas":
        if e.get("archived"):
            cache_name = e.get("archive_cache_name", "")
            folder = e.get("archive_folder", "")
            e["transcribed"] = bool(cache_name and (ARCHIVE_DIR / folder / cache_name).exists())
        else:
            e["transcribed"] = (_nas_cache_path(e["nas_idx"], e["path"]).exists()
                                or legacy_cache(NAS_CACHE_DIR, LIBRARY_PATH, e["nas_idx"], e["path"]) is not None)
    else:
        if e.get("archived"):
            folder = e.get("archive_folder", "")
            audio = ARCHIVE_DIR / folder / e["name"]
            cache = ARCHIVE_DIR / folder / (Path(e["name"]).stem + ".json")
        else:
            audio = UPLOAD_DIR / e["name"]
            cache = _local_cache_path(e["name"])
        e["exists"] = audio.exists()
        e["transcribed"] = cache.exists()
        if audio.exists():
            e["size"] = audio.stat().st_size
    return e


def sync_local_files():
    """Add any local uploads not yet in library, remove entries whose file is gone."""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    entries = _load()
    # Only consider non-archived local entries for sync
    local_names = {e["name"] for e in entries if e["type"] == "local" and not e.get("archived")}

    # Add new local files
    changed = False
    for f in UPLOAD_DIR.iterdir():
        if f.suffix.lower() in (".mp3", ".wav", ".m4a", ".mp4", ".flac", ".ogg", ".aac", ".mkv", ".avi", ".mov", ".webm"):
            if f.name not in local_names:
                entries.append({"type": "local", "name": f.name, "size": f.stat().st_size})
                changed = True

    if changed:
        _save(entries)
    return entries


@router.get("")
def get_library():
    with LIBRARY_LOCK:
        entries = sync_local_files()
        return [_enrich(e) for e in entries]


def _folder_path(value: str, allow_root: bool = False) -> str:
    path = value.strip()
    if not path and allow_root:
        return ""
    if (not path or len(path) > 240 or "\\" in path
            or any(part in ("", ".", "..") or part != part.strip() for part in path.split("/"))
            or any(ord(char) < 32 for char in path)):
        raise HTTPException(400, "文件夹路径不合法，请使用如 BBC/2026 的相对路径")
    return path


def _folder_list() -> list:
    saved = json.loads(FOLDERS_PATH.read_text(encoding="utf-8")) if FOLDERS_PATH.exists() else []
    folders = set(saved)
    # Preserve legacy metadata even if folder definitions were not saved yet.
    for entry in _load():
        if entry.get("library_folder"):
            folders.add(entry["library_folder"])
    for folder in list(folders):
        parts = folder.split("/")
        folders.update("/".join(parts[:i]) for i in range(1, len(parts)))
    return sorted(folders)


@router.get("/folders")
def list_library_folders():
    with LIBRARY_LOCK:
        return _folder_list()


class FolderRequest(BaseModel):
    path: str


@router.post("/folders")
def create_library_folder(req: FolderRequest):
    path = _folder_path(req.path)
    with LIBRARY_LOCK:
        folders = set(_folder_list())
        if path in folders:
            raise HTTPException(409, "文件夹已存在")
        parts = path.split("/")
        folders.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
        write_json(FOLDERS_PATH, sorted(folders))
    return {"status": "created", "path": path}


class RenameFolderRequest(BaseModel):
    path: str
    destination: str


@router.patch("/folders")
def rename_library_folder(req: RenameFolderRequest):
    path, destination = _folder_path(req.path), _folder_path(req.destination)
    if destination == path or destination.startswith(path + "/"):
        raise HTTPException(400, "不能把文件夹移动到自身或子文件夹中")
    with LIBRARY_LOCK:
        folders = _folder_list()
        if path not in folders:
            raise HTTPException(404, "文件夹不存在")
        affected = {f for f in folders if f == path or f.startswith(path + "/")}
        replacements = {f: destination + f[len(path):] for f in affected}
        if set(replacements.values()) & (set(folders) - affected):
            raise HTTPException(409, "目标文件夹已存在")
        entries = _load()
        for entry in entries:
            if entry.get("library_folder") in replacements:
                entry["library_folder"] = replacements[entry["library_folder"]]
        updated = set(folders) - affected | set(replacements.values())
        parts = destination.split("/")
        updated.update("/".join(parts[:i]) for i in range(1, len(parts)))
        # Save definitions first; if the next write fails the old folder remains
        # discoverable through entry metadata, rather than losing memberships.
        write_json(FOLDERS_PATH, sorted(updated))
        _save(entries)
    return {"status": "renamed", "path": destination}


@router.delete("/folders")
def delete_library_folder(req: FolderRequest):
    path = _folder_path(req.path)
    with LIBRARY_LOCK:
        folders = _folder_list()
        if path not in folders:
            raise HTTPException(404, "文件夹不存在")
        affected = {f for f in folders if f == path or f.startswith(path + "/")}
        destination = ""
        entries = _load()
        for entry in entries:
            if entry.get("library_folder") in affected:
                entry["library_folder"] = destination
        _save(entries)
        write_json(FOLDERS_PATH, sorted(set(folders) - affected))
    return {"status": "deleted", "files_returned_to": destination}


class EntryIdentity(BaseModel):
    type: str
    name: str = ""
    path: str = ""
    nas_idx: int = -1


class MoveEntriesRequest(BaseModel):
    folder: str = ""
    entries: list[EntryIdentity] = Field(min_length=1, max_length=500)


@router.post("/move")
def move_library_entries(req: MoveEntriesRequest):
    folder = _folder_path(req.folder, allow_root=True)
    with LIBRARY_LOCK:
        if folder and folder not in _folder_list():
            raise HTTPException(404, "目标文件夹不存在")
        entries = _load()
        matches = []
        for identity in req.entries:
            entry = next((e for e in entries if not e.get("archived") and (
                identity.type == "local" and e["type"] == "local" and e["name"] == identity.name
                or identity.type == "nas" and e["type"] == "nas" and e["path"] == identity.path
                and e["nas_idx"] == identity.nas_idx)), None)
            if entry is None:
                raise HTTPException(404, "文件已被移除或归档，请刷新列表")
            matches.append(entry)
        for entry in matches:
            entry["library_folder"] = folder
        _save(entries)
    return {"status": "moved", "count": len(matches)}


class NasEntry(BaseModel):
    nas_idx: int
    nas_name: str
    path: str
    name: str


@router.post("/nas")
def add_nas_entry(entry: NasEntry):
    with LIBRARY_LOCK:
        return _add_nas_entry(entry)


def _add_nas_entry(entry: NasEntry):
    entries = _load()
    # Update if path already exists, otherwise append
    for e in entries:
        if e["type"] == "nas" and e["path"] == entry.path and e["nas_idx"] == entry.nas_idx:
            e["nas_idx"] = entry.nas_idx
            e["nas_name"] = entry.nas_name
            e["name"] = entry.name
            _save(entries)
            return {"status": "updated"}
    entries.append({
        "type": "nas",
        "name": entry.name,
        "nas_idx": entry.nas_idx,
        "nas_name": entry.nas_name,
        "path": entry.path,
    })
    _save(entries)
    return {"status": "added"}


class RemoveRequest(BaseModel):
    path: str = ""
    name: str = ""
    nas_idx: int = -1


@router.delete("/entry")
def remove_entry(req: RemoveRequest):
    from api.jobs import ensure_idle
    if req.name:
        ensure_idle({'type': 'local', 'name': req.name})
    elif req.path:
        for entry in _load():
            if entry['type'] == 'nas' and entry['path'] == req.path and (req.nas_idx < 0 or entry['nas_idx'] == req.nas_idx):
                ensure_idle(entry)
    with LIBRARY_LOCK:
        return _remove_entry(req)


def _remove_entry(req: RemoveRequest):
    entries = _load()
    if req.path:
        entries = [e for e in entries if not (e["type"] == "nas" and e["path"] == req.path
                   and (req.nas_idx < 0 or e["nas_idx"] == req.nas_idx))]
    elif req.name:
        entries = [e for e in entries if not (e["type"] == "local" and e["name"] == req.name)]
    _save(entries)
    return {"status": "removed"}
