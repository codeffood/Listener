"""Persist manual text, restore original and regenerate cloze in real Chrome."""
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
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app


def main():
    with tempfile.TemporaryDirectory(prefix='listener-correction-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / 'uploads', root / 'archive', root / 'cache/nas'
        for directory in (uploads, archive, cache): directory.mkdir(parents=True)
        library = root / 'library.json'
        library.write_text(json.dumps([{'type': 'local', 'name': 'lesson.wav'}]))
        original = 'The fun of connecting connecting with friends.'
        corrected = 'The fun of connecting with friends.'
        segments = [{'id': 0, 'start': 0, 'end': 3, 'text': original,
                     'words': [{'word': 'connecting', 'start': 1, 'end': 1.4}]},
                    {'id': 1, 'start': 3.2, 'end': 6, 'text': 'Goodbye. Goodbye.'}]
        target = uploads / 'lesson.json'
        target.write_text(json.dumps(segments))
        with wave.open(str(uploads / 'lesson.wav'), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\0\0' * 128000)
        media_before = (uploads / 'lesson.wav').read_bytes()
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive,
                               'NAS_CACHE_DIR': cache, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', cache))
        stack.enter_context(patch('api.listening.PLAN_PATH', root / 'plan.json'))
        stack.enter_context(patch('api.jobs.ensure_idle'))
        settings = {'repeat_count': 3, 'nas_list': [], 'seek_start_offset': 0,
                    'pause_between_repeats': 0.1, 'pause_between_segments': 0.1}
        stack.enter_context(patch('api.settings.load_settings', return_value=settings))
        stack.enter_context(patch('api.files.load_settings', return_value=settings))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(0.05)
            with sync_playwright() as p:
                chrome = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
                browser = p.chromium.launch(executable_path=str(chrome) if chrome.exists() else None,
                    headless=True, args=['--autoplay-policy=no-user-gesture-required', '--mute-audio'])
                try:
                    page = browser.new_page(viewport={'width': 1100, 'height': 900})
                    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('dialog', lambda dialog: dialog.accept())
                    page.goto(f'http://127.0.0.1:{port}/')
                    def reopen():
                        page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                        page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    reopen()
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s.listeningPlan.difficulty='all';s.prepareCloze();}''')
                    assert page.evaluate('Alpine.$data(document.body).clozeBlanks.length') == 7
                    page.get_by_role('button', name='编辑第 1 句文本', exact=True).click()
                    editor = page.get_by_role('dialog', name='编辑第 1 句文本', exact=True)
                    text = editor.get_by_label('本句文本', exact=True)
                    text.fill(corrected)
                    editor.get_by_role('button', name='保存文本', exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body).textEditorOpen')
                    assert json.loads(target.read_text())[0]['text'] == corrected
                    assert json.loads(target.read_text())[0]['words'] == segments[0]['words']
                    assert page.locator('[data-seg-idx="0"]').get_by_text('已手工修正', exact=True).is_visible()
                    assert page.evaluate('Alpine.$data(document.body).clozeTokens.length') == 0
                    page.get_by_role('button', name='🎧 精听', exact=True).click()
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s.listeningPlan.rounds[0].mode='cloze';s.prepareCloze();}''')
                    page.wait_for_function('Alpine.$data(document.body).clozeBlanks.length===6')
                    for idx, word in enumerate(corrected.split()):
                        page.locator(f'input[data-cloze-idx="{idx}"]').fill(word.strip('.'))
                    page.get_by_text('填词工具', exact=False).first.click()
                    page.get_by_role('button', name='检查答案', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).clozeFeedback.startsWith("6 / 6")')
                    # New page/cache load retains the correction, not a DOM-only edit.
                    page.reload(); reopen()
                    assert page.evaluate('Alpine.$data(document.body).segments[0].text') == corrected
                    page.get_by_role('button', name='编辑第 1 句文本', exact=True).click()
                    editor = page.get_by_role('dialog', name='编辑第 1 句文本', exact=True)
                    editor.get_by_label('本句文本', exact=True).fill('Do not save this.')
                    editor.get_by_role('button', name='取消', exact=True).click()
                    assert json.loads(target.read_text())[0]['text'] == corrected
                    page.set_viewport_size({'width': 390, 'height': 844})
                    page.get_by_role('button', name='编辑第 1 句文本', exact=True).click()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.get_by_role('button', name='恢复识别原文', exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body).textEditorOpen')
                    restored = json.loads(target.read_text())
                    assert restored[0]['text'] == original and not restored[0]['text_edited']
                    assert restored[1] == segments[1]
                    assert (uploads / 'lesson.wav').read_bytes() == media_before
                    assert not errors, errors
                    print('REAL_BROWSER_MANUAL_TEXT_SAVE_RELOAD_CLOZE_NEW_ANSWERS_CANCEL_RESTORE_MOBILE_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True; thread.join(timeout=10); sock.close()


if __name__ == '__main__':
    main()