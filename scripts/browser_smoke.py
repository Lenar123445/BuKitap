#!/usr/bin/env python3
"""Real desktop/mobile user flows against a temporary isolated database."""
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parent.parent

def main():
    with tempfile.TemporaryDirectory(prefix='kitapbu-browser-') as temporary:
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0))
            port = probe.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        database = Path(temporary)/'app.db'
        with open(Path(temporary)/'server.log','w+') as log:
            server = subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host','127.0.0.1','--port',str(port)],cwd=ROOT,env={**os.environ,'DB_PATH':str(database),'LLM_PROVIDER':'mock','MORPH_PROVIDER':'apertium','EMBEDDINGS_ENABLED':'false','AI_TOKEN_ACTIVE':'false','AI_API_TOKEN':'','YANDEX_API_KEY':'','YANDEX_FOLDER_ID':'','OCR_PROVIDER':'tesseract'},stdout=log,stderr=log)
            try:
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(base+'/health',timeout=1): break
                    except OSError:
                        if server.poll() is not None:
                            log.seek(0)
                            raise RuntimeError(log.read())
                        time.sleep(.1)
                else: raise RuntimeError('Server did not start')
                exercise(base,database)
            finally:
                server.terminate()
                try: server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)

def exercise(base,database):
    artifacts=ROOT/'artifacts'
    artifacts.mkdir(exist_ok=True)
    with sync_playwright() as p:
        env={**os.environ,'LD_LIBRARY_PATH':str(ROOT/'.runtime/root/usr/lib/x86_64-linux-gnu')+':'+os.environ.get('LD_LIBRARY_PATH','')}
        browser=p.chromium.launch(executable_path=os.environ.get('BROWSER_EXECUTABLE',p.chromium.executable_path),headless=True,env=env)
        context=browser.new_context(viewport={'width':1440,'height':1000})
        page=context.new_page()
        errors=[]
        quiz_requests=[]
        page.on('pageerror',lambda e: errors.append(str(e)))
        page.on('request',lambda request: quiz_requests.append(request.url)
                if request.method == 'GET' and '/api/quiz/' in request.url else None)
        page.goto(base)
        expect(page.locator('.book-card')).to_have_count(3)
        page.screenshot(path=str(artifacts/'library.png'),full_page=True)
        page.locator('.read-link').first.click()
        expect(page.locator('#reading-text .word').first).to_be_visible()
        original=page.locator('#reading-text').inner_text()
        word=page.locator('#reading-text .word').filter(has_text='Китапханәдә')
        for action,expected in [('translate','библиотека'),('morph','падеж')]:
            word.click()
            page.locator(f'[data-selection-action={action}]').click()
            expect(page.locator('#drawer-content')).to_contain_text(expected)
            if action=='morph': page.screenshot(path=str(artifacts/'reader-morph.png'),full_page=True)
            page.locator('#close-drawer').click()
        # Exercise rendering separately from generation: an unchanged fragment must explain
        # the specific failure, and a validated response must reach the selection drawer.
        for validated, text, reason, message in [
            (False, 'Китапханәдә', 'busy', 'Модель сейчас занята. Повторите чуть позже.'),
            (True, 'Гади вариант', 'adapted', 'Сложность снижена.'),
        ]:
            payload = {'original':'Китапханәдә', 'text':text, 'validated':validated,
                       'reason_code':reason, 'message':message, 'glosses':[], 'morph_hints':[]}
            page.route('**/api/selection', lambda route:
                       route.fulfill(status=200, content_type='application/json', body=json.dumps(payload)))
            try:
                word.click()
                page.locator('[data-selection-action=simplify]').click()
                # The selected-text heading is replaced by the rewrite. On
                # fallback it keeps the original without a duplicate text block.
                expect(page.locator('#drawer-content .drawer-selected')).to_have_text(text)
                expect(page.locator('#drawer-content .drawer-original')).to_have_count(int(validated))
                expect(page.locator('#drawer-content .adaptation-status')).to_have_text(message)
                assert page.locator('#reading-text').inner_text() == original
                page.locator('#close-drawer').click()
            finally:
                page.unroute('**/api/selection')
        word.click()
        page.locator('[data-selection-action=comment]').click()
        page.locator('#selection-comment').fill('Не понимаю этот суффикс')
        page.locator('.comment-form button').click()
        expect(page.locator('#drawer-content')).to_contain_text('с учётом вашего комментария')
        page.locator('#close-drawer').click()
        page.evaluate("""() => { const words=document.querySelectorAll('#reading-text p:first-child .word'); const range=document.createRange();range.setStart(words[0].firstChild,0);range.setEnd(words[2].firstChild,words[2].textContent.length);const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);document.dispatchEvent(new Event('selectionchange')); }""")
        expect(page.locator('#selection-menu')).to_be_visible()
        page.locator('[data-selection-action=translate]').click()
        expect(page.locator('#drawer-content')).to_contain_text('Утром Амина пришла в библиотеку')
        page.locator('#close-drawer').click()
        page.locator('#adapt-page').click()
        expect(page.locator('#reading-state')).to_have_text('Оригинал с подсказками')
        page.locator('#restore-original').click()
        expect(page.locator('#reading-state')).to_have_text('Оригинальный текст')
        assert page.locator('#reading-text').inner_text()==original
        assert any(url.endswith('/api/quiz/1/1') for url in quiz_requests), 'Questions must load while reading'
        requests_before_quiz=len(quiz_requests)
        page.locator('#next-page').click()
        intro=page.locator('.quiz-intro').bounding_box()
        dialog=page.locator('#quiz-dialog').bounding_box()
        page.mouse.move(intro['x']+30,intro['y']+12)
        page.mouse.down()
        page.mouse.move(dialog['x']-20,intro['y']+12,steps=10)
        page.mouse.up()
        expect(page.locator('#quiz-dialog')).to_be_visible()
        page.evaluate('window.getSelection().removeAllRanges()')
        page.get_by_role('button',name='Попробовать ↗').click()
        expect(page.locator('.quiz-option').first).to_be_visible()
        assert len(quiz_requests)==requests_before_quiz, 'A ready quiz should open from the prefetched cache'
        with sqlite3.connect(database) as db:
            questions=db.execute('SELECT axis,correct_id FROM quiz_questions WHERE doc_id=1 AND page_no=1 ORDER BY id').fetchall()
        for index,(axis,correct) in enumerate(questions):
            selector=f'.quiz-option:not([data-option="{correct}"])' if axis=='gist' else f'.quiz-option[data-option="{correct}"]'
            page.locator(selector).first.click()
            expect(page.locator('.quiz-verdict')).to_be_visible()
            page.get_by_role('button',name='Следующий вопрос →' if index+1<len(questions) else 'Посмотреть результат →').click()
        page.screenshot(path=str(artifacts/'quiz.png'),full_page=True)
        page.get_by_role('button',name='Читать дальше →').click()
        expect(page.locator('#page-number')).to_have_text('2')
        expect(page.locator('#score-gist')).to_have_text('35%')
        expect(page.locator('#score-grammar')).to_have_text('65%')
        expect(page.locator('#reading-state')).to_have_text('Оригинальный текст')
        page.locator('#adapt-page').click()
        expect(page.locator('#reading-state')).to_have_text('Оригинал с подсказками')
        page.locator('#page-jump').fill('1')
        page.locator('#page-jump-form button').click()
        expect(page.locator('#page-number')).to_have_text('1')
        page.locator('#next-page-direct').click()
        expect(page.locator('#page-number')).to_have_text('2')
        expect(page.locator('#quiz-dialog')).to_be_hidden()
        print('Reader and quiz passed',flush=True)
        page.goto(base+'/register')
        page.locator('#login').fill('browser_reader')
        page.locator('#password').fill('browser-test-pass-123')
        page.locator('[name=birth_year]').fill('1990')
        if page.locator('[name=placement_mode][value=manual]').count():
            page.locator('[name=placement_mode][value=manual]').check()
            page.locator('[name=level]').select_option('A2')
        page.locator('.auth-submit').click()
        expect(page.locator('.user-name')).to_have_text('browser_reader')
        page.get_by_role('button',name='Загрузить свой текст').click()
        page.locator('#upload-ocr').select_option('yandex')
        expect(page.locator('#upload-ocr-note')).to_contain_text('отправляются в Яндекс')
        page.locator('#upload-ocr').select_option('tesseract')
        page.locator('#upload-title-input').fill('Мой рассказ')
        page.locator('#upload-text').fill('Китаплар матур. Балалар китап укый.')
        page.locator('#upload-form button[type=submit]').click()
        expect(page.locator('.reading-heading h1')).to_have_text('Мой рассказ')
        expect(page.locator('#reading-text')).to_contain_text('Китаплар матур')
        if context.request.get(base+'/api/status').json()['ingest']['available']:
            from PIL import Image,ImageDraw,ImageFont
            image=Image.new('RGB',(1800,600),'white')
            draw=ImageDraw.Draw(image)
            font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',64)
            draw.multiline_text((90,90),'Әминә китап укый.\nБакчада чәчәкләр үсә.',font=font,fill='black',spacing=35)
            buffer=io.BytesIO()
            image.save(buffer,format='PDF',resolution=180)
            page.goto(base)
            page.get_by_role('button',name='Загрузить свой текст').click()
            page.locator('#upload-files').set_input_files({'name':'scan.pdf','mimeType':'application/pdf','buffer':buffer.getvalue()})
            page.locator('#upload-form button[type=submit]').click()
            expect(page.locator('#reading-text')).to_contain_text('Әминә китап укый',timeout=30000)
        print('Registration, text upload and real scanned PDF passed',flush=True)
        with sqlite3.connect(database) as db:
            owner=db.execute('SELECT id FROM users WHERE login=?',('browser_reader',)).fetchone()[0]
            for number in range(9):
                title=('ОченьДлинноеНазваниеБезПробелов'*7) if number==8 else f'История для полки {number}'
                cursor=db.execute('INSERT INTO documents(owner_id,title,source_type,page_count,created_at) VALUES(?,?,?,?,?)',(owner,title,'text',1,int(time.time())+number+1))
                db.execute('INSERT INTO pages(doc_id,page_no,raw_text) VALUES(?,?,?)',(cursor.lastrowid,1,'Китаплар матур.'))
        page.goto(base)
        expect(page.locator('.own-book-row')).to_have_count(8)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),'Desktop title overflow'
        page.locator('#shelf-page').fill('2')
        page.locator('.shelf-pagination button[type=submit]').click()
        expect(page.locator('#shelf-page')).to_have_value('2')
        page.locator('.shelf-pagination a[rel=prev]').click()
        delete=page.locator('[data-delete-doc]').first
        deleted_id=int(delete.get_attribute('data-delete-doc'))
        delete.click()
        page.locator('#delete-document-form button[type=submit]').click()
        expect(page.locator('#delete-document-dialog')).to_be_hidden()
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT COUNT(*) FROM documents WHERE id=?',(deleted_id,)).fetchone()[0]==0
            assert db.execute('SELECT COUNT(*) FROM pages WHERE doc_id=?',(deleted_id,)).fetchone()[0]==0
        print('Shelf pagination and deletion passed',flush=True)
        page.goto(base)
        page.locator('.read-link[data-read-doc="1"]').click()
        page.locator('input[value=isolated]').check()
        page.locator('#session-form button[type=submit]').click()
        expect(page.locator('#session-mode')).to_have_text('Отдельный прогресс')
        expect(page.locator('#score-gist')).to_have_text('50%')
        page.goto(base)
        page.locator('.read-link[data-read-doc="1"]').click()
        page.locator('#session-form button[type=submit]').click()
        expect(page.locator('#score-gist')).to_have_text('35%')
        page.goto(base+'/profile')
        page.get_by_role('button',name='Сбросить прогресс',exact=True).click()
        page.locator('#reset-dialog button[type=submit]').click()
        expect(page.locator('.profile-axis').first).to_contain_text('50%')
        page.get_by_role('button',name='Выйти из аккаунта').click()
        page.goto(base+'/login')
        page.locator('#login').fill('browser_reader')
        page.locator('#password').fill('browser-test-pass-123')
        page.locator('.auth-submit').click()
        expect(page.locator('.user-name')).to_have_text('browser_reader')
        mobile=browser.new_page(viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
        mobile.on('pageerror',lambda e: errors.append(str(e)))
        with sqlite3.connect(database) as db:
            db.execute('UPDATE documents SET title=? WHERE id=1',('ОченьДлинноеНазваниеБезПробелов'*7,))
        mobile.goto(base+'/read/1')
        expect(mobile.locator('#reading-text .word').first).to_be_visible()
        assert mobile.evaluate('document.documentElement.scrollWidth <= innerWidth'),'Mobile horizontal overflow'
        mobile.locator('#reading-text .word').first.click()
        expect(mobile.locator('#selection-menu')).to_be_visible()
        menu=mobile.locator('#selection-menu').bounding_box()
        assert menu['x']>=0 and menu['y']>=0 and menu['x']+menu['width']<=390 and menu['y']+menu['height']<=844,'Selection menu outside viewport'
        mobile.screenshot(path=str(artifacts/'reader-mobile.png'),full_page=True)
        assert not errors,errors
        browser.close()
        print('Browser smoke passed: sessions, reset, sign-in, mobile, no JS errors.',flush=True)

if __name__=='__main__': main()
