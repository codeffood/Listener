"""Real Chrome translation/Chinese toggles with isolated data and fake paid API."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch
import wave

import uvicorn
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
os.chdir(ROOT);sys.path.insert(0,str(ROOT))
from main import app
from core.ai_review import ReviewAnswer


def main():
    with tempfile.TemporaryDirectory(prefix='listener-translation-browser-') as temporary,ExitStack() as stack:
        root=Path(temporary);uploads=root/'uploads';archive=root/'archive';nas=root/'nas'
        for p in (uploads,archive,nas):p.mkdir()
        original=[{'id':0,'start':0,'end':3,'text':'She says the situation still sticks with her.'},
                  {'id':1,'start':3,'end':6,'text':'We know what it feels like.'}]
        cache=uploads/'lesson.json';cache.write_text(json.dumps(original));before=cache.read_bytes()
        with wave.open(str(uploads/'lesson.wav'),'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\0\0'*96000)
        library=root/'library.json';library.write_text('[{"type":"local","name":"lesson.wav"}]')
        for module in ('api.files','api.library','api.archive'):
            stack.enter_context(patch(module+'.UPLOAD_DIR',uploads));stack.enter_context(patch(module+'.ARCHIVE_DIR',archive))
        for module in ('api.library','api.archive'):
            stack.enter_context(patch(module+'.LIBRARY_PATH',library));stack.enter_context(patch(module+'.NAS_CACHE_DIR',nas))
        for module,field,path in [('api.library','FOLDERS_PATH',root/'folders.json'),('api.webdav','NAS_CACHE_DIR',nas),
            ('core.settings','SETTINGS_PATH',root/'settings.json'),('api.listening','PLAN_PATH',root/'plan.json'),
            ('core.ai_config','CONFIG_PATH',root/'ai.json'),('core.ai_config','SECRET_PATH',root/'key.json'),
            ('core.execution','CONFIG_PATH',root/'execution.json'),('core.execution','NODE_PATH',root/'node.json'),
            ('api.translation','ROOT',root/'translations'),('api.translation','REQUESTS',root/'requests')]:
            stack.enter_context(patch(module+'.'+field,path))
        (root/'key.json').write_text('{"api_key":"secret-browser"}')
        stack.enter_context(patch('api.jobs.ensure_idle'))
        stack.enter_context(patch('main.queue.start'));stack.enter_context(patch('main.queue.stop'))
        stack.enter_context(patch('api.jobs.queue.report',return_value={'jobs':[],'active':[],'counts':{},'total':0}))
        calls=[]
        def fake(payload,config,key,**kwargs):
            assert key=='secret-browser' and config['thinking']=='disabled';calls.append(payload)
            return ReviewAnswer({'translations':[{'id':i,'zh':['她说这件事仍让她难以释怀。','我们知道那是什么感觉。'][i]} for i in payload['requested_ids']]},{'finish_reason':'stop'})
        stack.enter_context(patch('core.translation.call_deepseek',side_effect=fake))
        sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error'))
        thread=threading.Thread(target=lambda:server.run(sockets=[sock]),daemon=True);thread.start()
        try:
            for _ in range(100):
                if server.started:break
                time.sleep(.05)
            with sync_playwright() as p:
                chrome=Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
                browser=p.chromium.launch(executable_path=str(chrome) if chrome.exists() else None,headless=True)
                try:
                    page=browser.new_page(viewport={'width':1100,'height':900});errors=[]
                    page.on('pageerror',lambda e:errors.append(str(e)))
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.locator('#library-scroll').get_by_role('button',name='▶ 播放',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    assert not page.get_by_label('显示中文提示',exact=True).is_visible()
                    page.once('dialog',lambda d:d.dismiss());page.get_by_role('button',name='AI中文翻译',exact=True).click()
                    assert not calls
                    page.once('dialog',lambda d:d.accept());page.get_by_role('button',name='AI中文翻译',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).translationRows[0] && !Alpine.$data(document.body).translationBusy')
                    assert len(calls)==1 and cache.read_bytes()==before
                    page.get_by_label('普通播放显示中文',exact=True).check()
                    assert '难以释怀' in page.get_by_label('当前句中文',exact=True).inner_text()
                    page.get_by_role('button',name='🎧 精听',exact=True).click()
                    assert not page.get_by_label('显示中文提示',exact=True).is_visible() # blind
                    page.get_by_role('button',name='进入第 2 轮 挖空',exact=True).click()
                    checkbox=page.get_by_label('显示中文提示',exact=True);checkbox.wait_for(state='visible')
                    assert not checkbox.is_checked();checkbox.check()
                    assert '难以释怀' in page.get_by_label('挖空中文提示',exact=True).inner_text()
                    # Switching only display must not pause audio or clear answers.
                    page.evaluate("(()=>{const s=Alpine.$data(document.body);s.clozeTokens[0].answer='kept';s.playing=true;})()")
                    checkbox.uncheck();checkbox.check()
                    assert page.evaluate('Alpine.$data(document.body).playing')
                    assert page.evaluate('Alpine.$data(document.body).clozeTokens[0].answer')=='kept'
                    page.get_by_role('button',name='进入第 3 轮 全文',exact=True).click()
                    assert not checkbox.is_visible()
                    page.get_by_role('button',name='进入第 2 轮 挖空',exact=True).click();assert checkbox.is_checked()
                    page.set_viewport_size({'width':390,'height':844})
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.get_by_role('button',name='普通播放',exact=True).click()
                    page.once('dialog',lambda d:d.accept());page.get_by_role('button',name='AI中文翻译',exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body).translationBusy')
                    assert len(calls)==1 # cache, no paid request
                    page.reload();page.wait_for_function('Alpine.$data(document.body).showChinese && Alpine.$data(document.body).clozeShowChinese')
                    page.get_by_role('button',name='设置',exact=True).click()
                    parallel=page.get_by_label('开启本机并行识别',exact=True)
                    assert not parallel.is_checked();assert page.get_by_label('计算并发数',exact=True).is_disabled()
                    parallel.check();assert page.get_by_label('计算并发数',exact=True).is_enabled()
                    assert not errors,errors
                    print('CHROME_TRANSLATION_ALIGN_CACHE_NO_REWRITE_CLOZE_ONLY_TOGGLE_NO_PAUSE_PERSIST_PARALLEL_MOBILE_OK')
                finally:browser.close()
        finally:server.should_exit=True;thread.join(10);sock.close()


if __name__=='__main__':main()