import copy
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from fastapi.testclient import TestClient
from main import app
from test_ai_review import sample


class AINasTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.cache=self.root/'nas';(self.cache/'0').mkdir(parents=True)
        self.library=self.root/'library.json'
        self.entries=[{'type':'nas','nas_idx':0,'path':'/BBC/lesson.mp3','name':'lesson.mp3'},
                      {'type':'nas','nas_idx':0,'path':'/BBC/lesson.video.mp4','name':'lesson.video.mp4'}]
        self.library.write_text(json.dumps(self.entries))
        self.original=sample()
        for name in ('lesson','lesson.video'):(self.cache/'0'/f'{name}.json').write_text(json.dumps(self.original))
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('api.library.LIBRARY_PATH',self.library))
        for module in ('api.library','api.webdav'):self.stack.enter_context(patch(module+'.NAS_CACHE_DIR',self.cache))
        self.stack.enter_context(patch('api.ai_review.REVIEW_DIR',self.root/'reviews'))
        self.stack.enter_context(patch('core.ai_config.CONFIG_PATH',self.root/'ai-config.json'))
        self.stack.enter_context(patch('core.ai_config.SECRET_PATH',self.root/'ai-secrets.json'))
        self.stack.enter_context(patch('core.settings.SETTINGS_PATH',self.root/'settings.json'))
        self.nas={'url':'http://nas.invalid','username':'test','password':'NAS-secret'}
        self.stack.enter_context(patch('api.webdav._get_nas',side_effect=lambda index:self.nas))
        self.stack.enter_context(patch('api.jobs.ensure_idle'))
        self.call=self.stack.enter_context(patch('api.ai_review.call_deepseek',side_effect=lambda payload,config,key:
            {'segments':[{'start_unit_id':0,'end_unit_id':len(payload['units'])-1}],'text_warnings':[]}))
        self.client=TestClient(app)
        self.client.put('/api/ai/config',json={'api_key':'AI-secret'})
        self.identity={'type':'nas','nas_idx':0,'path':'/BBC/lesson.mp3','name':''}

    def review(self):
        response=self.client.post('/api/ai/reviews',json=self.identity)
        self.assertEqual(response.status_code,200,response.text)
        return self.client.get('/api/ai/reviews/'+response.json()['id']).json()

    def test_nas_mp3_apply_does_not_touch_video_or_send_path_credentials(self):
        video=self.cache/'0/lesson.video.json';before=video.read_bytes()
        result=self.review()
        payload=self.call.call_args.args[0]
        for value in ('/BBC/','nas.invalid','NAS-secret','AI-secret'):self.assertNotIn(value,json.dumps(payload))
        response=self.client.post('/api/ai/apply',json={**self.identity,'review_id':result['id']})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(video.read_bytes(),before)
        self.assertEqual(self.client.post('/api/ai/restore',json=self.identity).status_code,200)

    def test_nas_preview_merge_and_clip_never_change_other_media_or_reidentify(self):
        self.call.side_effect = lambda payload,config,key: {'segments':payload['current_segments'],'text_warnings':[]}
        result=self.review();original=(self.cache/'0/lesson.json').read_bytes();video=(self.cache/'0/lesson.video.json').read_bytes()
        req={**self.identity,'review_id':result['id'],'expected_revision':0,'action':'merge','segment_id':0}
        merged=self.client.post('/api/ai/preview/edit',json=req)
        self.assertEqual(merged.status_code,200,merged.text);self.assertEqual(len(merged.json()['candidate']),1)
        source=self.root/'cached-audio.mp3';source.write_bytes(b'media')
        with patch('api.webdav._nas_audio_path',return_value=source), patch('core.audio.sentence_clip',return_value=b'wav') as renderer, patch('api.webdav.wdav.download_bytes') as download:
            response=self.client.post('/api/ai/preview/segment',json={**self.identity,'review_id':result['id'],
                'expected_revision':1,'segment_id':0})
            self.assertEqual(response.status_code,200,response.text);self.assertEqual(renderer.call_args.args[0],source)
            download.assert_not_called()
        self.assertEqual((self.cache/'0/lesson.json').read_bytes(),original)
        self.assertEqual((self.cache/'0/lesson.video.json').read_bytes(),video)
        self.assertEqual(self.call.call_count,1)

    def test_nas_configuration_change_refuses_preview_application(self):
        result=self.review();self.nas['url']='http://changed.invalid'
        before=(self.cache/'0/lesson.json').read_bytes()
        self.assertEqual(self.client.post('/api/ai/apply',json={**self.identity,'review_id':result['id']}).status_code,409)
        self.assertEqual((self.cache/'0/lesson.json').read_bytes(),before)

    def test_ambiguous_nas_stem_refused_before_paid_request(self):
        self.entries.append({'type':'nas','nas_idx':0,'path':'/Other/lesson.mp3','name':'lesson.mp3'})
        self.library.write_text(json.dumps(self.entries))
        self.assertEqual(self.client.post('/api/ai/reviews',json=self.identity).status_code,409)
        self.call.assert_not_called()

    def test_manual_segment_keeps_its_text_words_and_metadata(self):
        original=copy.deepcopy(self.original)
        original[0].update(text='Fixed text.',text_edited=True,text_revision=4,original_text='Wrong wrong text.')
        (self.cache/'0/lesson.json').write_text(json.dumps(original))
        self.call.side_effect=lambda payload,config,key:{'segments':[{'start_unit_id':0,'end_unit_id':0},
            {'start_unit_id':1,'end_unit_id':len(payload['units'])-1}],'text_warnings':[]}
        result=self.review();self.assertEqual(result['status'],'ready')
        self.assertEqual(result['candidate'][0],original[0])

    def test_ai_cannot_override_manual_locked_segment(self):
        original=copy.deepcopy(self.original);original[0].update(text='Fixed text.',text_edited=True)
        (self.cache/'0/lesson.json').write_text(json.dumps(original));before=(self.cache/'0/lesson.json').read_bytes()
        result=self.review();self.assertEqual(result['status'],'error')
        self.assertEqual((self.cache/'0/lesson.json').read_bytes(),before)


if __name__=='__main__':unittest.main()