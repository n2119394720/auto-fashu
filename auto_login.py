"""
auto_login.py —— 多账号密码自动登录模块
================================================
针对"只有账号(手机号/邮箱)+密码、无法扫码"的场景：
自动在番茄作家后台登录页填入手机号和密码，为每个账号保存独立的登录状态文件。

用法：
    python auto_login.py              # 对 accounts.json 里的全部账号依次执行密码自动登录
    python auto_login.py a1 a2        # 只登录指定账号
    python auto_login.py --check a1   # 只检测某个账号的现有登录态是否还有效（不执行登录）

登录流程说明（半自动设计）：
    1. 已有 state 文件且仍然有效 → 直接刷新 state 结束，全程零操作；
    2. 自动填写 手机号+密码 并提交；
    3. 若平台要求滑块/安全验证 → 暂停并提示你在浏览器窗口里手动拖一下
       （滑块无法可靠自动绕过；但登录态一旦拿到可保持数天~数周，只有过期才需要人工）；
    4. 自动登录失败/超时 → 自动降级为纯手动登录模式，保证流程永远不卡死。

安全说明：accounts.json 内含明文密码，已被 .gitignore 保护，切勿上传或分享给他人。
"""
from dataclasses import dataclass
import json
import os
import sys
import time
from urllib.parse import urlsplit
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright

ACCOUNTS_FILE = "accounts.json"
AUTHOR_URL = "https://fanqienovel.com/main/writer/?enter_from=author_zone"
LOGIN_URL = "https://fanqienovel.com/main/writer/login"

# 滑块/安全验证控件的常见特征（字节系 secsdk 验证码及通用兜底）
CAPTCHA_SELECTORS = [
    '[class*="secsdk"]',
    '[class*="captcha"]',
    '[id*="tcaptcha"]',
    '[class*="drag-btn"]',
]

# 登录失败常见提示文案
LOGIN_ERROR_KEYWORDS = ["密码错误", "密码不正确", "账号或密码", "账号不存在", "登录失败"]


def _cli_print(msg):
    """CLI 默认日志：Windows 控制台多为 GBK，直接打印 emoji 会触发 UnicodeEncodeError。
    先尝试正常打印，失败则按控制台编码替换不可编码字符。GUI 路径（log_fn 非空）不受影响。"""
    text = str(msg)
    try:
        print(text)
    except UnicodeEncodeError:
        enc = (sys.stdout.encoding or "gbk").lower()
        print(text.encode(enc, "replace").decode(enc, "replace"))


def load_accounts():
    """读取 accounts.json，返回 {id: account_dict}。"""
    if not os.path.exists(ACCOUNTS_FILE):
        return {}
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    out = {}
    for a in data.get("accounts", []):
        if a.get("id"):
            out[a["id"]] = a
    return out


def state_file_for(account):
    """该账号对应的登录状态文件（默认 state_<id>.json，可用 state_file 字段自定义）。"""
    return account.get("state_file") or f"state_{account['id']}.json"


def books_for(account):
    """该账号负责发布的书名列表（chapters/ 下的子目录名）。
    优先取 books 字段（列表，支持一个账号多本书）；兼容旧版 book 字段（单值）。"""
    books = account.get("books")
    if isinstance(books, list):
        out = [b for b in books if b]
        if out:
            return out
    if isinstance(books, str) and books.strip():
        return [books.strip()]
    single = account.get("book")
    if single:
        return [single]
    return []


def book_title_for(account, book_dir):
    """该书在番茄后台显示的书名（用于在后台匹配书籍卡片）。
    本地目录名可以和后台书名不一样：用可选的 book_titles 映射（目录名 -> 后台书名）指定，
    未配置则直接拿目录名去匹配（要求与后台书名一致或为其唯一子串）。"""
    titles = account.get("book_titles")
    if isinstance(titles, dict):
        t = titles.get(book_dir)
        if isinstance(t, str) and t.strip():
            return t.strip()
    return book_dir


class BrowserLaunchError(RuntimeError):
    """指定账号的浏览器未能启动。"""


