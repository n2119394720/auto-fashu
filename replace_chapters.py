"""Replace the title and body of an existing chapter through the writer console."""

import argparse
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeout, expect, sync_playwright

from auto_login import _launch_browser, book_title_for, load_accounts, state_file_for
from progress_lib import MARKER, cn_to_int
from publish import BOOK_MANAGE_URL, STATE_FILE, UPLOADED_DIR, normalize_content


TEXT_HEADING = re.compile(r'^\s*第\s*([0-9]+|[一二三四五六七八九十百零]+)\s*章(?=$|[\s：:、_])[\s：:、_]*(.*)$')


def _split_revision_text(text):
    lines = text.splitlines()
    headings = [(i, match) for i, line in enumerate(lines) if (match := TEXT_HEADING.match(line))]
    chapters = []
    for index, (start, match) in enumerate(headings):
        end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
        number = cn_to_int(match[1])
        if not number:
            raise ValueError('修订稿章号须为正整数')
        chapters.append((number, match[2].strip(), '\n'.join(lines[start + 1:end])))
    return chapters


@dataclass(frozen=True)
class Revision:
    number: int
    title: str
    body: str
    filename: str


def load_revisions(paths):
    """Read a batch without altering the selected files or the publishing queue."""
    revisions = {}
    for path in map(Path, paths):
        if path.suffix.lower() != ".txt":
            raise ValueError(f"请选择 TXT 文件（{path.name}）")
        data = path.read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = data.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{path.name} 无法读取，请另存为 UTF-8 文本") from exc
        if "\x00" in text:
            raise ValueError(f"{path.name} 含无效文本，请另存为 UTF-8 文本")

        name_heading = re.sub(r"^[0-9]+[ _-]+", "", path.stem)
        name_marker = MARKER.match(name_heading)
        chapters = _split_revision_text(text)
        if not chapters and name_marker and cn_to_int(name_marker[1]):
            chapters = [(cn_to_int(name_marker[1]), name_heading[name_marker.end():].lstrip(' ：:_'), text)]
        elif len(chapters) == 1 and name_marker:
            if cn_to_int(name_marker[1]) != chapters[0][0]:
                raise ValueError(f"{path.name} 的文件名与正文标注的章号不一致")
        if not chapters:
            raise ValueError(f"{path.name} 找不到章号，请在章节首行填写“第X章 标题”")

        for number, title, body in chapters:
            body = normalize_content(body)
            if not body:
                raise ValueError(f"{path.name} 的第{number}章正文为空")
            if number in revisions:
                other = revisions[number].filename
                raise ValueError(f"第{number}章有多份修订稿（{other}、{path.name}），请保留一份")
            revisions[number] = Revision(number, title, body, path.name)
    return dict(sorted(revisions.items()))


class ReplacementError(RuntimeError):
    pass


class SubmissionUnconfirmed(ReplacementError):
    pass


TABLE_ROWS = 'tr.arco-table-tr:has(td)'
BOOK_CARDS = '.home-book-item:has(a[href*="/chapter-manage/"])'
NEXT_PAGE = '.arco-pagination:visible .arco-pagination-item-next:visible'
EDITOR = '.serial-editor-content .ProseMirror[contenteditable="true"]:visible'
TITLE = '请输入标题'
# 成功提示的容器：Arco/Byte 的 message 组件与 role=alert；另外放宽到 message/notice/toast
# 类名族（对齐发书 _PUBLISH_NOTICE）——命中与否由 SUCCESS 的整句锚定正则把关
# （容器误匹配但文字不对时会被 filter 排除）。
TOAST = ('.arco-message-content:visible, .byte-message-content:visible, [role="alert"]:visible, '
         '[class*="message"]:visible, [class*="notice"]:visible, [class*="toast"]:visible')
# 替换成功后平台弹出的提示与发书相同（顶部居中白卡+绿勾，如"已提交，预计1小时内完成审核"）；
# 旧文案只覆盖"修改成功/提交成功"等字样，成功也会被判成"未收到提示"，于是每次都回退到预览复核。
SUCCESS = re.compile(
    r'^\s*(?:章节)?(?:修改成功|修改已提交(?:审核)?|提交(?:审核)?成功|已提交审核'
    r'|已提交(?:，预计\d+小时内完成审核)?|定时发布成功|发布成功)[！!。]?\s*$'
)
DIALOGS = '[role="dialog"]:visible, .arco-modal:visible, .arco-drawer:visible, .byte-modal:visible, .byte-drawer:visible'


