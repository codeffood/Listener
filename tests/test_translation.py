import copy
from contextlib import ExitStack
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from main import app
from core import translation,ai_config
from core.ai_review import ReviewError,ReviewAnswer
from api.ai_review import _request_lock


class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.uploads=self.root/'uploads';self.uploads.mkdir()
        self.cache=self.uploads/'lesson.json'
        self.original=[{'id':0,'start':0,'end':3,'text':'She says the situation still sticks with her.'},
                       {'id':1,'start':3,'end':5,'text':'Hello again.'}]
        self.cache.write_text(json.dumps(self.original));(self.uploads/'lesson.mp3').write_bytes(b'media')
        self.library=self.root/'library.json';self.library.write_text('[{"type":"local","name":"lesson.mp3"}]')
        for module in ('api.files','api.library'):self.stack.enter_context(patch(module+'.UPLOAD_DIR',self.uploads))
        self.stack.enter_context(patch('api.library.LIBRARY_PATH',self.library))
        self.stack.enter_context(patch('api.jobs.ensure_idle'))
        self.stack.enter_context(patch('api.translation.ROOT',self.root/'translations'))
        self.stack.enter_context(patch('api.translation.REQUESTS',self.root/'requests'))
        self.stack.enter_context(patch('core.ai_config.CONFIG_PATH',self.root/'ai-config.json'))
        self.stack.enter_context(patch('core.ai_config.SECRET_PATH',self.root/'ai-secrets.json'))
        self.call=self.stack.enter_context(patch('core.translation.call_deepseek',side_effect=lambda payload,config,key,**kw:
            ReviewAnswer({'translations':[{'id':i,'zh':'中文第'+str(i)+'行'} for i in payload['requested_ids']]},
                         {'finish_reason':'stop','completion_tokens':20})))
        self.client=TestClient(app);self.identity={'type':'local','name':'lesson.mp3','nas_idx':-1,'path':''}

    def start(self,force=False):
        ai_config.save_config(ai_config.DEFAULT_CONFIG,key='test-private-key')
        response=self.client.post('/api/ai/translations',json={**self.identity,'force':force})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def test_save_full_context_line_alignment_and_cache_no_rewrite_or_extra_call(self):
        before=self.cache.read_bytes();result=self.start()
        self.assertEqual(self.client.get('/api/ai/translations/'+result['id']).json()['status'],'done')
        status=self.client.post('/api/ai/translations/status',json=self.identity).json()
        self.assertEqual(status['translations'],['中文第0行','中文第1行'])
        payload=self.call.call_args.args[0]
        self.assertEqual(payload['lines'],[{'id':i,'text':s['text']} for i,s in enumerate(self.original)])
        self.assertNotIn('start',json.dumps(payload));self.assertNotIn('test-private-key',json.dumps(payload))
        config=self.call.call_args.args[1];self.assertEqual(config['thinking'],'disabled');self.assertEqual(config['max_tokens'],8192)
        self.assertEqual(ai_config.load_config()['thinking'],'enabled')
        self.assertEqual(self.cache.read_bytes(),before)
        self.assertEqual(self.start()['status'],'cached');self.assertEqual(self.call.call_count,1)
        for p in self.root.rglob('*.json'):
            if p.name!='ai-secrets.json':self.assertNotIn('test-private-key',p.read_text())

    def test_incomplete_repeated_or_invalid_ids_never_save(self):
        bads=[{}, {'translations':[]}, {'translations':[{'id':0,'zh':'中文'}]},
              {'translations':[{'id':0,'zh':'中文'},{'id':0,'zh':'重复'}]},
              {'translations':[{'id':True,'zh':'中文'},{'id':1,'zh':'中文'}]},
              {'translations':[{'id':0,'zh':''},{'id':1,'zh':'中文'}]}]
        for answer in bads:
            with self.subTest(answer=answer):
                self.call.side_effect=lambda *a,**k:answer
                result=self.start()
                self.assertEqual(self.client.get('/api/ai/translations/'+result['id']).json()['status'],'error')
                self.assertFalse(list((self.root/'translations').glob('*.json')))

    def test_changed_english_during_request_refuses_save_and_keeps_original_metadata(self):
        def change(payload,*args,**kw):
            changed=copy.deepcopy(self.original);changed[0]['text']='Edited English.'
            self.cache.write_text(json.dumps(changed))
            return {'translations':[{'id':0,'zh':'旧中文'},{'id':1,'zh':'中文'}]}
        self.call.side_effect=change;result=self.start()
        status=self.client.get('/api/ai/translations/'+result['id']).json()
        self.assertEqual(status['status'],'error');self.assertIn('发生变化',status['error'])
        self.assertFalse(list((self.root/'translations').glob('*.json')))
        self.assertEqual(json.loads(self.cache.read_text())[0]['text'],'Edited English.')

    def test_manual_edit_invalidates_only_that_line_and_translates_missing_using_full_context(self):
        self.start()
        changed=copy.deepcopy(self.original);changed[0]['text']='Corrected line.';self.cache.write_text(json.dumps(changed))
        status=self.client.post('/api/ai/translations/status',json=self.identity).json()
        self.assertEqual(status['translations'],['','中文第1行'])
        self.start();self.assertEqual(self.call.call_args.args[0]['requested_ids'],[0])
        self.assertEqual(len(self.call.call_args.args[0]['lines']),2)

    def test_reindex_merge_split_time_only_and_repeated_identical_lines(self):
        self.original[1]['text']=self.original[0]['text'];self.cache.write_text(json.dumps(self.original));self.start()
        status=self.client.post('/api/ai/translations/status',json=self.identity).json()
        self.assertEqual(status['translations'],['中文第0行','中文第1行'])
        changed=copy.deepcopy(self.original);changed[0]['start']=.2;self.cache.write_text(json.dumps(changed))
        self.assertEqual(self.client.post('/api/ai/translations/status',json=self.identity).json()['translations'],status['translations'])
        changed=[{'id':0,'start':0,'end':5,'text':self.original[0]['text']+' '+self.original[1]['text']}]
        self.cache.write_text(json.dumps(changed))
        self.assertEqual(self.client.post('/api/ai/translations/status',json=self.identity).json()['translations'],[''])

    def test_missing_key_locked_ai_and_upstream_error_keep_data(self):
        response=self.client.post('/api/ai/translations',json=self.identity)
        self.assertEqual(response.status_code,400);self.call.assert_not_called()
        _request_lock.acquire()
        try:self.assertEqual(self.client.post('/api/ai/translations',json=self.identity).status_code,409)
        finally:_request_lock.release()
        self.call.side_effect=ReviewError('接口超时',{'error_type':'timeout'})
        result=self.start();status=self.client.get('/api/ai/translations/'+result['id']).json()
        self.assertEqual(status['status'],'error');self.assertEqual(status['diagnostics']['error_type'],'timeout')

    def test_failed_forced_translation_keeps_existing_saved_translations(self):
        self.start();saved=list((self.root/'translations').glob('*.json'))[0];before=saved.read_bytes()
        self.call.side_effect=ReviewError('模型返回截断')
        req=self.start(force=True)
        self.assertEqual(self.client.get('/api/ai/translations/'+req['id']).json()['status'],'error')
        self.assertEqual(saved.read_bytes(),before)
        self.assertEqual(self.client.post('/api/ai/translations/status',json=self.identity).json()['translations'],['中文第0行','中文第1行'])

    def test_archiving_and_restoring_keeps_translation_sidecar(self):
        self.start();before=self.cache.read_bytes();archive=self.root/'archive';folder=archive/'BBC';folder.mkdir(parents=True)
        with patch('api.archive.ARCHIVE_DIR',archive):
            entry={'type':'local','name':'lesson.mp3','archived':True,'archive_folder':'BBC'}
            self.library.write_text(json.dumps([entry]))
            (self.uploads/'lesson.mp3').replace(folder/'lesson.mp3');self.cache.replace(folder/'lesson.json')
            status=self.client.post('/api/ai/translations/status',json=self.identity)
            self.assertEqual(status.status_code,200,status.text)
            self.assertEqual(status.json()['translations'],['中文第0行','中文第1行'])
            entry.pop('archived');entry.pop('archive_folder');self.library.write_text(json.dumps([entry]))
            (folder/'lesson.mp3').replace(self.uploads/'lesson.mp3');(folder/'lesson.json').replace(self.cache)
            self.assertEqual(self.client.post('/api/ai/translations/status',json=self.identity).json()['translations'],status.json()['translations'])
            self.assertEqual(self.cache.read_bytes(),before)

    def test_duplicate_lines_context_change_does_not_swap_meanings(self):
        source=['Right.','A sentence.','Right.'];keys=translation.row_keys(source)
        saved={'entries':{keys[0]:{'source_text':'Right.','zh':'正确。'},keys[2]:{'source_text':'Right.','zh':'好的。'}}}
        self.assertEqual(translation.aligned(source,saved),['正确。','','好的。'])
        self.assertEqual(translation.aligned(['Right.','Different sentence.','Right.'],saved),['','',''])

    def test_nas_archive_restore_uses_same_identity_without_mixing_video_or_another_nas(self):
        from api.translation import location
        a={'type':'nas','nas_idx':0,'path':'/lesson.mp3','name':''}
        from api.ai_review import Identity
        self.assertNotEqual(location(Identity(**a),'nas0'),location(Identity(**{**a,'path':'/lesson.video.mp4'}),'nas0'))
        self.assertNotEqual(location(Identity(**a),'nas0'),location(Identity(**{**a,'nas_idx':1}),'nas1'))

    def test_translation_request_uses_non_thinking_json_text_only_and_ignores_review_effort(self):
        from core.translation import translate, prepare
        payload=prepare([s['text'] for s in self.original],[0,1])
        from core.ai_review import call_deepseek
        with patch('core.translation.call_deepseek',call_deepseek),patch('core.ai_review.urllib.request.build_opener') as network:
            network.return_value.open.return_value.__enter__.return_value.read.return_value=json.dumps({
                'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'translations':[{'id':0,'zh':'中文'},{'id':1,'zh':'你好'}]})}}],
                'usage':{'prompt_tokens':20,'completion_tokens':10}}).encode()
            result,stats=translate(payload,ai_config.DEFAULT_CONFIG,'test-private-key')
            body=json.loads(network.return_value.open.call_args.args[0].data)
            self.assertEqual(body['thinking'],{'type':'disabled'});self.assertNotIn('reasoning_effort',body)
            self.assertEqual(body['max_tokens'],8192);self.assertEqual(body['response_format'],{'type':'json_object'})
            self.assertIn('translate',body['messages'][0]['content'].lower())
            self.assertNotIn('word_timestamps',json.dumps(body));self.assertNotIn('test-private-key',json.dumps(body))
            self.assertEqual(len(result),2);self.assertEqual(stats['completion_tokens'],10)


if __name__=='__main__':unittest.main()