def _launch_browser(p, account_id=None, *, headless=False):
    """按账号启动指定浏览器；默认可见（登录流程），无人值守体检/发文显式传 headless=True。

    无指定账号时沿用 Edge → Chrome → 内置 Chromium 的启动顺序。所有失败都包装为
    BrowserLaunchError，调用方据此报告“浏览器未启动”，不能当作登录态过期。
    """
    mode = "无头模式" if headless else "可见模式"
    if account_id is not None:
        if account_id in ("a1", "a2"):
            channel, name = "msedge", "Microsoft Edge"
        else:
            channel, name = "chrome", "Google Chrome"
        try:
            return p.chromium.launch(headless=bool(headless), channel=channel)
        except Exception as exc:
            raise BrowserLaunchError(
                f"账号 [{account_id}] 无法启动 {name}（{mode}），请确认浏览器已安装且可以正常打开。"
            ) from exc

    last_error = None
    for channel in ("msedge", "chrome"):
        try:
            return p.chromium.launch(headless=bool(headless), channel=channel)
        except Exception as exc:
            last_error = exc
            continue
    try:
        return p.chromium.launch(headless=bool(headless))
    except Exception as exc:
        raise BrowserLaunchError(
            f"账号 [默认] 无法启动 Microsoft Edge / Google Chrome / 内置 Chromium（{mode}），"
            "请确认浏览器已安装且可以正常打开。"
        ) from exc


def _check_state_alive(context, page):
    """旧版快速检查（仅供旧登录流程兼容）。新代码请用三态 probe_login_state。"""
    try:
        page.goto(AUTHOR_URL, timeout=60000)
        page.wait_for_timeout(4000)
    except Exception:
        pass
    if "/login" in (page.url or ""):
        return False
    try:
        page.wait_for_timeout(2000)
        return "/login" not in (page.url or "")
    except Exception:
        return False


@dataclass(frozen=True)
class LoginStateProbe:
    """登录态三态结果：alive / expired / unknown。

    used_visible 表示有效性由可见浏览器最终确认，后续发文应切到可见模式排查。
    code 为稳定分类：alive / expired / captcha / navigation_error / non_author /
    unreadable_url / visible_launch_failed / launch_failed 等。
    """
    status: str
    reason: str
    used_visible: bool = False
    code: str = ""


def _probe_once(state_file, account_id=None, *, headless=True, log=print):
    """在独立浏览器里探测一次登录态并总是关闭；绝不自动执行登录。"""
    with sync_playwright() as p:
        browser = None
        context = None
        try:
            browser = _launch_browser(p, account_id, headless=headless)
            context = browser.new_context(storage_state=state_file)
            page = context.new_page()
            try:
                page.goto(AUTHOR_URL, timeout=60000)
                page.wait_for_timeout(4000)
            except PlaywrightTimeout:
                return "unknown", "作家后台加载超时", "navigation_error"
            except Exception as exc:
                return "unknown", f"作家后台加载异常（{type(exc).__name__}）", "navigation_error"

            def inspect_page():
                # 无头/可见都只认公开的登录页跳转作为失效证据，不把缺少登录控件当作已失效。
                try:
                    url = page.url
                except Exception:
                    return "unknown", "无法读取当前页面地址", "unreadable_url"
                if not isinstance(url, str) or not url.strip():
                    return "unknown", "当前页面地址为空，无法确认", "unreadable_url"
                try:
                    parsed = urlsplit(url)
                except ValueError:
                    return "unknown", "当前页面地址无法解析", "unreadable_url"
                if parsed.scheme not in ("http", "https") or parsed.hostname not in (
                        "fanqienovel.com", "www.fanqienovel.com"):
                    return "unknown", "当前页面不是番茄作家后台（可能被跳转）", "non_author"
                if parsed.path.rstrip("/").endswith("/login") or "/login/" in parsed.path:
                    return "expired", "平台将页面明确重定向到登录页", "expired"
                try:
                    captcha = _captcha_visible(page)
                except Exception:
                    captcha = None
                if captcha is True:
                    return "unknown", "页面出现验证码/安全验证，本模式无法代表真实登录态", "captcha"
                if captcha is not False:
                    return "unknown", "无法确认页面是否有验证码", "captcha"
                return None

            verdict = inspect_page()
            if verdict:
                return verdict
            try:
                page.wait_for_timeout(2000)
            except Exception as exc:
                return "unknown", f"二次读取页面超时/异常（{type(exc).__name__}）", "navigation_error"
            verdict = inspect_page()
            if verdict:
                return verdict

            try:
                context.storage_state(path=state_file)
            except Exception as exc:
                # 页面仍可用，原存储不会被破坏；发文可继续用原登录态。
                log(f"[登录体检] 登录态有效，但刷新凭证文件失败（{type(exc).__name__}），将沿用原文件")
            return "alive", "已进入作家后台，未发现登录跳转或验证码", "alive"
        except BrowserLaunchError:
            raise
        except Exception as exc:
            return "unknown", f"登录态体检异常（{type(exc).__name__}）", "probe_error"
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass


