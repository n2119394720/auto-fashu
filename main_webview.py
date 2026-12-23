import json
import logging
import os
import sys
import tempfile
import threading
from datetime import datetime

import webview
from playwright.sync_api import sync_playwright

from auto_login import (
    book_title_for,
    books_for,
    load_accounts,
    password_login,
    probe_login_state,
    state_file_for,
)
from progress_lib import book_remaining, reset_to
from publish import _book_lock, make_volume_dir, publish_from_directory
from replace_chapters import load_revisions, replace_book

STATE_FILE = "state.json"
CONFIG_FILE = "config.json"


def _headless_enabled(config):
    """三种无人值守任务（批量发文/单本发文/替换章节）共用的无头开关归一化：
    只有显式的布尔 False 才关闭无头；缺失、字符串 "false"、0、null 等一律保持开启（默认无头）。"""
    value = config.get('headless_publish')
    return not (type(value) is bool and value is False)


def _effective_headless(headless_setting, used_visible):
    """共享无头设置是否对后续发文任务生效：若本次登录体检用过可见复核，则沿用可见模式。"""
    return bool(headless_setting and not used_visible)


class _DropNativeNoise(logging.Filter):
    """屏蔽 pywebview 6.x 在 JS 线程上内省 WinForms/WebView2 对象树产生的噪音日志
    （"Error while processing window.native.xxx: maximum recursion depth exceeded" 一类）。
    这类日志不影响功能，只是控制台刷屏。"""
    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not (msg.startswith("Error while processing window.")
                    or "maximum recursion depth exceeded" in msg)


logging.getLogger().addFilter(_DropNativeNoise())
logging.getLogger('webview').addFilter(_DropNativeNoise())


