import argparse
import datetime
import glob
import os
import re
import shutil
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from playwright.sync_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

from auto_login import BrowserLaunchError, _launch_browser, probe_login_state
from progress_lib import CHAPTER_TAG, MARKER, cn_to_int, read_text_lenient

_FILENAME_HEADING = re.compile(CHAPTER_TAG)

STATE_FILE = "state.json"
ACCOUNTS_FILE = "accounts.json"
CHAPTERS_DIR = "chapters"
UPLOADED_DIR = "uploaded"

# 番茄作家书籍管理首页
BOOK_MANAGE_URL = "https://fanqienovel.com/main/writer/book-manage"


def _filename_heading(file_path):
    raw_title = Path(file_path).stem
    return raw_title, _FILENAME_HEADING.search(raw_title), re.match(r"^\s*([0-9]+)", raw_title)


def chapter_sort_key(file_path):
    """按文件名或正文首行的章号自然排序。"""
    raw_title, heading, prefix = _filename_heading(file_path)
    match = heading or prefix
    if not match:
        try:
            match = MARKER.match(read_text_lenient(file_path, first_line=True))
        except OSError:
            match = None
    number = cn_to_int(match[1]) if match else None
    return (not number, number or 0, raw_title.casefold())


def _read_draft(file_path):
    raw_title, heading, prefix = _filename_heading(file_path)
    text = read_text_lenient(file_path, strict=True)
    first, _, rest = text.partition("\n")
    first_heading = MARKER.match(first)
    match = heading or prefix or first_heading
    number = cn_to_int(match[1]) if match else None
    if not number:
        raise ValueError("无法识别有效章号")
    if first_heading and number != cn_to_int(first_heading[1]):
        raise ValueError("文件名与正文首行的章号不一致")
    title = raw_title[heading.end():].strip(" \t_：:、") if heading else ""
    if not title and first_heading:
        title = first[first_heading.end():].strip(" \t_：:、")
    if not title and not heading:
        title = re.sub(r"^\s*[0-9]+[\s_]*", "", raw_title).strip()
    body = rest if first_heading else text
    if not body.strip():
        raise ValueError("章节正文为空")
    return number, title or f"第{number}章", body


def _archive_chapter(file_path, archive_dir):
    """归档同名文件时比对内容，避免覆盖既有备份或移动掉唯一原稿。"""
    src = Path(file_path)
    dest = Path(archive_dir) / src.name
    if src.resolve() == dest.resolve():
        raise ValueError("归档目录与原稿目录重合")
    try:
        target = dest.open("xb")
    except FileExistsError:
        if not dest.is_file() or src.read_bytes() != dest.read_bytes():
            raise FileExistsError(f"归档中已有不同内容的同名文件：{dest}") from None
    else:
        try:
            with target, src.open("rb") as source:
                shutil.copyfileobj(source, target)
        except OSError:
            dest.unlink(missing_ok=True)
            raise
    src.unlink()
    return dest


# 成功提示的容器：Arco/Byte 的 message 组件与 role=alert；另外放宽到 message/notice/toast
# 类名族——命中与否由 _PUBLISH_SUCCESS 的整句锚定正则把关（容器误匹配但文字不对时会被 filter 排除）。
_PUBLISH_NOTICE = (
    '.arco-message-content:visible, .byte-message-content:visible, [role="alert"]:visible, '
    '[class*="message"]:visible, [class*="notice"]:visible, [class*="toast"]:visible'
)
# 提交后平台实际弹出的提示是"已提交，预计1小时内完成审核"（顶部居中白卡+绿勾），
# 旧文案只覆盖"发布成功/提交成功"等字样，成功也会被判成"未收到提示"。
_PUBLISH_SUCCESS = re.compile(
    r"^\s*(?:章节)?(?:发布成功|定时发布成功|提交成功|提交审核成功|已提交审核"
    r"|已提交(?:，预计\d+小时内完成审核)?[！!。]?)\s*$"
)


def _find_chapter_row(page, chapter_num, log=None):
    """只在当前页查找第 chapter_num 章的现有提交记录（草稿接管/绝不覆盖的前提）。

    章节管理页默认最新在前（降序）：顺序发书时待发的下一章号是"后台尚未出现过"
    的最大章号，若已存在（草稿/已提交）只可能落在当前页；当前页没有即直接走
    【新建章节】，不再向后翻页。同章号出现多条候选行仍按完整性故障报错。"""
    heading = re.compile(rf"^第\s*0*{chapter_num}\s*章")
    rows = page.locator('tr:visible:has(td), .chapter-item:visible')
    matches = rows.filter(has=page.locator('td:first-child, .chapter-title').filter(has_text=heading))
    match_count = matches.count()
    if match_count > 1:
        raise RuntimeError(f"后台出现多个第{chapter_num}章候选行，请人工核对")
    if match_count == 1:
        return matches.first
    if log:
        log(f"    [去重] 当前页无第{chapter_num}章候选，直接新建")
    return None


class PublishSubmissionUncertain(RuntimeError):
    """确认发布按钮的点击已发起或可能已到达平台，但没有确定回执。

    这类异常禁止任何自动重试、章节归档或成功计数；只能由人工回到后台核实。
    """


def _confirm_publish(page, button, before_click=None):
    """只有收到本次点击之后新出现的成功提示才返回。

    before_click 在即将调用 button.click 时同步触发，供调用方立即标记“可能已提交”，
    即使点击调用自身抛错或后续任何异常，也绝不能进入自动重试。
    点击前的旧提示/旧状态检查失败不触发该标记，且不会转换成可重试故障。
    """
    success = page.locator(_PUBLISH_NOTICE).filter(has_text=_PUBLISH_SUCCESS).first
    try:
        success.wait_for(state="hidden", timeout=5000)
    except Exception as exc:
        raise RuntimeError(
            "页面仍有旧的发布成功提示或无法读取旧提示，尚未点击确认提交；"
            "本章暂停、未提交、未归档，请人工核对页面后再运行"
        ) from exc

    if before_click is not None:
        before_click()
    try:
        button.click(timeout=8000)
    except Exception as exc:
        raise PublishSubmissionUncertain(
            "点击【确认发布】时发生异常，平台可能已经收到提交请求；"
            "已停止本书且绝不会自动重发，请在作家后台人工核实本章真实状态"
        ) from exc

    try:
        success.wait_for(state="visible", timeout=15000)
    except Exception as exc:
        raise PublishSubmissionUncertain(
            "已点击【确认发布】，但等待平台明确回执超时或异常；平台可能已受理，"
            "已停止本书且绝不会自动重发或归档，请在作家后台人工核实本章真实状态"
        ) from exc


def _submission_failure_summary(submission):
    """确认提交阶段（started）之后异常时的分档文案；三档都绝不自动重发。

    入参 submission 是 publish_book 里按章维护的 {"started","clicked","confirmed"} 状态，
    只能单调推进（started→clicked→confirmed）。本函数按当前回执确定度分三档：
      confirmed > 平台已明确确认本次提交，归档/收尾才异常 → 绝不重发、不计成功、请补归档
      clicked   > 已点击确认发布但回执未知 → 平台可能已受理，立即人工核实
      （其余）  > 确认阶段异常、可能尚未点击 → 防重复提交，停止本书
    """
    if submission["confirmed"]:
        return ("平台已明确确认本次提交，但成功后的归档/收尾异常；本章绝不重发，"
                "本次不计成功、未归档，请人工核对后补归档")
    if submission["clicked"]:
        return ("已发起【确认发布】按钮点击但回执未知，平台可能已受理；本章绝不自动重发、"
                "未归档、不计成功，请立即到作家后台人工核实是否已发布/已定时")
    return ("确认发布阶段发生异常，可能尚未点击或提交请求未发出；为防重复提交，"
            "已停止本书不自动重试，本章未归档、不计成功，请人工核对页面")


# 瞬时故障特征：以下情况“过几秒重跑即可安全恢复”——重跑时后台会先核对章节状态
# （已有提交记录 → 直接归档；已存草稿 → 接管草稿重新提交），不会重复发布。
# 完整性故障（多个候选行、翻页异常、内容核对不符、归档冲突等）一律不重试，需人工处理。
# 注意：不包含任何“确认发布点击之后”的提示，提交后的未知状态由局部 submit_started 阻断。
_TRANSIENT_HINTS = (
    "章节管理表格加载超时",
    "无法定位唯一的发布确认按钮",
    "已请求保存草稿",
    "章节管理入口重新点击失败",
    "无法定位唯一的【新建章节】入口",
    "Cannot navigate",  # 跳转失败（如平台链接畸形）→ 5 秒后整章重跑
    # 定时发布在【确认发布】之前设置/核对失败：尚未点击提交，重跑整章安全（不会自动重发）。
    # 给一次安全重试，避免一章的定时设置抖动就停住整本书（用户投诉的“卡住”）。
    "定时发布设置未通过验证",
    "无法确认定时发布已关闭",
)


def _is_transient_failure(exc):
    """仅按异常特征判断确认提交前是否可重试；调用方必须另查提交阶段标记。"""
    if isinstance(exc, PublishSubmissionUncertain):
        return False
    if isinstance(exc, PlaywrightTimeout):
        return True
    return any(hint in str(exc) for hint in _TRANSIENT_HINTS)


def scan_chapter_books():
    """扫描 chapters/ 子目录，返回 (根目录散落文件列表, [(书名, 子路径, 已排序txt列表)])。"""
    root_txt_files = glob.glob(os.path.join(CHAPTERS_DIR, "*.txt"))
    book_dirs = []
    if os.path.isdir(CHAPTERS_DIR):
        for name in sorted(os.listdir(CHAPTERS_DIR)):
            if name.startswith("."):
                continue  # 跳过 .work 等隐藏工作目录
            sub_path = os.path.join(CHAPTERS_DIR, name)
            if os.path.isdir(sub_path):
                txts = sorted(glob.glob(os.path.join(sub_path, "*.txt")), key=chapter_sort_key)
                if txts:
                    book_dirs.append((name, sub_path, txts))
    return root_txt_files, book_dirs


def _volume_name(number):
    if not number:
        return None
    digits = "一二三四五六七八九十"
    return f"第{digits[number - 1] if 1 <= number <= 10 else number}卷"


