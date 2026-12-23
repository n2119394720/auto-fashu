# 番茄自动发文助手（fanqie_auto_publish）🍅⚡

基于 **Playwright + pywebview** 的本地自动化工具：把本地 `chapters/` 目录中按书归类的 `.txt` 章节存稿，一键批量发布到 [番茄小说作家后台](https://fanqienovel.com/writer)。支持 **多账号、无人值守、定时发布、断点续发、已发章节替换**，自带图形界面（GUI）与终端命令行两套入口。

> ⚠️ **使用范围**：本工具仅供作者批量发布与维护**自己账号名下**的章节稿件。请遵守番茄小说平台《作者协议》与内容安全规范，切勿用于刷量、灌水或任何其他不当用途。详见文末[免责声明](#免责声明)。

---

## 核心特性

| 特性 | 说明 |
| --- | --- |
| 🖥️ GUI + CLI 双入口 | `main_webview.py` 提供本地图形窗口（页签式布局：单本发文 / 批量发文 / 章节替换 / 账本与账号，深浅双主题，零 CDN 离线可用，底部日志控制台 + 进度条 + 导出）；终端命令支持完全无人值守，两套入口共用同一条发文管线 |
| 🔑 多账号自动登录 | `accounts.json` 配置手机号 + 密码，逐个自动填表登录，每个账号独立保存 `state_<id>.json`；遇滑块验证暂停提示人工拖动，失败自动降级为纯手动登录，流程永不卡死 |
| 📚 多书隔离管理 | 每本书一个 `chapters/` 子目录，自动扫描列出；发布成功自动归档到 `uploaded/<书名>/`（可按卷建子目录），多本书永不混乱 |
| ⏯️ 断点续发（草稿接管） | 平台已有**草稿**状态的同号章节 → 自动接管编辑补全；已发布 / 定时 / 审核中章节 → 跳过，**绝不覆盖** |
| 🧾 大文件多章账本 | GUI 和命令行均可按章处理合并 TXT（每章以行首「第X章」为标记，支持汉字数字），`.progress.json` 逐章记录已确认提交的章号 |
| ⏰ 定时发布 | 平台侧「定时发布」开关 + 日期/时间自动填写（默认明天 10:00 上线），适合"夜里本地发、早上自动更" |
| 🤖 弹窗斩杀 | 自动击穿"新手引导 / 错别字警告 / 内容风险检测 / 检测方式选择"等阻塞弹窗，强制"仅基础检测"等合规动作 |
| 🙈 无头隐藏窗口 | 批量发文 / 单本发文 / 章节替换三种无人值守任务默认**无头**运行、不弹浏览器窗口；`config.json` 的 `headless_publish` 可切换，只有显式写 `false` 才弹出窗口（详见[无头运行](#无头运行隐藏浏览器弹窗)） |
| 📝 正文排版归一 | 自动去除空行与行首缩进（平台导出稿的 4 空格缩进），通过 Quill / ProseMirror 段落级 API 注入，平台行距紧凑均匀 |
| ✏️ 已发章节替换 | 批量替换已发布章节的标题与正文：分页全量检索定位、修改前原稿 JSON 备份、提交后预览页复核正文、失败章节不阻断整批并输出跳过清单 |
| 🍪 Cookie 转换 | `convert_state.py` 把浏览器 Cookie-Editor 插件导出的 JSON 转成 Playwright `storage_state`（无需任何依赖，系统自带 Python 即可运行） |

## 项目结构

```text
fanqie_auto_publish/
├── main_webview.py           # GUI 入口（pywebview 加载 web/，登录/发文/替换全功能）
├── web/                     # GUI 前端：index.html + app.css + app.js（零 CDN 依赖，深浅双主题）
├── login.py                 # 默认账号手动登录 → state.json（兼容 --account/--check 密码自动登录）
├── auto_login.py            # 多账号密码自动登录 → state_<id>.json（登录/体检/浏览器启动的公共模块）
├── publish.py               # 核心发文管线（终端交互 + 无人值守多账号 CLI）
├── progress_lib.py          # 大文件多章账本引擎（.progress.json 逐章记账、断点续发）
├── replace_chapters.py      # 已发布章节标题/正文批量替换（含 CLI）
├── convert_state.py         # Cookie-Editor 导出 JSON → Playwright storage_state（零依赖）
├── requirements.txt         # 依赖：playwright、pywebview
├── .gitignore
│
├── accounts.json            # 账号配置（含明文密码，.gitignore 保护，切勿提交/分享）
├── config.json              # GUI 设置（source_dir / archive_dir / headless_publish，首次使用自动生成）
├── state.json               # 默认账号登录态（.gitignore 保护）
├── state_<id>.json          # 各账号登录态，如 state_a1.json …（.gitignore 保护）
│
├── chapters/                # 【源目录】待发存稿：每本书一个子目录（.gitignore 保护）
│   ├── 006 破案变强/
│   │   ├── 001 第1章 xxx.txt     # 文件模式：一章一个 txt
│   │   ├── 存稿全文.txt          # 账本模式：多章大文件（行首「第X章」标记）
│   │   ├── .progress.json      # 账本（账本模式下自动生成）
│   │   └── .publish.lock       # 发文锁（进程退出即释放）
│   └── .work/                   # 账本模式临时工作区（自动清理）
│
├── uploaded/                # 【归档目录】发布留底：uploaded/<书名>[/第N卷]/（.gitignore 保护）
│   └── .replacement-backups/    # 章节替换前的原稿 JSON 备份（自动生成）
│
└── logs/                    # GUI 运行日志导出（logs/gui_log_时间戳.txt，自动生成）
```

> **注意**：章节 txt 必须放在 `chapters/` 的**书名词子目录**里，不要散放在根目录（交互模式会检测并提示）。

## 环境准备

- **Python 3.10+**（Windows / macOS / Linux 均可；GUI 的"打开目录"功能使用 `os.startfile`，主要面向 Windows）
- 安装依赖：

  ```bash
  pip install -r requirements.txt
  ```

- **浏览器**：登录与发文优先调用系统自带的 **Microsoft Edge** 或 **Google Chrome**（账号 `a1`/`a2` 固定用 Edge，其余账号固定用 Chrome，详见 `auto_login.py` 的 `_launch_browser`）；若系统没有这两个浏览器，会自动兜底到 Playwright 内置 Chromium，需先执行：

  ```bash
  python -m playwright install chromium
  ```

## 快速开始

### 方式一：图形界面（推荐日常使用）

```bash
python main_webview.py
```

窗口（"时序红笺"）操作流。界面为**页签式布局 + 底部日志控制台**，右上角按钮可一键切换**深色 / 浅色主题**（记住选择，日志控制台与全部配色随之切换）；前端零 CDN 依赖（图标为内嵌 SVG、字体走系统），离线可用：

- **顶栏**：账号下拉（默认账号或 accounts.json 中任一账号）+【重置授权】登录 + 登录态指示胶囊；
- **页签 1「单本发文」**：目录配置（草稿来源 / 发布归档，持久化到 `config.json`）→ 选书 → 数量 / 卷号 / 定时 / 不留底 / 保留原稿格式 →【启动全自动发文】；
- **页签 2「批量发文」**（等价 `publish.py --all-accounts`）：勾选目标账号（全不勾 = 全部）+ 每本书章数 + 独立的定时 / 卷 / 不留底 / 保留格式参数；每个账号发前自动体检登录态，过期整账号跳过不影响其余，结束输出【发完总览】；
- **页签 3「章节替换」**：后台完整书名 + AI 申报 → 选修订 txt 预览核对 → 提交；修改前自动备份原稿，失败章节不阻断整批；
- **页签 4「账本与账号」**：各账号凭证状态（登录态文件是否存在 / 更新时间，可刷新）+ **账本对齐**（等价 `--reset-to`：把存稿 ≤N 章记为已发，不发章）；
- **底部日志控制台**（恒深色、可折叠、可拖拽调高）：运行日志 + 进度条 +【导出】（保存为 `logs/gui_log_时间戳.txt`）/【清空】。

> 关于启动时可能滚过的一串 `[pywebview] Error while processing window.native...` 日志：这是 pywebview 6.x 在 JS-API 线程上内省 WinForms/WebView2 对象树产生的**无害噪音**（COM 对象线程亲和性 + 异常 repr 递归），不影响任何功能；`main_webview.py` 已内置过滤器自动屏蔽，升级 pywebview 后如出现新形态噪音可对照 `_DropNativeNoise` 类补充。

> 任何环节卡住时 GUI 会弹窗请求人工辅助（如在浏览器里手动点一下"确认发布"），点【确定】继续、点【取消】跳过。

### 方式二：终端命令行

**① 登录（三选一）**

```bash
python login.py                    # 默认账号：浏览器手动登录 → state.json
python auto_login.py a1 a2         # 指定账号密码自动登录 → state_a1.json …
python auto_login.py              # 全部账号
python auto_login.py --check a1   # 只检测登录态是否仍有效（不执行登录）
python login.py --account a1 [--check]   # 等价入口
```

**② 交互发文（终端逐步问答）**

```bash
python publish.py
# 选书 → 发布数量（回车=全部）→ 卷号（回车=不切卷）→ 定时/立即 → 排版
```

**③ 无人值守 / 计划任务**

```bash
python publish.py --all-accounts                    # 全部账号，每本书各发最早 1 章，明天 10:00 定时上线
python publish.py --account a1 --count 3             # 账号 a1 的每本书各发最早 3 章
python publish.py --account a3 --book "007 牢房签到" --count 1   # 只发该账号名下指定的一本书
python publish.py --all-accounts --now                # 立即发布（关闭定时）
python publish.py --all-accounts --at 08:00           # 定时为明天 08:00 上线
python publish.py --all-accounts --volume 2          # 归档到"第二卷"并执行平台侧切卷
python publish.py --account a1 --reset-to 115         # 平台已手动发到 115 章？对齐账本（不发章）
python publish.py --all-accounts --no-backup          # 不留底（发布文本不存入 uploaded/）
python publish.py --all-accounts --keep-format        # 保留原稿空行/缩进（默认会自动紧凑化）
```

- 使用 `--count N` 或 `--volume N` 指定正整数；`--at HH:MM` 会先验证时间格式。非法值会在启动浏览器前被拒绝。
- 大文件账本会逐章更新；不留底时也会保留合并存稿原件，仅记录账本。归档中若已有同名且内容不同的文件，发布会停止并保留源稿，不会覆盖备份。
- 手动移动或重命名单章文件会改变该章的本地章号来源；需要调整已发进度时，仅用 `--reset-to N` 明确对齐账本。

运行结束后会自动输出【发完总览】：每本书还剩多少章没发、下一待发章号。

**④ 替换已发布章节（修订稿）**

```bash
# 预览（只本地校验，不提交）
python replace_chapters.py --book "后台完整书名" 修订1.txt 修订2.txt

# 提交替换（必须显式声明 AI 使用情况）
python replace_chapters.py --book "后台完整书名" --ai no --apply 修订1.txt 修订2.txt

# 使用指定账号的登录态
python replace_chapters.py --account a1 --book "后台完整书名" --ai no --apply 修订1.txt
```

要点：

- 修订稿每章以「第X章 标题」行开头，支持一个文件合并多章；编码自动兼容 UTF-8（带/不带 BOM）/ GBK；
- 重号、文件名与章号不一致、正文为空、同一章多份修订稿都会**整批拒绝**，避免误操作；
- 定位：书籍卡片与章节列表**分页全量扫描**，核对章号/标题/原正文后才动手；
- 留底：修改前把原标题、原正文、原 HTML 备份到 `uploaded/.replacement-backups/<书id>-<时间戳>/`；
- 复核：提交后等待平台成功提示；拿不到明确提示时**自动打开预览页比对正文**，不一致则报告"未确认"；
- 容错：**章节级失败不阻断整批**，逐章记录原因并继续；失败清单写入备份目录 `skipped.txt`，修正后重跑即可；
- GUI 的"替换已发章节"区域走同一条管线（`replace_book`）。

**⑤ Cookie 转换工具（免扫码登录备选方案）**

在浏览器登录番茄后台后，用 Cookie-Editor 等插件把 `fanqienovel.com` 的 Cookie 导出为 JSON，再转换：

```bash
python convert_state.py state_a3.json                   # 原地转换（原始内容自动备份为 .bak.json）
python convert_state.py raw_export.json state_a3.json   # 写入新文件
```

转换后的 `state_a3.json` 即可直接当登录态使用（可配合 `accounts.json` 的 `state_file` 字段自定义）。

同一本书不能同时从 GUI 与命令行发文；书目录下的 `.publish.lock` 由操作系统管理，进程退出即释放锁。若账本损坏，请先备份并修复账本，再运行发文；程序不会自动按零进度重发。

## 存稿准备规范

| 项 | 规则 |
| --- | --- |
| 目录 | `chapters/<书名>/` 一书一目录；文件模式与账本模式可混用（目录里出现"多章大文件"或 `.progress.json` 即自动按账本处理） |
| 文件模式命名 | `001 第1章 标题.txt` 或 `第1章 标题.txt`；章号解析优先级：文件名「第X章」→ 文件名开头数字 → 正文首行「第X章」 |
| 大文件多章 | 一个 txt 存多章，每章以**独占一行**的「第X章 …」开始（支持「第十章」「一百零二章」等汉字数字，最大 999） |
| 编码 | 自动宽容读取 UTF-8 / UTF-8 BOM / GBK，记事本保存即可 |
| 正文首行 | 若首行是「第X章 标题」会自动剔除（标题进标题栏，正文从次行开始），避免"双黄蛋" |
| 修订稿（替换用） | 同样支持多章合并；文件名可带 `NNN ` 前缀 |

## accounts.json 配置指南

```json
{
  "accounts": [
    {
      "id": "a1",
      "username": "手机号或邮箱",
      "password": "密码",
      "books": ["006 破案变强", "008-3  直觉破案"],
      "book_titles": {
        "006 破案变强": "破案就变强？这年轻专家太邪门！"
      }
    }
  ]
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | ✅ | 账号唯一标识；决定登录态文件 `state_<id>.json` 与浏览器选择（`a1`/`a2` → Edge，其余 → Chrome） |
| `username` / `password` | ✅ | 登录凭据 |
| `books`（兼容旧 `book`） | ✅ | 该账号负责的书名列表（对应 `chapters/` 子目录名），一个账号可管多本 |
| `book_titles` | ⬜ | 本地目录名 → 番茄后台完整书名的映射；不配则直接用目录名匹配后台书卡片 |
| `state_file` | ⬜ | 自定义登录态文件名（如放 `convert_state.py` 转换来的文件） |

> 🔒 `accounts.json` 含**明文密码**，已被 `.gitignore` 保护，**切勿提交、上传或分享给他人**；泄露后请立即修改账号密码。

## 无人值守计划任务（Windows 示例）

"夜间本地发文 + 次日定时上线"组合拳：

```powershell
# 每天 20:00 触发：所有账号各发最早 1 章，挂平台定时 → 次日 10:00 统一上线
schtasks /Create /SC DAILY /TN "FanqieAutoPublish" /ST 20:00 ^
  /TR "python E:\vs_code\auto_fashu\fanqie_auto_publish\publish.py --all-accounts"
```

或在"任务计划程序"里建任务：触发器 = 每日 20:00，操作 = 启动程序 `python`，参数 `E:\...\publish.py --all-accounts`。

无人值守模式的行为约定（设计取舍，务必了解）：

- 每本书只发**最早的 N 章**（`--count`，默认 1），保证按章序发布、不乱序；
- 任何一章失败/存草稿 → **不归档、不记账**，文件留在原位，下次运行自动续发（草稿会被"草稿接管"续上）；
- 匹配不到书卡片 → **跳过整本书**（宁可漏发，绝不发进别的书）；
- 某账号浏览器起不来 / 登录态过期 → 跳过该账号，不影响其他账号。

## 无头运行（隐藏浏览器弹窗）

三种无人值守任务——**批量发文、单本发文、章节替换**——共用 `config.json` 里的同一个无头开关 `headless_publish`，控制是否弹出可见浏览器窗口：

- **默认无头**：不弹浏览器窗口、后台静默运行。只有把它**显式写成 JSON 布尔 `false`** 才会弹出可见窗口；
- **容错归一化**：`headless_publish` 缺失、字符串 `"false"`、`0`、`null` 等**都不是**布尔 `false`，一律按"无头开启"处理，避免配置笔误误弹窗；
- **可见复核自动沿用**：发文前会对登录态做一次体检。若无头状态下无法确认登录态、改用可见浏览器复核通过，则**本次该账号剩余的所有发文任务都沿用可见模式**，保证人工能看见浏览器；
- 三个入口 `start_bulk_publish` / `start_publish` / `start_replacement` 都按这套规则把无头参数传给底层发文任务。

### 确认发布后「绝不自动重发」

点击平台「确认发布」之后（进入 `submission.started` 阶段），**任何异常都只会停止本书、绝不自动重试**，防止重复提交。按回执确定度分三档提示：

- **平台已确认**（`confirmed`）：成功后的归档/收尾才异常 → 绝不重发、不计成功、请人工补归档；
- **已点击、回执未知**（`clicked`）：平台可能已受理 → 绝不自动重发、未归档、立即到作家后台人工核实；
- **确认阶段异常**：可能尚未点击 → 为防重复提交，停止本书、不自动重试。

只有**提交阶段之前**的"瞬时故障"（导航超时、找不到确认按钮等）才允许自动重试一次；完整性故障与一切"确认发布之后"的异常一律不重试。

**定时发布设置/核对失败**（发生在点击「确认发布」**之前**）同样属于"提交前瞬时故障"：会自动**安全重试一次**（重跑整章、重新定位并核对明天的日期/时刻），而不是让一章的定时设置抖动就停住整本书。若 3 轮内部核对仍失败，则停在本章——此时**一定尚未点击确认、未归档、不计成功**，绝不会自动重发。

> 相关回归测试：`tests/test_no_republish.py`、`tests/test_shared_settings.py`、`tests/test_batch_replace_entry.py`、`tests/test_publish_schedule.py`。

## 常见问题

**Q：多久要重新登录？**
登录态一般可保持数天 ~ 数周。用 `python auto_login.py --check a1` 可随时体检；过期后重跑 `python auto_login.py a1` 即可。

**Q：滑块 / 安全验证怎么办？**
自动绕过滑块不可靠，脚本会暂停并提示你在弹出的浏览器里手动拖一下（或干脆手动登录），回终端/GUI 确认后继续。拿到登录态后可复用很久。

**Q：发错了书怎么办？**
交互模式点错前会有明确提示；无人值守模式匹配不到卡片会整本跳过。后台书名对不上时，用 `accounts.json` 的 `book_titles` 做"目录名 → 后台书名"映射。

**Q：为什么"已存在"的章节会被跳过？**
只有**草稿**会被接管补全；已发布 / 定时 / 审核中的同号章节一律跳过重发（本地照常归档记账），防止覆盖。

**Q：平台界面改版后脚本点不动了？**
工具依赖后台页面结构（"章节管理""新建章节""确认发布"等按钮与 Quill/ProseMirror 编辑器）。根据日志里的卡点提示，调整 `publish.py` / `auto_login.py` / `replace_chapters.py` 里对应的选择器即可。

## 打包分发（可选）

`main_webview.py` 已内置 PyInstaller 兼容逻辑（`sys.frozen` 时从 `_MEIPASS` 读取 `web/`）。如需打包 exe：

```bash
pip install pyinstaller
pyinstaller --noconsole --add-data "web;web" main_webview.py
```

浏览器走系统 Edge/Chrome（不捆绑内核），体积可控；`accounts.json`、`state_*.json`、`chapters/`、`uploaded/` 放在 exe 同目录使用。

## 免责声明

1. 本项目为**个人/团队创作提效工具**，与番茄小说（字节跳动）无官方关联。
2. 请仅用于**自己名下的作家账号**。发布内容须遵守平台《作者协议》、内容安全规范及相关法律法规；平台询问"是否使用 AI"时请**如实申报**（发文管线默认勾选"否"，替换命令要求显式 `--ai yes/no`）。
3. 请合理控制发文频率与账号数量，**不得**将无人值守功能用于刷量、灌水、恶意竞争或任何损害平台与其他用户利益的行为。
4. 自动化工具在特定情形下可能违反平台规则，请自行评估并自担风险；作者不对因使用本工具产生的账号处罚、内容纠纷或其他直接/间接损失负责。
5. `accounts.json`、`state_*.json` 为敏感登录凭证，保管责任在使用者；一旦泄露应立即修改密码并重新登录。

## 许可

个人项目，代码按现状提供（AS IS），不构成任何担保。
