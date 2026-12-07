import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from main import app


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.uploads = self.root / "uploads"
        self.archive = self.root / "archive"
        self.cache = self.root / "cache/nas"
        self.library = self.root / "library.json"
        self.folders = self.root / "library-folders.json"
        for path in (self.uploads, self.archive, self.cache):
            path.mkdir(parents=True)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for module in ("api.library", "api.archive"):
            for key, path in {"UPLOAD_DIR": self.uploads, "ARCHIVE_DIR": self.archive,
                              "NAS_CACHE_DIR": self.cache, "LIBRARY_PATH": self.library}.items():
                self.stack.enter_context(patch(module + "." + key, path))
        self.stack.enter_context(patch("api.library.FOLDERS_PATH", self.folders))
        self.stack.enter_context(patch("api.webdav.NAS_CACHE_DIR", self.cache))
        self.stack.enter_context(patch("api.files.UPLOAD_DIR", self.uploads))
        self.stack.enter_context(patch("api.files.ARCHIVE_DIR", self.archive))
        self.entries = [
            {"type": "nas", "nas_idx": 0, "nas_name": "NAS", "path": "/one/lesson.mp3", "name": "lesson.mp3"},
            {"type": "local", "name": "local.wav"},
        ]
        (self.uploads / "local.wav").write_bytes(b"audio")
        (self.uploads / "local.json").write_text('[{"text":"Local complete sentence.","start":0,"end":3}]')
        (self.cache / "0").mkdir()
        (self.cache / "0/lesson.json").write_text('[{"text":"NAS complete sentence.","start":0,"end":3}]')
        self.save_entries()
        self.client = TestClient(app)

    def save_entries(self):
        self.library.write_text(json.dumps(self.entries), encoding="utf-8")

    def create(self, path):
        result = self.client.post("/api/library/folders", json={"path": path})
        self.assertEqual(result.status_code, 200, result.text)

    def move(self, folder, entries=None):
        return self.client.post("/api/library/move", json={"folder": folder, "entries": entries or self.entries})

    def test_create_nested_folders_and_no_audio_directories(self):
        self.create("BBC/2026/November")
        self.assertEqual(self.client.get("/api/library/folders").json(), ["BBC", "BBC/2026", "BBC/2026/November"])
        self.assertFalse((self.uploads / "BBC").exists())
        self.assertEqual(self.client.post("/api/library/folders", json={"path": "BBC"}).status_code, 409)

    def test_folder_validation(self):
        for path in ("../outside", "/absolute", "A//B", "A/../B", "A\\B", "A/ B"):
            self.assertEqual(self.client.post("/api/library/folders", json={"path": path}).status_code, 400, path)

    def test_move_only_changes_metadata_and_persists_after_reload(self):
        self.create("BBC/2026")
        contents = {p: p.read_bytes() for p in (self.uploads / "local.wav", self.uploads / "local.json", self.cache / "0/lesson.json")}
        self.assertEqual(self.move("BBC/2026").status_code, 200)
        entries = self.client.get("/api/library").json()
        self.assertTrue(all(e["library_folder"] == "BBC/2026" and e["transcribed"] for e in entries))
        self.assertTrue(all(p.read_bytes() == value for p, value in contents.items()))
        self.assertTrue(all(e["library_folder"] == "BBC/2026" for e in json.loads(self.library.read_text())))

    def test_move_batch_missing_entry_does_not_partially_update(self):
        self.create("A")
        result = self.move("A", [self.entries[0], {"type": "local", "name": "missing.wav"}])
        self.assertEqual(result.status_code, 404)
        self.assertNotIn("library_folder", json.loads(self.library.read_text())[0])

    def test_rename_descendants_and_delete_folder_never_delete_files(self):
        self.create("BBC/2026")
        self.move("BBC/2026")
        result = self.client.patch("/api/library/folders", json={"path": "BBC", "destination": "Learning/BBC"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.get("/api/library/folders").json(), ["Learning", "Learning/BBC", "Learning/BBC/2026"])
        self.assertTrue(all(e["library_folder"] == "Learning/BBC/2026" for e in json.loads(self.library.read_text())))
        result = self.client.request("DELETE", "/api/library/folders", json={"path": "Learning/BBC"})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(all(e["library_folder"] == "" for e in json.loads(self.library.read_text())))
        self.assertEqual(result.json()["files_returned_to"], "")
        self.assertTrue((self.uploads / "local.wav").exists())
        self.assertTrue((self.cache / "0/lesson.json").exists())

    def test_folder_cycle_and_destination_collision_rejected(self):
        self.create("A/B")
        self.create("C")
        for destination, status in (("A/B/A", 400), ("C", 409)):
            self.assertEqual(self.client.patch("/api/library/folders", json={"path": "A", "destination": destination}).status_code, status)

    def test_nas_archive_restore_preserves_cache_and_folder(self):
        self.create("Learning")
        self.move("Learning")
        original = (self.cache / "0/lesson.json").read_bytes()
        req = {"path": "/one/lesson.mp3", "nas_idx": 0}
        self.assertEqual(self.client.post("/api/archive/archive", json={**req, "folder": "Done"}).status_code, 200)
        self.assertFalse((self.cache / "0/lesson.json").exists())
        self.assertTrue(self.client.get("/api/archive/browse?path=Done").json()["files"][0]["transcribed"])
        self.assertEqual(self.client.post("/api/webdav/nas/transcribe/status", json=req).json()["status"], "done")
        self.assertEqual(self.client.post("/api/archive/restore", json=req).status_code, 200)
        self.assertEqual((self.cache / "0/lesson.json").read_bytes(), original)
        self.assertFalse((self.cache / "lesson.json").exists())
        entry = self.client.get("/api/library").json()[0]
        self.assertEqual(entry["library_folder"], "Learning")
        self.assertTrue(entry["transcribed"])

    def test_local_archive_restore_preserves_cache(self):
        original = (self.uploads / "local.json").read_bytes()
        self.assertEqual(self.client.post("/api/archive/archive", json={"name": "local.wav", "folder": "Done"}).status_code, 200)
        self.assertEqual(self.client.post("/api/archive/restore", json={"name": "local.wav"}).status_code, 200)
        self.assertEqual((self.uploads / "local.json").read_bytes(), original)

    def test_legacy_misplaced_cache_read_without_moving(self):
        original = (self.cache / "0/lesson.json").read_bytes()
        (self.cache / "0/lesson.json").replace(self.cache / "lesson.json")
        req = {"path": "/one/lesson.mp3", "nas_idx": 0}
        self.assertTrue(self.client.get("/api/library").json()[0]["transcribed"])
        result = self.client.post("/api/webdav/nas/transcribe/status", json=req).json()
        self.assertEqual(result["status"], "done")
        self.assertEqual((self.cache / "lesson.json").read_bytes(), original)
        self.assertFalse((self.cache / "0/lesson.json").exists())

    def test_ambiguous_legacy_basename_not_used_for_wrong_file(self):
        (self.cache / "0/lesson.json").replace(self.cache / "lesson.json")
        self.entries.append({"type": "nas", "nas_idx": 1, "path": "/two/lesson.mp3", "name": "lesson.mp3"})
        self.save_entries()
        result = self.client.post("/api/webdav/nas/transcribe/status", json={"nas_idx": 0, "path": "/one/lesson.mp3"}).json()
        self.assertEqual(result["status"], "not_started")

    def test_restore_conflicting_cache_never_overwrites(self):
        req = {"path": "/one/lesson.mp3", "nas_idx": 0}
        self.client.post("/api/archive/archive", json={**req, "folder": "Done"})
        (self.cache / "0/lesson.json").write_text("[]")
        self.assertEqual(self.client.post("/api/archive/restore", json=req).status_code, 409)
        self.assertEqual((self.cache / "0/lesson.json").read_text(), "[]")
        self.assertTrue(json.loads(self.library.read_text())[0]["archived"])

    def test_cleanup_does_not_delete_local_transcription(self):
        result = self.client.post("/api/files/cache/cleanup")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["deleted_orphan"], 0)
        self.assertTrue((self.uploads / "local.json").exists())

    def test_nas_mp3_video_add_remove_and_cache_status_stay_independent(self):
        video = {'nas_idx': 0, 'nas_name': 'NAS', 'path': '/BBC/episode.video.mp4', 'name': 'episode.video.mp4'}
        mp3 = {**video, 'path': '/BBC/episode.mp3', 'name': 'episode.mp3'}
        cache = self.cache / '0/episode.video.json'
        cache.write_text('[{"id":0,"start":1,"end":4,"text":"Corrected video text.","text_edited":true}]')
        original = cache.read_bytes()
        self.assertEqual(self.client.post('/api/library/nas', json=video).status_code, 200)
        entries = self.client.get('/api/library').json()
        self.assertFalse(any(e.get('path') == mp3['path'] for e in entries))
        self.assertEqual(self.client.post('/api/library/nas', json=mp3).status_code, 200)
        self.assertEqual(self.client.post('/api/library/nas', json={**mp3, 'nas_idx': 1}).status_code, 200)
        entries = [e for e in self.client.get('/api/library').json() if e.get('path', '').startswith('/BBC/')]
        self.assertEqual(len(entries), 3)
        self.assertTrue(next(e for e in entries if e['path'] == video['path'])['transcribed'])
        self.assertTrue(all(not e['transcribed'] for e in entries if e['path'] == mp3['path']))
        self.assertEqual(self.client.post('/api/webdav/nas/transcribe/status', json=video).json()['status'], 'done')
        self.assertEqual(self.client.post('/api/webdav/nas/transcribe/status', json=mp3).json()['status'], 'not_started')
        self.assertEqual(self.client.request('DELETE', '/api/library/entry', json={'nas_idx': 0, 'path': mp3['path']}).status_code, 200)
        remaining = self.client.get('/api/library').json()
        self.assertTrue(any(e.get('path') == video['path'] for e in remaining))
        self.assertTrue(any(e.get('path') == mp3['path'] and e['nas_idx'] == 1 for e in remaining))
        self.assertEqual(cache.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()