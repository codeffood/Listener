import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from fastapi.testclient import TestClient
from core.jobs import JobQueue, job_key
from main import app


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'jobs.sqlite3'
        self.calls = []
        self.queue = JobQueue(self.path, lambda item, options, progress: self.calls.append(item['name']) or 3)
        self.addCleanup(self.queue.stop)

    def test_read_only_report_does_not_create_database(self):
        self.assertEqual(self.queue.report()['total'], 0)
        self.assertIsNone(self.queue.latest({'type': 'local', 'name': 'a.wav'}))
        self.assertFalse(self.path.exists())

    def test_fifo_dedup_status_and_pagination(self):
        items = [{'type': 'local', 'name': name} for name in ('a.wav', 'b.wav', 'c.wav')]
        result = self.queue.submit(items, start=False)
        self.assertEqual(result['submitted'], 3)
        self.assertEqual(self.queue.submit(items[:1], start=False)['duplicates'], 1)
        report = self.queue.report()
        self.assertEqual([j['position'] for j in report['active']], [1, 2, 3])
        while self.queue.process_one():
            pass
        self.assertEqual(self.calls, ['a.wav', 'b.wav', 'c.wav'])
        self.assertEqual(self.queue.report()['counts']['done'], 3)
        self.assertEqual(self.queue.report('done', 1, 1)['jobs'][0]['name'], 'b.wav')
        self.assertEqual(self.queue.report()['jobs'][0]['sentence_count'], 3)

    def test_failures_continue_and_persist_after_restart(self):
        def runner(item, options, progress):
            progress('识别中')
            if item['name'] == 'bad.wav':
                raise ValueError('bad audio')
            return 4
        self.queue.runner = runner
        self.queue.submit([{'type': 'local', 'name': 'bad.wav'}, {'type': 'local', 'name': 'good.wav'}], start=False)
        self.queue.process_one(); self.queue.process_one()
        restarted = JobQueue(self.path, runner)
        self.addCleanup(restarted.stop)
        report = restarted.report()
        self.assertEqual(report['counts']['error'], 1)
        self.assertEqual(report['counts']['done'], 1)
        self.assertEqual(restarted.latest({'type': 'local', 'name': 'bad.wav'})['message'], 'bad audio')

    def test_background_worker_runs_single_job_at_a_time_without_browser(self):
        first_started, release = threading.Event(), threading.Event()
        counts = []
        def runner(item, options, progress):
            counts.append(item['name'])
            if len(counts) == 1:
                first_started.set(); release.wait(5)
            return 1
        self.queue.runner = runner
        self.queue.submit([{'type': 'local', 'name': 'a'}, {'type': 'local', 'name': 'b'}])
        self.assertTrue(first_started.wait(3))
        self.assertEqual(counts, ['a'])
        self.assertEqual(self.queue.report()['counts']['processing'], 1)
        self.assertEqual(self.queue.report()['counts']['queued'], 1)
        release.set()
        for _ in range(100):
            if self.queue.report()['counts']['done'] == 2: break
            time.sleep(0.02)
        self.assertEqual(counts, ['a', 'b'])
        self.assertEqual(self.queue.report()['counts']['done'], 2)

    def test_cancel_only_waiting_and_retry_uses_new_job(self):
        result = self.queue.submit([{'type': 'local', 'name': 'a'}], start=False)
        identifier = result['job_ids'][0]
        self.queue.cancel(identifier)
        self.assertEqual(self.queue.report()['counts']['cancelled'], 1)
        self.queue.process_one()
        self.assertEqual(self.calls, [])
        with patch.object(self.queue, 'start'):
            retried = self.queue.retry(identifier)
        self.assertNotEqual(retried['job_ids'][0], identifier)
        self.queue.process_one()
        with self.assertRaises(ValueError):
            self.queue.cancel(retried['job_ids'][0])
        self.assertEqual(self.queue.clear_finished(), 2)
        self.assertEqual(self.queue.report()['total'], 0)

    def test_clear_history_keeps_pending_and_cancel_does_not_stop_running_worker(self):
        results = self.queue.submit([{'type': 'local', 'name': 'a'}, {'type': 'local', 'name': 'b'}], start=False)
        self.queue.process_one()
        self.assertEqual(self.queue.clear_finished(), 1)
        self.assertEqual(self.queue.report()['counts']['queued'], 1)
        self.assertEqual(self.queue.latest({'type': 'local', 'name': 'b'})['id'], results['job_ids'][1])

    def test_simultaneous_submissions_deduplicate_atomically(self):
        threads = [threading.Thread(target=lambda: self.queue.submit([{'type': 'local', 'name': 'same.wav'}], start=False)) for _ in range(8)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(self.queue.report()['counts']['queued'], 1)

    def test_interrupted_processing_recovers_fifo(self):
        result = self.queue.submit([{'type': 'local', 'name': 'recover'}], start=False)
        with self.queue._connect() as connection:
            connection.execute("UPDATE jobs SET status='processing' WHERE id=?", (result['job_ids'][0],))
        self.queue.start()
        for _ in range(100):
            if self.queue.report()['counts']['done']: break
            time.sleep(0.02)
        self.assertEqual(self.calls, ['recover'])
        self.assertEqual(self.queue.report()['counts']['done'], 1)

    def test_nas_identity_includes_backend_index(self):
        self.assertNotEqual(job_key({'type': 'nas', 'nas_idx': 0, 'path': '/x'}), job_key({'type': 'nas', 'nas_idx': 1, 'path': '/x'}))

    def test_delete_waiting_job_never_runs_and_positions_recalculate(self):
        result = self.queue.submit([{'type': 'local', 'name': 'a'}, {'type': 'local', 'name': 'b'}], start=False)
        self.queue.delete(result['job_ids'][0])
        self.assertIsNone(self.queue.get_active({'type': 'local', 'name': 'a'}))
        report = self.queue.report()
        self.assertEqual(report['total'], 1)
        self.assertEqual(report['active'][0]['position'], 1)
        self.assertEqual(report['active'][0]['name'], 'b')
        self.queue.process_one()
        self.assertEqual(self.calls, ['b'])
        self.queue.delete(result['job_ids'][1])
        self.assertEqual(self.queue.report()['total'], 0)
        with self.assertRaises(LookupError):
            self.queue.delete(result['job_ids'][1])

    def test_delete_processing_is_rejected_atomically_without_losing_results(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(item, options, progress):
            started.set(); release.wait(5)
            return 8
        self.queue.runner = runner
        result = self.queue.submit([{'type': 'local', 'name': 'a'}])
        self.assertTrue(started.wait(3))
        with self.assertRaises(ValueError):
            self.queue.delete(result['job_ids'][0])
        release.set()
        for _ in range(100):
            if self.queue.report()['counts']['done']: break
            time.sleep(0.02)
        self.assertEqual(self.queue.report()['jobs'][0]['sentence_count'], 8)

    def test_delete_cancelled_and_failed_history(self):
        result = self.queue.submit([{'type': 'local', 'name': 'cancel'}, {'type': 'local', 'name': 'fail'}], start=False)
        self.queue.cancel(result['job_ids'][0])
        self.queue.delete(result['job_ids'][0])
        self.queue.runner = lambda *args: (_ for _ in ()).throw(ValueError('failure'))
        self.queue.process_one()
        self.queue.delete(result['job_ids'][1])
        self.assertEqual(self.queue.report()['total'], 0)


class JobsApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.library = self.root / 'library.json'
        self.folders = self.root / 'folders.json'
        self.uploads = self.root / 'uploads'
        self.cache = self.root / 'cache'
        self.uploads.mkdir(); self.cache.mkdir()
        self.entries = [
            {'type': 'local', 'name': 'a.wav', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'b.wav', 'library_folder': 'BBC/Sub'},
            {'type': 'local', 'name': 'cached.wav', 'library_folder': 'BBC'},
            {'type': 'nas', 'name': 'n.mp3', 'nas_idx': 0, 'path': '/n.mp3', 'nas_name': 'Test', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'other.wav'},
            {'type': 'local', 'name': 'archived.wav', 'library_folder': 'BBC', 'archived': True},
        ]
        self.library.write_text(json.dumps(self.entries))
        self.folders.write_text(json.dumps(['BBC', 'BBC/Sub']))
        for entry in self.entries:
            if entry['type'] == 'local' and not entry.get('archived'): (self.uploads / entry['name']).write_bytes(b'audio')
        (self.uploads / 'cached.json').write_text('[{"text":"cached","start":0,"end":1}]')
        self.queue = JobQueue(self.root / 'jobs.sqlite3', lambda *args: 1)
        self.addCleanup(self.queue.stop)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('api.jobs.queue', self.queue))
        self.stack.enter_context(patch.object(self.queue, 'start'))
        self.stack.enter_context(patch('api.library.LIBRARY_PATH', self.library))
        self.stack.enter_context(patch('api.library.FOLDERS_PATH', self.folders))
        self.stack.enter_context(patch('api.library.UPLOAD_DIR', self.uploads))
        self.stack.enter_context(patch('api.files.UPLOAD_DIR', self.uploads))
        self.stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', self.cache))
        self.stack.enter_context(patch('api.webdav._get_nas', return_value={'name': 'Test', 'url': 'http://test.invalid', 'username': 'user', 'password': 'secret-password'}))
        self.stack.enter_context(patch('core.execution.CONFIG_PATH', self.root/'execution-config.json'))
        self.client = TestClient(app)

    def test_folder_batch_skips_cached_and_archived_and_optionally_includes_children(self):
        response = self.client.post('/api/jobs/folder', json={'folder': 'BBC'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['submitted'], 2)
        self.assertEqual(response.json()['skipped'], 1)
        response = self.client.post('/api/jobs/folder', json={'folder': 'BBC', 'include_children': True})
        self.assertEqual(response.json()['submitted'], 1)
        self.assertEqual(response.json()['duplicates'], 2)
        self.assertEqual(self.queue.report()['counts']['queued'], 3)
        self.assertEqual((self.uploads / 'cached.json').read_text(), '[{"text":"cached","start":0,"end":1}]')
        self.assertNotIn('secret-password', self.queue.path.read_bytes().decode(errors='ignore'))
        self.assertNotIn('http://test.invalid', self.queue.path.read_bytes().decode(errors='ignore'))

    def test_root_batch_only_unfiled_and_invalid_folder_rejected(self):
        result = self.client.post('/api/jobs/folder', json={'folder': ''}).json()
        self.assertEqual(result['submitted'], 1)
        self.assertEqual(self.queue.report()['jobs'][0]['name'], 'other.wav')
        self.assertEqual(self.client.post('/api/jobs/folder', json={'folder': '../outside'}).status_code, 400)
        self.assertEqual(self.client.post('/api/jobs/folder', json={'folder': 'missing'}).status_code, 404)

    def test_single_transcription_joins_same_queue_and_guard_protects_active_cache(self):
        response = self.client.post('/api/files/transcribe/a.wav')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.queue.report()['counts']['queued'], 1)
        self.assertEqual(self.client.post('/api/files/transcribe/a.wav').json()['duplicates'], 1)
        self.assertEqual(self.client.delete('/api/files/transcribe/a.wav/clear').status_code, 409)
        self.assertEqual(self.client.get('/api/files/transcribe/a.wav/status').json()['job_status'], 'queued')
        identifier = response.json()['job_ids'][0]
        self.assertEqual(self.client.post(f'/api/jobs/{identifier}/cancel').status_code, 200)
        self.assertEqual(self.client.delete('/api/files/transcribe/a.wav/clear').status_code, 200)

    def test_new_submissions_read_latest_saved_execution_and_do_not_change_queued_snapshot(self):
        from core.execution import DEFAULTS, save_config
        response = self.client.post('/api/files/transcribe/a.wav', json={})
        first = response.json()['job_ids'][0]
        self.assertEqual(json.loads(self.queue.get(first)['options'])['execution']['mode'], 'local')
        save_config({**DEFAULTS, 'remote_host':'192.168.100.44','default_mode':'remote'})
        second = self.client.post('/api/webdav/nas/transcribe',json={'nas_idx':0,'path':'/n.mp3'}).json()['job_ids'][0]
        options = json.loads(self.queue.get(second)['options'])
        self.assertEqual(options['execution']['mode'],'remote')
        self.assertEqual(options['execution']['url'],'http://192.168.100.44:19080')
        save_config({**DEFAULTS,'remote_host':'192.168.100.44','default_mode':'auto'})
        folder = self.client.post('/api/jobs/folder',json={'folder':'BBC','include_children':True}).json()
        fresh = [jid for jid in folder['job_ids'] if jid not in (first,second)]
        self.assertEqual(len(fresh),1)
        self.assertEqual(json.loads(self.queue.get(fresh[0])['options'])['execution']['mode'],'auto')
        self.assertEqual(json.loads(self.queue.get(first)['options'])['execution']['mode'],'local')
        self.assertEqual(json.loads(self.queue.get(second)['options'])['execution']['mode'],'remote')

    def test_retries_use_current_setting_retain_recognition_and_preserve_old_task(self):
        from core.execution import DEFAULTS, save_config
        first = self.client.post('/api/files/transcribe/a.wav',json={}).json()['job_ids'][0]
        original = json.loads(self.queue.get(first)['options'])
        self.queue.cancel(first)
        save_config({**DEFAULTS,'remote_host':'192.168.100.44','default_mode':'remote'})
        retried = self.client.post('/api/jobs/'+first+'/retry').json()['job_ids'][0]
        options = json.loads(self.queue.get(retried)['options'])
        self.assertEqual(options['execution']['mode'],'remote')
        self.assertEqual({k:v for k,v in options.items() if k!='execution'},
                         {k:v for k,v in original.items() if k!='execution'})
        self.assertEqual(json.loads(self.queue.get(first)['options']),original)
        self.queue.cancel(retried)
        save_config({**DEFAULTS,'default_mode':'local'})
        result = self.client.post('/api/jobs/bulk',json={'action':'retry','ids':[retried]}).json()
        self.assertEqual(result['succeeded'],1,result)
        new_id = result['results'][0]['result']['job_ids'][0]
        self.assertEqual(json.loads(self.queue.get(new_id)['options'])['execution']['mode'],'local')

    def test_transcription_adapter_reuses_cache_and_preserves_saved_options(self):
        from api.jobs import run_transcription, transcription_options
        progress = []
        self.assertEqual(run_transcription(self.entries[2], transcription_options(), progress.append), 1)
        with patch('api.files.transcribe', return_value=[{'start': 0, 'end': 1, 'text': 'Hello.'}]) as transcribe:
            options = {**transcription_options(), 'max_segment_duration': 7.0}
            result = run_transcription(self.entries[0], options, progress.append)
        self.assertEqual(result, 1)
        self.assertEqual(transcribe.call_args.kwargs['max_duration'], 7.0)
        self.assertTrue((self.uploads / 'a.json').exists())

    def test_archived_or_removed_nas_job_fails_instead_of_writing_orphan_cache(self):
        from api.jobs import run_transcription, transcription_options
        with self.assertRaises(ValueError):
            run_transcription(self.entries[-1], transcription_options(), lambda stage: None)
        with self.assertRaises(ValueError):
            run_transcription({'type': 'nas', 'nas_idx': 0, 'path': '/removed', 'name': 'removed.mp3'}, transcription_options(), lambda stage: None)

    def test_report_filters_cancel_retry_clear_without_removing_files(self):
        self.client.post('/api/jobs/folder', json={'folder': ''})
        job = self.client.get('/api/jobs?status=queued').json()['jobs'][0]
        self.assertEqual(self.client.post('/api/jobs/' + job['id'] + '/cancel').status_code, 200)
        self.assertEqual(self.client.post('/api/jobs/' + job['id'] + '/retry').status_code, 200)
        self.assertEqual(self.client.delete('/api/jobs/history').json()['deleted'], 1)
        self.assertEqual(self.queue.report()['counts']['queued'], 1)
        self.assertTrue((self.uploads / 'other.wav').exists())

    def test_delete_api_only_removes_task_and_preserves_library_audio_cache(self):
        result = self.client.post('/api/jobs/folder', json={'folder': ''}).json()
        before = self.library.read_bytes()
        cached = (self.uploads / 'cached.json').read_bytes()
        identifier = result['job_ids'][0]
        response = self.client.delete('/api/jobs/' + identifier)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.queue.report()['total'], 0)
        self.assertEqual(self.library.read_bytes(), before)
        self.assertEqual((self.uploads / 'cached.json').read_bytes(), cached)
        self.assertTrue((self.uploads / 'other.wav').exists())
        self.assertEqual(self.client.delete('/api/jobs/' + identifier).status_code, 404)

    def test_delete_running_api_returns_conflict(self):
        result = self.client.post('/api/jobs/folder', json={'folder': ''}).json()
        identifier = result['job_ids'][0]
        with self.queue._connect() as connection:
            connection.execute("UPDATE jobs SET status='processing' WHERE id=?", (identifier,))
        self.assertEqual(self.client.delete('/api/jobs/' + identifier).status_code, 409)
        self.assertEqual(self.queue.report()['counts']['processing'], 1)


if __name__ == '__main__':
    unittest.main()