def make_volume_dir(book_name, volume_num, archive_root=UPLOADED_DIR):
    """计算归档目录并创建；返回 (volume_dir, volume_name 或 None)。"""
    if not book_name or book_name.startswith(".") or Path(book_name).name != book_name:
        raise ValueError("书名必须是草稿根目录下的一个子目录名")
    volume_name = _volume_name(volume_num)
    volume_dir = os.path.join(archive_root, book_name, volume_name) if volume_name \
        else os.path.join(archive_root, book_name)
    os.makedirs(volume_dir, exist_ok=True)
    return volume_dir, volume_name


# 定时发布：只在“确认发布”点击之前执行。短超时 + 总预算 + 最多 3 次有界尝试，
# 每次重新定位控件、重新计算“明天”，最终必须双读开关和字段都一致才返回 True。
_SCHEDULE_MAX_ATTEMPTS = 3
_SCHEDULE_BUDGET_SECONDS = 20.0
_SCHEDULE_LOCATE_TIMEOUT_MS = 1500
_SCHEDULE_WRITE_TIMEOUT_MS = 1800
_SCHEDULE_POLL_INTERVAL_SECONDS = 0.12
_SCHEDULE_STABLE_GAP_SECONDS = 0.2
_SCHEDULE_NATIVE_VALUE_JS = """(el, value) => {
    el.focus();
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(el, value); else el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
}"""


def _schedule_timeout(deadline, preferred_ms):
    """给单次 Playwright 操作分配不超过本次总预算的毫秒超时。"""
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms < 100:
        raise RuntimeError("定时发布时间设置超出等待预算")
    return min(preferred_ms, remaining_ms)


def _schedule_normalize_date(raw):
    match = re.fullmatch(r"\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*", str(raw))
    if not match:
        return None
    try:
        return datetime.date(int(match[1]), int(match[2]), int(match[3])).isoformat()
    except ValueError:
        return None


def _schedule_normalize_time(raw, allow_empty_seconds=True):
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*", str(raw))
    if not match or not allow_empty_seconds:
        return None
    hour, minute, second = int(match[1]), int(match[2]), match[3]
    if hour > 23 or minute > 59 or (second is not None and int(second) != 0):
        return None
    return f"{hour:02d}:{minute:02d}"


def _schedule_value_matches(raw, expected, kind, allow_empty_seconds=True):
    """按真实回读值判断，不把空值、占位符、错误日期或只填了一半当成成功。"""
    if not isinstance(raw, str) or not raw.strip():
        return False
    if kind == "date":
        return _schedule_normalize_date(raw) == expected
    if kind == "time":
        return _schedule_normalize_time(raw, allow_empty_seconds) == expected
    if kind == "combined":
        # 日期与时间同框：2026-12-20 10:00 / 2026-12-20T10:00:00。
        expected_date, expected_time = expected
        text = raw.strip()
        for split in (text.find(" "), text.find("T"), text.find("t")):
            if split <= 0:
                continue
            date_part, time_part = text[:split], text[split + 1:].strip()
            if (_schedule_normalize_date(date_part) == expected_date
                    and _schedule_normalize_time(time_part, allow_empty_seconds) == expected_time):
                return True
        return False
    return False


def _schedule_is_visible(locator):
    try:
        return locator.count() > 0 and bool(locator.is_visible())
    except PlaywrightError:
        return False


def _locate_schedule_switch(scope):
    """唯一定位定时开关：优先 role=switch，兼容原生 checkbox；无控件返回 None。

    返回多个候选时抛错，绝不随意挑第一个；调用方仅在确实无控件且 enable=False
    时才允许按立即发布继续。
    """
    anchor = scope.get_by_text("定时发布", exact=True)
    container = anchor.locator("xpath=ancestor::*[position()<=4]")
    for locator in (container.get_by_role("switch"), container.locator('input[type="checkbox"]')):
        count = locator.count()
        if count > 1:
            raise RuntimeError(f"定时开关候选不唯一（找到 {count} 个）")
        if count == 1:
            switch = locator.first
            if not switch.is_visible():
                raise RuntimeError("定时开关控件不可见")
            return switch
    return None


