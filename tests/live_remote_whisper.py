"""Opt-in real local HTTP worker + preloaded Whisper; no production/API writes."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));os.chdir(ROOT)
from core import execution,remote
from core.jobs import JobQueue
from test_remote import options


def main():
    os.environ['HF_HUB_OFFLINE']='1'
    with tempfile.TemporaryDirectory(prefix='listener-real-remote-') as temporary:
        root=Path(temporary);worker=root/'worker';worker.mkdir();(worker/'data').mkdir()
        (worker/'data/execution-config.json').write_text(json.dumps({**execution.DEFAULTS,'receive_enabled':True,
                                                                  'node_name':'Isolated Whisper worker','workers':1}))
        audio=root/'lesson.wav'
        text='She says the situation still sticks with her, meaning she remembers it well and it still upsets her.'
        command=("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::NotSet,"
            "[System.Speech.Synthesis.VoiceAge]::NotSet,0,[Globalization.CultureInfo]'en-US'); "
            "$s.SetOutputToWaveFile('"+str(audio).replace("'","''")+"'); $s.Speak('"+text+"'); $s.Dispose()")
        subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',command],check=True)
        with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
        process=subprocess.Popen([sys.executable,str(ROOT/'tests/remote_instance.py'),str(worker),str(port),'real'],
                                 stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        try:
            base=f'http://127.0.0.1:{port}'
            for _ in range(150):
                if process.poll() is not None:raise RuntimeError(process.stderr.read().decode(errors='replace'))
                try:remote.request(base,'/api/compute/info');break
                except remote.Unavailable:time.sleep(.05)
            received=[]
            with patch('core.execution.CONFIG_PATH',root/'execution-config.json'),\
                 patch('core.execution.NODE_PATH',root/'execution-node.json'):
                execution.save_config({**execution.DEFAULTS,'remote_host':'127.0.0.1','remote_port':port})
                def run(item,opts,progress):
                    result=remote.remote_transcribe(item,opts,progress,audio)
                    received.extend(result);remote.finish_remote(progress);return len(result)
                q=JobQueue(root/'jobs.sqlite3',run)
                jid=q.submit([{'type':'local','name':audio.name}],{**options(),'whisper_model':'base.en',
                            'max_segment_duration':5.,'execution':remote.execution_snapshot('remote')},start=False)['job_ids'][0]
                started=time.monotonic()
                while time.monotonic()-started<120:
                    with q._connect() as c:c.execute('UPDATE jobs SET next_attempt=0')
                    q.process_one()
                    if q.get(jid)['status'] in ('done','error'):break
                    time.sleep(.1)
                assert q.get(jid)['status']=='done',q.get(jid)['message']
                rendered=' '.join(s['text'] for s in received)
                assert 'she says the situation' in rendered.lower(),rendered
                print('REAL_REMOTE_WHISPER_OUTPUT',rendered,flush=True)
                print('REAL_REMOTE_WHISPER_SEGMENTS',len(received),'SECONDS',round(time.monotonic()-started,2),flush=True)
                state=json.loads(q.get(jid)['state'])
                assert remote.request(base,'/api/compute/tasks/'+state['request_id'])['status']=='expired'
                assert not list((worker/'data/compute-tasks').glob('*.wav'))
                print('REAL_LOCAL_HTTP_BASE_EN_WHISPER_RESULT_RELEASE_OK_NO_PAID_API',flush=True)
        finally:
            process.terminate()
            try:process.wait(10)
            except subprocess.TimeoutExpired:process.kill();process.wait()
            if process.stderr:process.stderr.close()


if __name__=='__main__':main()