FINAL_ACTION = re.compile(r'^(?:确认发布|确认修改|提交修改|确认提交(?:审核)?)$')
AI_QUESTION = re.compile(r'^是否使用\s*AI\s*[：:]?$', re.IGNORECASE)
POPUP_ACTIONS = (
    (None, '我知道了'),
    (None, '知道了'),
    (None, '仅基础检测'),
    (re.compile(r'错别字|错字'), '提交'),
)


def _grant_backup_access(backup_dir, log):
    """Windows 上 tempfile.mkdtemp 会创建仅属主可进入（等同 0o700）的目录，
    非提权的当前用户读不到备份与 skipped.txt。用 icacls 授予当前用户可继承的完全控制；
    授权失败仅告警，不阻断替换流程。"""
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    try:
        result = subprocess.run(
            ["icacls", str(backup_dir), "/grant", f"{user}:F", "/T", "/C"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"警告：无法为备份目录设置用户 {user} 的访问权限（{exc}）", "text-yellow-400")
        return
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        log(f"警告：icacls 授权备份目录失败（{detail[-1] if detail else '未知原因'}）", "text-yellow-400")


def _unique(locator, description):
    locator.first.wait_for(state='attached', timeout=20000)
    if locator.count() != 1:
        raise ReplacementError(f'{description}不唯一，已停止')
    return locator


def _writer_link(href):
    url = urlsplit(urljoin(BOOK_MANAGE_URL, href or ''))
    if url.scheme != 'https' or url.netloc != 'fanqienovel.com':
        raise ReplacementError('链接不属于番茄作家后台，已停止')
    return url


def _scan_pages(page, items, snapshot_js):
    """Follow the same Arco paginator on both screens, waiting for fresh rows."""
    seen = []
    while True:
        items.first.wait_for(state='visible', timeout=20000)
        snapshot = items.evaluate_all(snapshot_js)
        if snapshot in seen:
            raise ReplacementError('分页没有返回新数据，无法确认目标唯一')
        seen.append(snapshot)
        yield snapshot
        next_button = page.locator(NEXT_PAGE)
        if next_button.count() == 0:
            return
        if next_button.count() != 1:
            raise ReplacementError('分页按钮不唯一，已停止')
        if next_button.evaluate("el => el.matches('.arco-pagination-item-disabled, [aria-disabled=true], :disabled')"):
            return
        next_button.click(timeout=5000)
        # The active page may change before its asynchronous table/card data arrives.
        for _ in range(80):
            page.wait_for_timeout(250)
            if items.count() and items.evaluate_all(snapshot_js) != snapshot:
                break
        else:
            raise ReplacementError('翻页超时，无法确认目标唯一')


def _find_book(page, title):
    page.goto(BOOK_MANAGE_URL, wait_until='commit', timeout=60000)
    matches = []
    for items in _scan_pages(page, page.locator(BOOK_CARDS), '''els => els.map(el => {
        const titleContainer = el.querySelector('.info-content-title');
        // The platform can put badges such as 征文作品 next to the title.
        const titleNode = titleContainer?.querySelector(':scope > .hoverup') || titleContainer;
        return [
            titleNode?.innerText.trim(),
            [...el.querySelectorAll('a[href*="/chapter-manage/"]')].map(a => a.getAttribute('href'))
        ];
    })'''):
        for name, links in items:
            if name == title:
                matches.extend(links)
    if len(matches) != 1:
        raise ReplacementError(f'找不到唯一的《{title}》，请核对账号和后台完整书名')
    url = _writer_link(matches[0])
    match = re.fullmatch(r'/main/writer/chapter-manage/([0-9]+)&[^/]+/?', url.path)
    if not match:
        raise ReplacementError('无法验证该作品的章节管理链接')
    return url.geturl(), match[1]


def _chapter_number_and_title(text):
    heading = MARKER.match(text)
    return (cn_to_int(heading[1]), text[heading.end():].lstrip(' ：:_\n').strip()) if heading else (None, '')


def _is_modification_link(url, book_id, chapter_id):
    if url.path.rstrip('/') == f'/main/writer/{book_id}/publish/{chapter_id}' and not url.fragment:
        return parse_qs(url.query).get('enter_from') == ['modifychapter']
    route, _, query = url.fragment.partition('?')
    return (url.path.rstrip('/') == '/main/writer'
            and route.rstrip('/') == f'/publish/{book_id}&{chapter_id}'
            and parse_qs(query).get('enter_from') == ['modifychapter'])


def _find_chapters(page, manage_url, book_id, revisions):
    page.goto(manage_url, wait_until='commit', timeout=60000)
    page.get_by_role('columnheader', name='审核状态', exact=True).wait_for(timeout=20000)
    matches = {number: [] for number in revisions}
    for rows in _scan_pages(page, page.locator(TABLE_ROWS), r'''els => els.map(el => {
        const title = el.cells[0]?.querySelector('a[href*="/preview/"]');
        return [title?.innerText.trim() || el.cells[0]?.innerText.trim(),
            el.cells[3]?.innerText.trim(), title?.getAttribute('href'),
            [...el.lastElementChild.querySelectorAll('a[href*="enter_from=modifychapter"]')].map(a => a.getAttribute('href'))];
    })'''):
        for name, status, preview_link, edit_links in rows:
            number, title = _chapter_number_and_title(name or '')
            if number in matches:
                matches[number].append((title, status, preview_link, edit_links))

    targets = {}
    for number, rows in matches.items():
        if len(rows) != 1:
            raise ReplacementError(f'第{number}章在章节列表中不存在或章号重复，整批未替换')
        title, status, preview_link, edit_links = rows[0]
        if status != '已发布' or len(edit_links) != 1:
            raise ReplacementError(f'第{number}章状态为「{status or "未知"}」或没有唯一的修改入口，整批未替换')
        preview = _writer_link(preview_link)
        edit = _writer_link(edit_links[0])
        existing = re.fullmatch(r'/main/writer/preview/([0-9]+)&([0-9]+)/?', preview.path)
        if not existing or existing[1] != book_id or not _is_modification_link(edit, book_id, existing[2]):
            raise ReplacementError(f'第{number}章的预览与修改链接无法相互验证')
        targets[number] = title, edit.geturl(), preview.geturl()
    return targets


def _open_existing_editor(page, url, number, expected_title):
    page.goto(url, wait_until='commit', timeout=60000)
    editor = _unique(page.locator(EDITOR), '正文编辑器')
    heading = _unique(page.get_by_placeholder(TITLE, exact=True), '章节标题框')
    form = heading.locator('xpath=../../..')
    chapter_number = _unique(form.locator('input.serial-input:not([placeholder])'), '章号框')
    # Inputs and ProseMirror may be mounted before the original chapter finishes loading.
    for _ in range(80):
        old_title = heading.input_value(timeout=3000).strip()
        original_number = chapter_number.input_value(timeout=3000).strip()
        old_body = editor.inner_text(timeout=3000)
        if (page.url == url and original_number.isdecimal() and int(original_number) == number
                and old_title and (not expected_title or ' '.join(old_title.split()) == ' '.join(expected_title.split()))
                and old_body.strip() and editor.is_editable()):
            return editor, heading, old_title, old_body
        page.wait_for_timeout(250)
    raise ReplacementError('原章号、原标题或正文未能在编辑器中核对，未修改')


def _fill_body(editor, body):
    # Paste as a user would: ProseMirror turns the paste into an editor transaction.
    # Direct DOM replacement can be reverted or leave the application's model unchanged.
    editor.press('Control+a', timeout=5000)
    editor.evaluate('''(el, body) => {
        const selection = window.getSelection();
        if (document.activeElement !== el || !selection?.rangeCount
                || !el.contains(selection.anchorNode) || !el.contains(selection.focusNode)
                || selection.toString().length === 0) {
            throw Error('未能选中原章节正文');
        }
        const range = document.createRange();
        range.selectNodeContents(el);
        selection.removeAllRanges();
        selection.addRange(range);
        const data = new DataTransfer();
        data.setData('text/plain', body);
        const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
        if (el.dispatchEvent(event)) throw Error('正文编辑器未接收粘贴操作');
    }''', body)
    if normalize_content(editor.inner_text()) != body:
        raise ReplacementError('编辑器正文与修订稿不一致，未提交')


def _fill_title(heading, new_title):
    # 标题是普通 input：fill 会触发应用自身监听的输入事件，再回读确认新值已生效。
    heading.fill(new_title, timeout=5000)
    current = heading.input_value(timeout=1000)
    if ' '.join(current.split()) != ' '.join(new_title.split()):
        raise ReplacementError(f'章节标题未能改为「{new_title}」，未提交')


def _handle_known_popup(page, log):
    dialogs = page.locator(DIALOGS)
    for message, caption in POPUP_ACTIONS:
        scope = dialogs.filter(has_text=message) if message else dialogs
        button = scope.get_by_role('button', name=caption, exact=True)
        if button.count() != 1 or not button.is_enabled(timeout=1000):
            continue
        try:
            button.click(timeout=1000)
        except PlaywrightTimeout:
            continue
        if log:
            log(f'已处理平台弹窗【{caption}】')
        button.wait_for(state='hidden', timeout=3000)
        return True
    return False


def _popup_details(page):
    buttons = page.locator(DIALOGS).get_by_role('button').all_inner_texts()
    notices = page.locator(TOAST).all_inner_texts()
    details = list(dict.fromkeys(text.strip() for text in notices + buttons if text.strip()))
    return f'（页面显示：{"、".join(details)[:180]}）' if details else ''


def _wait_for_confirmation(page, log):
    confirm = page.locator(DIALOGS).get_by_role('button', name=FINAL_ACTION)
    deadline = monotonic() + 20
    while monotonic() < deadline:
        if _handle_known_popup(page, log):
            continue
        if confirm.count() == 1:
            return confirm
        page.wait_for_timeout(200)
    raise ReplacementError(f'未找到唯一的发布设置确认按钮{_popup_details(page)}')


def _prepare_confirmation(page, number, title, ai_usage, log=None):
    while _handle_known_popup(page, log):
        pass
    next_button = _unique(page.get_by_role('button', name='下一步', exact=True), '下一步按钮')
    next_button.click(timeout=8000)
    confirm = _wait_for_confirmation(page, log)
    panel = confirm.locator("xpath=ancestor::*[@role='dialog' or "
                            "contains(concat(' ', normalize-space(@class), ' '), ' arco-modal ') or "
                            "contains(concat(' ', normalize-space(@class), ' '), ' byte-modal ') or "
                            "contains(concat(' ', normalize-space(@class), ' '), ' arco-drawer ') or "
                            "contains(concat(' ', normalize-space(@class), ' '), ' byte-drawer ')][1]")
    chapter = re.compile(rf'^第\s*0*{number}\s*章\s*{re.escape(" ".join(title.split()))}$')
    try:
        panel.get_by_text(chapter).first.wait_for(state='visible', timeout=3000)
    except PlaywrightTimeout as exc:
        raise ReplacementError('发布设置中的章号与标题无法核对，未提交') from exc
    if panel.get_by_text(AI_QUESTION).count() or panel.locator('label').get_by_text(ai_usage, exact=True).count():
        option = _unique(panel.get_by_text(ai_usage, exact=True), 'AI 声明选项')
        radio = option.locator('xpath=ancestor-or-self::label[1]').locator('input[type="radio"]')
        if radio.count() == 0:
            radio = panel.get_by_role('radio', name=ai_usage, exact=True, include_hidden=True)
        radio = _unique(radio, 'AI 声明单选框')
        if not radio.is_checked():
            option.click(timeout=5000)
        try:
            expect(radio).to_be_checked(timeout=3000)
        except AssertionError as exc:
            raise ReplacementError(f'AI 声明【{ai_usage}】未能选中，未提交') from exc
        if log:
            log(f'已核验 AI 声明【{ai_usage}】')
    if not confirm.is_enabled():
        raise ReplacementError('平台要求补充信息，未提交；请在后台检查')
    return confirm


def _submit(page, number, title, ai_usage, log=None):
    confirm = _prepare_confirmation(page, number, title, ai_usage, log)
    toast = page.locator(TOAST).filter(has_text=SUCCESS)
    try:
        toast.first.wait_for(state='hidden', timeout=5000)
    except PlaywrightTimeout as exc:
        raise ReplacementError('提交前已有提示，无法确认本次提交结果') from exc
    try:
        confirm.click(timeout=8000)
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if toast.count():
                return toast.first.inner_text(timeout=1000)
            _handle_known_popup(page, log)
            page.wait_for_timeout(150)
    except PlaywrightTimeout as exc:
        raise SubmissionUnconfirmed(f'提交结果未确认{_popup_details(page)}') from exc
    raise SubmissionUnconfirmed(f'未收到明确成功提示{_popup_details(page)}')


def _published_body_matches(context, preview_url, expected_body):
    preview = context.new_page()
    try:
        preview.goto(preview_url, wait_until='domcontentloaded', timeout=12000)
        if preview.url != preview_url:
            return False
        content = _unique(preview.locator('.preview-content:visible'), '章节预览正文')
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if normalize_content(content.inner_text(timeout=1000)) == expected_body:
                return True
            preview.wait_for_timeout(250)
        return False
    finally:
        preview.close()


def _write_skip_report(backup_dir, skipped):
    """把被跳过的章节清单写入备份目录 skipped.txt（每行「第N章：原因」）。"""
    lines = [f'第{num}章：{reason}' for num, reason in skipped]
    report = Path(backup_dir) / 'skipped.txt'
    report.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return report


def replace_book(state_file, book_title, revisions, archive_dir, ai_usage, *, log, progress, account_id=None,
                 headless_publish=True):
    """Preflight the whole batch; back up each existing title and body before filling them.

    headless_publish=True（默认）无人值守运行在无头浏览器；CLI `--visible` 或调用方
    可显式传 False 临时排查界面。只改变浏览器启动方式，不改变提交/预览复核安全边界。

    章节级失败（内容风险、平台要求补充信息等）不会中断整批：跳过该章、记录原因并继续下一章；
    作品/章节定位等批量级失败仍会停止整批。结果里的 skipped 为「第N章：原因」清单，
    skipped_report（如有）是记录该清单的 skipped.txt 文件路径。
    """
    done = 0
    skipped = []
    backup_dir = None
    skipped_report = None
    try:
        with sync_playwright() as playwright:
            browser = _launch_browser(playwright, account_id, headless=headless_publish)
            try:
                context = browser.new_context(storage_state=state_file)
                page = context.new_page()
                log('正在查找后台作品和目标章节（包括分页）…')
                manage_url, book_id = _find_book(page, book_title)
                targets = _find_chapters(page, manage_url, book_id, revisions)
                backup_root = Path(archive_dir) / '.replacement-backups'
                backup_root.mkdir(parents=True, exist_ok=True)
                backup_dir = Path(tempfile.mkdtemp(prefix=f'{book_id}-', dir=backup_root))
                _grant_backup_access(backup_dir, log)
                log(f'已定位目标章节。原稿备份目录：{backup_dir.resolve()}')
                for number, revision in revisions.items():
                    title, url, preview_url = targets[number]
                    log(f'核对第{number}章：{title}')
                    try:
                        editor, heading, old_title, old_body = _open_existing_editor(page, url, number, title)
                        new_title = revision.title.strip() or old_title
                        body_changed = normalize_content(old_body) != revision.body
                        title_changed = ' '.join(old_title.split()) != ' '.join(new_title.split())
                        if not body_changed and not title_changed:
                            log(f'第{number}章正文与标题均已相同，未重复提交。')
                        else:
                            backup = {'book': book_title, 'number': number,
                                      'original_title': old_title, 'new_title': new_title,
                                      'original_body': old_body, 'original_html': editor.inner_html(),
                                      'replacement_body': revision.body, 'source': revision.filename}
                            with (backup_dir / f'{number}.json').open('x', encoding='utf-8') as file:
                                json.dump(backup, file, ensure_ascii=False, indent=2)
                            while _handle_known_popup(page, log):
                                pass
                            if title_changed:
                                _fill_title(heading, new_title)
                                log(f'第{number}章标题已改为「{new_title}」。')
                            if body_changed:
                                _fill_body(editor, revision.body)
                                log(f'第{number}章正文已填入。')
                            log(f'第{number}章修改已填入，正在处理发布设置…')
                            try:
                                status = _submit(page, number, new_title, ai_usage, log)
                            except SubmissionUnconfirmed as exc:
                                log(f'第{number}章未捕捉到成功提示，正在复核后台预览正文…')
                                try:
                                    matches = _published_body_matches(context, preview_url, revision.body)
                                except (PlaywrightTimeout, ReplacementError) as check_error:
                                    raise ReplacementError(f'{exc}，后台预览复核未完成；请先核对提交结果') from check_error
                                if not matches:
                                    raise ReplacementError(f'{exc}，后台预览正文尚未与修订稿一致；请先核对提交结果') from exc
                                status = '后台预览正文已与修订稿一致'
                            log(f'第{number}章：{status}', 'text-green-400')
                    except Exception as exc:
                        skipped.append((number, str(exc)))
                        log(f'第{number}章跳过（{exc}），继续下一章…', 'text-yellow-400')
                        continue
                    done += 1
                    progress(done, len(revisions))

                if skipped:
                    log(f'【替换结束】成功 {done}/{len(revisions)} 章，未替换成功的章节共 {len(skipped)} 章：', 'text-yellow-400')
                    for num, reason in skipped:
                        log(f'  第{num}章：{reason}')
                    skipped_report = str(_write_skip_report(backup_dir, skipped))
                    log(f'未替换成功清单已记录到：{skipped_report}', 'text-yellow-400')
                else:
                    log(f'【替换结束】成功 {done}/{len(revisions)} 章，全部章节均已替换（或本就相同未重复提交）。', 'text-green-400')
            finally:
                browser.close()
    except Exception as exc:
        log(f'替换已停止：{exc}', 'text-red-400')
        if skipped:
            log(f'未替换成功的章节共 {len(skipped)} 章：', 'text-yellow-400')
            for num, reason in skipped:
                log(f'  第{num}章：{reason}')
        if skipped and backup_dir is not None:
            try:
                skipped_report = str(_write_skip_report(backup_dir, skipped))
                log(f'未替换成功清单已记录到：{skipped_report}', 'text-yellow-400')
            except OSError:
                pass
        return {'done': done, 'total': len(revisions), 'error': str(exc),
                'skipped': [f'第{num}章：{reason}' for num, reason in skipped],
                **({'skipped_report': skipped_report} if skipped_report else {})}
    return {'done': done, 'total': len(revisions),
            'skipped': [f'第{num}章：{reason}' for num, reason in skipped],
            **({'skipped_report': skipped_report} if skipped_report else {})}


def main(argv=None):
    parser = argparse.ArgumentParser(description='批量替换番茄已发布章节的标题与正文。默认预览本地修订稿。')
    parser.add_argument('--account', help='账号配置中的 ID，省略时使用默认登录态')
    parser.add_argument('--book', required=True, help='番茄后台完整书名，或已配置映射的本地书名')
    parser.add_argument('--ai', choices=('yes', 'no'), help='修订稿是否使用 AI，提交时必填')
    parser.add_argument('--archive-dir', default=UPLOADED_DIR, help='归档目录（默认 uploaded）')
    parser.add_argument('--apply', action='store_true', help='向番茄提交替换')
    parser.add_argument('--visible', action='store_true', help='调试用：临时使用可见浏览器（默认无头）')
    parser.add_argument('files', metavar='TXT', nargs='+', help='一份或多份修订稿')
    args = parser.parse_args(argv)

    if args.apply and args.ai is None:
        parser.error('--apply 需要配合 --ai yes 或 --ai no')
    book_title = args.book.strip()
    if not book_title:
        parser.error('请填写番茄后台显示的完整书名')

    state_file = STATE_FILE
    try:
        if args.account:
            account = load_accounts().get(args.account)
            if account is None:
                parser.error(f'找不到账号 {args.account}')
            state_file = state_file_for(account)
            book_title = book_title_for(account, book_title)
        revisions = load_revisions(args.files)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print(f'账号 {args.account or "默认账号"}，作品《{book_title}》，共 {len(revisions)} 章', flush=True)
    for revision in revisions.values():
        title = f' {revision.title}' if revision.title else ''
        print(f'  第{revision.number}章{title}（{revision.filename}）')
    if not args.apply:
        print('预览结束。核对后可加上 --apply 和实际的 --ai 选项提交。')
        return 0

    if not Path(state_file).is_file():
        login_command = f'python auto_login.py {args.account}' if args.account else 'python login.py'
        parser.error(f'找不到登录状态 {state_file}，请先运行 {login_command}')

    result = replace_book(
        state_file, book_title, revisions, args.archive_dir, '是' if args.ai == 'yes' else '否',
        log=lambda message, color=None: print(message, flush=True),
        progress=lambda done, total: print(f'已处理 {done}/{total} 章', flush=True),
        account_id=args.account, headless_publish=not args.visible,
    )
    skipped = result.get('skipped') or []
    if skipped:
        print(f'\n【未替换成功章节】以下 {len(skipped)} 章未替换成功（已记录，修正后可重新运行）：')
        for line in skipped:
            print(f'  {line}')
        if result.get('skipped_report'):
            print(f'清单已记录到：{result["skipped_report"]}')
    if result.get('error'):
        print(f'替换停止，已处理 {result["done"]}/{result["total"]} 章。')
        return 1
    print(f'处理完成，共 {result["done"]}/{result["total"]} 章。修改生效状态以番茄后台为准。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
