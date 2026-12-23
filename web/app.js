/* ============================================================
   时序红笺 — 前端逻辑
   与 main_webview.py 的 Api 契约保持一致（方法名/参数顺序不变）
   ============================================================ */
(() => {
'use strict';

const $ = (id) => document.getElementById(id);
const api = () => (window.pywebview ? window.pywebview.api : null);
const hasKernal = () => !!window.pywebview;

/* ---------- 全局状态 ---------- */
let currentBooks = [];
let bulkAccounts = [];
let isBusy = false;
let busyMode = null; // 'login' | 'single' | 'bulk' | 'replace'
let headlessPublish = true;
let headlessSaveInFlight = false;

/* ============================================================
   主题（深浅双主题，localStorage 持久化）
   ============================================================ */
function applyTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    try { localStorage.setItem('fap-theme', theme); } catch (e) {}
    $('theme-icon').setAttribute('href', theme === 'dark' ? '#i-sun' : '#i-moon');
}
try { applyTheme(localStorage.getItem('fap-theme') || 'dark'); } catch (e) { applyTheme('dark'); }
$('btn-theme').addEventListener('click', () => {
    applyTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
});

/* ============================================================
   页签切换
   ============================================================ */
$('tabs').addEventListener('click', (e) => {
    const btn = e.target.closest('.tab');
    if (!btn || isBusy) return;
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('on'));
    document.querySelectorAll('.pane').forEach(p => p.classList.remove('on'));
    btn.classList.add('on');
    $('pane-' + btn.dataset.tab).classList.add('on');
});

/* ============================================================
   日志（Python 端通过 evaluate_js 调用 window.appendLog / window.updateProgress）
   ============================================================ */
function updateLogCount() {
    const n = $('log').querySelectorAll('.log-line').length;
    $('log-count').textContent = n ? `${n} 行` : '';
}
window.appendLog = function (msg, colorClass = 'text-gray-300') {
    const div = document.createElement('div');
    div.className = 'log-line ' + String(colorClass).replace(/\s+/g, ' ');
    div.textContent = msg;
    $('log').appendChild(div);
    $('log').scrollTop = $('log').scrollHeight;
    updateLogCount();
};
window.updateProgress = function (current, total) {
    if (!total || total <= 0) return;
    const percent = Math.min(100, Math.round((current / total) * 100));
    $('progress').classList.add('show');
    $('progress-bar').style.width = percent + '%';
    $('progress-text').textContent = `${current}/${total}`;
};

/* ---------- 日志控制台交互 ---------- */
$('btn-clear').addEventListener('click', () => {
    $('log').innerHTML = '<div class="log-line">&gt; 运行日志已被清空。</div>';
    updateLogCount();
});

/* 日志区高度：拖拽顶边手柄调节（localStorage 持久化），折叠/展开保留 */
const LOG_MIN = 64, LOG_DEFAULT = 232;
let logHeight = 0;
try { logHeight = parseInt(localStorage.getItem('fap-log-height'), 10) || 0; } catch (e) { logHeight = 0; }
if (logHeight) $('logbar').style.height = logHeight + 'px';