def probe_login_state(account_id=None, *, state_file=None, log=print, headless=True):
    """三态登录体检：先无头；非 alive 时用新的可见浏览器有界复核一次。

    只有最终可见页面明确跳到 /login 才返回 expired。无头启动失败、验证码、
    未知页面或可见复核技术失败均返回 unknown，不混报为过期，不自动重试/登录。
    """
    if not state_file:
        if account_id is None:
            state_file = "state.json"
        else:
            state_file = state_file_for(load_accounts()[account_id])
    tag = f"[{account_id or '默认'}]"
    mode = "无头" if headless else "可见"
    code = ""

    try:
        status, reason, code = _probe_once(state_file, account_id, headless=headless, log=log)
    except BrowserLaunchError as exc:
        if not headless:
            log(f"{tag} ⚠️ 可见浏览器未能启动：{exc}")
            return LoginStateProbe("unknown", str(exc), used_visible=False,
                                   code="visible_launch_failed")
        status, reason, code = "unknown", str(exc), "launch_failed"

    if status == "alive":
        if headless:
            log(f"{tag} ✅ {mode}体检确认登录态有效")
        return LoginStateProbe("alive", reason, used_visible=not headless, code=code)

    if not headless:
        # 已经是可见体检：不再启动第二个可见窗口。保留原三态结论，只有 expired 明确判失效。
        return LoginStateProbe(status, reason, used_visible=True, code=code or status)

    if code == "launch_failed":
        log(f"{tag} ⚠️ 无头浏览器未能启动：{reason}")
    else:
        log(f"{tag} ⚠️ {mode}体检未确认登录态有效（{reason}），自动打开可见浏览器复核一次…")

    try:
        visible_status, visible_reason, visible_code = _probe_once(
            state_file, account_id, headless=False, log=log)
    except BrowserLaunchError as exc:
        if code == "launch_failed":
            return LoginStateProbe(
                "unknown",
                f"无头浏览器未能启动（{reason}）；可见浏览器也未能启动（{exc}）",
                used_visible=False, code="launch_failed")
        log(f"{tag} ⚠️ 可见浏览器复核未能启动：{exc}")
        return LoginStateProbe(
            "unknown",
            f"{mode}体检未确认（{reason}）；可见浏览器复核未能启动（{exc}）",
            used_visible=False, code="visible_launch_failed")

    if visible_status == "alive":
        log(f"{tag} ✅ 可见浏览器复核确认登录态有效，后续发文将使用可见模式")
        return LoginStateProbe("alive", visible_reason, used_visible=True, code=visible_code)
    if visible_status == "expired":
        log(f"{tag} ❌ 可见浏览器复核明确跳到登录页：登录态已失效，请重新登录")
        return LoginStateProbe("expired", visible_reason, used_visible=True, code="expired")
    log(f"{tag} ⚠️ 可见浏览器复核仍无法确认（{visible_reason}）；未确认登录态失效，本次不发布")
    return LoginStateProbe(
        "unknown",
        f"{mode}体检未确认（{reason}）；可见复核未确认（{visible_reason}）",
        used_visible=True, code=visible_code or "unknown")