class Api:
    def __init__(self):
        self.window = None
        self._config_lock = threading.RLock()
        self.config = self.load_config()
        self._revision_preview = None

    def set_window(self, window):
        self.window = window
        # pywebview 6.x 会在 JS-API 生成线程（非 UI 线程）里 dir()/getattr() 遍历 js_api
        # 的全部属性。我们的 Api 持有 window 引用，而 window.native 是 WinForms/WebView2
        # COM 对象，跨线程访问会抛线程亲和性异常并刷屏。标记不可序列化即可让内省直接跳过。
        try:
            window._serializable = False
        except Exception:
            pass

    def load_config(self):
        default_config = {}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    default_config.update(data)
            except Exception: pass
        # 只有真正的 JSON false 才关闭无头；缺失、字符串 "false"、0、null 等一律保持开启。
        default_config['headless_publish'] = _headless_enabled(default_config)
        return default_config

    def save_config(self):
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(CONFIG_FILE))
            with self._config_lock:
                with tempfile.NamedTemporaryFile(
                        mode='w', encoding='utf-8', dir=parent,
                        prefix='.config-', suffix='.tmp', delete=False) as tmp:
                    tmp_path = tmp.name
                    json.dump(self.config, tmp, indent=4, ensure_ascii=False)
                os.replace(tmp_path, CONFIG_FILE)
                tmp_path = None
            return True
        except Exception as exc:
            self.log(f"保存配置失败：{exc}", "text-red-500")
            return False
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def get_config(self):
        return dict(self.config)

    def set_headless_publish(self, enabled):
        """持久化三种无人值守任务共用的无头设置；失败回滚，不关闭登录。"""
        if type(enabled) is not bool:
            return {"ok": False, "error": "无头运行设置必须为布尔值"}
        with self._config_lock:
            previous = self.config.get('headless_publish', True)
            self.config['headless_publish'] = enabled
            if self.save_config():
                return {"ok": True, "headless_publish": enabled}
            self.config['headless_publish'] = previous
            return {"ok": False, "error": "无头运行设置保存失败，已恢复原设置"}

    def choose_dir(self, key='archive_dir'):
        if not self.window: return None
        dialog_type = getattr(webview, 'FileDialog', None)
        open_flag = dialog_type.FOLDER if dialog_type else webview.FOLDER_DIALOG
        try:
            result = self.window.create_file_dialog(open_flag)
            if isinstance(result, tuple) or isinstance(result, list):
                if result and result[0]:
                    self.config[key] = result[0]
                    self.save_config()
                    return result[0]
        except Exception as e:
            self.log(f"选择目录出错: {e}", "text-red-400")
        return None

    def log(self, msg, color="text-gray-300"):
        if self.window:
            try:
                args = f"{json.dumps(str(msg))}, {json.dumps(color)}"
                self.window.evaluate_js(f'window.appendLog({args});')
            except Exception as e:
                print("GUI Eval Error:", e)

    def _update_progress(self, current, total):
        if self.window:
            try:
                self.window.evaluate_js(f"window.updateProgress({current}, {total});")
            except Exception:
                pass

    def check_login_state(self, account_id=None):
        account = load_accounts().get(account_id) if account_id else None
        if account_id and account is None:
            return False
        return os.path.isfile(state_file_for(account) if account else STATE_FILE)

    def get_books(self):
        """列出含待发章节的书籍。"""
        books = []
        source_dir = self.config.get('source_dir')
        if not source_dir or not os.path.isdir(source_dir):
            return books
        for name in sorted(os.listdir(source_dir)):
            sub_path = os.path.join(source_dir, name)
            if name.startswith(".") or not os.path.isdir(sub_path):
                continue
            try:
                count, _ = book_remaining(sub_path)
            except (ValueError, OSError) as exc:
                self.log(f"无法读取《{name}》的存稿进度：{exc}", "text-red-500")
                continue
            if count:
                books.append({
                    "name": name,
                    "count": count,
                    "published_volumes": self._get_published_volume_count(name),
                })
        return books

    def _get_published_volume_count(self, book_name):
        """Count published volume folders for one book in archive_dir."""
        if not book_name:
            return 0

        archive_dir = self.config.get('archive_dir')
        if not archive_dir or not os.path.isdir(archive_dir):
            return 0

        book_archive_path = os.path.join(archive_dir, book_name)
        if not os.path.isdir(book_archive_path):
            return 0

        try:
            child_dirs = []
            txt_files = 0
            for child in os.listdir(book_archive_path):
                child_path = os.path.join(book_archive_path, child)
                if os.path.isdir(child_path):
                    child_dirs.append(child)
                elif os.path.isfile(child_path) and child.lower().endswith(".txt"):
                    txt_files += 1

            # If no explicit volume folder exists but txt files are archived directly,
            # treat it as one effective volume to avoid showing 0 misleadingly.
            if not child_dirs and txt_files > 0:
                return 1

            return len(child_dirs)
        except Exception:
            return 0

    def get_accounts(self):
        """Return accounts defined in accounts.json (id + books) for the GUI account selector."""
        try:
            accounts = load_accounts()
            return [{"id": a["id"], "books": books_for(a)} for a in accounts.values()]
        except Exception:
            return []

    def get_account_states(self):
        """各账号登录凭证文件状态（GUI 凭证指示灯用）。"""
        def entry(aid, sf):
            has = os.path.isfile(sf)
            updated = None
            if has:
                updated = datetime.fromtimestamp(os.path.getmtime(sf)).strftime("%m-%d %H:%M")
            return {"id": aid, "state_file": sf, "has_state": has, "updated": updated}

        out = [entry("(default)", STATE_FILE)]
        for a in load_accounts().values():
            out.append(entry(a["id"], state_file_for(a)))
        return out

    def start_bulk_publish(self, account_ids, count, volume_num, scheduled, schedule_time,
                          no_backup=False, keep_format=False):
        """多账号批量发文（GUI 版 publish.py --all-accounts）。

        每个选中账号依次发布其名下每本书最早 count 章；草稿/归档目录使用 GUI
        配置的 source_dir / archive_dir；某账号失败不影响其余账号。"""
        source_dir = self.config.get('source_dir')
        archive_root = self.config.get('archive_dir')
        if not source_dir or not archive_root:
            return {"error": "请先设置草稿来源目录和归档目录"}
        if type(count) is not int or count < 1:
            return {"error": "每本书发布章数必须为正整数"}
        if volume_num is not None and (type(volume_num) is not int or volume_num < 1):
            return {"error": "卷号必须为正整数"}
        accounts = load_accounts()
        if not accounts:
            return {"error": "未找到 accounts.json 或其中没有任何账号，无法多账号批量发文"}
        ids = [a for a in (account_ids or []) if a in accounts]
        if not ids:
            ids = list(accounts.keys())
            self.log(f"未勾选任何账号，默认执行全部账号（{len(ids)} 个）", "text-gray-400")

        if scheduled:
            self.log(f"▶ 批量发文模式：平台侧【定时发布】，明天 {schedule_time} 统一上线", "text-accent-400 font-bold")
        else:
            self.log("▶ 批量发文模式：立即发布", "text-accent-400 font-bold")
        if no_backup:
            self.log("  ⚠ 已勾选【不留底】：发布正文不会存入归档目录（账本模式下仍会记进度账本）", "text-yellow-500")
        if keep_format:
            self.log("  已勾选【保留原稿格式】：不压缩空行与行首缩进", "text-gray-400")

        def show_issue(message):
            if self.window:
                self.window.create_confirmation_dialog('发布暂停', message)

        summary = []
        total_published = 0
        book_published = {}
        for aid in ids:
            account = accounts[aid]
            sf = state_file_for(account)
            book_names = books_for(account)

            if not os.path.isfile(sf):
                self.log(f"账号 [{aid}] 未登录（没有 {sf}），跳过该账号 —— 请先在上方选中该账号点【重置授权】", "text-yellow-500 font-bold")
                summary.append({"id": aid, "published": 0, "skipped": "未登录"})
                continue

            # 发书前向公共体检传共享配置：无头不确定时才允许一次可见复核；
            # 复核确认后，本账号剩余全部发书任务都沿用可见模式。
            headless_setting = _headless_enabled(self.config)
            try:
                probe = probe_login_state(
                    aid, state_file=sf, log=self.log, headless=headless_setting,
                )
            except Exception as exc:
                self.log(f"账号 [{aid}] 登录态无法确认（体检异常：{exc}），跳过该账号、不发布", "text-yellow-500")
                summary.append({"id": aid, "published": 0, "skipped": "登录态未确认"})
                continue
            if probe.status == "expired":
                self.log(f"账号 [{aid}] 登录态 {sf} 已过期，跳过该账号 —— 请重新登录后再跑批量", "text-yellow-500 font-bold")
                summary.append({"id": aid, "published": 0, "skipped": "登录态已过期"})
                continue
            if probe.status != "alive":
                self.log(f"账号 [{aid}] 登录态未确认（{probe.reason}），跳过该账号、不发布", "text-yellow-500 font-bold")
                skipped = ("浏览器启动失败" if probe.code in {"launch_failed", "visible_launch_failed"}
                           else "登录态未确认")
                summary.append({"id": aid, "published": 0, "skipped": skipped})
                continue

            effective_headless = _effective_headless(headless_setting, probe.used_visible)

            self.log(f"━━━ 账号 [{aid}] 开始批量发文（每本书各发最早 {count} 章）━━━", "text-cyan-300 font-bold")
            acct_published = 0
            for book in book_names:
                book_dir = os.path.join(source_dir, book)
                if (not os.path.isdir(book_dir)
                        or os.path.dirname(os.path.realpath(book_dir)) != os.path.realpath(source_dir)):
                    self.log(f"  账号 [{aid}] 【{book}】 草稿目录不存在于草稿来源目录下，跳过这本书", "text-gray-400")
                    continue
                book_title = book_title_for(account, book)
                try:
                    volume_dir, _ = make_volume_dir(book, volume_num, archive_root=archive_root)
                    n = publish_from_directory(
                        sf, book, book_dir, volume_dir, count=count, volume_num=volume_num,
                        export_backup=not no_backup, book_title=book_title, interactive=False,
                        scheduled=scheduled, schedule_time=schedule_time, keep_format=keep_format,
                        account_id=aid, log=self.log, progress=self._update_progress,
                        on_issue=show_issue, headless_publish=effective_headless,
                    )
                    acct_published += n
                    book_published[book] = book_published.get(book, 0) + n
                    self.log(f"  账号 [{aid}] 【{book}】 成功发布 {n} 章", "text-green-400 font-bold")
                except BrowserLaunchError as exc:
                    self.log(f"  账号 [{aid}] 【{book}】 {exc}", "text-red-500")
                except (OSError, ValueError) as exc:
                    self.log(f"  账号 [{aid}] 【{book}】 发文暂停：{exc}", "text-red-500")
            total_published += acct_published
            self.log(f"✅ 账号 [{aid}] 结束：本次共成功发布 {acct_published} 章", "text-green-400 font-bold")
            summary.append({"id": aid, "published": acct_published})

        self.log_remaining_books(source_dir, published=book_published)
        self.log(f"🏁 批量发文完成：{len(summary)} 个账号，共成功发布 {total_published} 章", "text-green-400 font-bold")
        return {"published": total_published, "accounts": summary}

    def align_ledger(self, book_name, chapter_num):
        """手动对齐账本：把存稿里 ≤N 的章号全部记为已发布（不发任何章）。"""
        source_dir = self.config.get('source_dir')
        if not source_dir or not os.path.isdir(source_dir):
            return {"error": "请先设置草稿来源目录"}
        book_name = (book_name or "").strip()
        if not book_name:
            return {"error": "请先在上方选择一本书"}
        if type(chapter_num) is not int or chapter_num < 1:
            return {"error": "对齐章号必须为正整数"}
        book_dir = os.path.join(source_dir, book_name)
        if (not os.path.isdir(book_dir)
                or os.path.dirname(os.path.realpath(book_dir)) != os.path.realpath(source_dir)):
            return {"error": f"草稿目录下找不到书籍【{book_name}】"}
        try:
            with _book_lock(book_dir):
                data = reset_to(book_dir, chapter_num)
        except (OSError, ValueError) as exc:
            return {"error": str(exc)}
        recorded = data.get("published", [])
        top = max(recorded) if recorded else 0
        self.log(f"🧾 账本对齐：【{book_name}】已记到第 {chapter_num} 章（账本最高已发：第 {top} 章），下次发文将从其后继续", "text-accent-400 font-bold")
        return {"aligned_to": chapter_num, "recorded_top": top}

    def save_log_export(self, lines):
        """把 GUI 运行日志行导出到 logs/ 目录，返回文件路径。"""
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            log_dir = os.path.join(os.getcwd(), "logs")
            os.makedirs(log_dir, exist_ok=True)
            path = os.path.join(log_dir, f"gui_log_{stamp}.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.log(f"📤 运行日志已导出：{path}", "text-emerald-400")
            return path
        except Exception as exc:
            return {"error": str(exc)}

    def do_login(self, account_id=None):
        """Login flow with Playwright, runs in background thread to prevent GUI lock.
        account_id 为 None 时走原有的扫码/手动流程（state.json）；
        否则对 accounts.json 中该账号执行密码自动登录（state_<id>.json）。"""
        def _login_thread():
            if account_id:
                accounts = load_accounts()
                if account_id not in accounts:
                    self.log(f"accounts.json 中找不到账号 {account_id}", "text-red-400")
                    return
                self.log(f">>> 正在为账号 [{account_id}] 执行密码自动登录...", "text-indigo-400 font-bold")
                try:
                    ok = password_login(
                        accounts[account_id],
                        log_fn=self.log,
                        on_wait=lambda: bool(self.window.create_confirmation_dialog(
                            '需要完成验证',
                            '请在弹出的浏览器窗口中完成滑块/安全验证（或手动登录）。\n完成后点击【确定】继续；点击【取消】放弃该账号。')),
                    )
                    if ok:
                        self.log(f"✅ 账号 [{account_id}] 登录成功", "text-green-400 font-bold")
                    else:
                        self.log(f"❌ 账号 [{account_id}] 登录未完成", "text-red-500")
                except Exception as e:
                    self.log(f"账号 [{account_id}] 自动登录流程崩溃: {e}", "text-red-500")
                return

            self.log(">>> 收到启动指令，正在呼叫大魔王浏览器...", "text-indigo-400 font-bold")
            try:
                with sync_playwright() as p:
                    try:
                        # 尝试优先调用系统自带的 Edge 浏览器，解决 PyInstaller 打包后由于路径不对找不到浏览器内核的问题
                        browser = p.chromium.launch(channel="msedge", headless=False)
                    except Exception:
                        try:
                            # 备用方案：调用系统安装的 Chrome
                            browser = p.chromium.launch(channel="chrome", headless=False)
                        except Exception:
                            # 终极兜底方案
                            browser = p.chromium.launch(headless=False)
                    if os.path.exists(STATE_FILE):
                        self.log("发现已有登录凭证，尝试加载...")
                        context = browser.new_context(storage_state=STATE_FILE)
                    else:
                        context = browser.new_context()
                        
                    page = context.new_page()
                    self.log("正在强行进入番茄工作台...")
                    try:
                        page.goto("https://fanqienovel.com/main/writer/?enter_from=author_zone", timeout=60000)
                    except Exception as e:
                        pass
                        
                    self.log("【动作需求】请在弹出的浏览器中扫码或输入密码登录！", "text-yellow-400 font-bold")
                    
                    # 阻塞直到用户在弹窗点击确定 (调用前端 js await 函数不需要我们管，由于是后台线程直接等待 js 执行完毕不好弄，用 python 原生锁或者继续依赖前端触发即可)
                    # wait, in eel/webview, evaluate_js does not return a blocking JS promise result natively unless we use call/callbacks.
                    # Instead, we just show dialog to the user via PyWebView dialog
                    result = self.window.create_confirmation_dialog('登录确认', '请在浏览器弹出窗口中完成登录操作。\n确认您已经看到作家后台主界面后，点击【确定】以保存状态！\n点击【取消】则放弃保存。')
                    
                    if result:
                        context.storage_state(path=STATE_FILE)
                        self.log(f"✅ 登录凭证已签发，写入成功！", "text-green-400 font-bold")
                    else:
                        self.log("❌ 登录流程已中止，凭证未保存。", "text-red-400")
                        
                    browser.close()
            except Exception as e:
                self.log(f"登录流程崩溃: {e}", "text-red-500")

        # start in thread
        th = threading.Thread(target=_login_thread, daemon=True)
        th.start()
        # Python api call blocks until returned!
        # If we block here, JS `await do_login()` waits until login finishes.
        th.join() 
        return True


    def open_source_folder(self):
        """Open the source drafts folder in Windows File Explorer"""
        try:
            target_dir = self.config.get('source_dir')
            if not target_dir:
                self.log("没有配置待发草稿目录！", "text-red-400")
                return
            os.makedirs(target_dir, exist_ok=True)
            os.startfile(target_dir)
            self.log(f"已为您打开本地草稿来源目录：{target_dir}", "text-green-300")
        except Exception as e:
            self.log(f"打开源码目录失败: {e}", "text-red-500")

    def open_data_folder(self):
        """Open the uploaded records folder in Windows File Explorer"""
        try:
            target_dir = self.config.get('archive_dir')
            if not target_dir:
                self.log("没有配置归档目录！", "text-red-400")
                return
            os.makedirs(target_dir, exist_ok=True)
            os.startfile(target_dir)
            self.log(f"已为您打开本地归档文件目录：{target_dir}", "text-blue-300")
        except Exception as e:
            self.log(f"打开目录失败: {e}", "text-red-500")

    def log_remaining_books(self, source_dir, highlight=None, published=None):
        """发文流程结束后，统计并输出每一本书还剩余多少章没发。

        账本书（目录里有 .progress.json 或多章大文件）按账本统计“存稿有、未记账”的章；
        普通书按源目录里还剩下的 txt 文件数统计（已发的已被移走归档）。
        highlight：本次刚发完的书名，该行会高亮显示。
        published：{书名: 本次成功发布章数}，提供时每本书额外标注“本次成功发布 N 章”。
        """
        if not source_dir or not os.path.isdir(source_dir):
            return
        header = "📊 发完总览：每一本书还剩余多少章没发"
        if published:
            header = "📊 发完总览：每本书还剩多少章 / 本次成功发了几章"
        self.log(f"\n{header}", "text-cyan-300 font-bold")
        total = 0
        shown = 0
        unreadable = 0
        for name in sorted(os.listdir(source_dir)):
            if name.startswith("."):
                continue
            sub = os.path.join(source_dir, name)
            if not os.path.isdir(sub):
                continue
            try:
                remaining, nxt = book_remaining(sub)
            except (ValueError, OSError) as exc:
                self.log(f"   · {name}: 无法统计，{exc}", "text-red-500")
                unreadable += 1
                continue
            shown += 1
            pub = f"｜本次成功发布 {published[name]} 章" if published and name in published else ""
            if remaining == 0:
                color = "text-green-400 font-bold" if name == highlight else "text-green-400"
                self.log(f"   · {name}: 已全部发完 ✅（剩余 0 章）{pub}", color)
            else:
                tail = f"，下一待发：第{nxt}章" if nxt else ""
                color = "text-yellow-300 font-bold" if name == highlight else "text-gray-300"
                self.log(f"   · {name}: 还剩 {remaining} 章没发{tail}{pub}", color)
                total += remaining
        if unreadable:
            self.log(f"已统计 {shown} 本书，合计剩余 {total} 章。另有 {unreadable} 本无法统计。", "text-yellow-500")
        elif shown == 0:
            self.log("   （源目录下没有书籍）", "text-gray-500")
        elif total == 0:
            self.log(f"🎉 共 {shown} 本书，全部发完，没有剩余章节！", "text-green-400 font-bold")
        else:
            self.log(f"合计：共 {shown} 本书，还剩 {total} 章没发", "text-gray-300 font-bold")


    def preview_replacement(self, book_name, account_id=None, ai_usage=None):
        self._revision_preview = None
        try:
            if ai_usage not in ('是', '否'):
                raise ValueError("请选择修订稿是否使用 AI")
            book_name = book_name.strip()
            if not book_name:
                raise ValueError("请填写番茄后台显示的完整书名")
            account = load_accounts().get(account_id) if account_id else None
            if account_id and account is None:
                raise ValueError(f"找不到账号 {account_id}")
            state_file = state_file_for(account) if account else STATE_FILE
            if not os.path.isfile(state_file):
                raise ValueError("当前账号没有登录凭证，请先使用【重置授权】登录")
            book_title = book_title_for(account, book_name) if account else book_name
            dialog_type = getattr(webview, 'FileDialog', None)
            open_flag = dialog_type.OPEN if dialog_type else webview.OPEN_DIALOG
            files = self.window.create_file_dialog(
                open_flag, allow_multiple=True, file_types=("TXT 修订稿 (*.txt)",),
            )
            if not files:
                return None
            revisions = load_revisions(files)
            if not revisions:
                raise ValueError("请选择至少一份修订稿")
            archive_dir = self.config.get('archive_dir') or 'uploaded'
            self._revision_preview = state_file, book_title, revisions, archive_dir, ai_usage, account_id
            return {
                "book": book_title,
                "chapters": [
                    {"number": rev.number, "title": rev.title, "filename": rev.filename,
                     "characters": len(rev.body.replace('\n', ''))}
                    for rev in revisions.values()
                ],
            }
        except (OSError, ValueError) as exc:
            return {"error": str(exc)}

    def clear_replacement_preview(self):
        self._revision_preview = None

    def start_replacement(self):
        preview, self._revision_preview = self._revision_preview, None
        if preview is None:
            return {"error": "请先选择修订稿并预览"}
        state_file, book_title, revisions, archive_dir, ai_usage, account_id = preview
        self.log(f"开始替换《{book_title}》的 {len(revisions)} 章标题与正文", "text-accent-400")
        self._update_progress(0, len(revisions))
        headless_setting = _headless_enabled(self.config)
        return replace_book(state_file, book_title, revisions, archive_dir, ai_usage,
                            log=self.log, progress=self._update_progress, account_id=account_id or None,
                            headless_publish=headless_setting)

    def start_publish(self, book_name_filter, publish_count, volume_num, account_id=None,
                      schedule_publish=False, schedule_time="10:00", no_backup=False,
                      keep_format=False):
        """通过 pywebview 的 API 线程运行共享发布流程。"""
        source_dir = self.config.get('source_dir')
        archive_root = self.config.get('archive_dir')
        try:
            if not source_dir or not archive_root:
                raise ValueError("请先设置草稿目录和归档目录")
            book_dir = os.path.join(source_dir, book_name_filter)
            if (not os.path.isdir(book_dir)
                    or os.path.dirname(os.path.realpath(book_dir)) != os.path.realpath(source_dir)):
                raise ValueError("请从草稿目录中选择一本书")
            if publish_count is not None and (type(publish_count) is not int or publish_count < 1):
                raise ValueError("发布数量必须为正整数")
            if volume_num is not None and (type(volume_num) is not int or volume_num < 1):
                raise ValueError("卷号必须为正整数")
            account = load_accounts().get(account_id) if account_id else None
            if account_id and account is None:
                raise ValueError(f"找不到账号 {account_id}")
            state_file = state_file_for(account) if account else STATE_FILE
            if not os.path.isfile(state_file):
                raise ValueError("找不到所选账号的登录凭证，请先登录")
            book_title = book_title_for(account, book_name_filter) if account else book_name_filter
            volume_dir, _ = make_volume_dir(book_name_filter, volume_num, archive_root=archive_root)

            def show_issue(message):
                if self.window:
                    self.window.create_confirmation_dialog('发布暂停', message)

            headless_setting = _headless_enabled(self.config)
            probe = probe_login_state(
                account_id or None, state_file=state_file, log=self.log,
                headless=headless_setting,
            )
            if probe.status == "expired":
                return {"error": f"登录态已过期：{state_file}。请先重新登录，本次未发布任何章节。"}
            if probe.status != "alive":
                return {"error": f"无法确认登录态是否有效（{probe.reason}），本次未发布任何章节。请检查浏览器或重新登录后再试。"}
            effective_headless = _effective_headless(headless_setting, probe.used_visible)
            done = publish_from_directory(
                state_file, book_name_filter, book_dir, volume_dir, count=publish_count,
                volume_num=volume_num, account_id=account_id, book_title=book_title,
                scheduled=schedule_publish, schedule_time=schedule_time, interactive=False,
                export_backup=not no_backup, keep_format=keep_format,
                log=self.log, progress=self._update_progress, on_issue=show_issue,
                headless_publish=effective_headless,
            )
        except Exception as exc:
            self.log(f"发文流程停止：{exc}", "text-red-500")
            return {"error": str(exc)}

        self.log_remaining_books(source_dir, highlight=book_name_filter, published={book_name_filter: done})
        return {"done": done}


if __name__ == '__main__':
    api = Api()
    
    # Path setup for PyInstaller compatibility
    if getattr(sys, 'frozen', False):
        current_dir = sys._MEIPASS
    else:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        
    html_path = 'file://' + os.path.join(current_dir, 'web', 'index.html').replace('\\', '/')
    
    window = webview.create_window(
        '时序红笺',
        html_path, 
        js_api=api,
        width=1180, 
        height=800,
        min_size=(900, 560),
        frameless=False,      # Can be True for completely custom window bar
        text_select=True
    )
    api.set_window(window)
    # Start app
    webview.start()
