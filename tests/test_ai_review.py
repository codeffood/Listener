import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch
import urllib.error

from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app
from core.ai_review import prepare, validate_answer, build_candidate, call_deepseek, ReviewError, ReviewAnswer


def sample():
    tokens = "Now anyone will know what it feels like but why does it hurt so much?".split()
    words = [{'word': ' ' + t, 'start': i * .5, 'end': (i+1)*.5} for i, t in enumerate(tokens)]
    result = []
    for i, group in enumerate((words[:5], words[5:])):
        result.append({'id': i, 'start': group[0]['start'], 'end': group[-1]['end'],
                       'speech_start': group[0]['start'], 'speech_end': group[-1]['end'],
                       'text': ' '.join(w['word'].strip() for w in group), 'words': group})
    return result


class AICoreTests(unittest.TestCase):
    def test_whole_context_merge_preserves_all_words_and_times(self):
        original = sample(); payload, notes = prepare(original, 5)
        answer = {'segments': [{'start_unit_id': 0, 'end_unit_id': len(payload['units'])-1}], 'text_warnings': []}
        ranges, warnings = validate_answer(answer, payload)
        candidate = build_candidate(original, payload, ranges, .15)
        self.assertEqual(candidate[0]['text'], ' '.join(s['text'] for s in original))
        self.assertEqual(candidate[0]['words'], original[0]['words'] + original[1]['words'])
        self.assertEqual(candidate[0]['speech_start'], original[0]['start'])
        self.assertEqual(candidate[0]['speech_end'], original[-1]['end'])
        self.assertEqual(notes, [])
        self.assertIn('current_segments', payload)

    def test_bad_ranges_and_warnings_refused(self):
        payload, _ = prepare(sample(), 5)
        end = len(payload['units']) - 1
        valid = {'segments': [{'start_unit_id': 0, 'end_unit_id': end}], 'text_warnings': []}
        invalids = [None, {**valid, 'text': 'rewrite'}, {**valid, 'segments': []},
            {**valid, 'segments': [{'start_unit_id': True, 'end_unit_id': end}]},
            {**valid, 'segments': [{'start_unit_id': 1, 'end_unit_id': end}]},
            {**valid, 'segments': [{'start_unit_id': 0, 'end_unit_id': end-1}]},
            {**valid, 'segments': [{'start_unit_id': 0, 'end_unit_id': end+1}]},
            {**valid, 'segments': [{'start_unit_id': 0, 'end_unit_id': 5}, {'start_unit_id': 5, 'end_unit_id': end}]},
            {**valid, 'text_warnings': [{'start_unit_id': 0, 'end_unit_id': 2, 'reason': ''}]}]
        for answer in invalids:
            with self.subTest(answer=answer), self.assertRaises(ReviewError): validate_answer(answer, payload)

    def test_manual_edit_locked_and_keeps_metadata(self):
        original = sample(); original[0].update(text='Corrected sentence.', text_edited=True, original_text='Wrong wrong sentence.', text_revision=2)
        payload, notes = prepare(original, 5)
        self.assertEqual(payload['units'][0]['kind'], 'protected_manual')
        with self.assertRaises(ReviewError):
            validate_answer({'segments': [{'start_unit_id': 0, 'end_unit_id': len(payload['units'])-1}], 'text_warnings': []}, payload)
        ranges = [{'start_unit_id': 0, 'end_unit_id': 0}, {'start_unit_id': 1, 'end_unit_id': len(payload['units'])-1}]
        candidate = build_candidate(original, payload, ranges, .15)
        self.assertEqual(candidate[0], original[0])
        self.assertTrue(notes)

    def test_old_srt_atomic_units_only_merge(self):
        original = [{'id': 0, 'start': 0, 'end': 3, 'text': 'First fragment'},
                    {'id': 1, 'start': 3, 'end': 7, 'text': 'continues here.'}]
        payload, notes = prepare(original, 5)
        self.assertEqual(len(payload['units']), 2)
        self.assertEqual(payload['units'][0]['kind'], 'atomic_cue')
        candidate = build_candidate(original, payload, [{'start_unit_id': 0, 'end_unit_id': 1}], 0)
        self.assertEqual(candidate[0]['text'], 'First fragment continues here.')
        self.assertEqual(candidate[0]['speech_end'], 7)
        self.assertEqual(len(notes), 2)

    def test_unchanged_boundaries_retain_all_metadata(self):
        original = sample(); original[0].update(original_text=original[0]['text'], text_revision=2,
                                               start_limit=0, end_limit=original[0]['end'])
        payload, _ = prepare(original, 5)
        candidate = build_candidate(original, payload, payload['current_segments'], .15)
        self.assertEqual(candidate, original)

    def test_budget_and_invalid_timing_no_request(self):
        with self.assertRaises(ReviewError): prepare(sample(), float('nan'))
        original = sample(); original[0]['words'][1]['start'] = -1
        with self.assertRaises(ReviewError): prepare(original, 5)
        huge = [{'start': 0, 'end': 4001, 'text': ' '.join(['x']*4001),
                 'words': [{'word': 'x', 'start': i, 'end': i+1} for i in range(4001)]}]
        with self.assertRaises(ReviewError): prepare(huge, 5)

    def test_json_response_errors_blank_truncated_and_redacted_http(self):
        config = {'base_url': 'https://api.deepseek.com', 'model': 'configured-model', 'timeout': 30}
        payload, _ = prepare(sample(), 5)
        for choice in [{'finish_reason': 'length', 'message': {'content': '{}'}},
                       {'finish_reason': 'stop', 'message': {'content': '   '}},
                       {'finish_reason': 'stop', 'message': {'content': 'invalid'}}]:
            with patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({'choices': [choice]}).encode()
                with self.assertRaises(ReviewError): call_deepseek(payload, config, 'secret-test')
        with patch('core.ai_review.urllib.request.build_opener') as mock:
            mock.return_value.open.side_effect = urllib.error.HTTPError('url', 401, 'secret-test', {}, io.BytesIO(b'secret-test'))
            with self.assertRaises(ReviewError) as caught: call_deepseek(payload, config, 'secret-test')
            self.assertNotIn('secret-test', str(caught.exception))

    def test_request_uses_json_and_only_transcript_no_credentials(self):
        config = {'base_url': 'https://api.deepseek.com/v1', 'model': 'chosen-model', 'timeout': 30}
        payload, _ = prepare(sample(), 8)
        answer = {'segments': [{'start_unit_id': 0, 'end_unit_id': len(payload['units'])-1}], 'text_warnings': []}
        with patch('core.ai_review.urllib.request.build_opener') as mock:
            mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({'choices': [
                {'finish_reason': 'stop', 'message': {'content': json.dumps(answer)}}]}).encode()
            self.assertEqual(call_deepseek(payload, config, 'secret-test'), answer)
            request = mock.return_value.open.call_args.args[0]
            body = json.loads(request.data)
            self.assertEqual(request.full_url, 'https://api.deepseek.com/v1/chat/completions')
            self.assertEqual(body['response_format'], {'type': 'json_object'})
            self.assertEqual(body['model'], 'chosen-model')
            self.assertNotIn('secret-test', request.data.decode())

    def test_thinking_request_uses_configured_budget_without_ignored_temperature(self):
        payload, _ = prepare(sample(), 5)
        config = {'base_url': 'https://api.deepseek.com', 'model': 'deepseek-flash', 'timeout': 300,
                  'thinking': 'enabled', 'reasoning_effort': 'low', 'max_tokens': 32768}
        answer = {'segments': payload['current_segments'], 'text_warnings': []}
        with patch('core.ai_review.urllib.request.build_opener') as mock:
            mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(answer),
                    'reasoning_content': 'secret-test private reasoning'}}],
                'usage': {'prompt_tokens': 123, 'completion_tokens': 234, 'total_tokens': 357,
                          'completion_tokens_details': {'reasoning_tokens': 200}, 'private': 'secret-test'}}).encode()
            result = call_deepseek(payload, config, 'secret-test')
            body = json.loads(mock.return_value.open.call_args.args[0].data)
            self.assertEqual(body['thinking'], {'type': 'enabled'})
            self.assertEqual(body['reasoning_effort'], 'low')
            self.assertEqual(body['max_tokens'], 32768)
            self.assertNotIn('temperature', body)
            self.assertEqual(mock.return_value.open.call_args.kwargs['timeout'], 300)
            self.assertEqual(result, answer)
            self.assertEqual(result.diagnostics['reasoning_tokens'], 200)
            self.assertEqual(result.diagnostics['finish_reason'], 'stop')
            self.assertGreaterEqual(result.diagnostics['elapsed_seconds'], 0)
            self.assertNotIn('secret-test', json.dumps(result.diagnostics))
            self.assertNotIn('reasoning_content', result.diagnostics)

    def test_non_thinking_explicitly_disables_thinking_and_omits_effort(self):
        payload, _ = prepare(sample(), 5)
        for effort in ('low', 'high', 'max'):
            with self.subTest(effort=effort), patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                    'choices': [{'finish_reason': 'stop', 'message': {'content': '{}'}}]}).encode()
                call_deepseek(payload, {'thinking': 'disabled', 'reasoning_effort': effort, 'max_tokens': 4096}, 'secret-test')
                body = json.loads(mock.return_value.open.call_args.args[0].data)
                self.assertEqual(body['thinking'], {'type': 'disabled'})
                self.assertNotIn('reasoning_effort', body)
                self.assertEqual(body['temperature'], 0)
                self.assertEqual(body['max_tokens'], 4096)

    def test_distinct_finish_reasons_keep_usage_without_retries_or_provider_text(self):
        payload, _ = prepare(sample(), 5)
        reasons = {'length': '预算', 'aborted': '生成中断',
                   'insufficient_system_resource': '资源不足', 'content_filter': '内容过滤',
                   'tool_calls': '工具调用', 'secret-test': '未知结束原因'}
        for reason, message in reasons.items():
            with self.subTest(reason=reason), patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                    'choices': [{'finish_reason': reason, 'message': {'content': 'secret-test',
                        'reasoning_content': 'secret-test'}}],
                    'usage': {'completion_tokens': 8192, 'completion_tokens_details': {'reasoning_tokens': 8000}}}).encode()
                with self.assertRaises(ReviewError) as caught: call_deepseek(payload, {}, 'secret-test')
                self.assertIn(message, str(caught.exception))
                d = caught.exception.diagnostics
                self.assertEqual(d['completion_tokens'], 8192)
                self.assertEqual(d['reasoning_tokens'], 8000)
                self.assertIn('elapsed_seconds', d)
                self.assertNotIn('secret-test', str(caught.exception) + json.dumps(d))
                self.assertEqual(mock.return_value.open.call_count, 1)

    def test_empty_invalid_json_and_invalid_envelope_have_separate_diagnostics(self):
        payload, _ = prepare(sample(), 5)
        for content, error_type in [('   ', 'empty_content'), ('{', 'invalid_json'), ('[]', 'invalid_json_schema')]:
            with self.subTest(content=content), patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                    'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}).encode()
                with self.assertRaises(ReviewError) as caught: call_deepseek(payload, {}, 'secret-test')
                self.assertEqual(caught.exception.diagnostics['error_type'], error_type)
        for raw in (b'invalid', b'null', b'{}', b'{"choices":[]}'):
            with self.subTest(raw=raw), patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.return_value.__enter__.return_value.read.return_value = raw
                with self.assertRaises(ReviewError) as caught: call_deepseek(payload, {}, 'secret-test')
                self.assertEqual(caught.exception.diagnostics['error_type'], 'invalid_response')

    def test_timeout_http_error_and_large_response_do_not_retry_or_leak_key(self):
        payload, _ = prepare(sample(), 5)
        for error in (TimeoutError('secret-test'), urllib.error.URLError('secret-test'),
                      urllib.error.HTTPError('url', 503, 'secret-test', {}, io.BytesIO(b'secret-test'))):
            with self.subTest(error=type(error)), patch('core.ai_review.urllib.request.build_opener') as mock:
                mock.return_value.open.side_effect = error
                with self.assertRaises(ReviewError) as caught: call_deepseek(payload, {}, 'secret-test')
                self.assertEqual(mock.return_value.open.call_count, 1)
                self.assertIn('elapsed_seconds', caught.exception.diagnostics)
                self.assertNotIn('secret-test', str(caught.exception) + json.dumps(caught.exception.diagnostics))
        with patch('core.ai_review.urllib.request.build_opener') as mock:
            mock.return_value.open.return_value.__enter__.return_value.read.return_value = b' ' * (8 * 1024 * 1024 + 1)
            with self.assertRaises(ReviewError) as caught: call_deepseek(payload, {}, 'secret-test')
            self.assertEqual(caught.exception.diagnostics['error_type'], 'response_too_large')

    def test_invalid_request_config_is_rejected_before_network(self):
        payload, _ = prepare(sample(), 5)
        with patch('core.ai_review.urllib.request.build_opener') as mock:
            for config in ({'max_tokens': 393217}, {'max_tokens': True}, {'timeout': 1},
                           {'thinking': 'auto'}, {'reasoning_effort': 'invalid'}, {'base_url': 'https://evil.invalid'}):
                with self.subTest(config=config), self.assertRaises(ReviewError): call_deepseek(payload, config, 'secret-test')
            mock.assert_not_called()


class AIApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.uploads = self.root / 'uploads'; self.uploads.mkdir()
        self.cache = self.uploads / 'lesson.json'
        self.original = sample(); self.cache.write_text(json.dumps(self.original))
        (self.uploads / 'lesson.mp3').write_bytes(b'media')
        self.library = self.root / 'library.json'; self.library.write_text('[{"type":"local","name":"lesson.mp3"}]')
        self.reviews = self.root / 'reviews'
        for module in ('api.files', 'api.library'):
            self.stack.enter_context(patch(module + '.UPLOAD_DIR', self.uploads))
        self.stack.enter_context(patch('api.library.LIBRARY_PATH', self.library))
        self.stack.enter_context(patch('api.ai_review.REVIEW_DIR', self.reviews))
        self.stack.enter_context(patch('core.ai_config.CONFIG_PATH', self.root / 'ai-config.json'))
        self.stack.enter_context(patch('core.ai_config.SECRET_PATH', self.root / 'ai-secrets.json'))
        self.stack.enter_context(patch('core.settings.SETTINGS_PATH', self.root / 'settings.json'))
        self.idle = self.stack.enter_context(patch('api.jobs.ensure_idle'))
        self.call = self.stack.enter_context(patch('api.ai_review.call_deepseek', side_effect=lambda payload, config, key:
            {'segments': [{'start_unit_id': 0, 'end_unit_id': len(payload['units'])-1}], 'text_warnings': []}))
        self.client = TestClient(app)
        self.identity = {'type': 'local', 'name': 'lesson.mp3', 'nas_idx': -1, 'path': ''}

    def config(self, **extra):
        return self.client.put('/api/ai/config', json={'base_url': 'https://api.deepseek.com', 'model': 'chosen-model', 'timeout': 30, **extra})

    def review(self):
        self.config(api_key='secret-test')
        response = self.client.post('/api/ai/reviews', json=self.identity)
        self.assertEqual(response.status_code, 200, response.text)
        return self.client.get('/api/ai/reviews/' + response.json()['id']).json()

    def test_key_save_keep_replace_delete_no_echo_or_general_settings(self):
        self.assertFalse(self.client.get('/api/ai/config').json()['has_api_key'])
        self.assertFalse((self.root/'ai-config.json').exists())
        saved = self.config(api_key='secret-test')
        self.assertTrue(saved.json()['has_api_key']); self.assertNotIn('secret-test', saved.text)
        self.config(api_key='')
        self.assertEqual(json.loads((self.root/'ai-secrets.json').read_text())['api_key'], 'secret-test')
        self.assertNotIn('secret-test', self.client.get('/api/settings').text)
        self.assertNotIn('secret-test', (self.root/'ai-config.json').read_text())
        self.config(clear_api_key=True)
        self.assertFalse((self.root/'ai-secrets.json').exists())
        self.call.assert_not_called()

    def test_new_settings_round_trip_preserves_saved_key_and_rejects_invalid_limits(self):
        self.config(api_key='secret-test')
        new = {'thinking': 'enabled', 'reasoning_effort': 'max', 'max_tokens': 65536, 'timeout': 300}
        result = self.config(**new)
        self.assertEqual(result.status_code, 200)
        for k, v in new.items(): self.assertEqual(self.client.get('/api/ai/config').json()[k], v)
        self.assertEqual(json.loads((self.root/'ai-secrets.json').read_text())['api_key'], 'secret-test')
        before = (self.root/'ai-config.json').read_bytes()
        for extra in ({'max_tokens': 0}, {'max_tokens': 393217}, {'max_tokens': True},
                      {'max_tokens': 1.5}, {'thinking': 'auto'}, {'reasoning_effort': 'medium'}, {'timeout': 601}):
            with self.subTest(extra=extra):
                self.assertEqual(self.config(**extra).status_code, 422)
                self.assertEqual((self.root/'ai-config.json').read_bytes(), before)
        self.call.assert_not_called()

    def test_legacy_config_load_supplies_new_defaults_without_rewriting(self):
        old = {'base_url': 'https://api.deepseek.com', 'model': 'legacy-model', 'timeout': 180}
        p = self.root/'ai-config.json'; p.write_text(json.dumps(old)); before = p.read_bytes()
        public = self.client.get('/api/ai/config').json()
        self.assertEqual(public['model'], 'legacy-model'); self.assertEqual(public['timeout'], 180)
        self.assertEqual(public['thinking'], 'enabled'); self.assertEqual(public['reasoning_effort'], 'low')
        self.assertEqual(public['max_tokens'], 32768); self.assertEqual(p.read_bytes(), before)
        self.call.assert_not_called()

    def test_success_and_validation_failure_preserve_response_diagnostics(self):
        d = {'finish_reason': 'stop', 'prompt_tokens': 123, 'completion_tokens': 456,
             'reasoning_tokens': 400, 'elapsed_seconds': 2.5}
        self.call.side_effect = lambda payload, config, key: ReviewAnswer({
            'segments': [{'start_unit_id': 0, 'end_unit_id': len(payload['units'])-1}], 'text_warnings': []}, d)
        before = self.cache.read_bytes(); preview = self.review()
        self.assertEqual(preview['diagnostics'], d)
        self.assertEqual(preview['status'], 'ready'); self.assertEqual(self.cache.read_bytes(), before)
        self.call.side_effect = lambda payload, config, key: ReviewAnswer({'segments': [], 'text_warnings': []}, d)
        preview = self.review()
        self.assertEqual(preview['status'], 'error'); self.assertEqual(preview['diagnostics'], d)
        self.assertEqual(self.cache.read_bytes(), before)

    def test_provider_failure_diagnostics_persist_without_applying_or_retrying(self):
        d = {'finish_reason': 'length', 'completion_tokens': 32768, 'reasoning_tokens': 32000,
             'elapsed_seconds': 5.0}
        self.call.side_effect = ReviewError('AI 达到输出预算，原结果未修改', d)
        before = self.cache.read_bytes(); preview = self.review()
        self.assertEqual(preview['status'], 'error'); self.assertEqual(preview['diagnostics'], d)
        self.assertEqual(self.cache.read_bytes(), before); self.assertEqual(self.call.call_count, 1)
        for p in self.reviews.glob('*.json'): self.assertNotIn('secret-test', p.read_text())

    def test_invalid_host_and_key_not_echoed_even_validation_error(self):
        response = self.config(api_key='secret-test', base_url='https://evil.invalid')
        self.assertEqual(response.status_code, 400); self.assertNotIn('secret-test', response.text)
        response = self.config(api_key='secret-test' * 100)
        self.assertEqual(response.status_code, 422); self.assertNotIn('secret-test', response.text)
        self.assertFalse((self.root/'ai-secrets.json').exists())

    def test_ai_responses_not_cached_and_cross_site_key_write_refused(self):
        response = self.client.get('/api/ai/config')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        response = self.client.put('/api/ai/config', json={'api_key': 'secret-test'}, headers={'Origin': 'https://evil.invalid'})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('secret-test', response.text)
        self.assertFalse((self.root/'ai-secrets.json').exists())
        response = self.client.put('/api/ai/config', json={'api_key': 'secret-test'}, headers={'Origin': 'http://testserver'})
        self.assertEqual(response.status_code, 200)

    def test_no_key_no_paid_request_and_queue_guard(self):
        self.assertEqual(self.client.post('/api/ai/reviews', json=self.identity).status_code, 400)
        self.call.assert_not_called()
        self.config(api_key='secret-test')
        self.idle.side_effect = HTTPException(409, 'processing')
        self.assertEqual(self.client.post('/api/ai/reviews', json=self.identity).status_code, 409)
        self.call.assert_not_called()

    def test_preview_does_not_write_apply_restore_without_recognition_or_media_changes(self):
        before = self.cache.read_bytes()
        preview = self.review()
        self.assertEqual(preview['status'], 'ready'); self.assertEqual(len(preview['candidate']), 1)
        self.assertEqual(before, self.cache.read_bytes())
        self.assertNotIn('secret-test', json.dumps(preview))
        history = self.client.post('/api/ai/history', json=self.identity).json()
        self.assertEqual(history['preview']['id'], preview['id'])
        response = self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(json.loads(self.cache.read_text())), 1)
        self.assertEqual((self.uploads/'lesson.mp3').read_bytes(), b'media')
        self.assertTrue(self.client.post('/api/ai/history', json=self.identity).json()['available'])
        response = self.client.post('/api/ai/restore', json=self.identity)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(self.cache.read_text()), self.original)
        self.assertFalse(self.client.post('/api/ai/history', json=self.identity).json()['available'])
        self.assertEqual(self.call.call_count, 1)

    def test_saved_preview_presentation_is_built_on_read_without_rewriting_or_calling_ai(self):
        preview = self.review()
        path = self.reviews / (preview['id'] + '.json')
        saved = path.read_bytes(); original_cache = self.cache.read_bytes()
        result = self.client.get('/api/ai/reviews/' + preview['id']).json()
        self.assertEqual(result['presentation']['rows'][0]['kind'], 'merge')
        self.assertEqual([s['number'] for s in result['presentation']['rows'][0]['before']], [1, 2])
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.cache.read_bytes(), original_cache)
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(self.client.post('/api/ai/history', json=self.identity).json()['preview']['presentation'], result['presentation'])
        record = json.loads(saved); record['candidate'][0]['text'] = 'Unmappable old preview.'
        path.write_text(json.dumps(record)); saved = path.read_bytes()
        result = self.client.get('/api/ai/reviews/' + preview['id']).json()
        self.assertIn('presentation_error', result)
        self.assertNotIn('presentation', result)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.cache.read_bytes(), original_cache)
        self.assertEqual(self.call.call_count, 1)

    def test_preview_merge_undo_reset_changes_preview_only_then_saves_and_restores(self):
        self.call.side_effect = lambda payload, config, key: {'segments': [
            {'start_unit_id': 0, 'end_unit_id': 7}, {'start_unit_id': 8, 'end_unit_id': 14}], 'text_warnings': []}
        original = self.cache.read_bytes(); preview = self.review()
        ai_candidate = copy.deepcopy(preview['candidate'])
        def edit(action, revision, segment_id=0):
            return self.client.post('/api/ai/preview/edit', json={**self.identity, 'review_id': preview['id'],
                'expected_revision': revision, 'action': action, 'segment_id': segment_id})
        merged = edit('merge', 0)
        self.assertEqual(merged.status_code, 200, merged.text)
        merged = merged.json(); self.assertEqual(len(merged['candidate']), 1)
        self.assertIn('know what it feels like', merged['candidate'][0]['text'])
        self.assertTrue(merged['manual_adjusted']); self.assertTrue(merged['can_undo'])
        self.assertEqual(merged['save_state'], 'pending')
        self.assertEqual(self.cache.read_bytes(), original)
        self.assertEqual(edit('merge', 0).status_code, 409)
        self.assertEqual(self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id'],
                         'expected_revision': 0}).status_code, 409)
        undone = edit('undo', 1).json(); self.assertEqual(undone['candidate'], ai_candidate)
        self.assertFalse(undone['can_undo'])
        self.assertEqual(edit('undo', 2).status_code, 409)
        merged = edit('merge', 2).json()
        reset = edit('reset', 3).json(); self.assertEqual(reset['candidate'], ai_candidate)
        merged = edit('merge', 4).json(); self.assertEqual(self.cache.read_bytes(), original)
        applied = self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id'],
                                  'expected_revision': 5})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()['review']['save_state'], 'saved')
        self.assertEqual(len(json.loads(self.cache.read_text())), 1)
        history = self.client.post('/api/ai/history', json=self.identity).json()
        self.assertTrue(history['available']); self.assertEqual(history['preview']['save_state'], 'saved')
        self.assertTrue(history['preview']['presentation'])
        cache_before = self.cache.read_bytes()
        self.assertEqual(self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id'],
                         'expected_revision': 5}).status_code, 200)
        self.assertEqual(self.cache.read_bytes(), cache_before)
        self.assertEqual(edit('merge', 5).status_code, 409)
        self.assertEqual(self.client.post('/api/ai/restore', json=self.identity).status_code, 200)
        self.assertEqual(json.loads(self.cache.read_text()), self.original)
        self.assertEqual(self.client.post('/api/ai/history', json=self.identity).json()['preview']['save_state'], 'pending')
        self.assertEqual(self.call.call_count, 1)

    def test_preview_edit_refuses_manual_locked_segments_stale_cache_and_last_segment(self):
        preview = self.review()
        request = {**self.identity, 'review_id': preview['id'], 'expected_revision': 0,
                   'action': 'merge', 'segment_id': 0}
        self.assertEqual(self.client.post('/api/ai/preview/edit', json=request).status_code, 400)
        self.call.side_effect = lambda payload, config, key: {'segments': payload['current_segments'], 'text_warnings': []}
        preview = self.review(); request['review_id'] = preview['id']
        changed = copy.deepcopy(self.original); changed[0]['text'] = 'Edited by another page.'
        self.cache.write_text(json.dumps(changed)); before = self.cache.read_bytes()
        self.assertEqual(self.client.post('/api/ai/preview/edit', json=request).status_code, 409)
        state = self.client.post('/api/ai/history', json=self.identity).json()['preview']
        self.assertEqual(state['save_state'], 'stale'); self.assertEqual(self.cache.read_bytes(), before)
        changed[0].update(text_edited=True); self.cache.write_text(json.dumps(changed))
        preview = self.review(); request['review_id'] = preview['id']
        before = self.cache.read_bytes()
        self.assertEqual(self.client.post('/api/ai/preview/edit', json=request).status_code, 409)
        self.assertEqual(self.cache.read_bytes(), before)

    def test_preview_clip_uses_candidate_timing_without_applying_or_paid_call(self):
        preview = self.review(); before = self.cache.read_bytes()
        with patch('core.audio.sentence_clip', return_value=b'wav-audio') as renderer:
            response = self.client.post('/api/ai/preview/segment', json={**self.identity,
                'review_id': preview['id'], 'expected_revision': 0, 'segment_id': 0})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.content, b'wav-audio')
            self.assertEqual(response.headers['content-type'], 'audio/wav')
            self.assertEqual(renderer.call_args.args[0], self.uploads/'lesson.mp3')
            self.assertEqual(renderer.call_args.args[1], preview['candidate'])
            self.assertEqual(renderer.call_args.args[4:], (1.0, True))
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertEqual(self.call.call_count, 1)

    def test_applied_preview_after_later_manual_edit_is_marked_stale(self):
        preview = self.review()
        self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']})
        changed = json.loads(self.cache.read_text()); changed[0]['text'] = 'Later correction.'
        self.cache.write_text(json.dumps(changed))
        result = self.client.post('/api/ai/history', json=self.identity).json()
        self.assertFalse(result['available']); self.assertEqual(result['preview']['save_state'], 'stale')

    def test_stale_preview_or_changed_identity_cannot_apply(self):
        preview = self.review()
        self.assertEqual(self.client.post('/api/ai/apply', json={**self.identity, 'name': 'other.mp3', 'review_id': preview['id']}).status_code, 409)
        changed = copy.deepcopy(self.original); changed[0]['text'] = 'Edited.'
        self.cache.write_text(json.dumps(changed))
        self.assertEqual(self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']}).status_code, 409)
        self.assertEqual(json.loads(self.cache.read_text()), changed)

    def test_restore_refuses_later_manual_edit(self):
        preview = self.review()
        self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']})
        changed = json.loads(self.cache.read_text()); changed[0]['text'] = 'Later correction.'
        self.cache.write_text(json.dumps(changed))
        self.assertEqual(self.client.post('/api/ai/restore', json=self.identity).status_code, 409)
        self.assertEqual(json.loads(self.cache.read_text()), changed)

    def test_api_failure_retains_cache_and_no_key_in_preview(self):
        self.call.side_effect = ReviewError('AI failed')
        before = self.cache.read_bytes(); preview = self.review()
        self.assertEqual(preview['status'], 'error')
        self.assertEqual(before, self.cache.read_bytes())
        for p in self.reviews.glob('*.json'): self.assertNotIn('secret-test', p.read_text())

    def test_interrupted_preview_detected_and_latest_only(self):
        first = self.review(); second = self.review()
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(self.client.get('/api/ai/reviews/' + first['id']).status_code, 404)
        p = self.reviews / (second['id'] + '.json'); record = json.loads(p.read_text()); record['status'] = 'processing'
        p.write_text(json.dumps(record))
        self.assertEqual(self.client.post('/api/ai/history', json=self.identity).json()['preview']['status'], 'error')

    def test_failed_cache_save_preserves_original(self):
        preview = self.review(); before = self.cache.read_bytes()
        from core.storage import write_json
        def fail_cache(path, value):
            if path == self.cache: raise OSError('disk')
            return write_json(path, value)
        with patch('api.ai_review.write_json', side_effect=fail_cache):
            with self.assertRaises(OSError): self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']})
        self.assertEqual(self.cache.read_bytes(), before)

    def test_unchanged_ai_answer_does_not_rewrite_cache(self):
        self.call.side_effect = lambda payload, config, key: {'segments': payload['current_segments'], 'text_warnings': []}
        before = self.cache.read_bytes(); mtime = self.cache.stat().st_mtime_ns
        preview = self.review()
        self.assertEqual(preview['changed_boundaries'], 0)
        result = self.client.post('/api/ai/apply', json={**self.identity, 'review_id': preview['id']})
        self.assertEqual(result.json()['status'], 'unchanged')
        self.assertEqual(before, self.cache.read_bytes()); self.assertEqual(mtime, self.cache.stat().st_mtime_ns)


if __name__ == '__main__':
    unittest.main()