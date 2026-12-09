"""Real browser library regression; uses temporary data and always tears down.

Run separately with an existing Playwright installation. Never mounts or edits
production data. No screenshots or synthetic audio are left after completion.
"""
import json
import os
from pathlib import Path
import socket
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
import sys
sys.path.insert(0, str(ROOT))
from main import app


def main():
    with tempfile.TemporaryDirectory(prefix="listener-browser-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / "uploads", root / "archive", root / "cache/nas"
        for directory in (uploads, archive, cache):
            directory.mkdir(parents=True)
        library = root / "library.json"
        folders = root / "library-folders.json"
        entries = [{"type": "nas", "nas_idx": 0, "nas_name": "Test NAS", "path": f"/lesson-{i}.mp3",
                    "name": f"Lesson {i:03}.mp3"} for i in range(100, 0, -1)]
        entries.append({"type": "local", "name": "Archive.wav"})
        library.write_text(json.dumps(entries))
        folders.write_text(json.dumps(["BBC", "BBC/2026", "Other"]))
        with wave.open(str(uploads / "Archive.wav"), "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b"\0\0" * 32000)
        (uploads / "Archive.json").write_text('[{"id":0,"start":0,"end":2,"text":"Complete cached sentence."}]')
        for module in ("api.library", "api.archive"):
            for key, value in {"UPLOAD_DIR": uploads, "ARCHIVE_DIR": archive, "NAS_CACHE_DIR": cache, "LIBRARY_PATH": library}.items():
                stack.enter_context(patch(module + "." + key, value))
        stack.enter_context(patch("api.library.FOLDERS_PATH", folders))
        stack.enter_context(patch("api.files.UPLOAD_DIR", uploads))
        stack.enter_context(patch("api.files.ARCHIVE_DIR", archive))
        stack.enter_context(patch("api.webdav.NAS_CACHE_DIR", cache))
        settings = {"repeat_count": 3, "nas_list": []}
        stack.enter_context(patch("api.settings.load_settings", return_value=settings))
        sock = socket.socket(); sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(0.05)
            with sync_playwright() as playwright:
                chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
                browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.exists() else None, headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1100, "height": 900})
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"http://127.0.0.1:{port}/")
                    page.wait_for_function("window.Alpine && Alpine.$data(document.body).libraryItems.length === 101")
                    assert page.locator('#library-scroll [data-file-key]').count() == 25
                    page.get_by_role('button', name='A→Z', exact=True).first.click()
                    page.wait_for_function("document.querySelector('#library-scroll [data-file-key]').textContent.includes('Archive.wav')")
                    page.locator('#library-scroll').evaluate("el => el.scrollTop = 410")
                    page.wait_for_timeout(250)
                    page.get_by_role('button', name='设置', exact=True).click()
                    page.get_by_role('button', name='文件', exact=True).click()
                    page.wait_for_function("document.getElementById('library-scroll').scrollTop >= 400")
                    page.reload()
                    page.wait_for_function("window.Alpine && Alpine.$data(document.body).librarySort === 'asc' && document.getElementById('library-scroll').scrollTop >= 400")
                    assert not errors, errors
                    # Padding around the checkbox is clickable; only the handle
                    # can drag, so mouse movement never steals a checkbox click.
                    page.locator('#library-scroll').evaluate('el => el.scrollTop = 0')
                    hit = page.locator('#library-scroll .library-checkbox-hit').first
                    checkbox = hit.locator('input')
                    hit.click(position={"x": 3, "y": 3})
                    assert checkbox.is_checked()
                    hit.click(position={"x": 40, "y": 40})
                    assert not checkbox.is_checked()
                    checkbox.check()
                    assert checkbox.is_checked()
                    checkbox.focus()
                    page.keyboard.press('Space')
                    assert not checkbox.is_checked()
                    assert page.locator('#library-scroll [data-file-key][draggable="true"]').count() == 0
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===0')
                    # Folder-wide selection spans all pages, unlike Select Page.
                    all_files = page.get_by_role('button', name='全选当前文件夹', exact=True)
                    clear_files = page.get_by_role('button', name='全取消文件选择', exact=True)
                    assert clear_files.is_disabled()
                    all_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===101')
                    assert all_files.is_disabled()
                    page.get_by_role('button', name='下一页', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).libraryPage===2')
                    assert page.locator('#library-scroll input[type=checkbox]:checked').count() == 25
                    clear_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===0')
                    assert page.locator('#library-scroll input[type=checkbox]:checked').count() == 0
                    page.get_by_label('搜索文件', exact=True).fill('Lesson 001')
                    page.wait_for_function('Alpine.$data(document.body).visibleLibraryItems.length===1 && Alpine.$data(document.body).libraryPage===1')
                    all_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===1')
                    clear_files.click()
                    page.get_by_label('搜索文件', exact=True).fill('')
                    page.wait_for_function('Alpine.$data(document.body).visibleLibraryItems.length===101 && Alpine.$data(document.body).selectedFiles.length===0')
                    page.wait_for_function('Alpine.$data(document.body).libraryPage===1')
                    # The direct-root bookmark may still remember page 2 from
                    # the cross-page check. Reset it before the later archive
                    # restore assertion expects Archive.wav on the first page.
                    page.evaluate('Alpine.$data(document.body).setLibraryPage(1)')
                    # Native drag events with DataTransfer exercise real Alpine event handlers.
                    page.evaluate("""() => {
                      const source = document.querySelector('#library-scroll .library-drag-handle');
                      const target = document.querySelector('[data-folder-path="BBC"]');
                      const dataTransfer = new DataTransfer();
                      source.dispatchEvent(new DragEvent('dragstart', {bubbles:true,dataTransfer}));
                      target.dispatchEvent(new DragEvent('drop', {bubbles:true,dataTransfer}));
                    }""")
                    page.wait_for_function("Alpine.$data(document.body).libraryItems.find(f=>f.name==='Archive.wav').library_folder==='BBC'")
                    page.wait_for_function('Alpine.$data(document.body).visibleLibraryItems.length===100 && Alpine.$data(document.body).unfiledLibraryCount===100')
                    assert page.locator('#library-scroll').get_by_text('Archive.wav', exact=True).count() == 0
                    page.locator('[data-folder-path="BBC"] button').last.click()
                    page.wait_for_function("document.querySelectorAll('#library-scroll [data-file-key]').length===1")
                    all_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===1')
                    assert page.evaluate("Alpine.$data(document.body).selectedLibraryItems[0].name") == 'Archive.wav'
                    clear_files.click()
                    page.locator('[data-folder-path="BBC"] button').first.click()
                    assert page.locator('[data-folder-path="BBC/2026"]').count() == 1
                    page.locator('[data-folder-path="BBC"] button').first.click()
                    assert page.locator('[data-folder-path="BBC/2026"]').count() == 0
                    # Folder creation via the actual dialog.
                    page.once('dialog', lambda dialog: dialog.accept('Learning/Week 1'))
                    page.get_by_role('button', name='＋ 新建文件夹', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).libraryFolder==='Learning/Week 1'")
                    page.locator('[data-folder-path="BBC"] button').last.click()
                    page.locator('#library-scroll button[title="归档"]').click()
                    page.get_by_placeholder('如: 2024/BBC 或 已学完').fill('Done')
                    page.get_by_role('button', name='确认归档', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).archiveItems.length===1")
                    page.get_by_role('button', name='📦 归档库').click()
                    page.locator('#archive-scroll').get_by_text('Done', exact=True).click()
                    page.locator('#archive-scroll').get_by_role('button', name='↩ 恢复', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).libraryItems.some(f=>f.name==='Archive.wav' && f.transcribed)")
                    assert (uploads / 'Archive.json').exists()
                    # Deleting a nested category must return its files to the
                    # main list, not to its parent category.
                    page.locator('#library-scroll button[title="移动到文件夹"]').click()
                    page.get_by_label('目标文件夹', exact=True).select_option('BBC/2026')
                    page.get_by_role('button', name='确认移动', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).libraryItems.find(f=>f.name==='Archive.wav').library_folder==='BBC/2026'")
                    page.locator('[data-folder-path="BBC"] button').first.click()
                    page.locator('[data-folder-path="BBC/2026"] button').last.click()
                    page.once('dialog', lambda dialog: dialog.accept())
                    page.get_by_role('button', name='删除分类', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).libraryFolder==='' && Alpine.$data(document.body).unfiledLibraryCount===101")
                    assert page.locator('#library-scroll').get_by_text('Archive.wav', exact=True).count() == 1
                    assert (uploads / 'Archive.json').exists()
                    assert page.get_by_role('button', name='📥 未分类 / 根目录', exact=True).count() == 0
                    assert not errors, errors
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.wait_for_timeout(150)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile horizontal overflow'
                    assert all_files.is_visible() and clear_files.is_visible()
                    all_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===101')
                    clear_files.click()
                    page.wait_for_function('Alpine.$data(document.body).selectedFiles.length===0')
                    print('REAL_BROWSER_FOLDER_SELECT_ALL_CROSS_PAGE_FILTER_CLEAR_CHECKBOX_DRAG_ARCHIVE_MOBILE_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == '__main__':
    main()