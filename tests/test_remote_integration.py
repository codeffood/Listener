import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch

from core import execution,remote
from core.jobs import JobQueue,JobDeferred
from core.settings import DEFAULT_SETTINGS
from test_remote import options


class RemoteIntegrationTests(unittest.TestCase):
    def test_real_nas_path_dispatch_download_and_caller_cache_save(self):
        from api.jobs import run_transcription
        class Dav(BaseHTTPRequestHandler):
            gets=[]
            def do_HEAD(self):
                self.send_response(200);self.send_header('Content-Length','4');self.end_headers()
            def do_GET(self):
                self.gets.append(self.path)
                self.send_response(200);self.send_header('Content-Length','4');self.end_headers();self.wfile.write(b'test')
            def do_PROPFIND(self):
                body=('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:href>'
                      +self.path+'</d:href><d:propstat><d:prop><d:displayname>test.mp3</d:displayname>'
                      '<d:getcontentlength>4</d:getcontentlength><d:getlastmodified>x</d:getlastmodified>'
                      '<d:getetag>v1</d:getetag><d:resourcetype/></d:prop>'
                      '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>').encode()
                self.send_response(207);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        dav=ThreadingHTTPServer(('127.0.0.1',0),Dav)
        thread=threading.Thread(target=dav.serve_forever,daemon=True);thread.start()
        with tempfile.TemporaryDirectory(prefix='listener-nas-integration-') as temp:
            root=Path(temp);server_root=root/'server';caller_root=root/'caller'
            for p in [server_root,caller_root]:p.mkdir();(p/'data').mkdir()
            nas={'url':f'http://127.0.0.1:{dav.server_port}','username':'reader','password':'test-password','root':'/BBC'}
            (server_root/'data/settings.json').write_text(json.dumps({**DEFAULT_SETTINGS,'nas_list':[nas]}))
            (server_root/'data/execution-config.json').write_text(json.dumps({**execution.DEFAULTS,'receive_enabled':True}))
            with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
            process=subprocess.Popen([sys.executable,str(Path(__file__).with_name('remote_instance.py')),str(server_root),str(port)],
                                     stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            try:
                base=f'http://127.0.0.1:{port}'
                for _ in range(1200):
                    if process.poll() is not None:raise AssertionError(process.stderr.read().decode(errors='replace'))
                    try:remote.request(base,'/api/compute/info');break
                    except remote.Unavailable:time.sleep(.05)
                else:raise AssertionError('Isolated NAS worker did not start within 60 seconds')
                library=caller_root/'library.json';item={'type':'nas','name':'test.mp3','nas_idx':0,'path':'/BBC/test.mp3'}
                library.write_text(json.dumps([item]));cache=caller_root/'nas';(cache/'0').mkdir(parents=True)
                with patch('core.execution.CONFIG_PATH',caller_root/'data/execution-config.json'),\
                     patch('core.execution.NODE_PATH',caller_root/'data/execution-node.json'),\
                     patch('api.library.LIBRARY_PATH',library),patch('api.webdav.NAS_CACHE_DIR',cache),\
                     patch('api.webdav._get_nas',return_value=nas):
                    execution.save_config({**execution.DEFAULTS,'remote_host':'127.0.0.1','remote_port':port})
                    q=JobQueue(caller_root/'q.sqlite3',run_transcription)
                    jid=q.submit([item],{**options(),'execution':remote.execution_snapshot('remote')},start=False)['job_ids'][0]
                    for _ in range(100):
                        with q._connect() as c:c.execute('UPDATE jobs SET next_attempt=0')
                        q.process_one()
                        if q.get(jid)['status'] in ('done','error'):break
                        time.sleep(.05)
                    self.assertEqual(q.get(jid)['status'],'done',q.get(jid)['message'])
                    self.assertEqual(json.loads((cache/'0/test.json').read_text())[0]['text'],'Hello from the remote worker.')
                    self.assertEqual(Dav.gets,['/BBC/test.mp3'])
                    self.assertFalse((server_root/'data/library.json').exists())
                    self.assertFalse((cache/'audio').exists())
            finally:
                process.terminate()
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:process.kill();process.wait()
                if process.stderr:process.stderr.close()
                dav.shutdown();dav.server_close();thread.join(2)

    def test_real_http_upload_dispatch_receive_result_release_and_caller_restart(self):
        with tempfile.TemporaryDirectory(prefix='listener-remote-integration-') as temp:
            root=Path(temp);server_root=root/'server';caller_root=root/'caller'
            for p in (server_root,caller_root):p.mkdir();(p/'data').mkdir()
            server_config={**execution.DEFAULTS,'receive_enabled':True,'node_name':'Test worker','workers':2}
            (server_root/'data/execution-config.json').write_text(json.dumps(server_config))
            with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
            process=subprocess.Popen([sys.executable,str(Path(__file__).with_name('remote_instance.py')),str(server_root),str(port)],
                                     stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            base=f'http://127.0.0.1:{port}'
            try:
                for _ in range(1200):
                    if process.poll() is not None:
                        raise AssertionError(process.stderr.read().decode(errors='replace'))
                    try:
                        remote.request(base,'/api/compute/info');break
                    except remote.Unavailable:time.sleep(.05)
                else:raise AssertionError('Isolated server did not start')
                with patch('core.execution.CONFIG_PATH',caller_root/'data/execution-config.json'),\
                     patch('core.execution.NODE_PATH',caller_root/'data/execution-node.json'):
                    execution.save_config({**execution.DEFAULTS,'remote_host':'127.0.0.1','remote_port':port,'default_mode':'remote'})
                    media=caller_root/'test.wav';media.write_bytes(b'synthetic-file')
                    opts={**options(),'whisper_model':'small.en','max_segment_duration':7.,'execution':remote.execution_snapshot()}
                    received=[]
                    def run(item,opts,progress):
                        result=remote.remote_transcribe(item,opts,progress,media)
                        if result is not None:
                            received.append(result);remote.finish_remote(progress)
                        return len(result)
                    q=JobQueue(caller_root/'jobs.sqlite3',run)
                    jid=q.submit([{'type':'local','name':'test.wav'}],opts,start=False)['job_ids'][0]
                    q.process_one()
                    restarted=JobQueue(caller_root/'jobs.sqlite3',run)
                    for _ in range(100):
                        with restarted._connect() as c:c.execute('UPDATE jobs SET next_attempt=0')
                        restarted.process_one()
                        if restarted.get(jid)['status']=='done':break
                        time.sleep(.05)
                    self.assertEqual(restarted.get(jid)['status'],'done')
                    self.assertEqual(len(received),1);self.assertEqual(received[0][0]['text'],'Hello from the remote worker.')
                    state=json.loads(restarted.get(jid)['state'])
                    self.assertEqual(remote.request(base,'/api/compute/tasks/'+state['request_id'])['status'],'expired')
                    called=json.loads((server_root/'recognizer-called.json').read_text())
                    self.assertEqual(called['model_name'],'small.en');self.assertEqual(called['max_duration'],7.)
                    self.assertFalse((server_root/'data/uploads/test.wav').exists())
                    self.assertEqual(len(list((server_root/'data/compute-tasks').glob('*.json'))),1)
            finally:
                process.terminate()
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:process.kill();process.wait()
                if process.stderr:process.stderr.close()


if __name__=='__main__':unittest.main()