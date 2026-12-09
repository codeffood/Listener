import copy
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from main import app
from core import execution, remote
from core.jobs import JobQueue, JobDeferred
from core.settings import DEFAULT_SETTINGS


def options():
    return {k:DEFAULT_SETTINGS[k] for k in ('whisper_model','min_segment_duration','max_segment_duration',
        'merge_threshold','split_by_punctuation','use_srt','end_padding','vad_min_silence_ms')}


def segments():
    return [{'id':0,'start':0.,'end':1.,'speech_start':0.,'speech_end':.9,'text':'Hello.',
             'words':[{'word':' Hello.','start':0.,'end':.9}]}]


class Progress:
    def __init__(self):self.state={};self.stages=[]
    def __call__(self,stage):self.stages.append(stage)
    def update(self,**kw):self.state.update(kw)


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('core.execution.CONFIG_PATH',self.root/'config.json'))
        self.stack.enter_context(patch('core.execution.NODE_PATH',self.root/'node.json'))
        self.audio=self.root/'a.wav';self.audio.write_bytes(b'audio')
        self.config={**execution.DEFAULTS,'remote_host':'127.0.0.1','remote_port':1234,'receive_enabled':True}
        execution.save_config(self.config)
        self.progress=Progress();self.item={'type':'local','name':'a.wav'}
        self.opts={**options(),'execution':remote.execution_snapshot('remote')}
        self.info={**execution.protocol_info(),'node_id':'a'*32,'receive_enabled':True,'models':list(execution.MODELS)}

    def test_configuration_defaults_no_file_write_and_invalid_addresses(self):
        execution.CONFIG_PATH.unlink()
        self.assertEqual(execution.load_config()['default_mode'],'local');self.assertFalse(execution.CONFIG_PATH.exists())
        for extra in [{'remote_host':'0.0.0.0'},{'remote_host':'http://host/path'}, {'remote_port':0},
                      {'workers':9},{'cpu_threads':41},{'remote_host':'host:1234'}, {'remote_host':'x..y'}]:
            with self.subTest(extra=extra),self.assertRaises(ValueError):execution.validate({**self.config,**extra})
        self.assertEqual(remote.remote_url(execution.validate({**self.config,'remote_host':'::1'})), 'http://[::1]:1234')

    def test_auto_falls_back_only_before_dispatch(self):
        self.opts['execution']['mode']='auto'
        with patch('core.remote.capabilities',side_effect=remote.Unavailable()):
            self.assertIsNone(remote.remote_transcribe(self.item,self.opts,self.progress,self.audio))
        self.assertEqual(self.progress.state['actual'],'local');self.assertNotIn('request_id',self.progress.state)

    def test_remote_down_is_explicit_error_not_local_fallback(self):
        with patch('core.remote.capabilities',side_effect=remote.Unavailable()),self.assertRaises(ValueError):
            remote.remote_transcribe(self.item,self.opts,self.progress,self.audio)
        self.assertNotIn('request_id',self.progress.state)

    def test_lost_submit_response_reuses_same_id_and_cannot_fallback(self):
        self.opts['execution']['mode']='auto';submitted=[]
        def send(base,path,payload=None,**kw):
            submitted.append(json.loads(kw['raw'].split(b'\r\n\r\n')[1].split(b'\r\n--')[0])['request_id'])
            raise remote.Unavailable()
        with patch('core.remote.capabilities',return_value=self.info),patch('core.remote.request',side_effect=send):
            for _ in range(2):
                with self.assertRaises(JobDeferred):remote.remote_transcribe(self.item,self.opts,self.progress,self.audio)
        self.assertEqual(submitted[0],submitted[1]);self.assertEqual(self.progress.state['actual'],'remote')

    def test_success_verifies_source_options_and_result_then_releases(self):
        def send(base,path,payload=None,**kw):
            if path=='/api/compute/upload':return {'request_id':self.progress.state['request_id']}
            if path.endswith('/result'):return {'request_id':self.progress.state['request_id'],
                'source':self.progress.state['source'],'options':options(),'segments':segments()}
            return {'request_id':self.progress.state['request_id'],'status':'done'}
        with patch('core.remote.capabilities',return_value=self.info),patch('core.remote.request',side_effect=send) as requests:
            self.assertEqual(remote.remote_transcribe(self.item,self.opts,self.progress,self.audio),segments())
            remote.finish_remote(self.progress)
            self.assertTrue(requests.call_args.args[1].endswith('/release'))

    def test_node_mismatch_after_dispatch_cannot_submit_again(self):
        self.progress.state={'request_id':'b'*32,'remote_node':'c'*32,'remote_base':'http://localhost','actual':'remote'}
        with patch('core.remote.capabilities',return_value=self.info),patch('core.remote.request') as send,self.assertRaises(ValueError):
            remote.remote_transcribe(self.item,self.opts,self.progress,self.audio)
        send.assert_not_called()

    def test_disabling_new_receive_does_not_block_existing_result_poll(self):
        self.progress.state={'request_id':'b'*32,'remote_id':'b'*32,'remote_node':'a'*32,
            'remote_base':'http://localhost','actual':'remote','source':remote.source_descriptor(self.item,self.audio)}
        self.info['receive_enabled']=False
        def send(base,path,payload=None,**kw):
            if path.endswith('/info'):return self.info
            if path.endswith('/result'):return {'request_id':'b'*32,'source':self.progress.state['source'],
                'options':options(),'segments':segments()}
            return {'request_id':'b'*32,'status':'done'}
        with patch('core.remote.request',side_effect=send):
            self.assertEqual(remote.remote_transcribe(self.item,self.opts,self.progress,self.audio),segments())

    def test_execution_address_can_change_without_moving_already_dispatched_tasks(self):
        q=JobQueue(self.root/'q.sqlite3',lambda *args:1)
        q.submit([self.item],self.opts,start=False)
        with patch('api.jobs.queue',q):
            client=TestClient(app)
            response=client.put('/api/execution/config',json={**self.config,'remote_port':4321})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(client.put('/api/execution/config',json={**self.config,'workers':2}).status_code,409)
        saved=q.get(q.selection()[0]);self.assertTrue(json.loads(saved['options'])['execution']['url'].endswith(':1234'))

    def test_nas_metadata_only_no_media_or_credentials(self):
        item={'type':'nas','nas_idx':0,'path':'/BBC/test.mp3'}
        nas={'url':'http://nas.invalid','username':'user','password':'never-send-password','root':'/BBC'}
        self.info['nas_sources']={'0':execution.nas_fingerprint(nas)}
        def send(base,path,payload=None,**kw):
            if path=='/api/compute/tasks':
                self.assertNotIn('never-send-password',json.dumps(payload));self.assertNotIn('raw',kw)
                return {'request_id':self.progress.state['request_id']}
            return {'request_id':self.progress.state['request_id'],'status':'queued','stage':'等待','position':2}
        with patch('api.webdav._get_nas',return_value=nas),patch('core.webdav.get_client') as client,\
             patch('core.remote.capabilities',return_value=self.info),patch('core.remote.request',side_effect=send):
            client.return_value.info.return_value={'size':10,'modified':'x'}
            with self.assertRaises(JobDeferred) as caught:remote.remote_transcribe(item,self.opts,self.progress)
            self.assertIn('2',str(caught.exception))

    def test_result_validation_rejects_bad_text_time_words(self):
        import numpy as np
        valid=segments();valid[0]['words'][0]['end']=np.float64(.9)
        self.assertEqual(remote.validated_result(valid),valid)
        for result in [[], [{'id':0,'start':0,'end':1,'text':''}], [{'id':1,'start':0,'end':1,'text':'x'}],
                       [{'id':0,'start':True,'end':1,'text':'x'}], [{'id':0,'start':0,'end':1,'text':'x','words':[{}]}]]:
            with self.subTest(result=result),self.assertRaises(ValueError):remote.validated_result(result)

    def test_cancel_unconfirmed_and_retry_unknown_leave_local_task_untouched(self):
        from api.jobs import safe_action
        q=JobQueue(self.root/'q.sqlite3',lambda *args:1)
        jid=q.submit([self.item],self.opts,start=False)['job_ids'][0]
        state={'request_id':'c'*32,'remote_base':'http://worker','actual':'remote'}
        with q._connect() as c:
            c.execute("UPDATE jobs SET status='remote_wait',state=? WHERE id=?",(json.dumps(state),jid))
        with patch('api.jobs.queue',q),patch('core.remote.request',side_effect=remote.Unavailable()):
            for action in ['cancel','delete','retry']:
                with self.assertRaises(ValueError):safe_action(jid,action)
            self.assertEqual(q.get(jid)['status'],'remote_wait')
            with q._connect() as c:c.execute("UPDATE jobs SET status='error' WHERE id=?",(jid,))
            with self.assertRaises(ValueError):safe_action(jid,'retry','local')
            self.assertEqual(q.report()['total'],1)

    def test_retry_explicit_remote_failure_can_override_to_local(self):
        from api.jobs import safe_action
        q=JobQueue(self.root/'q.sqlite3',lambda *args:1)
        jid=q.submit([self.item],self.opts,start=False)['job_ids'][0]
        with q._connect() as c:
            c.execute("UPDATE jobs SET status='error',state=? WHERE id=?",(json.dumps({'request_id':'c'*32,'remote_base':'http://worker'}),jid))
        with patch('api.jobs.queue',q),patch.object(q,'start'),patch('core.remote.request',return_value={'status':'error'}):
            result=safe_action(jid,'retry','local')
        self.assertEqual(json.loads(q.get(result['job_ids'][0])['options'])['execution']['mode'],'local')

    def test_compute_budget_nonblocking_enforces_node_local_limit(self):
        pool=execution.ResourcePool()
        execution.save_config({**self.config,'workers':2,'parallel_enabled':True})
        self.assertTrue(pool.try_acquire());self.assertTrue(pool.try_acquire());self.assertFalse(pool.try_acquire())
        pool.release();self.assertTrue(pool.try_acquire());pool.release();pool.release()


class ComputeApiTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('core.execution.CONFIG_PATH',self.root/'config.json'))
        self.stack.enter_context(patch('core.execution.NODE_PATH',self.root/'node.json'))
        self.stack.enter_context(patch('api.compute.ROOT',self.root/'compute'))
        self.q=JobQueue(self.root/'queue.sqlite3',lambda i,o,p:__import__('api.compute',fromlist=['run_compute']).run_compute(i,o,p))
        self.addCleanup(self.q.stop);self.stack.enter_context(patch('api.jobs.queue',self.q));self.stack.enter_context(patch.object(self.q,'start'))
        execution.save_config({**execution.DEFAULTS,'receive_enabled':True})
        self.client=TestClient(app);self.id=uuid.uuid4().hex
        self.media=b'audio';self.srt=b'1\n00:00:00,000 --> 00:00:01,000\nHello.'
        self.metadata={'request_id':self.id,'caller_node':'a'*32,'source':{'type':'upload','name':'test.wav',
            'size':len(self.media),'sha256':hashlib.sha256(self.media).hexdigest()},'options':options(),**execution.protocol_info()}

    def submit(self):
        return self.client.post('/api/compute/upload',data={'metadata':json.dumps(self.metadata)},
                                files={'file':('test.wav',self.media,'application/octet-stream')})

    def test_upload_dedup_result_release_no_file_library_dependency(self):
        first=self.submit();self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(self.submit().json()['request_id'],self.id);self.assertEqual(self.q.report()['total'],1)
        with patch('core.transcriber.transcribe',return_value=segments()) as transcribe:
            self.q.process_one();self.assertEqual(transcribe.call_args.kwargs['model_name'],options()['whisper_model'])
        result=self.client.get(f'/api/compute/tasks/{self.id}/result')
        self.assertEqual(result.status_code,200,result.text);self.assertEqual(result.json()['source'],self.metadata['source'])
        self.assertFalse((self.root/'compute'/(self.id+'.wav')).exists())
        self.assertEqual(self.client.post(f'/api/compute/tasks/{self.id}/release').status_code,200)
        self.assertEqual(self.client.get(f'/api/compute/tasks/{self.id}').json()['status'],'expired')
        self.assertEqual(self.submit().json()['status'],'expired');self.assertEqual(self.q.report()['total'],1)

    def test_disallowed_or_version_mismatch_requests_do_not_run(self):
        execution.save_config(execution.DEFAULTS);self.assertEqual(self.submit().status_code,403)
        execution.save_config({**execution.DEFAULTS,'receive_enabled':True})
        self.metadata['algorithm']='bad';self.assertEqual(self.submit().status_code,409)
        self.metadata['algorithm']=execution.protocol_info()['algorithm'];self.metadata['source']['name']='../test.wav'
        self.assertEqual(self.submit().status_code,400);self.assertEqual(self.q.report()['total'],0)

    def test_uncommitted_upload_failure_is_cleaned_and_does_not_queue(self):
        with patch('api.compute.write_json',side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):self.submit()
        self.assertFalse(list((self.root/'compute').glob('*.wav')))
        self.assertEqual(self.q.report()['total'],0)

    def test_upload_hash_failure_never_queues(self):
        self.metadata['source']['sha256']='0'*64;self.assertEqual(self.submit().status_code,400)
        self.assertEqual(self.q.report()['total'],0)

    def test_receive_task_does_not_use_library_cache_or_forward_remote(self):
        execution.save_config({**execution.load_config(),'default_mode':'remote','remote_host':'127.0.0.1','remote_port':9999})
        self.submit()
        with patch('core.transcriber.transcribe',return_value=segments()),patch('core.remote.remote_transcribe') as forwarding:
            self.q.process_one()
        forwarding.assert_not_called()
        self.assertEqual(self.client.get(f'/api/compute/tasks/{self.id}').json()['status'],'done')

    def test_duplicate_submission_with_changed_options_is_rejected(self):
        self.submit();self.metadata['options']['max_segment_duration']=6
        self.assertEqual(self.submit().status_code,409);self.assertEqual(self.q.report()['total'],1)

    def test_srt_forwarded_without_new_recognition_options(self):
        self.metadata['options']['use_srt']=True
        self.metadata['source']['srt_sha256']=hashlib.sha256(self.srt).hexdigest()
        response=self.client.post('/api/compute/upload',data={'metadata':json.dumps(self.metadata)},files={
            'file':('test.wav',self.media),'subtitle':('test.srt',self.srt)})
        self.assertEqual(response.status_code,200,response.text)
        with patch('core.transcriber.transcribe',return_value=segments()) as transcribe:
            self.q.process_one();self.assertTrue(transcribe.call_args.kwargs['use_srt'])
            self.assertTrue(transcribe.call_args.kwargs['srt_path'].endswith('.srt'))

    def test_cancel_is_idempotent_and_processing_protected(self):
        self.submit();url=f'/api/compute/tasks/{self.id}/cancel'
        self.assertEqual(self.client.post(url).status_code,200);self.assertEqual(self.client.post(url).status_code,200)
        self.assertFalse((self.root/'compute'/(self.id+'.wav')).exists())
        self.id=uuid.uuid4().hex;self.metadata['request_id']=self.id;self.submit()
        jid=self.q.report()['active'][0]['id']
        with self.q._connect() as c:c.execute("UPDATE jobs SET status='processing' WHERE id=?",(jid,))
        self.assertEqual(self.client.post(f'/api/compute/tasks/{self.id}/cancel').status_code,409)
        self.assertEqual(self.client.post(f'/api/compute/tasks/{self.id}/release').status_code,409)

    def test_bulk_partial_results_selection_and_compute_file_cleanup(self):
        self.submit();jid=self.q.report()['active'][0]['id']
        another=self.q.submit([{'type':'local','name':'local.wav'}],start=False)['job_ids'][0]
        with self.q._connect() as c:c.execute("UPDATE jobs SET status='processing' WHERE id=?",(another,))
        self.assertEqual(len(self.client.get('/api/jobs/selection').json()['ids']),2)
        response=self.client.post('/api/jobs/bulk',json={'action':'delete','ids':[jid,another,'missing']})
        self.assertEqual(response.status_code,200,response.text);result=response.json()
        self.assertEqual(result['succeeded'],1);self.assertEqual(result['skipped'],2)
        self.assertFalse((self.root/'compute'/(self.id+'.wav')).exists())

    def test_expiry_keeps_active_and_tombstone_prevents_resubmission(self):
        from api.compute import cleanup_expired,path_for
        self.submit();p=path_for(self.id);record=json.loads(p.read_text());record['created']=0;p.write_text(json.dumps(record))
        cleanup_expired();self.assertEqual(self.client.get(f'/api/compute/tasks/{self.id}').json()['status'],'queued')
        self.q.cancel(record['queue_id']);cleanup_expired()
        self.assertEqual(self.client.get(f'/api/compute/tasks/{self.id}').json()['status'],'expired')

    def test_nas_requires_matching_configuration_and_allowed_root(self):
        nas={'url':'http://nas','username':'u','password':'private','root':'/BBC'}
        self.metadata['source']={'type':'nas','nas_idx':0,'path':'/BBC/test.mp3',
             'nas_fingerprint':execution.nas_fingerprint(nas),'version':{'size':'4','modified':'x','etag':''}}
        with patch('api.webdav._get_nas',return_value=nas),patch('core.webdav.get_client') as client,\
             patch('core.webdav.download_file') as download,patch('core.transcriber.transcribe',return_value=segments()):
            client.return_value.info.return_value={'size':4,'modified':'x'}
            download.side_effect=lambda u,n,p,r,l:Path(l).write_bytes(b'test')
            response=self.client.post('/api/compute/tasks',json=self.metadata);self.assertEqual(response.status_code,200,response.text)
            self.q.process_one();self.assertEqual(self.client.get(f'/api/compute/tasks/{self.id}').json()['status'],'done')
            self.assertEqual(download.call_count,1)
        self.assertNotIn('private',self.q.path.read_bytes().decode(errors='ignore'))
        self.metadata['request_id']=uuid.uuid4().hex;self.metadata['source']['path']='/private/test.mp3'
        with patch('api.webdav._get_nas',return_value=nas):
            self.assertEqual(self.client.post('/api/compute/tasks',json=self.metadata).status_code,400)