def _switch_to_password_mode(page):
    """点击“密码登录”，从默认的短信验证码模式切到密码模式。"""
    try:
        pw_btn = page.get_by_text("密码登录", exact=False).first
        if pw_btn.is_visible(timeout=5000):
            pw_btn.click(force=True)
            page.wait_for_timeout(800)
            return True
    except Exception:
        pass
    return False


def _fill_credentials(page, username, password):
    """填入手机号/邮箱与密码；页面上没有密码框时返回 False。"""
    pwd_input = page.locator('input[type="password"]').first
    if not pwd_input.is_visible(timeout=5000):
        return False
    user_input = page.locator('input[name="username"]').first
    if not user_input.is_visible():
        user_input = page.locator('input[placeholder*="手机号"], input[placeholder*="邮箱"]').first
    user_input.fill(username)
    pwd_input.fill(password)
    return True


def _click_submit(page):
    """点击登录提交按钮。"""
    for name in ["登录/注册", "登录"]:
        try:
            btn = page.get_by_role("button", name=name, exact=True).first
            if btn.is_visible(timeout=800):
                btn.click(force=True)
                return True
        except Exception:
            continue
    try:
        page.locator('input[type="password"]').first.press("Enter")
        return True
    except Exception:
        return False


def _captcha_visible(page):
    """保守判断验证码是否可见；任何一档读不清都返回 None，不当作“没有验证码”。"""
    for sel in CAPTCHA_SELECTORS:
        try:
            if page.locator(sel).first.is_visible(timeout=200):
                return True
        except Exception:
            # 第一档不存在与“检查本身失败”要分开；后一种不能静默当作 False。
            return None
    return False


def _login_error_visible(page):
    for kw in LOGIN_ERROR_KEYWORDS:
        try:
            if page.get_by_text(kw, exact=False).first.is_visible(timeout=200):
                return kw
        except Exception:
            continue
    return None


def _finish_with_manual_login(context, page, sf, tag, on_wait, log_fn):
    """兜底：完全交给用户手动登录，确认进入作家后台后保存状态。"""
    if on_wait is not None:
        if not on_wait():
            return False
    else:
        try:
            input(f"{tag} 登录完成后，请回到这里按回车键保存 >>> ")
        except (EOFError, KeyboardInterrupt):
            return False
    for _ in range(60):
        url = page.url or ""
        if "/main/writer" in url and "/login" not in url:
            context.storage_state(path=sf)
            log_fn(f"{tag} ✅ 手动登录完成，凭证已保存到 {sf}")
            return True
        page.wait_for_timeout(1000)
    log_fn(f"{tag} ❌ 未能确认进入作家后台，本次未保存登录态")
    return False


