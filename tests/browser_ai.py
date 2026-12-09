"""Exercise API Key/AI preview/apply/restore in real Chrome with no external API calls."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from unittest.mock import patch
import wave

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT); sys.path.insert(0, str(ROOT))
from main import app
from test_ai_review import sample
from core.ai_review import ReviewAnswer, ReviewError


def main():
    with tempfile.TemporaryDirectory(prefix='listener-ai-browser-') as temporary, ExitStack() as stack:
        root=Path(temporary); uploads=root/'uploads'; archive=root/'archive'; nas=root/'nas'
        stack.enter_context(patch('core.execution.NODE_PATH', root/'node.json'))
        for p in (uploads,archive,nas):p.mkdir()
        original=sample(); cache=uploads/'lesson.json'; cache.write_text(json.dumps(original))
        with wave.open(str(uploads/'lesson.wav'),'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\0\0'*160000)
        library=root/'library.json';library.write_text('[{"type":"local","name":"lesson.wav"}]')
        for module in ('api.files','api.library','api.archive'):
            stack.enter_context(patch(module+'.UPLOAD_DIR',uploads));stack.enter_context(patch(module+'.ARCHIVE_DIR',archive))
        for module in ('api.library','api.archive'):
            stack.enter_context(patch(module+'.LIBRARY_PATH',library));stack.enter_context(patch(module+'.NAS_CACHE_DIR',nas))
        stack.enter_context(patch('api.library.FOLDERS_PATH',root/'folders.json'))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR',nas))
        stack.enter_context(patch('api.listening.PLAN_PATH',root/'plan.json'))
        stack.enter_context(patch('core.settings.SETTINGS_PATH',root/'settings.json'))
        stack.enter_context(patch('core.ai_config.CONFIG_PATH',root/'ai-config.json'))
        stack.enter_context(patch('core.ai_config.SECRET_PATH',root/'ai-secrets.json'))
        stack.enter_context(patch('api.ai_review.REVIEW_DIR',root/'reviews'))
        stack.enter_context(patch('api.jobs.ensure_idle'))
        stack.enter_context(patch('main.queue.start'));stack.enter_context(patch('main.queue.stop'))
        stack.enter_context(patch('api.jobs.queue.report',return_value={'jobs':[],'active':[],'counts':{},'total':0}))
        calls=[]; configs=[]; failures=[]
        def fake(payload,config,key):
            assert key=='secret-browser';calls.append(payload);configs.append(config)
            diagnostics={'thinking':config['thinking'],'reasoning_effort':config['reasoning_effort'],
                'max_tokens':config['max_tokens'],'finish_reason':'stop','elapsed_seconds':1.5,
                'prompt_tokens':123,'completion_tokens':456,'reasoning_tokens':400}
            if failures:
                diagnostics.update(finish_reason='length',completion_tokens=32768,reasoning_tokens=32000)
                raise ReviewError('AI 达到输出预算，原结果未修改',diagnostics)
            return ReviewAnswer({'segments':[{'start_unit_id':0,'end_unit_id':7},
                                            {'start_unit_id':8,'end_unit_id':len(payload['units'])-1}],
                                 'text_warnings':[{'start_unit_id':4,'end_unit_id':5,
                                    'reason':'Possible repetition; listen before editing.'}]},diagnostics)
        stack.enter_context(patch('api.ai_review.call_deepseek',side_effect=fake))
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
                    page.get_by_role('button',name='设置',exact=True).click()
                    key=page.get_by_label('DeepSeek API Key',exact=True)
                    assert key.get_attribute('type')=='password'
                    assert page.get_by_label('DeepSeek 模型名',exact=True).input_value()=='deepseek-flash'
                    assert page.get_by_label('DeepSeek 最大输出预算',exact=True).input_value()=='32768'
                    assert page.get_by_label('DeepSeek 超时秒数',exact=True).input_value()=='300'
                    page.get_by_label('DeepSeek 思考模式',exact=True).select_option('disabled')
                    assert page.get_by_label('DeepSeek 思考强度',exact=True).is_disabled()
                    page.get_by_label('DeepSeek 思考模式',exact=True).select_option('enabled')
                    page.get_by_label('DeepSeek 思考强度',exact=True).select_option('low')
                    key.fill('secret-browser');page.get_by_role('button',name='保存 AI 设置',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).aiConfig.has_api_key && !Alpine.$data(document.body).aiConfigBusy')
                    assert key.input_value()=='' and not calls
                    assert 'secret-browser' not in page.request.get(f'http://127.0.0.1:{port}/api/ai/config').text()
                    key.fill('temporary-unsaved');page.get_by_role('button',name='文件',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).aiKeyDraft==='' ")
                    page.locator('#library-scroll').get_by_role('button',name='▶ 播放',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    page.get_by_role('button',name='AI 校验分句',exact=True).click()
                    page.once('dialog',lambda d:d.dismiss())
                    page.get_by_role('button',name='发送全文校验',exact=True).click()
                    assert not calls
                    page.once('dialog',lambda d:d.accept())
                    page.get_by_role('button',name='发送全文校验',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).aiPreview?.status==='ready' && !Alpine.$data(document.body).aiBusy")
                    assert len(calls)==1 and len(json.loads(cache.read_text()))==2
                    assert configs[0]['thinking']=='enabled' and configs[0]['reasoning_effort']=='low'
                    assert configs[0]['max_tokens']==32768 and configs[0]['timeout']==300
                    diagnostic=page.get_by_label('AI 调用诊断',exact=True)
                    assert not diagnostic.is_visible()
                    page.get_by_text('调用详情（耗时 / token）',exact=True).click()
                    assert 'stop' in diagnostic.inner_text() and '456' in diagnostic.inner_text()
                    page.get_by_label('定位原段号',exact=True).fill('2')
                    page.get_by_role('button',name='定位原分句',exact=True).click()
                    row=page.locator('.ai-comparison-selected')
                    assert '原第 1–2 段 → 建议第 1–2 段' in row.inner_text()
                    assert '取消原第 1/2 段切点' in row.inner_text()
                    assert 'what' in row.inner_text() and 'it' in row.inner_text()
                    warning=page.get_by_label('AI 文字问题位置',exact=True)
                    assert '原第 1–2 段' in warning.inner_text() and 'what it' in warning.inner_text()
                    assert '0:02.00–0:03.00' in warning.inner_text()
                    page.get_by_role('button',name='定位文字疑点 1',exact=True).click()
                    assert row.is_visible()
                    assert page.evaluate('Alpine.$data(document.body).aiPreview.candidate.length')==2
                    page.get_by_role('button',name='合并方案第 1 段与下一段',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).aiPreview.candidate.length===1 && !Alpine.$data(document.body).aiBusy')
                    assert len(json.loads(cache.read_text()))==2 and len(calls)==1
                    assert '尚未保存' in page.get_by_label('AI 操作反馈',exact=True).inner_text()
                    page.get_by_role('button',name='试听方案第 1 段',exact=True).click()
                    page.wait_for_function("!Alpine.$data(document.body).aiAudioBusy && !document.getElementById('ai-preview-audio').paused")
                    assert page.evaluate("Math.abs(document.getElementById('ai-preview-audio').duration-7.5)<0.2")
                    page.get_by_role('button',name='撤销预览合并',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).aiPreview.candidate.length===2 && !Alpine.$data(document.body).aiBusy')
                    page.get_by_role('button',name='合并方案第 1 段与下一段',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).aiPreview.candidate.length===1 && !Alpine.$data(document.body).aiBusy')
                    page.get_by_role('button',name='关闭',exact=True).click()
                    page.get_by_role('button',name='AI 校验分句',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).aiPreview?.status==='ready'")
                    assert len(calls)==1
                    page.once('dialog',lambda d:d.accept())
                    page.get_by_role('button',name='应用 AI 分句',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).segments.length===1 && Alpine.$data(document.body).aiPreview.save_state==='saved' && !Alpine.$data(document.body).aiBusy")
                    assert len(json.loads(cache.read_text()))==1
                    assert page.get_by_role('button',name='应用 AI 分句',exact=True).is_disabled()
                    assert '保存成功' in page.get_by_label('AI 操作反馈',exact=True).inner_text()
                    page.get_by_role('button',name='关闭',exact=True).click()
                    page.get_by_role('button',name='AI 校验分句',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).aiPreview?.save_state==='saved'")
                    assert '已保存' in page.get_by_label('AI 保存状态',exact=True).inner_text()
                    page.get_by_role('button',name='关闭',exact=True).click()
                    page.get_by_role('button',name='🎧 精听',exact=True).click()
                    page.evaluate("(()=>{const s=Alpine.$data(document.body);s.listeningPlan.difficulty='all';s.prepareCloze()})()")
                    assert page.evaluate('Alpine.$data(document.body).clozeBlanks.length')==15
                    page.get_by_role('button',name='普通播放',exact=True).click()
                    page.get_by_role('button',name='AI 校验分句',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).aiRestoreAvailable')
                    page.set_viewport_size({'width':390,'height':844})
                    assert page.get_by_role('button',name='恢复 AI 前分句',exact=True).is_visible()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.once('dialog',lambda d:d.accept())
                    page.get_by_role('button',name='恢复 AI 前分句',exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    assert json.loads(cache.read_text())==original
                    page.get_by_role('button',name='关闭',exact=True).click()
                    page.get_by_role('button',name='AI 校验分句',exact=True).click()
                    failures.append(True)
                    page.once('dialog',lambda d:d.accept())
                    page.get_by_role('button',name='发送全文校验',exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).aiPreview?.status==='error' && !Alpine.$data(document.body).aiBusy")
                    page.wait_for_function("document.querySelector('[aria-label=\"AI 调用诊断\"]').textContent.includes('length')")
                    diagnostic=page.get_by_label('AI 调用诊断',exact=True)
                    page.locator('details.ai-diagnostics').evaluate('(el)=>{el.open=true}')
                    assert 'length' in diagnostic.inner_text() and '32000' in diagnostic.inner_text()
                    assert len(calls)==2 and json.loads(cache.read_text())==original
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.get_by_role('button',name='关闭',exact=True).click()
                    page.get_by_role('button',name='设置',exact=True).click()
                    assert page.get_by_label('DeepSeek 最大输出预算',exact=True).input_value()=='32768'
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.get_by_label('删除已保存的 API Key').check()
                    page.get_by_role('button',name='保存 AI 设置',exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body).aiConfig.has_api_key')
                    assert not (root/'ai-secrets.json').exists()
                    assert not errors,errors
                    print('REAL_CHROME_AI_KEY_REDACTION_CANCEL_WHOLE_CONTEXT_PREVIEW_REOPEN_APPLY_CLOZE_RESTORE_MOBILE_OK')
                finally:browser.close()
        finally:
            server.should_exit=True;thread.join(timeout=10);sock.close()


if __name__=='__main__':main()