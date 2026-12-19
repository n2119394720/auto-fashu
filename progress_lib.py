"""
progress_lib.py —— 大文件存稿 + 进度账本引擎
================================================
支持"一个 txt 里存很多章"的存稿模式（如平台导出文件：前面几行是导出头，
之后每章以独占一行的“第X章”开始）：

  - 内存拆章：按行首“第X章”标记把大文件切分，不落地任何拆分文件，大文件原样保留；
  - 进度账本：书目录下 .progress.json 记录已发布章号集合；
  - 发哪一章：取“存稿里有、账本里没有”的最早 count 章；
  - 发布方式：把这几章写成临时单章文件放进 chapters/.work/书名/，复用现有
    单章发布流水线（草稿接管/弹窗斩杀/定时发布全部照旧），成功后自动归档到
    uploaded/（= 发布留底），再更新账本、清理临时目录；
  - 失败/草稿：账本不动，下次运行自动续发（平台草稿会被“草稿接管”机制续上）。

命令行配套：
  python publish.py --account a1 --reset-to 115   # 手动对齐账本（平台已手发到115章）
  python publish.py --account a1 --no-backup       # 不留底（发布后不把章节文本存进 uploaded/）
"""
import glob
import json
import os
import re
import tempfile
from datetime import datetime

PROGRESS_FILE = ".progress.json"
WORK_DIR_NAME = ".work"

# 章标记行允许前导空白，其后可跟标题。
CHAPTER_TAG = r'第[^\S\r\n]*([0-9]+|[一二三四五六七八九十百零]+)[^\S\r\n]*章'
MARKER = re.compile(r'^[^\S\r\n]*' + CHAPTER_TAG, re.M)

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100}


def cn_to_int(s):
    """汉字数字 → int（支持到 999，如 一百零二）；阿拉伯数字直接转；失败返回 None。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total, num, ok = 0, 0, False
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            ok = True
        elif ch in _CN_UNITS:
            total += (num if num else 1) * _CN_UNITS[ch]
            num = 0
            ok = True
        else:
            return None
    if not ok:
        return None
    return total + num


def read_text_lenient(path, *, first_line=False, strict=False):
    """读取 UTF-8（含 BOM）或 GBK 存稿，可选择仅仅读取首行。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            with open(path, "r", encoding=encoding) as f:
                return f.readline() if first_line else f.read()
        except UnicodeDecodeError:
            continue
    if strict:
        raise ValueError(f"{os.path.basename(path)} 无法按 UTF-8 或 GBK 解码")
    with open(path, "r", encoding="gbk", errors="replace") as f:
        return f.readline() if first_line else f.read()


def split_chapters(text):
    """把全文按行首“第X章”标记拆成 [(章号, 标题, 正文), ...]。
    - 第一个标记之前的文本（导出头等）自动丢弃；
    - 标记行本身不属于正文（发布时章节标题走标题栏）；
    - 标题 = 标记行“第X章”之后的同段文字（常见为空）。"""
    lines = text.splitlines()
    marks = []
    for idx, line in enumerate(lines):
        heading = MARKER.match(line)
        number = cn_to_int(heading[1]) if heading else None
        if number:
            title = line[heading.end():].lstrip(" \t：:、").strip()
            marks.append((idx, number, title))
    out = []
    for k, (idx, number, title) in enumerate(marks):
        start = idx + 1
        end = marks[k + 1][0] if k + 1 < len(marks) else len(lines)
        while start < end and not lines[start].strip():
            start += 1
        while end > start and not lines[end - 1].strip():
            end -= 1
        out.append((number, title, "\n".join(lines[start:end])))
    return out


def _single_file_fallback(path, text):
    """整个文件没有“第X章”标记：按现有管线规则从文件名/首行推断章号，整文件视为一章。"""
    raw = os.path.splitext(os.path.basename(path))[0]
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""

    num, title = "", ""
    m = re.search(r'第\s*([0-9]+|[一二三四五六七八九十百零]+)\s*章[\s_：:]*(.*)', raw)
    if m:
        num, title = m.group(1), (m.group(2) or "").strip()
    m2 = re.match(r'第\s*([0-9]+|[一二三四五六七八九十百零]+)\s*章[\s：:]*(.*)', first)
    if m2:
        num = num or m2.group(1)
        title = title or (m2.group(2) or "").strip()
    if not num:
        m3 = re.match(r'^\s*([0-9]+)', raw)
        num = m3.group(1) if m3 else ""
    if not num:
        print(f"    [跳过] {os.path.basename(path)}：找不到“第X章”标记，无法确定章号（请在文件首行加“第X章”）")
        return []

    body = lines
    if body and re.match(r'第\s*[0-9一二三四五六七八九十百零]+\s*章', body[0].strip()):
        body = body[1:]
    while body and not body[0].strip():
        body = body[1:]
    if not title:
        title = f"第{num}章"
    n = int(num) if num.isdigit() else cn_to_int(num)
    if not n:
        return []
    return [(n, title, "\n".join(body))]