def _read_schedule_switch(switch, deadline):
    """实读开关：aria-checked 缺失/非法时改读 checked，读不到返回 None（不等于关闭）。"""
    try:
        aria = switch.get_attribute(
            "aria-checked", timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        if isinstance(aria, str) and aria.strip().lower() in {"true", "false"}:
            return aria.strip().lower() == "true"
    except PlaywrightError:
        pass
    try:
        checked = switch.evaluate(
            "el => typeof el.checked === 'boolean' ? el.checked : null",
            timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        if isinstance(checked, bool):
            return checked
    except PlaywrightError:
        pass
    try:
        checked = switch.is_checked(
            timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        if isinstance(checked, bool):
            return checked
    except PlaywrightError:
        pass
    return None


def _wait_schedule_switch(switch, expected, deadline):
    """点击后有限轮询实读，允许前端受控组件在一个渲染周期内更新。"""
    for poll in range(4):
        if _read_schedule_switch(switch, deadline) is expected:
            return True
        if poll < 3:
            time.sleep(_SCHEDULE_POLL_INTERVAL_SECONDS)
    return False


def _locate_schedule_fields(scope, deadline):
    """返回 (kind, fields)。合并日期时间优先，否则需要独立的日期和时刻。"""
    combined = scope.locator(
        'input[placeholder*="日期时间"]:visible, input[type="datetime-local"]:visible').first
    date_field = scope.locator(
        'input[placeholder*="日期"]:not([placeholder*="日期时间"]):visible, input[type="date"]:visible').first
    time_field = scope.locator(
        'input[placeholder*="时间"]:not([placeholder*="日期时间"]):visible, input[type="time"]:visible').first
    while True:
        if _schedule_is_visible(combined):
            return "combined", [combined]
        if _schedule_is_visible(date_field) and _schedule_is_visible(time_field):
            return "separate", [date_field, time_field]
        if time.monotonic() >= deadline:
            raise RuntimeError("未找到可见且完整的日期、时间输入框")
        time.sleep(_SCHEDULE_POLL_INTERVAL_SECONDS)


def _commit_schedule_field(field, deadline):
    """尝试用 Enter / Tab / blur 让日期时间控件提交并收起浮层。"""
    for key in ("Enter", "Tab"):
        try:
            field.press(key, timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        except PlaywrightError:
            pass
    try:
        field.evaluate("el => { if (typeof el.blur === 'function') el.blur(); }",
                       timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
    except PlaywrightError:
        pass


def _read_schedule_field(field, deadline):
    return field.input_value(timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))


def _write_schedule_field(field, value, kind, expected, deadline):
    """填写一个字段并尝试提交；fill 无效时用原生 setter + input/change 有限补偿。"""
    fill_error = None
    try:
        field.fill(value, timeout=_schedule_timeout(deadline, _SCHEDULE_WRITE_TIMEOUT_MS))
    except Exception as exc:
        fill_error = exc
    _commit_schedule_field(field, deadline)
    try:
        fill_matches = _schedule_value_matches(_read_schedule_field(field, deadline), expected, kind)
    except Exception:
        fill_matches = False
    if fill_matches:
        return

    # 部分日期组件不响应 fill 或格式化回显不同：仅在本轮做一次原生 value 注入，
    # 最终仍以真实 input_value 双读为准，注入本身从不视为成功。
    try:
        field.focus(timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        field.evaluate(_SCHEDULE_NATIVE_VALUE_JS, value,
                       timeout=_schedule_timeout(deadline, _SCHEDULE_WRITE_TIMEOUT_MS))
        _commit_schedule_field(field, deadline)
    except Exception as exc:
        if fill_error is not None:
            raise RuntimeError("无法写入定时日期/时间输入框") from fill_error
        raise RuntimeError("原生输入补偿未能提交日期/时间") from exc


def _pick_schedule_date(date_field, target_date, deadline):
    """部分只读/自定义日期框不响应键入：打开日期浮层点选目标日期并实读确认。"""
    try:
        date_field.click(timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        page = date_field.page
        cell = page.locator(
            f"td[title='{target_date}'], .arco-picker-cell[title='{target_date}'], "
            f"[data-date='{target_date}']").first
        cell.wait_for(state="visible", timeout=_schedule_timeout(deadline, _SCHEDULE_LOCATE_TIMEOUT_MS))
        cell.click(timeout=_schedule_timeout(deadline, _SCHEDULE_WRITE_TIMEOUT_MS))
        _commit_schedule_field(date_field, deadline)
        return _schedule_value_matches(_read_schedule_field(date_field, deadline), target_date, "date")
    except Exception:
        return False


def _schedule_snapshot_matches(switch, kind, fields, enable, expected, deadline):
    """读取一次开关 + 全部时间字段，任一异常/未知都视为未通过。"""
    try:
        if _read_schedule_switch(switch, deadline) is not enable:
            return False
        if not enable:
            return True
        values = [_read_schedule_field(field, deadline) for field in fields]
    except Exception:
        return False
    if kind == "combined":
        return _schedule_value_matches(values[0], expected, "combined")
    expected_date, expected_time = expected
    return (_schedule_value_matches(values[0], expected_date, "date")
            and _schedule_value_matches(values[1], expected_time, "time"))


def _stable_schedule_snapshot(switch, kind, fields, enable, expected, deadline):
    """同一轮填写后间隔双读；失焦、重渲染或回读异常导致任一不一致都不算成功。"""
    if not _schedule_snapshot_matches(switch, kind, fields, enable, expected, deadline):
        return False
    time.sleep(_SCHEDULE_STABLE_GAP_SECONDS)
    return _schedule_snapshot_matches(switch, kind, fields, enable, expected, deadline)


def _try_configure_schedule(scope, time_str, enable, log, deadline):
    """一轮设置：定位开关→实读状态→必要时点击并回读→填写并稳定双读。"""
    target_date = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    switch = _locate_schedule_switch(scope)
    if switch is None:
        if enable:
            raise RuntimeError("无法找到唯一的定时开关")
        log("[定时发布] 未找到定时控件，按立即发布处理")
        return target_date

    state = _read_schedule_switch(switch, deadline)
    if state is None:
        raise RuntimeError("无法读取定时开关的 aria-checked / checked 状态")
    if state is not enable:
        switch.click(timeout=_schedule_timeout(deadline, _SCHEDULE_WRITE_TIMEOUT_MS))
        if not _wait_schedule_switch(switch, enable, deadline):
            raise RuntimeError(f"点击后回读定时开关不是 {'开启' if enable else '关闭'}")

    if not enable:
        # 不用单次旧属性判断关闭：间隔双读 aria-checked/checked 必须稳定为 false。
        if not _stable_schedule_snapshot(switch, "separate", [], False, (target_date, time_str), deadline):
            raise RuntimeError("无法稳定确认定时开关已关闭")
        return target_date

    # 开关开启可能触发异步渲染；给字段一个受总预算约束的出现窗口。
    kind, fields = _locate_schedule_fields(scope, deadline)
    expected = (target_date, time_str)
    last_problem = None
    # 日期控件提交时可能清空时刻，或失焦重渲染丢值：同一轮最多重新填写一次，
    # 填完后必须开关+字段一起稳定双读通过。仍失败则交给外层重新定位、有限重试。
    for repair in range(2):
        try:
            if kind == "combined":
                _write_schedule_field(fields[0], f"{target_date} {time_str}", "combined", expected, deadline)
            else:
                # 先日期后时刻（有些 picker 选定日期会清空/覆盖时刻），最后重新写时刻。
                try:
                    _write_schedule_field(fields[0], target_date, "date", target_date, deadline)
                except Exception:
                    # 键入失败/日期框只读时才用浮层点选；点选后仍由下面的稳定双读裁决。
                    if not _pick_schedule_date(fields[0], target_date, deadline):
                        raise
                _write_schedule_field(fields[1], time_str, "time", time_str, deadline)
            if _stable_schedule_snapshot(switch, kind, fields, True, expected, deadline):
                return target_date
            try:
                raw = [_read_schedule_field(field, deadline) for field in fields]
                last_problem = f"实读值 {raw!r} 与目标不一致"
            except Exception as exc:
                last_problem = f"回读异常（{type(exc).__name__}）"
            # 日期 picker 可能在填写时刻前异步清空时刻：本轮只对丢失的字段/整套做一次重填。
            if repair == 0:
                if kind == "separate":
                    try:
                        date_ok = _schedule_value_matches(
                            _read_schedule_field(fields[0], deadline), target_date, "date")
                    except Exception:
                        date_ok = False
                    if date_ok:
                        # 最终重填时刻，再进入稳定双读。
                        _write_schedule_field(fields[1], time_str, "time", time_str, deadline)
                        if _stable_schedule_snapshot(switch, kind, fields, True, expected, deadline):
                            return target_date
        except Exception as exc:
            last_problem = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    raise RuntimeError(last_problem or "定时发布时间或开关未通过稳定双读")


def _apply_scheduled_publish(page, time_str="10:00", log=print, enable=True):
    """设置或清除平台侧【定时发布】，只在确认提交前调用。

    enable=True ：打开定时开关，逐章实读明天的 time_str（HH:MM），失焦/重渲染后
                  重新定位，有限重试，最终开关与日期/时间同时稳定双读通过才算成功；
    enable=False：有开关时必须实读关闭；只有确实没有任何定时控件才按立即发布继续。
    返回 False 时调用方必须暂停本章，此时尚未点击【确认发布】。
    """
    match = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", str(time_str or ""))
    if not match:
        log(f"[定时发布] 无效的时间 {time_str}，请使用 HH:MM")
        return False
    time_str = f"{int(match[1]):02d}:{match[2]}"
    deadline = time.monotonic() + _SCHEDULE_BUDGET_SECONDS
    last_reason = "未能完成设置"
    target_date = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    for attempt in range(1, _SCHEDULE_MAX_ATTEMPTS + 1):
        # 每轮（包括跨过午夜的下一轮）重新取“明天”，不复用首次计算的截止日期。
        target_date = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        try:
            target_date = _try_configure_schedule(page, time_str, enable, log, deadline)
            if enable:
                log(f"[定时发布] 已核对发布时间：{target_date} {time_str}")
            else:
                log("[定时发布] 开关已关闭，将立即发布")
            return True
        except Exception as exc:
            last_reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            if attempt < _SCHEDULE_MAX_ATTEMPTS and time.monotonic() < deadline:
                log(f"[定时发布] 第{attempt}次设置/核对未通过（{last_reason}），重新定位后重试…")
                time.sleep(min(0.35, max(0.0, deadline - time.monotonic())))
                continue
            break
    if enable:
        log(f"[定时发布] 无法核对发布时间 {target_date} {time_str}（{last_reason}）；"
            "尚未点击确认提交，本章未提交、未归档、不计成功")
    else:
        log(f"[定时发布] 无法确认定时开关已关闭（{last_reason}）；"
            "尚未点击确认提交，本章未提交、未归档、不计成功")
    return False


def normalize_content(content):
    """正文排版归一化（默认启用）：去掉空行与每行首尾空白（含导出存稿的 4 空格缩进）。
    存稿导出稿段落之间有空行、段首有缩进，直接注入富文本编辑器会变成大量空段落，
    平台上显示行距巨大；归一化后每段一行、紧凑均匀。
    想保留原稿空行/缩进时传 keep_format=True 跳过。"""
    out = [ln.strip() for ln in content.splitlines()]
    return "\n".join([ln for ln in out if ln])


# 段落级正文注入：每行转成独立 <p> 段落，结构与手动逐段打字完全一致。
# 顺序：Quill 官方 API（番茄 .ql-editor）→ execCommand insertHTML（通用 contenteditable）
# → 旧 innerText 兜底。返回使用的策略名，便于日志排查。
INJECT_PARAGRAPHS_JS = r"""
([el, text]) => {
    const lines = String(text).replace(/\n$/, "").split("\n");
    const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/^ +| {2,}| +$/g, spaces => "&nbsp;".repeat(spaces.length));
    const html = lines.map(s => "<p>" + (esc(s) || "<br>") + "</p>").join("");
    el.focus();
    try {
        if (el.quill) {
            el.quill.setContents(el.quill.clipboard.convert(html), 0);
            return "quill";
        }
    } catch (e) {}
    try {
        const range = document.createRange();
        range.selectNodeContents(el);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        if (document.execCommand("insertHTML", false, html)) return "insertHTML";
    } catch (e) {}
    el.innerText = text;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return "innerText";
}
"""


# ---------------------------------------------------------------------------
# 后台书籍卡片定位（“章节管理”入口）
# 番茄后台书籍管理页会在书名旁边挂“征文作品”等徽标，长书名还可能被截断为
# “国运求生：大夏神将…”，旧版“整卡 has_text 子串 + hover”方案读不到完整书名时
# 就会报“找不到书籍”。这里逐卡枚举 .home-book-item，只读标题节点（.hoverup /
# title 属性，不含徽标），跟随 Arco 分页翻完所有页；比对时允许
# 精确 > 互相包含 > 截断后前缀 三级相似度；命中后优先点卡片自带的
# “章节管理”链接；旧版整卡悬停匹配仅保留为显式选项，默认关闭以防误选。
# 全部打出来，方便核对 accounts.json 的 book_titles 映射。
# ---------------------------------------------------------------------------
KNOWN_BADGE_WORDS = ("征文作品",)


def _norm_title(s):
    """书名比对归一化：去全部空白，并去掉“征文作品”等平台徽标词。"""
    s = re.sub(r"\s+", "", s or "")
    for word in KNOWN_BADGE_WORDS:
        s = s.replace(word, "")
    return s


def _title_similarity(card_title, match_text):
    """后台卡片读到的书名与目标书名的相似度：3=精确 2=互相包含 1=去截断后前缀匹配 0=无关。"""
    c = _norm_title(card_title)
    m = _norm_title(match_text)
    if not c or not m:
        return 0
    if c == m:
        return 3
    if m in c or c in m:
        return 2
    c2 = c.rstrip("….").strip()  # 卡片标题被截断为“国运求生：大夏神将…”时的前缀
    if c2 and (m.startswith(c2) or c2.startswith(m)):
        return 1
    return 0


_BOOK_CARD_TITLE_JS = r"""el => {
    const wrap = el.querySelector('.info-content-title') || el;
    const hover = wrap.querySelector('.hoverup');
    const node = hover || wrap;
    const clone = node.cloneNode(true);
    // 徽标在部分页面版本中会混进标题节点；剔除独立的徽标节点后再读标题。
    for (const child of [...clone.querySelectorAll('*')].reverse()) {
        const text = ((child.innerText || child.textContent) || '').trim();
        if (text === '征文作品') child.remove();
    }
    let short = ((clone.innerText || clone.textContent) || '').trim();
    let full = '';
    for (const cand of [hover, node, wrap, el]) {
        if (cand && cand.getAttribute) {
            full = (cand.getAttribute('title') || cand.getAttribute('data-title') || cand.getAttribute('aria-label') || '').trim();
            if (full) break;
        }
    }
    if (!short && !full) {
        short = ((el.innerText || '').split('\n').map(s => s.trim())[0]) || '';
    }
    return [short, full];
}"""


def _open_book_manage_entry(page, card, log=print):
    """打开指定书籍卡片的“章节管理”入口：优先卡片自带链接（hover 隐藏也能强点），再悬停触发。

    成功返回章节管理链接的 href（悬停等取不到链接时为空串），失败返回 None。
    调用方可用该 href 在 SPA 跳转未生效时直接 goto 补救。"""
    try:
        card.scroll_into_view_if_needed(timeout=3000)
        page.wait_for_timeout(300)
    except Exception:
        pass
    try:
        link = card.locator('a[href*="/chapter-manage/"]').first
        if link.count() > 0:
            href = link.get_attribute("href") or ""
            link.click(force=True)
            log("    - 已点击该卡片自带的【章节管理】入口")
            return href
    except Exception:
        pass
    for _ in range(2):
        try:
            card.hover(timeout=3000)
            page.wait_for_timeout(1000)
            btn = card.get_by_text("章节管理").first
            if btn.is_visible():
                btn.click(force=True)
                log("    - 悬停触发并点击【章节管理】")
                return ""
        except Exception:
            continue
    log("    [警告] 已匹配到书籍卡片，但【章节管理】入口点击失败")
    return None


def _legacy_hover_manage(page, match_text, log=print):
    """旧方案：整卡 has_text 子串 + hover 触发（保留给平台类名改版时的兜底）。"""
    try:
        return _legacy_hover_manage_inner(page, match_text, log)
    except Exception as exc:
        log(f"    [警告] 旧的 hover 匹配方案异常：{exc}")
        return False


def _legacy_hover_manage_inner(page, match_text, log=print):
    manage_clicked = False
    book_cards = page.locator('div, li, section, article').filter(has_text=match_text)
    for i in range(book_cards.count() - 1, -1, -1):  # 从后往前试（.last 优先）
        card = book_cards.nth(i)
        try:
            if not card.is_visible():
                continue
            card.hover(timeout=3000)
            page.wait_for_timeout(1000)
            manage_btn = card.get_by_text("章节管理").first
            if manage_btn.is_visible():
                manage_btn.click(force=True)
                manage_clicked = True
                break
        except Exception:
            continue
    if not manage_clicked:
        all_cards = page.locator('[class*="book"], [class*="card"], [class*="item"]').filter(has_text=match_text)
        for i in range(all_cards.count()):
            try:
                c = all_cards.nth(i)
                if c.is_visible():
                    c.hover(timeout=2000)
                    page.wait_for_timeout(800)
                    gb = page.get_by_text("章节管理").first
                    if gb.is_visible():
                        gb.click()
                        manage_clicked = True
                        break
            except Exception:
                continue
    if manage_clicked:
        log("    - （旧方案）已点击【章节管理】")
    return manage_clicked


def find_and_open_book_manage(page, match_text, log=print, max_pages=6, legacy_fallback=False):
    """在书籍管理页定位并打开 match_text 对应书籍的“章节管理”。

    成功（已点击该书入口）返回入口链接的 href（可能为空串，调用方可用它
    直接跳转补救）；失败返回 None，并打印后台实际读到的全部书名，便于
    核对 accounts.json 的 book_titles 映射是否过时。
    """
    card_root = page.locator(".home-book-item")
    scanned = []
    pages_seen = 0

    # 书籍管理页的卡片由前端异步加载；不能把首屏瞬时为空当作“没有这本书”：
    # 若读不到卡片，自动重载书籍管理页再试（首屏渲染过慢、网络抖动等场景）。
    for round_no in range(3):
        try:
            card_root.first.wait_for(state="visible", timeout=10000 if round_no == 0 else 15000)
        except Exception:
            pass
        if card_root.count() > 0:
            break
        if round_no == 2:
            break
        log(f"    [自动重试] 页面尚无书籍卡片（第 {round_no + 1}/2 次），自动重载书籍管理页...")
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
        except Exception:
            break

    for _ in range(max(max_pages, 1)):
        count = card_root.count()
        if count == 0:
            break
        pages_seen += 1
        best = None  # (score, card_index, title_read)
        for i in range(count):
            card = card_root.nth(i)
            try:
                if not card.is_visible():
                    continue
                vals = card.evaluate(_BOOK_CARD_TITLE_JS) or ["", ""]
            except Exception:
                continue
            short, full = str(vals[0]).strip(), str(vals[1]).strip()
            if short or full:
                scanned.append(short or full)
            for cand in (short, full):
                sc = _title_similarity(cand, match_text)
                if sc >= 1 and (best is None or sc > best[0]):
                    best = (sc, i, cand)
        if best is not None:
            sc, i, cand = best
            card = card_root.nth(i)
            log(f" -> 已定位到后台书籍卡片：《{cand}》"
                + ("（书名精确一致）" if sc == 3 else "（截断/包含匹配，请留意是否同名）"))
            return _open_book_manage_entry(page, card, log)
        # 本页没有匹配 → 跟随 Arco 分页翻下一页
        try:
            next_btn = page.locator(".arco-pagination-item-next").first
            if next_btn.count() == 0 or not next_btn.is_visible():
                break
            if next_btn.evaluate("el => el.matches('.arco-pagination-item-disabled, [aria-disabled=true], :disabled)"):
                break
            sig = card_root.first.evaluate("el => el.outerHTML").strip()
            next_btn.click(timeout=5000)
            for _ in range(20):
                page.wait_for_timeout(300)
                if card_root.count() and card_root.first.evaluate("el => el.outerHTML").strip() != sig:
                    break
        except Exception:
            break

    if pages_seen == 0:
        if legacy_fallback and _legacy_hover_manage(page, match_text, log):
            return ""
        url = page.url or ""
        log(f"    [诊断] 页面上读不到任何书籍卡片（.home-book-item），无法匹配【{match_text}】")
        if "/login" in url or "book-manage" not in url:
            log(f"    [诊断] 当前页面（{url}）不在书籍管理总览，登录态可能已过期")
            log("    [建议] 重新登录该账号：python auto_login.py <账号ID>")
        else:
            log("    [建议] 若浏览器里其实能看到卡片，说明平台卡片类名可能已变更，请复跑一次并留意日志")
        return None

    uniq = list(dict.fromkeys(scanned))
    if uniq:
        log(f"    [诊断] 后台已扫 {pages_seen} 页，实际读到的书名：" + "、".join(f"《{t}》" for t in uniq))
        log("    [提示] 若目标书在其中但写法不同（如带“征文作品”徽标、书名被截断或后台已改名），请更新 accounts.json 的 book_titles 映射；若确无此书，请核对账号")
    if legacy_fallback and _legacy_hover_manage(page, match_text, log):
        return ""
    log(f"    [拦截] 找不到匹配【{match_text}】的书籍卡片")
    return None


def _sanitize_href(href, page_url=""):
    """修复平台章节管理链接：其路径里混有未编码的 &（如 /chapter-manage/{书ID}&{编码书名}?type=1）。

    浏览器里直接点链接能跳转，但原始字符串交给 CDP 的 Page.navigate（page.goto）
    会被判为 invalid URL；把路径部分的 & 百分号编码为 %26（浏览器导航后 pathname
    仍解码回 &，效果与点击一致），相对路径再按当前页补全为绝对 URL。"""
    if not href:
        return ""
    if re.match(r"^https?://", href):
        target = href
    elif href.startswith("//"):
        target = "https:" + href
    else:
        origin = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]+", page_url or "")
        target = f"{origin.group(0) if origin else ''}{href}"
    path, sep, query = target.partition("?")
    path = path.replace("&", "%26")  # 只有 & 是路径里的非法字符；? 之后的查询串保持原样
    return f"{path}{sep}{query}"


def _enter_chapter_table(editor_page, manage_href, match_text, log, total=45):
    """等待章节管理表格（“审核状态”列头）就绪；超时自动重载/重新跳转，最多重试 3 次。

    manage_href : 书籍卡片上章节管理链接的 href（悬停入口拿不到时为空串）；
    match_text  : 书名（无 href 且仍停在总览页时，用它重新触发入口）。"""
    header = editor_page.get_by_role("columnheader", name="审核状态", exact=True)
    deadline = time.monotonic() + total
    attempt = 0
    while True:
        try:
            header.wait_for(timeout=max(3000, min(12000, int((deadline - time.monotonic()) * 1000))))
            return
        except PlaywrightTimeout:
            attempt += 1
            if attempt > 3 or time.monotonic() >= deadline:
                raise RuntimeError(
                    f"章节管理表格加载超时（当前 URL：{editor_page.url}），请重跑本章"
                )
            log(f"    [自动重试] 章节表格未加载（{attempt}/3），自动恢复...")
            if "chapter-manage" in (editor_page.url or ""):
                try:
                    editor_page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    pass
            else:
                # 还停在总览页：优先直接访问章节管理链接（已修复畸形 &），失败再重新点入口
                goto_failed = False
                if manage_href:
                    safe_href = _sanitize_href(manage_href, editor_page.url)
                    log(f"    [自动重试] 尚未跳转到章节管理，直接访问链接：{safe_href}")
                    try:
                        editor_page.goto(safe_href, timeout=60000)
                    except Exception as nav_exc:
                        goto_failed = True
                        log(f"    [自动重试] 直接访问链接失败：{str(nav_exc).splitlines()[0]}")
                if not manage_href or goto_failed:
                    log("    [自动重试] 重新触发【章节管理】入口...")
                    if find_and_open_book_manage(editor_page, match_text, log=log) is None:
                        raise RuntimeError("章节管理入口重新点击失败，无法打开章节表格")
            editor_page.wait_for_timeout(3000)


_DIALOG = '[role="dialog"]:visible, .arco-modal:visible, .arco-drawer:visible, .byte-modal:visible, .byte-drawer:visible'


def _click_dialog_button(action, caption, log):
    """点击弹窗按钮；按钮处于进入/退出动画（not stable）或已脱离 DOM 时改用 JS 强点。

    返回按钮是否已处理完（点击成功，或弹窗已自动消失无需再点）。"""
    try:
        action.click(timeout=3000)
        return True
    except PlaywrightTimeout:
        pass
    except Exception:
        return False
    try:
        handles = action.element_handles()
    except Exception:
        handles = []
    for handle in handles:
        try:
            handle.evaluate("el => el.click()")
            log(f"    [提示] 弹窗按钮【{caption}】处于动画/脱离状态，已改用 JS 强点")
            return True
        except Exception:
            continue
    log(f"    [提示] 弹窗【{caption}】已自行消失，跳过本次点击")
    return True


def _diagnose_publish_panel(page, log):
    """发布确认按钮定位失败时：转储页面 URL、可见按钮文字，并截图到系统临时目录。"""
    try:
        log(f"    [诊断] 当前页面：{page.url}")
    except Exception:
        pass
    try:
        names = [(b.inner_text() or "").strip() for b in page.locator("button:visible").all()]
        uniq = list(dict.fromkeys(n for n in names if n))
        log("    [诊断] 当前可见按钮：" + ("、".join(uniq) if uniq else "（无）"))
    except Exception:
        pass
    shot = os.path.join(tempfile.gettempdir(), f"fanqie_publish_debug_{time.strftime('%Y%m%d_%H%M%S')}.png")
    try:
        page.screenshot(path=shot, timeout=5000)
        log(f"    [诊断] 截图已保存：{shot}")
    except Exception:
        pass


def _wait_for_publish_button(page, log):
    dialogs = page.locator(_DIALOG)
    button = dialogs.get_by_role("button", name="确认发布", exact=True)
    popup_actions = (
        (None, "仅基础检测"),
        (re.compile(r"错别字|错字"), "提交"),
        (None, "我知道了"),
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        for message, caption in popup_actions:
            scope = dialogs.filter(has_text=message) if message else dialogs
            action = scope.get_by_role("button", name=caption, exact=True)
            try:
                if action.count() == 1 and action.is_enabled(timeout=1000):
                    if _click_dialog_button(action, caption, log):
                        log(f" -> 已处理平台提示【{caption}】")
                    break
            except PlaywrightTimeout:
                continue
        else:
            if button.count() == 1:
                return button
        # 页面下半部的教学卡片（y > 100 的"下一步"）可能挡在发布设置面板前：
        # 编辑器顶部工具栏的"下一步"y < 100，不会误伤
        try:
            for btn in page.get_by_text("下一步", exact=True).element_handles():
                box = btn.bounding_box()
                if box and box["y"] > 100:
                    btn.click()
                    log(f"    - > 坐标 (y={int(box['y'])}) 击破教学卡片『下一步』，教程翻篇")
                    page.wait_for_timeout(600)
                    break
        except Exception:
            pass
        page.wait_for_timeout(200)

    # 到点仍未找到：转储现场信息，再给一次全页搜索的机会（确认面板可能不在弹窗选择器内）
    _diagnose_publish_panel(page, log)
    whole = page.get_by_role("button", name="确认发布", exact=True)
    if whole.count() == 1:
        log("    [兜底] 未在弹窗选择器内找到【确认发布】，直接使用全页唯一按钮")
        return whole
    raise RuntimeError("无法定位唯一的发布确认按钮（上方已附诊断信息），请在浏览器检查当前弹窗")


def _dismiss_guide_popups(page, log, rounds=10):
    """空间坐标精确打击：y > 100 的"完成/我知道了/跳过"必是悬浮向导节点。

    既用于【新建章节】点击之前（清掉遮挡入口的公告/教学弹窗），也用于进入编辑器之后；
    多步教学卡片的"下一步"也在打击范围内（编辑器顶部工具栏的"下一步"y < 100，不受影响）；
    某轮没击破任何东西就停止。按 Escape 的强清理由调用方按需执行。"""
    for _ in range(rounds):
        clicked_guide = False
        try:
            # 发布设置面板已打开时不再动手（避免误点面板下方仍可见的教程"下一步"）
            if page.get_by_role("button", name="确认发布", exact=True).count() > 0:
                break
            for target_text in ["完成", "我知道了", "跳过", "下一步"]:
                for btn in page.get_by_text(target_text, exact=True).element_handles():
                    box = btn.bounding_box()
                    if box and box['y'] > 100:
                        log(f"    - > 坐标 (y={int(box['y'])}) 拦截到流氓向导节点 '{target_text}'，击破！")
                        btn.click()
                        page.wait_for_timeout(600)
                        clicked_guide = True
        except Exception:
            pass
        if not clicked_guide:
            break


def _topmost(visible_buttons):
    """返回可见按钮中 y 坐标最小（页面最靠上）的那个。

    教程/教学浮层是固定在页面下半部的卡片（y > 100），编辑器工具栏按钮在顶部；
    同名按钮并存时（如两个"下一步"），靠上的才是编辑器自己的。"""
    def y_of(btn):
        box = btn.bounding_box()
        return box["y"] if box else 1e9
    return visible_buttons[min(range(len(visible_buttons)), key=lambda i: y_of(visible_buttons[i]))]


def _locate_new_chapter_entry(context, editor_page, log, total=30):
    """定位【新建章节】入口，返回 (实际所在页, 按钮定位器)。

    优先当前 editor_page；找不到时扫描其它已进入章节管理（URL 含 chapter-manage）的
    标签页——处理"新标签页开得慢、管线等错了页"的场景。每轮重试前清扫一次悬浮向导
    弹窗（弹窗遮挡时按钮 3 秒仍不可见），耗尽时间后附现场诊断再抛错。"""
    deadline = time.monotonic() + total
    while True:
        candidates = [editor_page]
        for pg in context.pages:
            if pg is editor_page:
                continue
            try:
                if "chapter-manage" in (pg.url or ""):
                    candidates.append(pg)
            except Exception:
                continue
        for pg in candidates:
            for entry in (pg.get_by_role("button", name="新建章节", exact=True),
                          pg.get_by_text("新建章节", exact=True)):
                try:
                    if entry.count() == 0:
                        continue
                    target = entry.first
                    target.wait_for(state="visible", timeout=3000)
                except Exception:
                    continue
                if pg is not editor_page:
                    log(f"    [提示] 在另一个标签页找到【新建章节】入口，切换到该标签页：{pg.url}")
                return pg, target
        if time.monotonic() >= deadline:
            break
        for pg in candidates:
            _dismiss_guide_popups(pg, log, rounds=1)
            try:
                pg.wait_for_timeout(2000)
            except Exception:
                continue
    _diagnose_publish_panel(editor_page, log)
    raise RuntimeError("无法定位唯一的【新建章节】入口（上方已附诊断信息），请在浏览器检查当前页面")


def _select_volume(page, number, log):
    label = _volume_name(number)
    options = re.compile(rf'^(?:{re.escape(label)}|第{number}卷|卷{number})$')
    trigger = page.get_by_text(re.compile(r'^第[0-9一二三四五六七八九十百零]+卷$'))
    controls = []
    for candidate in trigger.all():
        if candidate.is_visible() and not candidate.evaluate(
            "el => !!el.closest('[class*=outline], [class*=placeholder]')"
        ):
            controls.append(candidate)
    if len(controls) != 1:
        raise RuntimeError(f"无法定位唯一的分卷选择控件，请检查{label}")
    control = controls[0]
    if options.fullmatch(control.inner_text().strip()):
        return
    control.click(timeout=5000)
    dialog = page.locator(_DIALOG).filter(has=page.get_by_role('button', name='确定', exact=True)).last
    choice = dialog.get_by_text(options)
    choice.first.wait_for(state='visible', timeout=5000)
    if choice.count() != 1:
        raise RuntimeError(f"后台分卷选项不唯一，请检查{label}")
    choice.click(timeout=5000)
    dialog.get_by_role('button', name='确定', exact=True).click(timeout=5000)
    dialog.wait_for(state='hidden', timeout=5000)
    selected = trigger.and_(page.get_by_text(options))
    selected.first.wait_for(state='visible', timeout=3000)
    log(f" -> 已核对分卷：{label}")


def publish_book(state_file, book_name_filter, txt_files, volume_dir, volume_num=None,
                 interactive=True, book_title=None, scheduled=False, schedule_time="10:00",
                 keep_format=False, account_id=None, *, headless_publish=True,
                 log=print, progress=None, on_issue=None, on_archived=None):
    """按顺序发布单章文件，确认平台状态并完成归档后才更新进度。

    headless_publish=True 为无人值守无头发文；调用方（GUI/账号批处理）可因登录态
    可见复核需要而显式为 False。旧终端交互入口默认仍传 headless_publish=False。
    点击确认发布之后的任何异常都会停止本书，不自动重发、归档或计成功。
    """
    if not txt_files:
        log(f"[{book_name_filter}] 没有待发章节")
        return 0
    if not os.path.exists(state_file):
        log(f"找不到登录状态文件 {state_file}！")
        log(f"  多账号模式请先运行：python auto_login.py （或指定账号）")
        log(f"  默认账号模式请先运行：python login.py")
        return 0

    match_text = book_title or book_name_filter
    time_str = schedule_time

    success_count = 0
    if progress:
        progress(0, len(txt_files))

    with sync_playwright() as p, closing(
            _launch_browser(p, account_id, headless=headless_publish)) as browser:
        context = browser.new_context(storage_state=state_file)
        page = context.new_page()

        # 上一章留下的【章节管理】标签页（可能开在独立新标签页）：下一章直接复用它，
        # 跳过"总览跳转 + 卡片匹配"，在该页点【新建章节】即可
        table_page = None
        last_manage_id = None

        for position, file_path in enumerate(txt_files, 1):
            filename = os.path.basename(file_path)
            # 上一章的章节管理标签页若已失效（被关闭 / 导航到别的页），关干净、重新走完整流程
            if table_page is not None:
                try:
                    if table_page.is_closed():
                        stale, stale_reason = True, "标签页已关闭"
                    elif "chapter-manage" not in (table_page.url or ""):
                        stale, stale_reason = True, f"URL 已漂走（当前 {table_page.url}）"
                    else:
                        stale, stale_reason = False, ""
                except Exception:
                    stale, stale_reason = True, "标签页状态不可读"
                if stale:
                    try:
                        table_page.close()
                    except Exception:
                        pass
                    log(f"    [提示] 上一章的章节管理标签页已失效（{stale_reason}），本章走完整流程")
                    table_page = None
            prior_pages = set(context.pages)
            stop_book = False
            attempt = 0
            # 提交阶段与重试边界：started=进入确认发布阶段；clicked=即将调用按钮 click；
            # confirmed=已收到本次点击后的成功提示。三者均不允许任何自动重试。
            submission = {"started": False, "clicked": False, "confirmed": False}
            while not stop_book:
                # 清掉上一轮尝试（或上一章）残留的标签页（保留主标签页与章节管理标签页），
                # 保证“新标签页”判定始终干净
                for extra in list(context.pages):
                    if extra is not page and extra is not table_page:
                        extra.close()
                this_table = None
                try:
                    chapter_num, chapter_title, content = _read_draft(file_path)
                    if not keep_format:
                        content = normalize_content(content)
                    destination = Path(volume_dir) / filename
                    source_path = Path(file_path)
                    if source_path.resolve() == destination.resolve():
                        raise ValueError("归档目录与原稿目录重合")
                    if os.path.lexists(destination) and (
                        not destination.is_file() or source_path.read_bytes() != destination.read_bytes()
                    ):
                        raise FileExistsError(f"归档中已有不同内容的同名文件：{destination}")
                    log(f"\n[{position}/{len(txt_files)}] 处理第{chapter_num}章《{chapter_title}》（{filename}）")
                    # 1. 章节入口：上一章留下的章节管理标签页仍可用（书 ID 对得上）时，
                    #    本章直接复用——页面里点【新建章节】即可，跳过"总览跳转 + 卡片匹配"；
                    #    否则走完整流程
                    skip_overview = (
                        table_page is not None
                        and (last_manage_id is None or last_manage_id in (table_page.url or ""))
                    )
                    manage_href = ""
                    if skip_overview:
                        # 明确指定复用上一章的章节管理标签页（而不是靠 pages[-1] 推断）
                        editor_page = table_page
                        log(" -> 复用上一章的章节管理页（跳过总览跳转与卡片匹配，直接点【新建章节】）")
                    else:
                        log(" -> 正在跳转回后台【我的小说】总览...")
                        page.goto(BOOK_MANAGE_URL, timeout=60000)
                        page.wait_for_timeout(3000)  # 等待列表刷出来

                        # 寻找特定小说的"章节管理"入口
                        # 先精确枚举书籍卡片（.home-book-item）：只读标题节点（剔除"征文作品"
                        # 徽标与"…"截断），跟随分页翻完所有页；失败时打印后台实际读到的书名。
                        log(f" -> 寻找【{match_text}】对应的小说卡片，准备悬停触发【章节管理】按钮...")
                        manage_href = find_and_open_book_manage(page, match_text, log=log)

                        # 书名未匹配时只跳过并保留章节文件，不点击任何未验证的作品。
                        if manage_href is None and interactive:
                            log("    [安全拦截] 书名未匹配，不会点击其他作品的【章节管理】入口。")
                            log("    [安全拦截] 不会盲点其他作品；本书已跳过，章节文件保留原位。")

                        if manage_href is None:
                            log(f"    为防止把章节发进别的书，跳过本书（章节文件保留原位）。")
                            log(f"    请检查：目录名/book_titles 映射是否与番茄后台的书名一致？")
                            stop_book = True
                            break

                    original_pages = len(context.pages)
                    # 【章节管理】可能弹出新标签页；等待 SPA 跳转完成（URL 含 chapter-manage）
                    # （跳过分支里 editor_page 已固定为复用的章节管理标签页，无需新标签页探测）
                    if not skip_overview:
                        if original_pages > 1 and context.pages[-1] != page:
                            editor_page = context.pages[-1]
                        else:
                            editor_page = page
                    for _ in range(10):
                        if "chapter-manage" in (editor_page.url or ""):
                            break
                        editor_page.wait_for_timeout(500)

                    # 点击后 5 秒内 URL 还没变：多半是点击未生效，直接访问章节管理链接
                    # （平台 href 路径里带未编码的 &，goto 前必须先修复，否则报 invalid URL）
                    if "chapter-manage" not in (editor_page.url or "") and manage_href:
                        safe_href = _sanitize_href(manage_href, editor_page.url)
                        log(" -> 页面尚未跳转到章节管理，直接访问链接")
                        # log(f" -> 页面尚未跳转到章节管理，直接访问链接：{safe_href}")
                        try:
                            editor_page.goto(safe_href, timeout=60000)
                        except Exception as nav_exc:
                            log(f" -> 直接访问链接失败（{str(nav_exc).splitlines()[0]}），继续等待/重试")

                    # 章节表格加载可能较慢：超时自动重载/重新跳转，而不是 12 秒一过就暂停本章
                    _enter_chapter_table(editor_page, manage_href, match_text, log)
                    # 记住本章的章节管理标签页（点【新建章节】/接管草稿可能另开编辑标签页）
                    this_table = editor_page
                    existing_row = _find_chapter_row(editor_page, chapter_num, log=log)
                    already_submitted = False
                    if existing_row is not None:
                        status_cell = existing_row.locator('td:nth-child(4)')
                        status = status_cell.inner_text(timeout=3000).strip() if status_cell.count() == 1 else ""
                        if status in {"草稿", "未发布"}:
                            log(f" -> 接管后台第{chapter_num}章草稿")
                            edit_icon = existing_row.locator('td').last.locator('svg, i, a, span, button, img').first
                            if edit_icon.is_visible():
                                edit_icon.click(force=True)
                            else:
                                existing_row.click(force=True)
                        elif status in {"已发布", "已上线", "已定时", "定时发布", "待发布", "审核中", "待审核", "审核通过"}:
                            log(f" -> 后台已有第{chapter_num}章提交记录，直接归档本地稿件")
                            already_submitted = True
                        else:
                            raise RuntimeError(f"后台已有第{chapter_num}章，但无法确认状态，请人工核对")
                    else:
                        # 先清扫遮挡弹窗、再定位入口（含跨标签页回退与逐轮自愈重试）
                        editor_page, new_btn = _locate_new_chapter_entry(context, editor_page, log)
                        new_btn.click(timeout=8000)

                    if not already_submitted:
                        page.wait_for_timeout(4000)

                        # 番茄点击【新建章节】或【编辑】后经常会弹出全新标签页
                        if len(context.pages) > original_pages:
                            editor_page = context.pages[-1]

                        # 疯狂点击对付番茄弹出来的各种“功能上新”教学框、提示遮罩
                        log(" -> 开始执行清道夫程序，清除所有遮挡视野的新手教学卡片...")
                        for _ in range(3):
                            editor_page.keyboard.press("Escape")
                            editor_page.wait_for_timeout(200)

                        # 空间坐标精确打击：y > 100 的“完成/我知道了/跳过”必是悬浮向导
                        _dismiss_guide_popups(editor_page, log, rounds=10)

                        if volume_num is not None and volume_num > 1:
                            _select_volume(editor_page, volume_num, log)

                        # 2. 填写章节序号和标题
                        log(" -> 分别填入左边的【章节序号】和右边的【主标题】...")

                        text_inputs = editor_page.locator('input[type="text"]:visible')
                        num_input = text_inputs.first
                        if not num_input.is_visible():
                            raise RuntimeError("未找到章号输入框")
                        num_input.fill(str(chapter_num), timeout=5000)

                        title_input = editor_page.get_by_placeholder("请输入标题", exact=False).first
                        if not title_input.is_visible():
                            title_input = editor_page.get_by_placeholder("请输入章节名", exact=False).first
                        if not title_input.is_visible():
                            if text_inputs.count() != 2:
                                raise RuntimeError("无法确认章节标题输入框")
                            title_input = text_inputs.last
                        title_input.fill(chapter_title, timeout=5000)
                        if (num_input.input_value(timeout=3000).strip() != str(chapter_num)
                                or title_input.input_value(timeout=3000) != chapter_title):
                            raise RuntimeError("编辑器中的章号或标题未通过核对")

                        # 3. 填写正文内容 (防误触防双击，强制填充)
                        log(" -> 开始注入长篇正文血肉...")
                        editor = editor_page.locator('.ql-editor').first
                        if not editor.is_visible():
                            editor = editor_page.locator('.ProseMirror').first
                        if not editor.is_visible():
                            editor = editor_page.locator('[contenteditable="true"]').first

                        if not editor.is_visible():
                            raise RuntimeError("未找到正文编辑器")
                        method = editor_page.evaluate(INJECT_PARAGRAPHS_JS, [editor.element_handle(), content])
                        page.wait_for_timeout(500)
                        if normalize_content(editor.inner_text(timeout=3000).replace("\xa0", " ")) != normalize_content(content.replace("\xa0", " ")):
                            raise RuntimeError("编辑器中的正文未通过核对")
                        log(f" -> 正文已填入并核对（{method}）")

                        # 4. 点击【下一步】进行正式发布
                        log(" -> 点击右上角的【下一步】准备正式拔剑发布...")
                        # 多个可见【下一步】并存时取最靠上的（编辑器工具栏）：
                        # 教学浮层固定在页面下半部（y > 100），旧逻辑取 DOM 最后一个，
                        # 浮层 append 在 body 末尾时点中的是教程卡片的"下一步"，教程翻篇而发布面板没打开
                        next_visible = [b for b in editor_page.get_by_text("下一步", exact=True).all() if b.is_visible()]
                        if next_visible:
                            _topmost(next_visible).click(force=True)

                            publish_btn = _wait_for_publish_button(editor_page, log)
                            panel = editor_page.locator(_DIALOG).filter(has=editor_page.get_by_role("button", name="确认发布", exact=True)).last
                            # AI 申报与定时发布相互独立：面板有"是否使用AI"问题时选"否"
                            ai_no_label = panel.get_by_text("否", exact=True).first
                            if ai_no_label.is_visible():
                                ai_no_label.click(timeout=3000)
                            # 定时发布必须按用户意图显式设置（要定时→打开并核对明天时刻；
                            # 要立即→确认开关已关），不再依赖"AI 问题可见"才执行；
                            # 面板选择器落空时退回全页找开关
                            submission = {"started": False, "clicked": False, "confirmed": False}
                            scope = panel if panel.count() else editor_page
                            if not _apply_scheduled_publish(scope, time_str, log=log, enable=scheduled):
                                raise RuntimeError(
                                    "定时发布设置未通过验证，尚未点击确认提交；本章未提交、未归档、不计成功"
                                    if scheduled else
                                    "无法确认定时发布已关闭，尚未点击确认提交；本章未提交、未归档、不计成功")
                            submission["started"] = True
                            _confirm_publish(
                                editor_page, publish_btn,
                                before_click=lambda: submission.__setitem__("clicked", True))
                            submission["confirmed"] = True
                            log(f" -> 平台已确认提交第{chapter_num}章")
                        else:
                            save_visible = [b for b in editor_page.get_by_text("存草稿", exact=True).all() if b.is_visible()]
                            if save_visible:
                                save_visible[0].click(timeout=5000)
                                raise RuntimeError("已请求保存草稿，待后台确认发布后再归档")
                            raise RuntimeError("未找到下一步或存草稿入口")

                    log(f" -> 已归档：{_archive_chapter(file_path, volume_dir)}")
                    if on_archived:
                        on_archived(file_path)
                    success_count += 1
                    if progress:
                        progress(success_count, len(txt_files))
                    # 留下本章的章节管理标签页给下一章复用（本章新开的编辑标签页照旧关闭）
                    if this_table is not None:
                        table_page = this_table
                    m_id = re.search(r"/chapter-manage/(\d+)", manage_href or "")
                    if m_id:
                        last_manage_id = m_id.group(1)
                    for opened_page in context.pages:
                        if opened_page not in prior_pages and opened_page is not table_page:
                            opened_page.close()
                    break  # 本章成功 → 处理下一章
                except Exception as exc:
                    # 第一道保险：只要进入确认提交阶段，无论异常类型/提示词是什么，
                    # 都绝不重试。点击后回执未知可能平台已受理，必须人工核实。
                    if submission["started"]:
                        summary = _submission_failure_summary(submission)
                        message = f"处理 {filename} 时暂停：{summary}。详情：{exc}"
                        log(message)
                        if on_issue:
                            on_issue(message)
                        stop_book = True
                        break
                    # 第二道保险：仅提交阶段之前、且确实属于瞬时故障时最多重试一次；
                    # 完整性故障（多候选行、翻页异常、核对不符等）不重试，需人工处理。
                    if attempt == 0 and _is_transient_failure(exc):
                        attempt += 1
                        log(f"    [自动重试] 本章遇到瞬时故障：{exc}")
                        log("    [自动重试] 5 秒后重试一次（章节文件保留原位，后台会重新核对章节状态，已提交的章会自动归档）")
                        time.sleep(5)
                        continue
                    message = f"处理 {filename} 时暂停：{exc}"
                    log(message)
                    if on_issue:
                        on_issue(message)
                    elif interactive:
                        input("请在浏览器核对本章状态，按回车结束本书 >>> ")
                    stop_book = True

            if stop_book:
                break

        log(f"[{book_name_filter}] 本次确认并归档 {success_count}/{len(txt_files)} 章")
        if interactive:
            input("按回车关闭浏览器 >>> ")

    return success_count


def publish_book_ledgered(state_file, book_name_filter, book_dir, count=1, volume_dir=None,
                          volume_num=None, interactive=False, book_title=None, scheduled=False,
                          schedule_time="10:00", export_backup=True, keep_format=False, account_id=None,
                          *, headless_publish=True, log=print, progress=None, on_issue=None):
    """发布多章存稿，每次确认并完成归档后立即更新这本书的账本。

    headless_publish 默认开启并透传给 publish_book；旧可见流程可显式传 False。
    """
    from progress_lib import WORK_DIR_NAME, build_chapter_index, load_progress, materialize_chapters, save_progress

    if not os.path.isfile(state_file):
        log(f"找不到登录状态文件 {state_file}，请先登录")
        return 0
    published = set(load_progress(book_dir)["published"])
    index = build_chapter_index(book_dir)
    pending = sorted(index.keys() - published)
    if not pending:
        if index:
            log(f"[{book_name_filter}] 账本暂无待发章节")
        else:
            log(f"[{book_name_filter}] 没有能识别章号的章节")
        return 0

    picks = []
    for number in pending[:count]:
        title, body, source = index[number]
        if not body.strip():
            log(f"第{number}章正文为空（{os.path.basename(source)}），发布到此章前暂停")
            break
        picks.append((number, title, body, source))
    if not picks:
        return 0
    log(f"[{book_name_filter}] 未发 {len(pending)} 章，本次发布：" + "、".join(str(p[0]) for p in picks))

    work_root = Path(book_dir).resolve().parent / WORK_DIR_NAME
    work_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="publish-", dir=work_root) as run_dir:
        pairs = materialize_chapters(book_dir, run_dir, picks)
        number_by_file = {path: number for number, path in pairs}
        archive_dir = Path(volume_dir) if export_backup and volume_dir else Path(run_dir) / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)

        def record_archived(path):
            number = number_by_file[path]
            saved = load_progress(book_dir)["published"]
            save_progress(book_dir, {*saved, number})
            log(f" -> 账本已记录第{number}章")

        return publish_book(
            state_file, book_name_filter, list(number_by_file), archive_dir,
            volume_num=volume_num, interactive=interactive, book_title=book_title,
            scheduled=scheduled, schedule_time=schedule_time, keep_format=keep_format,
            account_id=account_id, headless_publish=headless_publish,
            log=log, progress=progress, on_issue=on_issue, on_archived=record_archived,
        )


@contextmanager
def _book_lock(book_dir):
    """跨进程锁定书目录，进程退出后由操作系统释放。"""
    with open(Path(book_dir) / ".publish.lock", "a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"无法锁定《{Path(book_dir).name}》，请检查是否已有任务在运行") from exc
        yield


def publish_from_directory(state_file, book_name, book_dir, volume_dir, *, count=None,
                           export_backup=True, **options):
    """识别存稿模式，再进入对应的发布流程。"""
    from progress_lib import uses_ledger

    with _book_lock(book_dir):
        if uses_ledger(book_dir):
            return publish_book_ledgered(
                state_file, book_name, book_dir, count=count, volume_dir=volume_dir,
                export_backup=export_backup, **options,
            )
        paths = sorted(glob.glob(os.path.join(book_dir, "*.txt")), key=chapter_sort_key)
        if not export_backup:
            (options.get("log") or print)(
                f"[{book_name}] 注意：文件模式下 --no-backup 不生效——文件模式靠把原稿移入归档目录"
                f"记录发布进度，跳过归档会丢失进度记录，因此仍按原样归档。")
        return publish_book(state_file, book_name, paths[:count], volume_dir, **options)


def run_interactive():
    """原版交互流程：终端逐问（选书 → 数量 → 分卷），失败处等待人工介入。"""
    if not os.path.exists(STATE_FILE):
        print(f"找不到登录状态文件 {STATE_FILE}，请先运行 python login.py 进行登录！")
        return

    root_txt_files, book_dirs = scan_chapter_books()

    if root_txt_files:
        print(f"\n[提示] 发现 chapters/ 根目录下有 {len(root_txt_files)} 个散落的 txt 文件。")
        print(f"       多部小说管理模式要求章节放在子目录中，例如：")
        print(f"         chapters/ai编程末日/101 第101章.txt")
        print(f"         chapters/青冥独行录/001 第1章.txt")
        print(f"       请先将这些文件移入对应的书名子目录后再运行脚本。\n")
        return

    if not book_dirs:
        print(f"\n[{CHAPTERS_DIR}] 中没有找到任何待发章节！")
        print(f"请在 {CHAPTERS_DIR}/ 下按书名创建子目录并放入 txt 章节文件，例如：")
        print(f"  chapters/ai编程末日/101 第101章.txt")
        print(f"  chapters/青冥独行录/001 第1章.txt\n")
        return

    print(f"\n==================================================")
    print(f"即将开始【全自动】发文！多部小说隔离管理模式已启动！")
    print(f"==================================================")
    print(f"\n检测到以下小说有待发章节：\n")
    from progress_lib import book_remaining

    selectable = []
    for name, path, _ in book_dirs:
        try:
            count, _ = book_remaining(path)
        except (ValueError, OSError) as exc:
            print(f"  [{name}] 无法读取存稿：{exc}")
            continue
        if count:
            selectable.append((name, path, count))
            print(f"  [{len(selectable)}] {name}  （{count} 章待发）")
    if not selectable:
        print("没有可选的待发书目。")
        return
    print()

    choice = input(">>> 请输入序号选择要发布的小说：").strip()
    try:
        choice_idx = int(choice) - 1
        if choice_idx < 0 or choice_idx >= len(selectable):
            raise ValueError
    except ValueError:
        print("    [错误] 无效的序号，退出。")
        return

    book_name_filter, book_chapter_dir, total_chapters = selectable[choice_idx]

    print(f"\n已选择：【{book_name_filter}】，共 {total_chapters} 章待发")
    print(f"==================================================")

    # ============ 发布章节数量选择 ============
    publish_count_input = input(
        f"\n>>> 请输入本次要发布的章节数量（1-{total_chapters}），直接回车则发布全部："
    ).strip()

    if publish_count_input == "":
        publish_count = total_chapters
        print(f"    -> 将发布全部 {publish_count} 章")
    else:
        try:
            publish_count = int(publish_count_input)
            if publish_count <= 0:
                print("    [错误] 数量必须大于 0，退出。")
                return
            if publish_count > total_chapters:
                print(f"    [提示] 输入数量 {publish_count} 大于待发总数 {total_chapters}，将发布全部章节。")
                publish_count = total_chapters
            else:
                print(f"    -> 将发布前 {publish_count} 章")
        except ValueError:
            print("    [错误] 请输入有效的数字，退出。")
            return

    print(f"\n本次发布计划：【{book_name_filter}】× {publish_count} 章")
    print(f"==================================================\n")

    # ============ 卷号选择（决定发布后文件归档到哪个卷目录） ============
    volume_input = input(
        ">>> 请输入本次发布的章节属于第几卷（如 2、3），直接回车则不执行切换分卷操作："
    ).strip()

    volume_num = None
    if volume_input != "":
        try:
            volume_num = int(volume_input)
            if volume_num <= 0:
                print("    [错误] 卷号必须大于 0，退出。")
                return
        except ValueError:
            print("    [错误] 请输入有效的数字，退出。")
            return

    volume_dir, volume_name = make_volume_dir(book_name_filter, volume_num)
    if volume_name:
        print(f"    -> 将切换至【{volume_name}】，发布成功后文件归档至：uploaded/{book_name_filter}/{volume_name}/\n")
    else:
        print(f"    -> 不切换分卷（保持番茄平台当前默认），文件归档至：uploaded/{book_name_filter}/\n")

    print("\n>>> 准备启动浏览器大魔王...")

    # ============ 定时发布选择（平台侧“定时发布”，默认明天 10:00） ============
    sched_input = input(
        f">>> 是否启用平台【定时发布】？（回车=明天 10:00 上线；输入 HH:MM 自定义明天时刻；输入 n=立即发布）："
    ).strip().lower()
    scheduled = sched_input != "n"
    schedule_time = "10:00"
    if scheduled:
        m_time = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", sched_input)
        if m_time:
            schedule_time = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"
        tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        print(f"    -> 启用定时发布：{tomorrow} {schedule_time} 上线")
    else:
        print("    -> 立即发布（不启用定时）")

    kf_input = input(">>> 正文排版：回车=紧凑化（去空行/去行首缩进，平台行距正常）；输入 k=保留原稿格式：").strip().lower()
    keep_format = (kf_input == "k")

    try:
        publish_from_directory(
            STATE_FILE, book_name_filter, book_chapter_dir, volume_dir, count=publish_count,
            volume_num=volume_num, interactive=True, scheduled=scheduled,
            schedule_time=schedule_time, keep_format=keep_format, headless_publish=False,
        )
    except (OSError, ValueError) as exc:
        print(f"发文暂停：{exc}")


def publish_account(account, count=1, volume_num=None, book_filter=None, interactive=False, scheduled=True, schedule_time="10:00", export_backup=True, keep_format=False, headless_publish=True):
    """
    单账号多书模式：用同一账号的登录态，依次发布该账号名下的所有书。
    每本书各发最早 count 章（默认 1 章 = 每天每本书各更一章），每本书独立会话、独立归档，
    某本书失败不影响后面其他书。
    book_filter 非空时只发布该账号名下指定的那本书。
    scheduled=True 时启用平台侧定时发布（默认明天 schedule_time）。
    发布前用共享三态体检（默认无头）：alive 后按 effective_headless 逐书执行，若无头
    未确认而由可见复核确认 alive，则本次账号任务改用可见模式；expired/unknown 分开报告。
    返回该账号本次成功发布的章节总数。
    """
    from auto_login import book_title_for, books_for, state_file_for

    acct_id = account["id"]
    sf = state_file_for(account)

    print(f"\n{'=' * 50}")
    print(f"账号 [{acct_id}]  登录态: {sf}")

    if not os.path.exists(sf):
        print(f"  找不到登录状态 {sf}，跳过该账号")
        print(f"  请先运行：python auto_login.py {acct_id}  登录并生成状态文件")
        print(f"{'=' * 50}\n")
        return 0

    # 发书前共享三态体检：默认无头；未确认时由 probe 自动可见复核一次。
    # 过期/技术未知/浏览器启动失败分别报告，任何非 alive 都整账号跳过、绝不试发。
    print(f"  [{acct_id}] 正在体检登录态（{'优先无头' if headless_publish else '可见'}）…")
    try:
        probe = probe_login_state(acct_id, state_file=sf, log=print,
                                  headless=bool(headless_publish))
    except BrowserLaunchError as exc:
        print(f"  [浏览器启动失败] {exc}")
        print(f"{'=' * 50}\n")
        return 0
    except Exception as exc:
        print(f"  [登录态未确认] 体检过程异常（{type(exc).__name__}）：{exc}，跳过该账号、不发布")
        print(f"{'=' * 50}\n")
        return 0
    if probe.status != "alive":
        if probe.status == "expired":
            print(f"  [登录态已过期] {sf}：{probe.reason}；跳过该账号，不发布")
            print(f"  请先运行：python auto_login.py {acct_id}  重新登录")
        elif probe.code in {"launch_failed", "visible_launch_failed"}:
            print(f"  [浏览器启动失败] 无法完成登录体检：{probe.reason}；跳过该账号、不发布")
        else:
            print(f"  [登录态未确认] {sf}：{probe.reason}；无法确认是否有效（不判定过期），跳过该账号、不发布")
        print(f"{'=' * 50}\n")
        return 0
    effective_headless = bool(headless_publish) and not probe.used_visible
    print(f"  [{acct_id}] 登录态体检通过，后续发文使用{'无头' if effective_headless else '可见'}模式（逐章定时发布前实读核对）")

    books = books_for(account)
    if book_filter:
        if book_filter not in books:
            print(f"  书【{book_filter}】不在该账号配置的书目 {books} 中，跳过该账号")
            print(f"{'=' * 50}\n")
            return 0
        books = [book_filter]
    if not books:
        print(f"  accounts.json 里该账号没有配置 “books”（或 “book”）字段，跳过该账号")
        print(f"{'=' * 50}\n")
        return 0

    total_success = 0
    for book in books:
        sub_path = os.path.join(CHAPTERS_DIR, book)
        if not os.path.isdir(sub_path):
            print(f"\n[{acct_id}] 【{book}】 章节目录 {sub_path} 不存在，跳过这本书")
            continue

        title = book_title_for(account, book)
        print(f"\n[{acct_id}] 书籍【{book}】（后台书名：{title}）")
        try:
            volume_dir, _ = make_volume_dir(book, volume_num)
            n = publish_from_directory(
                sf, book, sub_path, volume_dir, count=count, volume_num=volume_num,
                export_backup=export_backup, book_title=title, interactive=interactive,
                scheduled=scheduled, schedule_time=schedule_time, keep_format=keep_format,
                account_id=acct_id, headless_publish=effective_headless,
            )
        except (OSError, ValueError) as exc:
            print(f"  [{book}] 发文暂停：{exc}")
            continue

        total_success += n
        print(f"  [{book}] 成功发布 {n} 章")

    print(f"\n{'=' * 50}")
    print(f"账号 [{acct_id}] 结束：本次共成功发布 {total_success} 章")
    print(f"{'=' * 50}\n")
    return total_success


def print_remaining_summary(accounts, book_filter=None):
    """全部书发完之后：输出每一本书还剩余多少章没发。

    accounts   : accounts.json 中的账号条目列表（含 id / books 字段）；
    book_filter : 指定时只统计那一本书（配合 --book 使用）。
    剩余章数按 progress_lib.book_remaining 计算：
      账本书（.progress.json/多章大文件）= 存稿有、账本未记的章；
      文件书 = 源目录里还剩下的 txt 文件数（已发的已被移走归档）。
    """
    from auto_login import books_for
    from progress_lib import book_remaining

    print(f"\n{'=' * 50}")
    print("【发完总览】每一本书还剩余多少章没发")
    print(f"{'=' * 50}")

    rows, seen = [], set()
    unreadable = 0
    for acct in accounts:
        aid = acct.get("id", "?")
        for book in books_for(acct):
            if book_filter and book != book_filter:
                continue
            key = (aid, book)
            if key in seen:
                continue
            seen.add(key)
            book_dir = os.path.join(CHAPTERS_DIR, book)
            if not os.path.isdir(book_dir):
                print(f"  [{aid}] {book}: 章节目录 {os.path.join(CHAPTERS_DIR, book)} 不存在，跳过统计")
                continue
            try:
                remaining, nxt = book_remaining(book_dir)
            except (OSError, ValueError) as exc:
                print(f"  [{aid}] {book}: 无法统计，{exc}")
                unreadable += 1
                continue
            rows.append((aid, book, remaining, nxt))

    total = 0
    for aid, book, remaining, nxt, in rows:
        if remaining == 0:
            print(f"  [{aid}] {book}: 已全部发完（剩余 0 章）")
        else:
            tail = f"，下一待发：第{nxt}章" if nxt else ""
            print(f"  [{aid}] {book}: 还剩 {remaining} 章没发{tail}")
            total += remaining

    print(f"{'=' * 50}")
    if unreadable:
        print(f"已统计 {len(rows)} 本书，合计剩余 {total} 章。另有 {unreadable} 本无法统计。")
    elif not rows:
        print("（没有可统计的书籍目录）")
    elif total == 0:
        print(f"共 {len(rows)} 本书：全部发完，没有剩余章节！")
    else:
        print(f"共 {len(rows)} 本书，合计还剩 {total} 章没发。")


def run_accounts(args):
    """多账号无人值守模式：每个账号依次发布其名下所有书（每本书各发最早 N 章），全程无 input()。"""
    from auto_login import load_accounts

    accounts = load_accounts()
    if not accounts:
        print(f"未找到 {ACCOUNTS_FILE} 或其中没有任何账号，无法运行多账号模式。")
        print(f"请先创建 {ACCOUNTS_FILE}，示例：")
        print('  { "accounts": [ { "id": "a1", "username": "手机号", "password": "密码", "books": ["书名1", "书名2"] } ] }')
        return

    if args.account:
        if args.account not in accounts:
            print(f"accounts.json 中找不到账号 {args.account}。可用账号: {list(accounts.keys())}")
            return
        targets = [accounts[args.account]]
    else:
        targets = list(accounts.values())

    count = int(args.count) if args.count else 1
    scheduled = not getattr(args, "now", False)
    schedule_time = getattr(args, "at", None) or "10:00"
    if scheduled:
        print(f"\n[模式] 启用平台侧【定时发布】：明天 {schedule_time} 统一上线（--now 可改回立即发布）")

    # --reset-to N：手动对齐账本（存稿里 ≤N 的章号全部记为已发布），不发任何章
    if getattr(args, "reset_to", None):
        from progress_lib import reset_to
        from auto_login import books_for
        n_reset = int(args.reset_to)
        for acct in targets:
            for book in books_for(acct):
                if args.book and book != args.book:
                    continue
                book_dir = os.path.join(CHAPTERS_DIR, book)
                if not os.path.isdir(book_dir):
                    continue
                print(f"\n[重置] 账号 [{acct['id']}] 书籍【{book}】→ 对齐到第 {n_reset} 章")
                try:
                    with _book_lock(book_dir):
                        reset_to(book_dir, n_reset)
                except (OSError, ValueError) as exc:
                    print(f"  [{book}] 无法对齐账本：{exc}")
        print("\n本轮账本对齐结束，具体结果见上方记录。")
        return

    export_backup = not getattr(args, "no_backup", False)
    for acct in targets:
        try:
            publish_account(acct, count=count, volume_num=args.volume, book_filter=args.book,
                            interactive=False, scheduled=scheduled, schedule_time=schedule_time,
                            export_backup=export_backup, keep_format=getattr(args, "keep_format", False),
                            headless_publish=not getattr(args, "visible", False))
        except BrowserLaunchError as exc:
            print(f"  [浏览器启动失败] {exc}")

    # —— 全部的书发完之后：输出每一本书还剩余多少章没发 ——
    print_remaining_summary(targets, book_filter=args.book)


def _positive_int(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请输入正整数") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def main():
    parser = argparse.ArgumentParser(description="番茄小说全自动发文脚本（支持多账号 / 无人值守 / 计划任务）")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--account", help="accounts.json 中的账号 ID（使用该账号的登录态与其书目）")
    target.add_argument("--all-accounts", action="store_true", help="依次跑完 accounts.json 中的全部账号")
    parser.add_argument("--book", help="只发该账号名下指定的一本书（默认发该账号 books 列表里的全部书）")
    parser.add_argument("--count", type=_positive_int, default=1, help="每本书本次发布的章节数（默认 1）")
    parser.add_argument("--volume", type=_positive_int, help="章节所属分卷号（不填则沿用平台当前分卷）")
    schedule = parser.add_mutually_exclusive_group()
    schedule.add_argument("--now", action="store_true", help="立即发布（默认定时到明天 10:00）")
    schedule.add_argument("--at", help="定时发布的时刻，格式 HH:MM（默认明天 10:00）")
    parser.add_argument("--reset-to", type=_positive_int, help="只对齐账本，把存稿里小于或等于该章号的章节记为已发布")
    parser.add_argument("--no-backup", action="store_true", help="账本模式下只记录进度，保留合并存稿，无需单章留底")
    parser.add_argument("--keep-format", action="store_true", help="保留原稿空行与缩进")
    parser.add_argument("--visible", action="store_true",
                        help="调试用：账号/全部账号无人值守流程临时使用可见浏览器（默认无头；GUI 可独立配置）")
    args = parser.parse_args()
    if args.at and not re.fullmatch(r"([01]?[0-9]|2[0-3]):[0-5][0-9]", args.at):
        parser.error("--at 必须为有效的 HH:MM 时间")
    if args.account or args.all_accounts:
        run_accounts(args)
        return
    if any((args.book, args.count != 1, args.volume, args.now, args.at, args.reset_to,
            args.no_backup, args.keep_format, args.visible)):
        parser.error("这些参数需要与 --account 或 --all-accounts 一起使用")
    run_interactive()


if __name__ == "__main__":
    main()