$('log-resizer').addEventListener('mousedown', (e) => {
    e.preventDefault();
    const bar = $('logbar'), rz = $('log-resizer');
    if (bar.classList.contains('collapsed')) setLogCollapsed(false);
    if (!logHeight) logHeight = bar.offsetHeight;
    bar.classList.add('no-anim');
    rz.classList.add('active');
    document.body.style.cursor = 'row-resize';
    document.body.style.userSelect = 'none';
    const onMove = (ev) => {
        const h = Math.max(LOG_MIN, Math.min(Math.floor(window.innerHeight * 0.85), window.innerHeight - ev.clientY));
        logHeight = h;
        bar.style.height = h + 'px';
    };
    const onUp = () => {
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
        bar.classList.remove('no-anim');
        rz.classList.remove('active');
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        try { localStorage.setItem('fap-log-height', String(logHeight)); } catch (err) {}
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
});

$('btn-export-log').addEventListener('click', async () => {
    const lines = [...$('log').querySelectorAll('.log-line')].map(d => d.textContent).filter(t => t.trim());
    if (lines.length === 0) { window.appendLog('[导出] 日志为空，没有可导出的内容', 'text-gray-500'); return; }
    if (!hasKernal()) {
        const blob = new Blob([lines.join('\n')], { type: 'text/plain;charset=utf-8' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `gui_log_${new Date().toISOString().slice(0, 19).replace(/[T:]/g, '')}.txt`;
        a.click();
        URL.revokeObjectURL(a.href);
        return;
    }
    try {
        const res = await api().save_log_export(lines);
        if (res && res.error) showModal('日志导出失败', res.error, true, false);
    } catch (e) {
        window.appendLog(`日志导出异常：${e}`, 'text-red-500');
    }
});
/* 折叠 / 展开（与拖拽高度互不覆盖） */
function setLogCollapsed(collapsed) {
    const bar = $('logbar');
    bar.classList.toggle('collapsed', collapsed);
    if (collapsed) {
        bar.dataset.prevH = bar.style.height || '';
        bar.style.height = '';
    } else {
        bar.style.height = bar.dataset.prevH || (logHeight ? logHeight + 'px' : '');
    }
    $('log-toggle-icon').setAttribute('href', collapsed ? '#i-chev-u' : '#i-chev-d');
    try { localStorage.setItem('fap-log-collapsed', collapsed ? '1' : ''); } catch (e) {}
}
$('btn-log-toggle').addEventListener('click', () => {
    setLogCollapsed(!$('logbar').classList.contains('collapsed'));
});
try {
    if (localStorage.getItem('fap-log-collapsed') === '1') setLogCollapsed(true);
} catch (e) {}

/* ============================================================
   弹窗（Promise）：showModal(title, message, isError, showCancel)
   ============================================================ */
window.showModal = function (title, message, isError = false, showCancel = true) {
    return new Promise((resolve) => {
        const modal = $('modal');
        const icon = $('modal-icon');
        icon.className = 'modal-icon ' + (isError ? 'e' : 'q');
        icon.querySelector('use').setAttribute('href', isError ? '#i-x' : '#i-check');
        $('modal-title').textContent = title;
        $('modal-msg').textContent = message;
        $('modal-cancel').style.display = showCancel ? '' : 'none';

        modal.classList.add('show');

        const cleanup = (val) => {
            modal.classList.remove('show');
            $('modal-ok').onclick = null;
            $('modal-cancel').onclick = null;
            $('modal-x').onclick = null;
            resolve(val);
        };
        $('modal-ok').onclick = () => cleanup(true);
        $('modal-cancel').onclick = () => cleanup(false);
        $('modal-x').onclick = () => cleanup(showCancel ? false : true);
    });
};

/* ============================================================
   状态指示 & 忙碌锁
   ============================================================ */
function setPill(cls, text) {
    const pill = $('status-pill');
    pill.classList.remove('ok', 'run', 'err');
    if (cls) pill.classList.add(cls);
    $('status-text').textContent = text;
}
async function checkState() {
    if (!hasKernal()) return;
    if (isBusy) return;
    const account = $('account-select').value;
    let ok;
    try { ok = await api().check_login_state(account || null); }
    catch (e) { window.appendLog(`读取账号凭证失败：${e}`, 'text-red-500'); return; }
    if (isBusy) return;
    if (ok) setPill('ok', '有登录凭证');
    else setPill('err', '未登录');
}

const BUSY_LABELS = {
    login: '等待登录完成…',
    single: '正在后台疯狂爆更…',
    bulk: '多账号批量发文运行中…',
    replace: '正在处理章节替换…',
};
function syncHeadlessControl() {
    const box = $('headless-publish-check');
    if (!box) return;
    box.checked = headlessPublish;
    box.disabled = isBusy || headlessSaveInFlight;
}

function setHeadlessSetting(enabled) {
    const box = $('headless-publish-check');
    if (!box || isBusy || headlessSaveInFlight) {
        syncHeadlessControl();
        return;
    }
    const desired = !!enabled;
    if (desired === headlessPublish) {
        syncHeadlessControl();
        return;
    }
    headlessSaveInFlight = true;
    syncHeadlessControl();
    // 串行处理：保存期间不接受第二次修改；失败时回到后端最后确认的值。
    Promise.resolve().then(async () => {
        try {
            const result = await api().set_headless_publish(desired);
            if (!result || result.ok !== true || result.headless_publish !== desired) {
                throw new Error((result && result.error) || '保存无头发文设置失败');
            }
            headlessPublish = desired;
        } catch (e) {
            window.appendLog(`无头发文设置未保存：${e && e.message ? e.message : e}`, 'text-red-400');
        } finally {
            headlessSaveInFlight = false;
            syncHeadlessControl();
        }
    });
}
$('headless-publish-check').addEventListener('change', (e) => {
    setHeadlessSetting(e.target.checked);
    syncHeadlessControl();
});

function setBusy(mode) {
    isBusy = true;
    busyMode = mode;
    document.body.classList.add('busy');
    syncHeadlessControl();
    const all = document.querySelectorAll('.content .btn, .content .icon-btn, .content select, .content input, .content .chip, .topbar .btn, .topbar select, #btn-login');
    all.forEach(el => { el.disabled = true; });
    if (mode === 'login') {
        $('btn-start-label').textContent = BUSY_LABELS.login;
        setPill('run', '登录中');
    } else if (mode === 'single' || mode === 'bulk') {
        $('btn-start-label').textContent = BUSY_LABELS[mode];
        setPill('run', '运行中');
    } else if (mode === 'replace') {
        setPill('run', '替换中');
    }
}
function setIdle() {
    isBusy = false;
    busyMode = null;
    document.body.classList.remove('busy');
    document.querySelectorAll('.content .btn, .content .icon-btn, .content select, .content input, .content .chip, .topbar .btn, .topbar select, #btn-login')
        .forEach(el => { el.disabled = false; });
    syncHeadlessControl();
    $('btn-start-label').textContent = '启动全自动发文';
    checkState();
}

/* ============================================================
   数据加载
   ============================================================ */
async function loadAccounts() {
    try {
        const accts = await api().get_accounts() || [];
        const sel = $('account-select');
        const prev = sel.value;
        sel.innerHTML = '<option value="">默认账号（state.json）</option>';
        accts.forEach(a => {
            const o = document.createElement('option');
            o.value = a.id;
            o.textContent = (a.books && a.books.length) ? `${a.id} → ${a.books.join('、')}` : a.id;
            sel.appendChild(o);
        });
        sel.value = prev;
    } catch (e) {}
}

async function loadAccountStates() {
    const box = $('account-states');
    let states = [];
    try { states = (await api().get_account_states()) || []; } catch (e) {
        box.innerHTML = `<span class="sub">读取失败：${e}</span>`;
        return;
    }
    box.innerHTML = '';
    if (!states.length) { box.innerHTML = '<span class="sub">（无可用账号）</span>'; return; }
    states.forEach(s => {
        const row = document.createElement('div');
        row.className = 'state-row ' + (s.has_state ? 'ok' : 'bad');
        row.title = s.state_file;
        const idText = s.id === '(default)' ? '默认账号' : s.id;
        row.innerHTML =
            `<span class="s-dot"></span>` +
            `<span class="s-id">${idText}</span>` +
            `<span class="s-state">${s.has_state ? '有效' : '未登录'}</span>` +
            `<span class="s-detail">${s.has_state ? `更新于 ${s.updated}` : s.state_file}</span>`;
        box.appendChild(row);
    });
}

async function renderBulkAccounts() {
    const box = $('bulk-accounts');
    box.innerHTML = '';
    try { bulkAccounts = (await api().get_accounts()) || []; } catch (e) { bulkAccounts = []; }
    if (!bulkAccounts.length) {
        $('bulk-accounts-hint').style.display = '';
        box.innerHTML = '<span class="sub">（无账号）</span>';
        return;
    }
    $('bulk-accounts-hint').style.display = 'none';
    bulkAccounts.forEach(a => {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'chip on';
        chip.dataset.id = a.id;
        chip.innerHTML = `${a.id}<span class="chip-books">${(a.books || []).length ? a.books.length + ' 本' : '未配置'}</span>`;
        chip.title = (a.books && a.books.length) ? `负责书目：${a.books.join('、')}` : '⚠ 未配置书目（books 字段）';
        chip.addEventListener('click', () => chip.classList.toggle('on'));
        box.appendChild(chip);
    });
}

async function refreshBooks() {
    const sel = $('book-select');
    sel.innerHTML = '<option value="">扫描中…</option>';
    $('book-status').textContent = '';
    $('refresh-icon').classList.add('spin');
    try {
        currentBooks = (await api().get_books()) || [];
        sel.innerHTML = '';
        if (!currentBooks.length) {
            sel.innerHTML = $('source-dir-text').dataset.configured === '1'
                ? '<option value="">草稿目录下暂无未发完的小说</option>'
                : '<option value="">请先选择草稿来源目录</option>';
            $('published-volume-status').textContent = '0';
            $('align-book-label').textContent = '未选择';
            return;
        }
        currentBooks.forEach((b, i) => {
            const o = document.createElement('option');
            o.value = String(i);
            o.textContent = `${b.name}（${b.count} 章未发）`;
            sel.appendChild(o);
        });
        sel.value = '0';
        updateBookStatus();
    } catch (e) {
        sel.innerHTML = '<option value="">读取书目失败</option>';
        window.appendLog(`[GUI错误] 刷新小说列表失败: ${e}`, 'text-red-500');
    } finally {
        setTimeout(() => $('refresh-icon').classList.remove('spin'), 400);
    }
}

function updateBookStatus() {
    const idx = parseInt($('book-select').value, 10);
    const book = currentBooks[idx];
    if (book) {
        $('published-volume-status').textContent = String(Math.max(0, Number(book.published_volumes) || 0));
        $('book-status').textContent = `共 ${book.count} 章待发`;
        $('align-book-label').textContent = book.name;
    } else {
        $('published-volume-status').textContent = '0';
        $('align-book-label').textContent = '未选择';
    }
}
$('book-select').addEventListener('change', updateBookStatus);
$('btn-refresh').addEventListener('click', refreshBooks);

/* ---------- 排版规范弹窗 ---------- */
$('btn-example').addEventListener('click', () => {
    showModal('TXT 文本排版规范', `⚠️ 重要：TXT 文件的第一行必须包含「第某章」和「本章标题」！
否则自动化脚本无法识别标题并会卡住运行。

【正确的排版示例】：

第71章 断臂

距离秦北望在归名碑前站了一整夜，又过去了三天。

北京，陆军总医院特勤病区。这里是国内最顶级的军事医疗中心，地下三层有一个不在任何公开楼层指引上的封闭病房区。

他盯着天花板。
……（正文内容）`, false, false);
});

/* ============================================================
   目录配置
   ============================================================ */
function syncDirRows() {
    const src = $('source-dir-text'), arc = $('archive-dir-text');
    $('source-row').classList.toggle('has-value', !!src.dataset.configured);
    $('archive-row').classList.toggle('has-value', !!arc.dataset.configured);
}
$('btn-choose-source-dir').addEventListener('click', async () => {
    if (isBusy) return;
    const dir = await api().choose_dir('source_dir');
    if (dir) {
        $('source-dir-text').textContent = dir;
        $('source-dir-text').dataset.configured = '1';
        syncDirRows();
        window.appendLog(`[SYSTEM] 草稿核心库挂载成功: ${dir}`, 'text-green-400');
        refreshBooks();
    }
});
$('btn-choose-dir').addEventListener('click', async () => {
    if (isBusy) return;
    const dir = await api().choose_dir('archive_dir');
    if (dir) {
        $('archive-dir-text').textContent = dir;
        $('archive-dir-text').dataset.configured = '1';
        syncDirRows();
        window.appendLog(`[SYSTEM] 归档保存点挂载成功: ${dir}`, 'text-green-400');
    }
});
$('btn-open-source').addEventListener('click', async () => {
    if (isBusy) return;
    if (!$('source-dir-text').dataset.configured) {
        showModal('核心路径校验', '尚未设置草稿来源目录！\n请先点击【选择目录】配置。', true, false);
        return;
    }
    await api().open_source_folder();
});
$('btn-open-data').addEventListener('click', async () => {
    if (isBusy) return;
    if (!$('archive-dir-text').dataset.configured) {
        showModal('核心路径校验', '尚未设置归档目录！\n请先点击【选择目录】配置。', true, false);
        return;
    }
    await api().open_data_folder();
});

/* ============================================================
   登录
   ============================================================ */
$('btn-login').addEventListener('click', async () => {
    if (isBusy) return;
    setBusy('login');
    try {
        const acct = $('account-select').value;
        await api().do_login(acct || null);
        loadAccountStates();
    } finally {
        setIdle();
    }
});
$('account-select').addEventListener('change', checkState);

/* ============================================================
   定时时刻标签
   ============================================================ */
function bindTimeLabel(timeId, labelId) {
    $(timeId).addEventListener('input', () => {
        if ($(timeId).value) $(labelId).textContent = $(timeId).value;
    });
}
bindTimeLabel('schedule-time', 'schedule-time-label');
bindTimeLabel('bulk-schedule-time', 'bulk-schedule-time-label');

/* ============================================================
   单本发文
   ============================================================ */
function optionalPositiveInt(input) {
    if (input.validity.badInput) return NaN;
    if (!input.value) return null;
    const v = Number(input.value);
    return Number.isSafeInteger(v) && v > 0 ? v : NaN;
}

$('btn-start').addEventListener('click', async () => {
    if (isBusy) return;
    if (!$('source-dir-text').dataset.configured || !$('archive-dir-text').dataset.configured) {
        showModal('应用预检未通过', '草稿来源目录与归档目录均不能为空！\n请先在「单本发文」页顶部完成 2 个目录配置。', true, false);
        return;
    }
    const idx = parseInt($('book-select').value, 10);
    const book = currentBooks[idx];
    if (!book) {
        showModal('请选择书籍', '请先刷新书目并选择要发布的书籍。\n（目录为空时请先点【选择目录】并【刷新】）', true, false);
        return;
    }
    const pCountRaw = optionalPositiveInt($('publish-count'));
    const vNum = optionalPositiveInt($('volume-num'));
    if (Number.isNaN(pCountRaw) || Number.isNaN(vNum)) {
        showModal('输入有误', '发布数量和卷号必须留空或填写正整数。', true, false);
        return;
    }
    const pCount = pCountRaw === null ? null : Math.min(pCountRaw, book.count);

    const scheduleOn = $('schedule-check').checked;
    const scheduleAt = $('schedule-time').value || '10:00';
    const noBackup = $('no-backup-check') ? $('no-backup-check').checked : false;
    const keepFormat = $('keep-format-check') ? $('keep-format-check').checked : false;

    setBusy('single');
    try {
        const acct = $('account-select').value;
        const result = await api().start_publish(book.name, pCount, vNum, acct || null, scheduleOn, scheduleAt, noBackup, keepFormat);
        if (result && result.error) await showModal('发文已停止', result.error, true, false);
        else {
            const done = result && Number.isInteger(result.done) ? result.done : 0;
            window.appendLog(`✅ 单本发文完成：《${book.name}》成功 ${done} 章`, 'text-green-400 font-bold');
        }
    } catch (e) {
        window.appendLog(`发文异常：${e}`, 'text-red-500');
    } finally {
        setIdle();
        refreshBooks();
        loadAccountStates();
    }
});

/* ============================================================
   多账号批量发文
   ============================================================ */
$('btn-bulk-start').addEventListener('click', async () => {
    if (isBusy) return;
    if (!$('source-dir-text').dataset.configured || !$('archive-dir-text').dataset.configured) {
        showModal('应用预检未通过', '批量发文需要草稿来源目录与归档目录都已配置！\n请先切换到「单本发文」页完成 2 个目录配置。', true, false);
        return;
    }
    if (!bulkAccounts.length) {
        showModal('无法批量发文', '未检测到 accounts.json 中的账号。\n请先创建 accounts.json（参考 README 配置指南）。', true, false);
        return;
    }
    const rawCount = $('bulk-count').value;
    let count = 1;
    if (rawCount) {
        const parsed = optionalPositiveInt($('bulk-count'));
        if (Number.isNaN(parsed)) { showModal('输入有误', '每本书发布章数必须为正整数。', true, false); return; }
        count = parsed;
    }
    const vNum = optionalPositiveInt($('bulk-volume-num'));
    if (Number.isNaN(vNum)) { showModal('输入有误', '目标分卷号必须留空或填写正整数。', true, false); return; }

    const selectedIds = [...document.querySelectorAll('#bulk-accounts .chip.on')].map(c => c.dataset.id);
    const scheduleOn = $('bulk-schedule-check').checked;
    const scheduleAt = $('bulk-schedule-time').value || '10:00';
    const noBackup = $('bulk-nobackup-check').checked;
    const keepFormat = $('bulk-keepformat-check').checked;

    const scope = selectedIds.length ? `选中的 ${selectedIds.length} 个账号（${selectedIds.join('、')}）` : '全部账号';
    const confirmed = await showModal('确认批量发文',
        `${scope} × 每本书各发最早 ${count} 章\n` +
        `定时上线：${scheduleOn ? `明天 ${scheduleAt}` : '立即发布'}　目标分卷：${vNum ? `第${vNum}卷` : '不切卷'}\n` +
        `不留底：${noBackup ? '是' : '否'}　保留原稿格式：${keepFormat ? '是' : '否'}\n\n` +
        '登录态过期的账号会自动跳过，不影响其余账号。确认开始？');
    if (!confirmed) return;

    setBusy('bulk');
    try {
        const result = await api().start_bulk_publish(selectedIds, count, vNum, scheduleOn, scheduleAt, noBackup, keepFormat);
        if (result && result.error) {
            await showModal('批量发文已停止', result.error, true, false);
        } else if (result) {
            const lines = (result.accounts || []).map(a =>
                a.skipped ? `  ${a.id}: 跳过（${a.skipped}）` : `  ${a.id}: 成功 ${a.published} 章`).join('\n');
            await showModal('批量发文完成',
                `共成功发布 ${result.published} 章：\n${lines}\n\n剩余章节统计见日志【发完总览】。`, false, false);
        }
    } catch (e) {
        window.appendLog(`批量发文异常：${e}`, 'text-red-500');
        await showModal('批量发文异常', String(e), true, false);
    } finally {
        setIdle();
        refreshBooks();
        loadAccountStates();
    }
});

/* ============================================================
   替换已发布章节
   ============================================================ */
$('btn-preview-replacement').addEventListener('click', async () => {
    if (isBusy) return;
    const book = $('replacement-book').value.trim();
    if (!book) { showModal('请填写书名', '请输入番茄作家后台显示的完整书名。', true, false); return; }
    const aiUsage = $('replacement-ai').value;
    if (!aiUsage) {
        showModal('请选择 AI 使用情况', '番茄提交修改时需要此声明。\n请选择本批修订稿是否使用 AI。', true, false);
        return;
    }
    const account = $('account-select').value;
    setBusy('replace');
    try {
        const preview = await api().preview_replacement(book, account || null, aiUsage);
        if (!preview) return;
        if (preview.error) {
            await showModal('无法预览修订稿', preview.error, true, false);
            return;
        }
        const chapters = (preview.chapters || []).map(c =>
            `第${c.number}章${c.title ? ` · ${c.title}` : ''}（${c.characters} 字符）\n  ${c.filename}`).join('\n');
        const confirmed = await showModal('确认替换已发布章节',
            `账号：${account || '默认账号'}\n目标作品：《${preview.book}》\n使用 AI：${aiUsage}\n\n${chapters}\n\n` +
            '将按修订稿替换章节标题与正文（修订稿未写新标题时保留原标题），保留原章号与分卷。\n确认后将在番茄后台提交原章节的修改。');
        if (!confirmed) return;
        const result = await api().start_replacement();
        const skipped = (result.skipped || []);
        const skippedNote = skipped.length
            ? `\n\n未替换成功的章节共 ${skipped.length} 章：\n` + skipped.join('\n') +
              (result.skipped_report ? `\n（清单已记录到 ${result.skipped_report}）` : '')
            : '';
        if (result.error) {
            const progress = Number.isInteger(result.done) ? `已处理 ${result.done} / ${result.total} 章。\n` : '';
            await showModal('替换已停止', progress + result.error + skippedNote, true, false);
        } else {
            await showModal('替换处理完成',
                `已处理 ${result.done} / ${result.total} 章（含标题与正文均相同、未重复提交的章节）。\n提交成功不代表已生效，请以番茄后台审核状态为准。${skippedNote}`, false, false);
        }
    } catch (e) {
        window.appendLog(`章节替换异常：${e}`, 'text-red-500');
        await showModal('章节替换异常', String(e), true, false);
    } finally {
        await api().clear_replacement_preview().catch(() => {});
        setIdle();
    }
});

/* ============================================================
   账本对齐 & 凭证刷新
   ============================================================ */
$('btn-align').addEventListener('click', async () => {
    if (isBusy) return;
    const idx = parseInt($('book-select').value, 10);
    const book = currentBooks[idx];
    if (!book) {
        showModal('请选择书籍', '请先在「单本发文」页刷新并选中要操作的书，再执行账本对齐。', true, false);
        return;
    }
    const parsed = optionalPositiveInt($('align-chapter'));
    if (Number.isNaN(parsed)) {
        showModal('输入有误', '对齐章号必须填写正整数。', true, false);
        return;
    }
    const confirmed = await showModal('确认账本对齐',
        `将把【${book.name}】存稿里第 1 ~ ${parsed} 章全部记为"已发布"，不会发布任何章节。\n\n` +
        '仅当你在番茄后台已手动发过这些章节时才需要此操作；否则会导致这些章节被永久跳过。');
    if (!confirmed) return;
    try {
        const result = await api().align_ledger(book.name, parsed);
        if (result && result.error) {
            await showModal('账本对齐失败', result.error, true, false);
            return;
        }
        await showModal('账本对齐完成',
            `【${book.name}】已对齐到第 ${parsed} 章${result.recorded_top ? `（账本当前最高已发：第 ${result.recorded_top} 章）` : ''}。\n下次自动发文将从其后继续。`, false, false);
        refreshBooks();
    } catch (e) {
        await showModal('账本对齐异常', String(e), true, false);
    }
});
$('btn-refresh-states').addEventListener('click', loadAccountStates);

/* ============================================================
   启动
   ============================================================ */
window.addEventListener('pywebviewready', async function () {
    window.appendLog('>>> UI 框架加载成功，已连接 Python 内核 🚀', 'text-accent-400 font-bold');
    try {
        const config = await api().get_config();
        headlessPublish = !(config && config.headless_publish === false);
        if (config && config.source_dir) {
            $('source-dir-text').textContent = config.source_dir;
            $('source-dir-text').dataset.configured = '1';
        }
        if (config && config.archive_dir) {
            $('archive-dir-text').textContent = config.archive_dir;
            $('archive-dir-text').dataset.configured = '1';
        }
        syncDirRows();
    } catch (e) {}
    syncHeadlessControl();
    loadAccounts();
    loadAccountStates();
    renderBulkAccounts();
    refreshBooks();
    checkState();
});

/* 非 pywebview 环境（直接浏览器打开）提示 */
setTimeout(() => {
    if (!hasKernal()) {
        window.appendLog('⚠ 当前未连接到 Python 内核：请通过 python main_webview.py 启动完整界面', 'text-yellow-400');
    }
}, 2500);

})();
