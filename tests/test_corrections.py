import copy
import json
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.uploads = self.root / 'uploads'
        self.archive = self.root / 'archive'
        self.nas = self.root / 'nas'
        self.library = self.root / 'library.json'
        for p in (self.uploads, self.archive, self.nas / '0'):
            p.mkdir(parents=True)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        for module in ('api.files', 'api.archive', 'api.library'):
            for key, path in {'UPLOAD_DIR': self.uploads, 'ARCHIVE_DIR': self.archive}.items():
                self.stack.enter_context(patch(module + '.' + key, path))
        for module in ('api.archive', 'api.library'):
            self.stack.enter_context(patch(module + '.LIBRARY_PATH', self.library))
            self.stack.enter_context(patch(module + '.NAS_CACHE_DIR', self.nas))
        self.stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', self.nas))
        self.stack.enter_context(patch('api.webdav._get_nas', return_value={'url': 'http://nas.invalid', 'username': 'test'}))
        self.idle = self.stack.enter_context(patch('api.jobs.ensure_idle'))
        self.transcribe = self.stack.enter_context(patch('api.files.transcribe', side_effect=AssertionError('Must not recognize audio')))
        self.download = self.stack.enter_context(patch('api.webdav.wdav.download_bytes', side_effect=AssertionError('Must not download')))
        self.segment = {'id': 0, 'start': 28.78, 'end': 40.35,
                        'text': 'The fun of connecting connecting with friends.',
                        'words': [{'word': ' connecting', 'start': 31.2, 'end': 31.52},
                                  {'word': ' connecting', 'start': 31.52, 'end': 31.62}],
                        'start_limit': 28.6, 'end_limit': 40.35, 'segmentation_version': 3}
        self.other = {'id': 1, 'start': 41, 'end': 42, 'text': 'Goodbye. Goodbye.'}
        self.segments = [self.segment, self.other]
        self.local_cache = self.uploads / 'lesson.json'
        self.nas_cache = self.nas / '0/lesson.json'
        for p in (self.local_cache, self.nas_cache):
            p.write_text(json.dumps(self.segments), encoding='utf-8')
        self.audio = self.uploads / 'lesson.mp3'; self.audio.write_bytes(b'original audio')
        self.audio_mtime = self.audio.stat().st_mtime_ns
        self.entries = [{'type': 'local', 'name': 'lesson.mp3'},
                        {'type': 'nas', 'nas_idx': 0, 'path': '/one/lesson.mp3', 'name': 'lesson.mp3'}]
        self.save_entries()
        self.client = TestClient(app)

    def save_entries(self):
        self.library.write_text(json.dumps(self.entries), encoding='utf-8')

    def request(self, segment=None, **overrides):
        segment = segment or self.segment
        return {'type': 'local', 'name': 'lesson.mp3', 'segment_id': 0,
                'expected_text': segment['text'], 'expected_start': segment['start'], 'expected_end': segment['end'],
                'expected_revision': segment.get('text_revision', 0),
                'text': 'The fun of connecting with friends.', **overrides}

    def correct(self, **overrides):
        return self.client.patch('/api/segments/text', json=self.request(**overrides))

    def test_correct_only_text_and_metadata_without_touching_media_words_or_other_sentence(self):
        result = self.correct()
        self.assertEqual(result.status_code, 200, result.text)
        current = json.loads(self.local_cache.read_text())
        edited = current[0]
        self.assertEqual(edited['text'], 'The fun of connecting with friends.')
        self.assertEqual(edited['original_text'], self.segment['text'])
        self.assertTrue(edited['text_edited']); self.assertEqual(edited['text_revision'], 1)
        untouched = {k:v for k,v in edited.items() if k not in ('text', 'original_text', 'text_edited', 'text_revision', 'text_modified_at')}
        self.assertEqual(untouched, {k:v for k,v in self.segment.items() if k != 'text'})
        self.assertEqual(current[1], self.other)
        self.assertEqual(self.audio.read_bytes(), b'original audio')
        self.assertEqual(self.audio.stat().st_mtime_ns, self.audio_mtime)
        self.transcribe.assert_not_called(); self.download.assert_not_called()
        self.assertEqual(self.client.get('/api/files/transcribe/lesson.mp3/status').json()['segments'], current)

    def test_repeated_edit_retains_first_original_and_restore_after_reopen(self):
        first = self.correct().json()['segment']
        second = self.client.patch('/api/segments/text', json=self.request(first, text='A different correction.')).json()['segment']
        self.assertEqual(second['original_text'], self.segment['text'])
        self.assertEqual(second['text_revision'], 2)
        restored = TestClient(app).patch('/api/segments/text', json=self.request(second, restore_original=True)).json()['segment']
        self.assertEqual(restored['text'], self.segment['text'])
        self.assertFalse(restored['text_edited']); self.assertEqual(restored['text_revision'], 3)

    def test_unchanged_text_does_not_rewrite_and_whitespace_normalizes(self):
        before = self.local_cache.stat().st_mtime_ns
        self.assertEqual(self.correct(text=self.segment['text']).status_code, 200)
        self.assertEqual(before, self.local_cache.stat().st_mtime_ns)
        edited = self.correct(text='  Corrected\n\ttext.  ').json()['segment']
        self.assertEqual(edited['text'], 'Corrected text.')

    def test_invalid_empty_and_extra_timing_fields_do_not_write(self):
        before = self.local_cache.read_bytes()
        for fields, status in [({'text': ''}, 400), ({'text': '   '}, 400), ({'text': None}, 400),
                               ({'text': 'a' * 20001}, 422), ({'segment_id': -1}, 422),
                               ({'start': 0}, 422), ({'name': '../lesson.mp3'}, 400),
                               ({'name': 'lesson.json'}, 400), ({'segment_id': 99}, 404)]:
            result = self.correct(**fields)
            self.assertEqual(result.status_code, status, result.text)
        self.assertEqual(before, self.local_cache.read_bytes())

    def test_conflict_other_browser_or_regenerated_cache_does_not_overwrite(self):
        self.correct()
        before = self.local_cache.read_bytes()
        self.assertEqual(self.correct().status_code, 409)
        self.assertEqual(before, self.local_cache.read_bytes())
        changed = copy.deepcopy(self.segments); changed[0]['end'] = 39.5
        self.local_cache.write_text(json.dumps(changed))
        self.assertEqual(self.correct().status_code, 409)

    def test_revision_conflict_even_after_restore_returns_same_original_text(self):
        first = self.correct().json()['segment']
        self.client.patch('/api/segments/text', json=self.request(first, restore_original=True))
        self.assertEqual(self.correct().status_code, 409)

    def test_processing_or_queued_file_refuses_changes(self):
        self.idle.side_effect = HTTPException(409, '正在排队或分句')
        before = self.local_cache.read_bytes()
        self.assertEqual(self.correct().status_code, 409)
        self.assertEqual(before, self.local_cache.read_bytes())

    def test_nas_edit_preserves_local_cache_and_remote_source(self):
        before = self.local_cache.read_bytes()
        response = self.correct(type='nas', name='', nas_idx=0, path='/one/lesson.mp3')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(json.loads(self.nas_cache.read_text())[0]['text_edited'])
        self.assertEqual(before, self.local_cache.read_bytes()); self.download.assert_not_called()

    def test_unique_legacy_nas_cache_corrects_in_place(self):
        legacy = self.nas / 'lesson.json'
        self.nas_cache.replace(legacy)
        response = self.correct(type='nas', name='', nas_idx=0, path='/one/lesson.mp3')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(json.loads(legacy.read_text())[0]['text_edited'])
        self.assertFalse(self.nas_cache.exists())

    def test_export_uses_corrected_text_and_keeps_original_time(self):
        self.correct()
        saved = json.loads(self.local_cache.read_text())
        response = self.client.post('/api/archive/export', json={'filename': 'lesson.mp3', 'segments': saved})
        self.assertEqual(response.status_code, 200)
        self.assertIn('The fun of connecting with friends.', response.text)
        self.assertNotIn('connecting connecting', response.text)
        self.assertIn('[00:28.78', response.text)

    def test_nas_ambiguous_basename_refuses_and_missing_owner_does_not_write(self):
        self.entries.append({'type': 'nas', 'nas_idx': 0, 'path': '/two/lesson.mp3'})
        self.save_entries()
        before = self.nas_cache.read_bytes()
        self.assertEqual(self.correct(type='nas', nas_idx=0, path='/one/lesson.mp3').status_code, 409)
        self.assertEqual(self.correct(type='nas', nas_idx=0, path='/missing/other.mp3').status_code, 404)
        self.assertEqual(before, self.nas_cache.read_bytes())

    def test_local_shared_cache_mp3_mp4_refuses_edit(self):
        (self.uploads / 'lesson.mp4').write_bytes(b'video')
        self.assertEqual(self.correct().status_code, 409)

    def test_archive_restore_keeps_manual_corrections_for_local_and_nas(self):
        for identity in ({'name': 'lesson.mp3'}, {'nas_idx': 0, 'path': '/one/lesson.mp3'}):
            self.assertEqual(self.client.post('/api/archive/archive', json={**identity, 'folder': 'Done'}).status_code, 200)
            args = {} if 'name' in identity else {'type': 'nas', **identity}
            result = self.correct(**args)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.client.post('/api/archive/restore', json=identity).status_code, 200)
        self.assertTrue(json.loads(self.local_cache.read_text())[0]['text_edited'])
        self.assertTrue(json.loads(self.nas_cache.read_text())[0]['text_edited'])

    def test_corrupt_cache_not_deleted_or_replaced(self):
        self.local_cache.write_text('{broken')
        self.assertEqual(self.correct().status_code, 409)
        self.assertEqual(self.local_cache.read_text(), '{broken')

    def test_source_srt_and_pdf_are_not_modified(self):
        for suffix in ('.srt', '.pdf'):
            (self.uploads / ('lesson' + suffix)).write_bytes(b'original reference')
        self.correct()
        for suffix in ('.srt', '.pdf'):
            self.assertEqual((self.uploads / ('lesson' + suffix)).read_bytes(), b'original reference')

    def test_failed_atomic_save_leaves_original_bytes(self):
        before = self.local_cache.read_bytes()
        with patch('core.storage.os.fsync', side_effect=OSError('Disk write failure')):
            with self.assertRaises(OSError): self.correct()
        self.assertEqual(self.local_cache.read_bytes(), before)
        self.assertFalse(list(self.uploads.glob('.metadata-*.tmp')))


if __name__ == '__main__':
    unittest.main()