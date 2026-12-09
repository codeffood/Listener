"""Real Chrome: saved server execution config and no per-task modal."""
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

import uvicorn
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));os.chdir(ROOT)
from main import app
from core.jobs import JobQueue


def main():
    with tempfile.TemporaryDirectory(prefix='listener-execution-browser-') as temporary,ExitStack() as stack:
        root=Path(temporary);uploads=root/'uploads';archive=root/'archive';uploads.mkdir();archive.mkdir()
        library=root/'library.json';library.write_text('[{"type":"local","name":"single.wav"}]')
        (uploads/'single.wav').write_bytes(b'audio')
        q=JobQueue(root/'q.sqlite3',lambda *args:1)
        q.submit([{'type':'local','name':f'test-{i}.wav'} for i in range(30)],start=False)
        for m in ['api.library','api.archive']:
            for k,v in {'LIBRARY_PATH':library,'UPLOAD_DIR':uploads,'ARCHIVE_DIR':archive}.items():stack.enter_context(patch(m+'.'+k,v))
        stack.enter_context(patch('api.library.FOLDERS_PATH',root/'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR',uploads))
        stack.enter_context(patch('api.jobs.queue',q));stack.enter_context(patch('main.queue',q))
        stack.enter_context(patch.object(q,'start'));stack.enter_context(patch.object(q,'stop'))
        for module,key,value in [('core.execution','CONFIG_PATH',root/'config.json'),('core.execution','NODE_PATH',root/'node.json'),
                                 ('core.settings','SETTINGS_PATH',root/'settings.json'),('api.listening','PLAN_PATH',root/'plan.json'),
                                 ('core.ai_config','CONFIG_PATH',root/'ai.json'),('core.ai_config','SECRET_PATH',root/'key.json')]:
            stack.enter_context(patch(module+'.'+key,value))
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
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.total===30')
                    page.get_by_role('button',name='📊 分句任务',exact=False).click()
                    dialog=page.get_by_role('dialog',name='分句任务报表',exact=True)
                    dialog.get_by_role('button',name='选择本页',exact=True).click()
                    assert page.evaluate('Alpine.$data(document.body).jobsSelected.length')==25
                    dialog.get_by_role('button',name='全选筛选结果',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsSelected.length===30')
                    dialog.get_by_role('button',name='下一页',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsPage===2')
                    assert page.evaluate('Alpine.$data(document.body).jobsSelected.length')==30
                    page.once('dialog',lambda d:d.accept())
                    dialog.get_by_role('button',name='批量取消',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.counts.cancelled===30 && !Alpine.$data(document.body).jobsBusy')
                    dialog.get_by_role('button',name='全选筛选结果',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsSelected.length===30')
                    page.once('dialog',lambda d:d.accept())
                    dialog.get_by_role('button',name='批量重试',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.counts.queued===30 && !Alpine.$data(document.body).jobsBusy')
                    dialog.get_by_role('button',name='全选筛选结果',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsSelected.length===60')
                    page.once('dialog',lambda d:d.accept());dialog.get_by_role('button',name='批量删除',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.total===0 && !Alpine.$data(document.body).jobsBusy')
                    page.get_by_label('关闭分句报表',exact=True).click()
                    page.get_by_role('button',name='设置',exact=True).click()
                    page.get_by_label('本节点名称',exact=True).fill('109')
                    page.get_by_label('远端IP或域名',exact=True).fill('192.168.100.44')
                    page.get_by_label('远端端口',exact=True).fill('29080')
                    page.get_by_label('开启本机并行识别',exact=True).check()
                    page.get_by_label('计算并发数',exact=True).fill('2')
                    page.get_by_label('每任务CPU线程',exact=True).fill('8')
                    page.get_by_label('分句执行方式',exact=True).select_option('remote')
                    page.get_by_role('button',name='保存执行设置',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).executionMessage.includes('已保存')")
                    config=json.loads((root/'config.json').read_text())
                    assert config['remote_port']==29080 and config['workers']==2 and config['cpu_threads']==8
                    assert config['default_mode']=='remote'
                    # Unsaved UI draft must never override the persisted server setting.
                    page.get_by_label('分句执行方式',exact=True).select_option('local')
                    page.get_by_role('button',name='文件',exact=True).click()
                    page.locator('#library-scroll').get_by_role('button',name='分句',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.active.length===1')
                    active=q.get_active({'type':'local','name':'single.wav'})
                    saved=json.loads(q.get(active['id'])['options'])
                    assert saved['execution']['mode']=='remote'
                    assert saved['execution']['url']=='http://192.168.100.44:29080'
                    assert page.get_by_role('dialog',name='选择本次执行位置',exact=True).count()==0
                    q.cancel(active['id'])
                    page.evaluate('()=>Alpine.$data(document.body).loadJobs()')
                    page.wait_for_function('!Alpine.$data(document.body).transcribingFiles["single.wav"]')
                    (uploads/'single.json').write_text('[{"id":0,"start":0,"end":1,"text":"Hello."}]')
                    page.evaluate('()=>Alpine.$data(document.body).openFile("single.wav")')
                    page.wait_for_function('Alpine.$data(document.body).segments.length===1')
                    page.evaluate('()=>Alpine.$data(document.body).reTranscribe()')
                    page.wait_for_function('Alpine.$data(document.body).transcribeStatus==="processing"')
                    # Wait for the actual submitted row, not merely the UI flag
                    # that is set before the cache clear/submit HTTP sequence.
                    page.evaluate('()=>Alpine.$data(document.body).loadJobs()')
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.active.some(j=>j.name==="single.wav")')
                    active=q.get_active({'type':'local','name':'single.wav'})
                    assert active is not None
                    assert json.loads(q.get(active['id'])['options'])['execution']['mode']=='remote'
                    assert page.get_by_role('dialog',name='选择本次执行位置',exact=True).count()==0
                    q.cancel(active['id'])
                    page.get_by_role('button',name='设置',exact=True).click()
                    page.set_viewport_size({'width':390,'height':844})
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert not errors,errors
                    print('CHROME_SAVED_SERVER_EXECUTION_NO_MODAL_SUBMIT_RETRANSCRIBE_BULK_RETRY_MOBILE_OK')
                finally:browser.close()
        finally:
            server.should_exit=True;thread.join(10);sock.close()


if __name__=='__main__':main()