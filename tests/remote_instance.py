"""Test-only real server process with isolated data and synthetic recognizer."""
import os
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
port=int(sys.argv[2])
os.chdir(ROOT)
import uvicorn
from fastapi.staticfiles import StaticFiles
from main import app
os.chdir(sys.argv[1])
import core.transcriber


def recognize(*args,**kwargs):
    # Record the real calling parameters but never load a model in this test.
    import json
    Path('recognizer-called.json').write_text(json.dumps(kwargs))
    time.sleep(.1)
    return [{'id':0,'start':0.,'end':1.,'speech_start':0.,'speech_end':.9,
             'text':'Hello from the remote worker.',
             'words':[{'word':' Hello','start':0.,'end':.2},{'word':' from','start':.2,'end':.3},
                      {'word':' the','start':.3,'end':.4},{'word':' remote','start':.4,'end':.7},
                      {'word':' worker.','start':.7,'end':.9}]}]


import api.files,api.webdav
if len(sys.argv)<4 or sys.argv[3]!='real':
    core.transcriber.transcribe=recognize
    api.files.transcribe=recognize;api.webdav.transcribe=recognize
for route in app.routes:
    if getattr(route,'path',None)=='/static':route.app=StaticFiles(directory=str(ROOT/'frontend'))
import main
def index():
    from fastapi.responses import HTMLResponse
    return HTMLResponse((ROOT/'frontend/index.html').read_text(encoding='utf-8'))
for route in app.routes:
    if getattr(route,'path',None)=='/':
        route.endpoint=index;route.dependant.call=index
uvicorn.run(app,host='127.0.0.1',port=port,log_level='error')