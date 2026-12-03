"""Read-only fallback for caches misplaced by the old NAS archive restore.

Only use a legacy basename if exactly one library entry owns it, so different
NAS accounts or remote directories cannot silently use another file's words.
"""
import json
from pathlib import Path


def legacy_cache(root: Path, library_path: Path, nas_idx: int, remote_path: str) -> Path | None:
    candidate = root / (Path(remote_path).stem + ".json")
    if not candidate.is_file() or not library_path.is_file():
        return None
    entries = json.loads(library_path.read_text(encoding="utf-8"))
    owners = {(e["nas_idx"], e["path"]) for e in entries
              if e["type"] == "nas" and Path(e["path"]).stem == Path(remote_path).stem}
    if owners == {(nas_idx, remote_path)}:
        return candidate
    return None