def build_chapter_index(book_dir):
    """索引一个书目录里的全部 txt：{章号: (标题, 正文, 来源文件)}。
    多章大文件逐章拆开；单章文件原样；同章号出现在多个文件时保留修改时间较新的并提示。"""
    index = {}
    for path in sorted(glob.glob(os.path.join(book_dir, "*.txt"))):
        text = read_text_lenient(path, strict=True)
        mt = os.path.getmtime(path)
        chapters = split_chapters(text) if MARKER.search(text) else _single_file_fallback(path, text)
        if len(chapters) == 1:
            raw_name = os.path.splitext(os.path.basename(path))[0]
            filename_heading = re.search(CHAPTER_TAG, raw_name)
            if filename_heading and cn_to_int(filename_heading[1]) != chapters[0][0]:
                raise ValueError(f"{os.path.basename(path)} 的文件名与正文首行章号不一致")
        for num, title, content in chapters:
            if num in index:
                old_src = index[num][2]
                if old_src == path:
                    raise ValueError(f"{os.path.basename(path)} 中出现重复的第{num}章")
                if mt > os.path.getmtime(old_src):
                    print(f"    [提示] 第{num}章同时存在于 {os.path.basename(old_src)} 与 {os.path.basename(path)}，采用较新的")
                    index[num] = (title, content, path)
            else:
                index[num] = (title, content, path)
    return index


def bigfile_present(book_dir):
    """书目录下是否存在“多章大文件”（≥2 个行首“第X章”标记）。"""
    for path in glob.glob(os.path.join(book_dir, "*.txt")):
        markers = MARKER.finditer(read_text_lenient(path))
        if next(markers, None) and next(markers, None):
            return True
    return False


def uses_ledger(book_dir):
    return os.path.isfile(progress_path(book_dir)) or bigfile_present(book_dir)


def progress_path(book_dir):
    return os.path.join(book_dir, PROGRESS_FILE)


def load_progress(book_dir):
    p = progress_path(book_dir)
    if not os.path.exists(p):
        return {"published": []}
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        entries = data.get("published", []) if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("published 应为章号列表")
        numbers = []
        for entry in entries:
            if type(entry) is not int and not (isinstance(entry, str) and entry.isdecimal()):
                raise ValueError("账本含有无效章号")
            number = int(entry)
            if number <= 0:
                raise ValueError("账本章号须大于零")
            numbers.append(number)
        data["published"] = sorted(set(numbers))
        return data
    except (ValueError, OSError) as exc:
        raise ValueError(f"无法读取进度账本 {p}，请核对文件：{exc}") from exc


def save_progress(book_dir, published):
    p = progress_path(book_dir)
    data = {"published": sorted(set(published)),
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=book_dir, prefix=".progress-", suffix=".tmp",
                                         mode="w", encoding="utf-8", delete=False) as f:
            temp_path = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, p)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
    return data


def reset_to(book_dir, n, index=None):
    """把账本手动对齐到“已发到第 n 章”：存稿里 ≤n 的章号全部记为已发布。"""
    idx = index if index is not None else build_chapter_index(book_dir)
    prog = load_progress(book_dir)
    merged = sorted(set(prog.get("published", [])) | {x for x in idx if x <= n})
    data = save_progress(book_dir, merged)
    top = max(merged) if merged else 0
    print(f"  [账本] 已对齐到第{n}章（当前记录已发最高：第{top}章）→ {progress_path(book_dir)}")
    return data


def materialize_chapters(book_dir, work_root, picks):
    """把待发章节写成临时单章文件（首行自带“第X章 标题”，正文在后）。
    picks: [(num, title, content, src)]；返回 [(num, 临时文件路径)]。"""
    sub = os.path.join(work_root, os.path.basename(os.path.normpath(book_dir)) or "book")
    os.makedirs(sub, exist_ok=True)
    out = []
    for num, title, content, _src in picks:
        name = f"{num:03d} 第{num}章 {title}".rstrip() + ".txt"
        name = re.sub(r'[\\/:*?"<>|]', '', name)
        fp = os.path.join(sub, name)
        with open(fp, "w", encoding="utf-8") as f:
            f.write(f"第{num}章{(' ' + title) if title else ''}\n\n")
            f.write(content)
            if not content.endswith("\n"):
                f.write("\n")
        out.append((num, fp))
    return out


def _next_chapter_from_files(txt_paths):
    """文件模式：取剩余 TXT 中最小的可识别章号。"""
    best = None
    for path in txt_paths:
        raw = os.path.splitext(os.path.basename(path))[0]
        match = re.search(CHAPTER_TAG, raw) or re.match(r'^\s*([0-9]+)', raw)
        if not match:
            match = MARKER.match(read_text_lenient(path, first_line=True))
        number = cn_to_int(match[1]) if match else None
        if number and (best is None or number < best):
            best = number
    return best


def book_remaining(book_dir):
    """统计一本书目录下还有多少章没发（发完全部书后的总览用）。

    - 账本模式（书目录有 .progress.json，或含有“多章大文件”）：
      剩余 = 存稿里有、账本未记的章；next = 其中最小（下一待发）章号；
    - 文件模式（每章一个独立 txt，已发的文件已被移走归档）：
      剩余 = 目录里还剩下的 txt 文件数；next = 其中最小章号。

    返回 (剩余章数, 下一待发章号或None)；目录不存在时返回 (0, None)。
    """
    if not os.path.isdir(book_dir):
        return 0, None
    if uses_ledger(book_dir):
        published = set(load_progress(book_dir)["published"])
        index = build_chapter_index(book_dir)
        pending = [n for n in sorted(index) if n not in published]
        return len(pending), (pending[0] if pending else None)
    txts = glob.glob(os.path.join(book_dir, "*.txt"))
    return len(txts), _next_chapter_from_files(txts)