class ParallelQueueTests(unittest.TestCase):
    def test_workers_run_concurrently_without_claiming_same_job(self):
        with tempfile.TemporaryDirectory() as directory:
            lock=threading.Lock();running=[];calls=[];started=threading.Event();release=threading.Event()
            def run(item,options,progress):
                with lock:
                    running.append(item['name']);calls.append(item['name'])
                    if len(running)==2:started.set()
                release.wait(3)
                with lock:running.remove(item['name'])
                return 1
            q=JobQueue(Path(directory)/'q.sqlite3',run,workers=lambda:2)
            try:
                q.submit([{'type':'local','name':str(i)} for i in range(4)])
                self.assertTrue(started.wait(2));release.set()
                for _ in range(100):
                    if q.report()['counts']['done']==4:break
                    time.sleep(.02)
                self.assertEqual(len(calls),4);self.assertEqual(len(set(calls)),4)
            finally:release.set();q.stop()

    def test_remote_state_survives_queue_restart_and_wait_is_not_clearable(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'q.sqlite3';seen=[]
            def run(item,options,progress):
                if not progress.state:
                    progress.update(request_id='a'*32);raise JobDeferred('waiting')
                seen.append(progress.state['request_id']);return 1
            q=JobQueue(path,run);q.submit([{'type':'local','name':'a'}],start=False);q.process_one()
            self.assertEqual(q.clear_finished(),0);self.assertEqual(q.report()['counts']['remote_wait'],1)
            with q._connect() as c:c.execute('UPDATE jobs SET next_attempt=0')
            restarted=JobQueue(path,run);restarted.process_one()
            self.assertEqual(seen,['a'*32]);self.assertEqual(restarted.report()['counts']['done'],1)


if __name__=='__main__':unittest.main()