def password_login(account, on_wait=None, log_fn=None):
    """
    为单个账号执行（密码）自动登录。

    account : accounts.json 中的条目（需要 id / username / password）
    on_wait : 需要用户介入时的回调 () -> bool；GUI 传弹窗回调，CLI 传 None 使用 input()
    log_fn  : 日志函数 (msg) -> None；默认 print

    返回 True 表示登录态保存成功。
    """
    log = log_fn or _cli_print
    acct_id = account["id"]
    sf = state_file_for(account)
    tag = f"[{acct_id}]"

    with sync_playwright() as p:
        browser = _launch_browser(p, acct_id)
        try:
            context = browser.new_context(
                storage_state=sf if os.path.exists(sf) else None
            )
            page = context.new_page()

            # 1) 优先验证已有登录态
            if os.path.exists(sf):
                log(f"{tag} 发现已有登录态 {sf}，先验证是否仍有效...")
                if _check_state_alive(context, page):
                    context.storage_state(path=sf)
                    log(f"{tag} ✅ 登录态仍有效，{sf} 已刷新，无需重新登录")
                    return True
                log(f"{tag} 登录态已过期，需要重新登录")

            # 2) 密码自动登录
            try:
                page.goto(LOGIN_URL, timeout=60000)
            except Exception:
                pass
            page.wait_for_timeout(2500)

            if _switch_to_password_mode(page):
                log(f"{tag} 已切换到密码登录模式")
            else:
                log(f"{tag} ⚠️ 登录页未找到“密码登录”入口（页面可能改版）")

            if not _fill_credentials(page, account.get("username", ""), account.get("password", "")):
                log(f"{tag} ⚠️ 页面上没有密码输入框，降级为手动登录模式")
                return _finish_with_manual_login(context, page, sf, tag, on_wait, log)

            _click_submit(page)
            log(f"{tag} 已提交账号密码，等待登录结果...")

            # 3) 结果等待循环：成功 / 密码错误 / 滑块验证 / 超时
            deadline = time.time() + 180
            prompted = False
            while time.time() < deadline:
                url = page.url or ""
                if "/main/writer" in url and "/login" not in url:
                    page.wait_for_timeout(2000)
                    if "/login" not in (page.url or ""):
                        context.storage_state(path=sf)
                        log(f"{tag} ✅ 登录成功，凭证已保存到 {sf}")
                        return True

                err = _login_error_visible(page)
                if err:
                    log(f"{tag} ❌ 登录失败，页面提示：{err}（请检查 accounts.json 中的账号密码）")
                    return False

                if _captcha_visible(page) and not prompted:
                    prompted = True
                    log(f"{tag} 👉 检测到滑块/安全验证，请在浏览器窗口中手动完成拖动...")
                    if on_wait is not None:
                        if not on_wait():
                            return False
                    else:
                        try:
                            input(f"{tag} 请在浏览器窗口完成验证后，回到这里按回车继续 >>> ")
                        except (EOFError, KeyboardInterrupt):
                            return False

                page.wait_for_timeout(1000)

            # 4) 超时 → 降级手动登录
            log(f"{tag} ⚠️ 自动登录超时，降级为手动登录：请在浏览器窗口中完成登录（任意方式）")
            return _finish_with_manual_login(context, page, sf, tag, on_wait, log)
        finally:
            browser.close()


def check_state_only(account, log_fn=None):
    """只检测账号现有登录态是否有效（不执行登录流程）。返回 bool。"""
    log = log_fn or _cli_print
    acct_id = account["id"]
    sf = state_file_for(account)
    tag = f"[{acct_id}]"
    if not os.path.exists(sf):
        log(f"{tag} 没有 {sf}，尚未登录")
        return False
    with sync_playwright() as p:
        browser = _launch_browser(p, acct_id)
        try:
            ctx = browser.new_context(storage_state=sf)
            pg = ctx.new_page()
            alive = _check_state_alive(ctx, pg)
            if alive:
                ctx.storage_state(path=sf)
            log(f"{tag} {'✅ 登录态有效' if alive else '❌ 登录态已过期，请重新登录（python auto_login.py %s）' % acct_id}")
            return alive
        finally:
            browser.close()


if __name__ == "__main__":
    accounts = load_accounts()
    if not accounts:
        print(f"未找到 {ACCOUNTS_FILE} 或其中没有任何账号。请先创建，示例内容：")
        print('{\n  "accounts": [\n    {"id": "a1", "username": "手机号", "password": "密码", "book": "书名"}\n  ]\n}')
        sys.exit(1)

    # --check 位置不限：`python auto_login.py --check a8` 与 `a8 --check` 等价
    raw = list(sys.argv[1:])
    check_mode = "--check" in raw
    if check_mode:
        raw.remove("--check")
    ids = raw
    if not ids:
        ids = list(accounts.keys())
    unknown = [i for i in ids if i not in accounts]
    if unknown:
        print(f"未知账号: {unknown}")
        print(f"可用账号: {list(accounts.keys())}")
        sys.exit(1)

    for tid in ids:
        try:
            if check_mode:
                check_state_only(accounts[tid])
            else:
                print(f"\n===== 开始密码自动登录：{tid} =====")
                password_login(accounts[tid])
        except BrowserLaunchError as exc:
            print(f"  [浏览器启动失败] {exc}")
