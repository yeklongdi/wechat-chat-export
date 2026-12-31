# 运行参数与故障定位

## 安装位置

`scripts/setup.ps1` 默认把环境建在 `%LOCALAPPDATA%/wechat-chat-export/venv`，与 skill 源码分开。可通过 `-Python` 选择解释器，通过 `-CacheDirectory` 指定环境目录。普通导出只安装 `requirements.txt`；`-WithTests` 另外安装测试依赖并运行合成测试。

模块位于 `scripts/vendor/`。不要改用不明镜像或自动下载旧二进制来替换读取模块。

## 升级与自检

从 Git 安装的用户先进入 **已安装的 Skill 目录**，执行 `git remote get-url origin`、`git branch --show-current`、`git status --short`。确认来源为 `yeklongdi/wechat-chat-export`、当前分支为 `main` 且没有本地改动后再执行以下命令。若来源不同、存在改动或无法快进，请先保留原目录，另选位置安装并核对差异。下载压缩包安装的用户也可采用这种方式。更新后重新打开 AI 客户端会话。

```powershell
git pull --ff-only origin main
./scripts/setup.ps1 -WithTests
& "$env:LOCALAPPDATA\wechat-chat-export\venv\Scripts\python.exe" -B scripts/check_env.py
```

只查本地版本可运行 `python -B scripts/check_env.py --version`（当前为 `5.0.0`）。自检不联网，不读取微信，也不判断远端是否有新版。自定义环境请使用初始化时输出的 Python。自检结果中 `offline_html_ready` 表示现有 JSON 转网页所需的文件及 Python 已就绪，`archive_offline_ready` 表示离线归档所需文件（含 `archive_search.py`、`archive_reader.py`、`archive_taxonomy.py`、`archive_stats.py`、`archive_checkup.py`、`media_*.py` 等）及 Python SQLite 已就绪，`export_environment_ready` 表示直接导出所需的平台、文件、Python 和模块检查通过。`fts5`、`fts5_trigram` 表示 SQLite FTS5 与 trigram 分词是否可用，`search_mode` 为 `fts5-trigram` 或降级 `like`；`optional.ffmpeg`/`optional.ffprobe`/`optional.media_playback` 表示可选媒体工具状态。`export_environment_ready` 为假时退出码为 1，请按 `hints` 排查；只做离线归档时以 `archive_offline_ready` 为准。通过自检不能确认微信版本兼容或登录状态。

## 选择群聊或好友

```powershell
& $taskPython -B $taskExporter --list-chats '讨论'
& $taskPython -B $taskExporter --chat '项目讨论群' --minutes 60
& $taskPython -B $taskExporter --chat '张三' --all-history
& $taskPython -B $taskExporter --chat '12345@chatroom' --chat 'wxid_example' --minutes 60
```

名称和 ID 均为示例。`--list-chats [关键字]` 只查名称、ID、条数和时间等元数据，不查正文，不生成文件。省略关键字列出全部可识别会话。按最近消息时间倒序排列，同一时刻按名称、ID 排序。退群后可搜残留标题、`@chatroom` 或“群聊”。

| 候选字段 | 核对方法 |
|---|---|
| `name`、`username`、`type` | 显示名、可传给 `--chat` 的 ID、群聊 `group` 或私聊 `private`。无原名群显示“群聊”，即使只有一个也须确认 ID。 |
| `name_source` | 依次使用 `contact`、`stranger`、`session` 的名称。没有名称时标为 `fallback_id`，保留 ID。无名称本身不能证明已退群。 |
| `message_count` | 各分片消息表总行数，含跨分片重复行。实际导出再按时段筛选并去重。 |
| `last_message_time` | 各分片最近时间，统一为 UTC+08:00。已有消息但时间不可用时取会话库备用值，空表留空。 |

`--chat` 优先精确匹配会话 ID，其次匹配完整群名、好友备注、昵称或微信号，名称匹配忽略大小写。名称重名或只有模糊匹配时返回 `status=needs_selection`、候选和退出码 2；选定准确 ID 后重试。联系人中存在但没有本机消息表的会话不作为可导出候选。无法映射的消息表数量会在列表结果的 `unmapped_table_count` 中报告；已知准确 ID 时仍可尝试显式指定。

联系人名称优先备注、昵称、微信号。可选 `session.db` 不可用时仍使用联系人、群列表和分片映射。已知名称但本机无聊天记录表与未找到会话会给出不同提示。群内发言人通过各分片自己的 `Name2Id` 映射到联系人名称，不跨分片套用数字 ID。未知发送方保留本地 ID，计入 `unresolved_sender_count`。

可重复 `--chat` 选择多个会话，每个会话分别写出文件。省略会话参数仍默认文件传输助手，兼容旧调用。无需进行任何转发。

## 选择时间和输出目录

- `--minutes N`：以脚本开始时刻为结束，向前 N 分钟；N 必须为正整数。省略时默认 60。
- `--start ISO --end ISO`：明确的左闭右开时间窗。
- `--start ISO`：从指定开始时间至执行时刻。
- `--all-history`：所选会话在本机保存的全部历史，时间窗从 Unix 起点至执行时刻；不能和 `--minutes`、`--start`、`--end` 混用。
- 时间不含偏移时按 UTC+08:00 解释；包含偏移时保留其实际时刻，输出统一为北京时间。
- `--output-root PATH`：在该目录下创建带时间和随机后缀的新目录，避免覆盖旧结果。默认是用户目录下的 `Documents/WeChat Exports`。

先验证参数，再读取任何本地微信内容。`--end` 不能单独使用，也不能与 `--minutes` 混用。

## 默认导出格式（Markdown + 离线 HTML）

单次导出默认生成三份实用文件（外加导出根目录总览 `全部聊天.html`），**默认不输出大体积 `聊天记录.json` 和 `聊天记录.txt`**：

- `聊天记录.md`：精简对话流 Markdown（按 `## YYYY-MM-DD` 分节，`**HH:MM 发送人**：正文`，引用用 `> ` 缩进，合并转发保留原始日期），适合分享、笔记归档以及发给 AI 讨论（大幅减少上下文 Token 消耗）。
- `聊天记录.html` + 根目录 `全部聊天.html`：离线交互网页查看器与多会话总览。
- `验证报告.json`：仅约 500 字节的脱敏核验摘要（不含任何正文、姓名或绝对路径），供回读核验与总览页「导出检查」使用。

格式开关（均与 `--list-chats` 互斥）：
- `--no-md` / `--no-html`：按需关闭 Markdown 或 HTML（及总览页）输出。
- `--json`：按需额外输出 `聊天记录.json`（当后续需要导入 `archive.py` 本地资料库或 Chrome 管理页时使用）。
- `--txt`：按需额外输出 `聊天记录.txt`。

```powershell
# 默认导出：生成 聊天记录.md + 聊天记录.html + 全部聊天.html + 验证报告.json
& $taskPython -B $taskExporter --chat '项目讨论群' --minutes 60
& $taskPython -B $taskExporter --chat '项目讨论群' --minutes 60 --include-images
# 需要后续归档入库时，额外带上 --json
& $taskPython -B $taskExporter --chat '项目讨论群' --minutes 60 --json
# 把已有旧 JSON 离线转换为精简 Markdown（不读取微信）
python -B scripts/render_markdown.py 'D:\导出\项目讨论群'
```

## 离线 HTML 查看器

v3.1.1 可直接将旧版 JSON 中的通话、名片和位置消息转成可读摘要。通话优先显示微信原有的时长或接听状态，无法解析时显示“[通话记录]”。在消息类型中选择“通话”即可筛选。没有录音，也不会从内部编号猜测语音或视频类型。旧网页请用原 JSON 重新生成，建议用 `--output` 指定新文件名。原 JSON 和 TXT 仍保留原内容，分享前请检查隐私信息。

实时导出默认启用 HTML（无需再手动传 `--html`，保留 `--html` 兼容；不需要网页时传 `--no-html`），每个会话在私有目录内生成 `聊天记录.html`，命令返回对应的 `html_file`；同时在 `--output-root` 生成或更新 `全部聊天.html` 总览（命令顶层返回 `overview_file`）。可同时请求普通图片，格式参数与 `--list-chats` 同用会在读取前退出，退出码为 2。

### 全部聊天单页总览（v5.3.1）

`全部聊天.html` 位于导出根目录（默认 `%USERPROFILE%\Documents\WeChat Exports`），汇总该根目录下所有含 `聊天记录.json` 的直接子目录。左侧列出会话（无消息会话折叠在后），顶部搜索框跨全部会话搜索并定位消息；「导出检查」列出会话条数、校验状态、完整度、图片可用情况和其他未提取媒体；打开会话后保留单会话页的搜索、发言人/类型/媒体筛选、日期跳转、引用定位、图片放大与媒体播放。用 `#chat=<导出目录名>` 可直接打开某个会话。详细使用见[在浏览器里离线阅读](getting-started.md#在浏览器里离线阅读)。

已有导出可离线重建总览，只需 Python 3.11+ 标准库和 Skill 自带文件：

```powershell
python -B scripts/render_overview.py "$env:USERPROFILE\Documents\WeChat Exports"
```

默认写入导出根目录的 `全部聊天.html` 并原子替换；`--output` 只允许导出根目录内的路径。脚本只读各导出目录中的 JSON 与 `验证报告.json`，跳过损坏或不安全目录并在 `skipped` 中报告，不读取微信、不修改导出、不访问网络。成功输出 `status=complete`、`overview_file`、`chat_count`、`nonempty_chats`、`empty_chats`、`message_count`、`html_bytes`、`html_sha256`、`skipped`；找不到导出时 `error_code=no_exports`，其他失败为 `overview_failed`，退出码 1。总览含全部聊天明文并内嵌脚本与样式，使用严格 CSP，不加载外部资源；移动或分享时连同整个导出根目录一起保管。`验证报告.json` 仍只记录每个会话导出的回读结果与 `html_exported`，不把总览页写入单会话报告。

已有记录可在 Skill 根目录单独转换，目录输入会自动查找 `聊天记录.json`。该入口只需 Python 3.11+ 标准库和 Skill 自带文件，无需初始化实时导出环境，不读取微信进程或数据库，不访问网络。

```powershell
python -B scripts/render_html.py 'D:\导出\项目讨论群'
python -B scripts/render_html.py 'D:\导出\项目讨论群\聊天记录.json' --output 'D:\导出\项目讨论群\阅读.html'
python -B scripts/render_html.py 'D:\导出\项目讨论群' --overwrite
```

默认写到 JSON 同目录，已有同名文件会被保留。仅在确认要替换目标文件时加 `--overwrite`。指定其他输出目录时，请选择已有的私有目录，将对应的 `images/` 一并放在该目录后再生成。脚本不复制图片，也不更改目录权限。成功时 stdout 输出 `status=complete`、`html_file`、`message_count`、`html_bytes`、`html_sha256`。失败时 stderr 输出 `status=failed` 与 `error_code`，参数错误退出码 2，目标已存在或转换失败退出码 1。

双击 HTML 即可使用。默认显示前 200 条。远距离跳转后只渲染目标附近至多 400 条，可向前或向后加载，也可显示全部。输入关键词后用回车或 Shift+回车在命中消息间跳转。可按发言人、类型筛选，按日期定位。同页有原消息时可点击引用跳回原文，目标被筛选隐藏时会重置条件。点图片可切换原比例与适配窗口，按 Esc 关闭。

顶部的原导出状态仅反映当时的记录。生成网页时会单独统计图片可用情况，之后若移动或删除图片，浏览器加载到对应消息时会提示文件无法显示。请将网页和同目录的 `images/` 一起移动。若生成时图片已缺失，请补齐图片后重新生成网页。

网页内嵌数据、样式和脚本，使用严格 CSP，不加载外部资源。只显示符合导出命名规则且通过本地路径检查的图片，缺失或不安全的图片显示占位文字。外部链接只允许 HTTP 和 HTTPS，需主动点击才打开。聊天内容与链接均来自原记录，请自行判断可信度，按明文资料保管网页和图片。

## 普通图片归档（试用）

默认只保留 `[图片]`。未传 `--include-images` 时不打开图片资源库、不查图片解码参数、不创建图片目录。与 `--list-chats` 同用会在参数检查时退出，退出码为 2。

```powershell
& $taskPython -B $taskExporter --chat '12345@chatroom' --minutes 10 --include-images
```

仅处理已选会话和时间窗内的普通图片（`local_type=3`）。先用资源库和硬链接索引定位，也可按消息 XML 的 MD5 在会话附件目录查找。只读取账号目录内的本地文件，拒绝链接和越界路径。支持 JPEG、PNG、GIF、WEBP 的明文、旧 XOR、V1、V2 容器。V2 只使用本机 `kvcomm` 文件名中的账号编号与当前用户名离线计算并校验，不从微信进程提取图片密钥。未能校验时记录 `image_key_unavailable`。`wxgf_unsupported` 表示暂不支持该图片格式。

先试高清图和原图，再试缩略图。首次成功时在本次私有目录内创建 `images/`。每份内容按 SHA-256 去重，文件名为递增序号、摘要前 12 位和扩展名。移动记录时一并移动图片目录。

| TXT 标注示例 | JSON 的 `image_export` |
|---|---|
| `[图片(原图): images/0001_a1b2c3d4e5f6.jpg]` | `status=exported`，`variant=original` |
| `[图片(缩略图): images/0002_f6e5d4c3b2a1.png]` | `status=exported`，`variant=thumbnail` |
| `[图片(本地缺失)]` | `status=missing`，本机未定位到可用文件 |
| `[图片(导出失败: decode_failed)]` | `status=failed`，原因见 `reason` |

成功项还记录 `relative_path`、`bytes`、`sha256`、`deduplicated`，对应消息的 `media_exported=true`。缺索引、缺文件、缺图片密钥或解码失败均保留文字。合并转发内嵌图片只统计，不提取。语音、视频、表情和文件本体不导出。

## 账号与版本

默认读取 `%APPDATA%\Tencent\xwechat\config\*.ini`。配置为 `MyDocument:` 时使用 Windows 实际“文档”位置，包括已迁移的目录。自定义根目录与“文档”目录下的 `xwechat_files\*\db_storage` 合并去重。这里的查找位置与默认导出路径相互独立。若自动查找失败，可明确传入目标账号的目录。

```text
--db-dir D:\WeChatData\xwechat_files\已选择的账号目录\db_storage
```

上述路径仅为示意。多账号时会在读取消息前停止，stderr 返回 `status=needs_account_selection`、`stage=account_select` 和退出码 2。`candidates` 包含 `account_dir`、`db_dir`、`last_active`。按数据库或 WAL 最新修改时间倒序排列，时间以 UTC+08:00 的 ISO 格式显示，无记录时为空。最近活跃不能证明当前登录身份。只向用户展示必要标识和时间，确认后将所选 `db_dir` 原样作为 `--db-dir` 参数并保留原会话、时间和输出位置。不要公开包含账号及路径的选择响应。

实时读取需要正在运行且已登录的 `Weixin.exe`。读取模块先尝试 Windows 4.1+ 的运行时对象扫描，再尝试旧版的只读扫描。主程序不调用 `capture-experimental`，也不调用第三方工具的默认文件写出流程。

### Windows 微信版本兼容性矩阵

| Windows 微信 | 会话查找 | 指定时间导出 | 条数核对 | 说明 |
|---|---|---|---|---|
| `4.1.6.46` | 通过（历史） | 通过（历史） | 通过（历史） | v1 参照基线，本轮未复测 |
| `4.2.1.11` | 通过 | 通过 | 通过 | 2026-12-13 实测通过（MyDocument: 配置解析、5 个数据库只读 HMAC-SHA512 校验、--list-chats 元数据检索、纯文本与 --include-images 离线 V2 图片导出及引用 svrid 溯源、脱敏验证报告回读均通过） |
| `4.2.0.13` | 未测 | 未测 | 未测 | 无实测结论 |
| 其他 4.x | 未测 | 未测 | 未测 | 不承诺兼容 |

版本号只从安装注册表或标准安装位置的程序版本信息读取，检测不到时为 `null`。合成测试不作为真机通过依据。

## 引用格式与核验

v3.1 的普通消息以 `sender_role` 标明本人（`self`）、联系人（`contact`）、系统事件（`system`）或未知（`unknown`）。同名联系人及名称为“我”“系统”的联系人显示账号以便区分。转换旧 JSON 时，缺少身份依据的“我”“系统”保留提示，不会自动归为本人或系统事件。

普通引用与合并转发中的引用共用两行排版。第一行是回复，下一行以两个空格缩进，原文续行以四个空格缩进。

```text
[2026-10-22T16:15:00+08:00] [小红] [引用消息]
同意！
  引用 小林 (wxid_a)：明早九点开会。
    请带上文档。
```

JSON 的 `sender`、`sender_username` 和 `display_sender` 分别保留原显示名、账号和 TXT 标签。同一会话出现多个同名账号时，标签附账号。普通引用的 `content` 只含本次回复，另保留 `app_message`。引用存在 `reference` 中，包含上述三个身份字段、`svrid`、`type`、`content` 与 `source_status`。

1. 优先用同会话原消息 ID 核对（`resolved_by_svrid`）。时间窗外只反查本次引用涉及的 ID、消息类型与发送方映射，不取原消息正文。
2. 其次用个人账号（`resolved_by_username`）。群 ID 不能作为个人。只有显示名时保留原名（`displayname_only`），重名时标为 `ambiguous_displayname`。
3. 来源缺失标为“引用来源未知”（`unknown`），不归给当前发言人。转发引用缺少显示名时同样处理。缺失正文用 `[原消息内容缺失]`，媒体显示类型，嵌套引用只显示内层回复。媒体和嵌套卡片的 `app_message.quoted_content` 保存可读摘要，避免写入原始传输 XML。

`metadata` 与 `验证报告.json` 的 `unresolved_reference_count` 合计普通消息和转发明细中的 `unknown` 与 `ambiguous_displayname`。回读按顺序检查每条正文、对应引用来源与完整引用内容。

## 成功与受限结果

联系人库及每个非空消息分片必须完成材料校验、已提交 WAL 合并、全部页 HMAC 认证以及 SQLite `quick_check`。程序先建立会话目录，解决名称歧义，再只查询选定会话的表和时间窗。逐个分片打开以限制内存占用，目录检索与正文读取分别取得快照。未获得某个分片的材料时中止，不能把其余分片当作完整导出。

联系人库不存在时，可使用可识别的原会话 ID，列表结果标注 `contacts_available=false`；联系人库存在但材料缺失、结构不符或认证失败时应中止。多人同名、缺少本机消息表或无匹配时间记录不应触发其他会话的全文读取。

合并转发必须包含可解析的 `recorditem`，声明条数与实际条数必须相同。TXT 应包含每一条正文及引用，JSON 需能重新读取并得到相同数量。

命令 `status=complete` 与 `验证报告.json` 的 `status=passed` 表示回读通过。归档的图片须在 `images/` 内，文件非空、字节数和 SHA-256 相符，并在 TXT 对应消息处有一致的标注。逐会话查看 `completeness` 判断范围内的完成度。

| 值 | 含义 |
|---|---|
| `empty` | 时间窗内没有消息。其他设备可能仍有记录。 |
| `partial` | 有消息，但存在未确认发送方或引用，或请求的图片缺失、失败。 |
| `complete` | 有消息且以上四项均为零。仅取得缩略图、未要求归档图片、跳过转发内嵌图片和其他媒体均不单独降级。 |

报告只含状态、微信版本、时区、起止时间（含起点、不含终点）、消息及展开条数、展开类型分布、未确认发送方与引用数、媒体统计和导出文件的字节数与 SHA-256。不写正文、会话名、姓名、账号或绝对路径。命令返回 JSON 为便于交付另含会话及文件路径，不宜直接用于反馈。多会话时 `exports` 内分列结果，顶层按总消息和缺失数判定完成度。

- `html_exported` 表示当次实时导出是否生成网页。为真时回读网页，核对 CSP、内嵌数据和页面内容，并记录 `html_bytes` 与 `html_sha256`。事后运行 `render_html.py` 不改写 `验证报告.json`。
- `media_files_exported` 表示是否实际写出过图片。`media_summary.images_requested` 是开关状态，`images_total` 是普通图片消息数，关闭归档时也统计。
- `images_original_exported`、`images_thumbnail_exported`、`images_missing`、`images_failed` 按消息计数。前两项之和减去 `images_deduplicated` 是本次实际保存的图片文件数。
- `forwarded_images_skipped` 统计转发明细里的图片。`other_media_not_exported` 统计普通消息和转发明细中未导出的语音、视频、表情及文件。

## 阶段诊断

未安装或客户端拒绝执行时先看 [使用指南](getting-started.md#卡在哪一步)。实时导出退出码 2 时检查账号、会话选择或图片、网页参数冲突，退出码 1 表示其他失败。失败时 stderr 输出单条 JSON，包含 `status=failed`、`stage`、`error_code`、`reason`、`hint` 和 `wechat_version`。

| stage | error_code | 处理方式 |
|---|---|---|
| `arg_validate` | `invalid_arguments` | 核对会话、时间互斥参数和输出路径。 |
| `env_check` | `unsupported_platform`、`sqlite_deserialize_missing`、`reader_unavailable` | 检查 Windows、Python 和 Skill 目录，重新初始化。 |
| `db_locate` | `db_dir_not_found`、`db_dir_unavailable`、`invalid_db_dir`、`message_db_not_found` | 检查数据位置、访问权限和消息分片，必要时明确指定账号目录。 |
| `account_select` | `multiple_accounts` | 等待确认账号，再传 `--db-dir`。 |
| `key_scan` | `no_verified_db_key` | 核对登录账号、微信版本和运行权限。只读检查仍失败时停止。 |
| `db_decrypt` | `snapshot_failed`、`page_auth_failed`、`sqlite_check_failed` | 快照不稳定可在微信空闲时重试一次。认证或结构检查失败时停止并反馈版本。 |
| `catalog_build` | `catalog_failed` | 核对联系人库、分片格式和版本。 |
| `chat_select` | `chat_selection_required` | 用 `--list-chats` 查找，确认准确会话 ID 后再传 `--chat`。 |
| `message_query` | `message_query_failed`、`export_failed` | 核对消息格式、转发明细和条数。`export_failed` 是未分类异常的兜底码。 |
| `output_write` | `output_permission_failed`、`write_failed` | 检查输出路径、访问控制和磁盘空间。权限设置失败时不得写入聊天文件。 |
| `output_validate` | `validation_failed` | 回读或报告生成失败，不交付为已验证结果。 |

反馈请提供 Windows 版本、微信完整版本、Skill 版本或下载日期、AI 客户端及版本、停止步骤、预期与实际结果，以及脱敏后的阶段码和提示。请勿提供账号、姓名、完整路径、候选清单、聊天正文、数据库、密钥或未脱敏截图。

## 本地资料库与增量归档（v4.0–v4.3）

v4.0 在保留 v3.1 单次导出（`export_wechat.py`、`render_html.py`）的同时，新增 `scripts/archive.py` 本地资料库；v4.1 增加只读阅读器与跨会话搜索；v4.2 增加分类/标签、图片统一浏览、统计与格式 2 迁移；v4.3 增加体检/修复、安全加固与性能基准；v5.0 正式归档语音、视频和文件附件，支持按需播放、媒体检索、补录、备份恢复与体检修复。只有用户明确要求归档、持续保存、增量更新、资料库备份/恢复或使用阅读器/搜索/分类标签/统计/体检时，才操作资料库；单次导出和 `render_html.py` 不会自动入库。一个资料库对应一个微信账号，可包含多个会话；默认根目录为 `%LOCALAPPDATA%\wechat-chat-export\libraries\`，可用 `--root` 指定私有目录。库目录 `lib_<8hex>/` 内含 `archive.sqlite3`、`objects/`、`pages/chat_<8hex>/聊天记录.html` 与 `images/`、`media/`、`recovery/`、`staging/`；v4.1 起另有可重建的 `search.sqlite3`，阅读器运行时另有 `reader.state`。目录权限为当前 Windows 用户与 SYSTEM 私有，资料为本地明文，权限不等于加密。v5.0 不常驻后台、不定时读取、不云同步、不写回微信。

版本：`python -B scripts/check_env.py --version` 输出 `5.0.0`，资料库 `FORMAT_VERSION=3`。自检中 `archive_offline_ready` 表示离线归档所需文件及 Python SQLite 就绪，`offline_html_ready` 表示旧 JSON 转网页就绪，`export_environment_ready` 表示直接导出就绪；`fts5`、`fts5_trigram`、`search_mode` 表示 FTS5/trigram 能力与当前搜索模式（`fts5-trigram` 或降级 `like`）；`optional.ffmpeg`/`optional.ffprobe`/`optional.media_playback` 表示可选媒体工具。`check_env.py` 的退出码仍由 `export_environment_ready` 决定，只做离线归档时以 `archive_offline_ready` 为准。

**格式兼容**：格式 1（v4.0）/格式 2（v4.3）库仍可被 v5.0 读取、搜索、统计、导出、校验和备份；会修改资料库的写命令（`import`、`bind`、`update`、`backfill`、`retry-images`、`retry-media`、`rebuild-page`、`resolve`、`category`、`tag`、`repair`）返回 `migration_required`（退出码 1），需先 `migrate`。旧 v4.0/v4.3 备份/恢复点仍可 `restore`，恢复时自动迁移到格式 3。迁移后旧版 v4.x 程序会以 `format_too_new` 拒绝打开；迁移前建议先 `backup`。

### 入口与命令表

入口为 `python -B scripts/archive.py <子命令>`。全局选项 `--root`、`--library` 放在子命令之后（`category`/`tag` 可放在动作之后）；`--library` 可传库 ID、别名或目录，只有一个库时可省略，多个库未指定时返回 `needs_library_selection`（退出码 2）。`restore` 的 `--root` 是恢复目标根目录，另有 `--source-root` 指定恢复点来源根目录。

| 子命令 | 用途 | 关键参数 |
|---|---|---|
| `init` | 建立新的本地资料库（格式 3） | `[--alias 名称]`；返回 `notice`、`estimated_initial_bytes` |
| `migrate` | 把格式 1/2 库迁移到格式 3 | `[--dry-run]` |
| `list` | 列出资料库；带 `--library` 时列出该库会话 | `[--library ...] [--category ...] [--tag ...]` |
| `status` | 查看库或会话的进度、覆盖、网页、分类标签、搜索索引、最近运行、恢复点 | `[--chat 会话]` |
| `import` | 离线导入旧 JSON；先预览，确认后应用 | `--input 路径 ... --preview` 或 `--apply [--preview-id ID]` |
| `bind` | 首次绑定微信账号和会话并归档 | `--chat 会话 [--from ISO、now、all 或 Nd] [--db-dir ...] [--include-images]` |
| `update` | 按已确认范围增量更新并自动维护网页 | `--chat 会话 ... [--lookback-days 7] [--db-dir ...] [--include-images 或 --no-images]` |
| `backfill` | 补查指定历史时段，不推进常规进度 | `--chat 会话 --start ISO --end ISO [--db-dir ...] [--include-images]` |
| `retry-images` | 只重试已归档记录中仍缺的普通图片 | `--chat 会话 [--db-dir ...] [--include-images]` |
| `rebuild-page` | 离线从资料库重建固定网页 | `[--chat 会话] [--replace-modified]` |
| `review` | 查看待核对冲突 | `[--chat 会话] [--conflict ID] [--all]` |
| `resolve` | 处理一条冲突 | `--conflict ID --decision keep-original、adopt-candidate 或 split` |
| `export` | 另存独立 TXT、JSON、验证报告、网页和图片 | `--chat 会话 --output 新目录 [--no-images] [--no-html]` |
| `search` | 跨会话搜索归档消息 | `--query ... [--chat ...] [--sender ...] [--type ...] [--start ...] [--end ...] [--limit 50] [--offset 0] [--sort relevance\|time] [--category ...] [--tag ...]` |
| `reindex` | 增量同步、单会话重建或全量重建搜索索引 | `[--chat 会话 ...] [--force]` |
| `serve` | 启动本机只读阅读器（仅 127.0.0.1，随机令牌） | `[--port 0] [--no-open]` |
| `category` | 分类管理：`create`/`list`/`set`/`clear`/`rename`/`delete` | `create NAME [--sort-order N]`、`set --chat ... --category ...`、`delete NAME --yes` 等 |
| `tag` | 标签管理：`create`/`list`/`attach`/`detach`/`delete` | `attach --chat ... --tag ...`、`delete NAME --yes` 等 |
| `stats` | 资料库概览与单会话统计 | `[--chat 会话] [--json]` |
| `checkup` | 只读体检：完整性、网页、索引、孤立文件、空间 | `[--chat 会话 ...] [--deep] [--json] [--details]` |
| `repair` | 安全修复：重建网页/搜索索引、清理过期临时文件 | `[--pages] [--search-index] [--staging] [--dry-run\|--apply] [--replace-modified]` |
| `verify` | 只读校验资料库、图片对象与网页摘要 | `[--chat 会话]` |
| `backup` | 生成独立备份：数据库快照、全部被引用图片、完整性清单 | `--output 新目录` |
| `restore` | 从独立备份或本地恢复点恢复到新目录并离线重建网页 | `--backup 目录 --root 新根` 或 `--recovery ID --library 来源库 [--source-root ...] --root 新根` |

完整操作、示例、冲突处理、网页与恢复细节见[本地资料库与增量归档操作指南](archive.md)。

### 与 v3.1 的关系

- v3.1 的单次导出（`export_wechat.py`）和独立网页转换（`render_html.py`）继续保留，行为不变，不会自动建立或写入资料库。只有用户明确要求归档时才建库。
- `import` 读取 v3.1 导出的 `聊天记录.json` 及同目录 `验证报告.json`；原文件和原报告不会被修改。缺报告时标为 `structure_only`，有报告且摘要一致时标为 `report_digest_match`；报告中的 `message_count` 与 JSON 不一致会按 `report_mismatch` 停止导入。输入路径或 JSON 为符号链接时拒绝导入。
- `export` 从资料库另存独立副本，格式与 v3.1 的 TXT、JSON、验证报告、网页和图片一致；它不修改资料库，也不代替 `backup`。
- v3.1 的 `--include-images` 是单次导出开关；v4.0 的图片偏好按会话记住，默认关闭，显式 `--include-images` 后保持开启；`update --no-images` 停止为该会话新增图片，不删除已有图片。语音、视频、表情、文件本体和转发内嵌图片仍不提取。
- v3.1 的 `验证报告.json` 与 v4.0 的 `verify` 是两套校验：前者校验单次导出文件，后者校验资料库、图片对象和网页摘要。`verify` 只读，不修改资料库。

### 退出码与脱敏反馈

- stdout 为 JSON；失败时 stderr 为 JSON，包含 `status`、`stage`、`error_code`、`reason`、`hint`；选择类错误另含 `candidates`。
- 退出码：`0` 成功（含 `status=partial`、网页待刷新、`checkup` 的 `ok`/`warning`、`repair` 的 `partial`）；`1` 失败（`status=failed` 或 `checkup` 的 `error`，如 `verify` 未通过、`arg_validate` 参数校验失败、`migration_required`、备份损坏、全部会话更新失败）；`2` 需要选择、重新预览、删除确认或写锁占用（`needs_library_selection`、`needs_selection`、`needs_account_selection`、`needs_preview`、`confirmation_required`、`library_busy`；命令行用法错误由 argparse 返回 2）。
- **`library_busy` 是 `status=failed`、`error_code=library_busy`、退出码 2**，不是 `status` 值。写锁被占用时等待后重试，不要并发写入。
- 结果中的 `write_status` 为 `committed`/`unchanged`，`content_status` 为 `complete`/`partial`，`page_status` 为 `published`/`pending`，并含 `counts`、`images`。`bind`、`backfill`、`retry-images` 在顶层返回这些字段；`import`、`update` 在 `chats[]` 中逐会话返回，顶层汇总 `counts`、`images` 与 `feedback`；`resolve` 返回 `write_status`、`page_status` 等，`rebuild-page` 返回逐会话 `page_status`。
- `feedback` 是脱敏摘要，常见字段有 `operation`、`write_status`、`content_status`、`page_status`、`counts`、`images`、`library_id`、`chat_id`、`message`。命令返回的路径、会话名、账号、候选、正文和 `review` 内容只用于本机交付；公开反馈请用 `feedback` 或脱敏计数，不要整段转发路径、会话名、账号或正文。
- 写锁：`import`（含预览）、`bind`、`update`、`backfill`、`retry-images`、`rebuild-page`、`resolve`、`migrate`、`backup`、`export`、`category`/`tag` 写操作、`repair --apply` 会占用写锁；`list`、`status`、`review`、`verify`、`checkup`、`stats`、`search`、`reindex`、`serve` 不占用写锁。写入用 SQLite 事务，网页在提交后发布；网页失败时资料已提交，`page_status=pending`，旧网页保留，之后 `rebuild-page` 即可。
- 隐私：资料库、图片、网页、搜索索引、恢复点、备份和另存导出均为本地明文；仅处理本人或获授权记录，不承诺零账号风险。不要把真实聊天内容、账号、密钥、数据库或未脱敏截图发到公开反馈。详见[安全与加密边界](security.md)。

### v4.1 阅读器与搜索（摘要）

- `serve [--root ...] [--library ...] [--port 0] [--no-open]`：只监听 `127.0.0.1`、随机令牌、只读、前台运行、Ctrl+C 退出；启动第一行 JSON 含 `url`（带 `token`）、`port`、`host`、`readonly`、`index`；已有健康服务返回 `already_running` 并复用 URL。不常驻、不读取微信。
- 路由：`/`、`/api/meta`、`/api/chats`、`/api/search`、`/api/stats`、`/api/images`、`/api/image/<sha>`、`/chat/<chat_id>/`、`/chat/<chat_id>/images/...`、`/images`、`/stats`、`/health`。所有页面/API 需 `token` 或 `X-Reader-Token`；校验 Host/Origin；CSP；无 CORS；无外部资源；只读 `archive.sqlite3`。`search.sqlite3` 是独立派生缓存，可能被阅读器建立/同步。
- 固定网页 URL 参数：`?q=<关键词>&focus=<server_id 或 row:序号>&reader=1`。无参数行为不变；`reader=1` 显示“返回资料库”。旧 v4.0 网页仍可打开，但会忽略这些参数，只打开会话；需先 `migrate` 再 `rebuild-page`（或 `repair --pages --apply`）才有参数能力。
- `search --query ...` 返回 `total`/`limit`/`offset`/`mode`/`results`/`chat_counts`/`index`；结果含 `chat`、`chat_id`、`sender`、`time`、`type`、`kind`、`snippet`、`matched_field`、`focus`、`category`、`tags`。3 字及以上走 FTS5 trigram，1–2 字或降级时 LIKE；引用/转发/卡片文本命中返回外层消息；待核对候选不入索引。
- `reindex [--chat ...] [--force]`：增量同步/单会话重建/全量重建；索引缺失/损坏自动重建；写入命令提交后自动同步，失败不回滚资料库。索引不进入备份/恢复点。

### v4.2 分类标签、图片浏览、统计与迁移（摘要）

- 分类：`category create NAME [--sort-order N]`、`list`、`set --chat ... --category ...`、`clear --chat ...`、`rename OLD NEW`、`delete NAME --yes`。标签：`tag create NAME`、`list`、`attach --chat ... --tag ...`、`detach --chat ... --tag ...`、`delete NAME --yes`。
- 一个会话 0/1 个分类、多个标签；重名不区分大小写；删除只解除关联；删除需 `--yes` 或交互确认，非交互返回 `confirmation_required`（退出码 2）。写操作走写锁/恢复点/`runs`，不改 `content_version`，有变化时 `library.revision+1`。`list --category/--tag`、`search --category/--tag`、`status` 输出分类/标签。
- 阅读器 `/images` 只列已归档可用图片（best asset：原图优先，否则缩略图），按会话/日期/版本筛选，分页/加载更多，灯箱，跳原消息；缺失/失败不列入但统计显示；不重新提取媒体。`/stats` 与 `archive.py stats` 展示概览和单会话月度、发言人、活跃时段、星期、类型、图片与完整性统计。
- `migrate --dry-run` / `migrate`：有数据时先建恢复点，补齐分类/标签表与 `media_objects`/`message_media`/`media_versions`/`media_derivatives`/`media_preferences`/`page_media`，`format_version=3`，`revision+1`；提交前做完整性与外键检查；失败不改原库；旧版 v4.x 程序会 `format_too_new`；迁移前建议 `backup`。

### v4.3 体检、修复、安全与性能（摘要）

- `checkup [--chat ...] [--deep] [--json] [--details]`：只读；`status=ok|warning|error`；`summary`、`checks[]`；无 error 退出码 0（可含 warning），有 error 退出码 1。检查 SQLite 完整性/外键、格式版本、消息摘要/server_id、覆盖/缺口、待核对/未确认、缺图/失败图、图片对象（`--deep` 全量 SHA）、网页、搜索索引、`runs`/`sources`、孤立文件、空间/恢复点。默认不输出正文/会话名/路径，`--details` 才本地显示。
- `repair [--pages] [--search-index] [--staging] [--dry-run|--apply] [--replace-modified]`：`--dry-run`/`--apply` 必须二选一；未指定范围默认全部；只修可重建项（网页、搜索索引、过期预览/临时文件、孤立页图），不删正式消息、图片对象、冲突、恢复点或备份；`--apply` 走写锁/恢复点/`runs`；`--dry-run` 只读；故障隔离，不产生半批数据。
- 安全：恢复清单严格校验、`safe_path`、对象 SHA-256、`verify`/`checkup` 报告孤立对象但不自动删除、阅读器令牌/回环/Host/Origin/CSP。加密：仍为本地明文，v4.3 只评估不内置；建议 BitLocker/EFS/加密容器；内置加密另立 v5.0。详见[安全与加密边界](security.md)。
- 性能：`tests/benchmark_library.py` 生成合成基准，报告见 `references/reports/`；数字为合成数据、单机、单次结果，不含真实微信。100k 目标：预览 ≤25s、首次应用 ≤50s、新增 100 条 ≤25s、网页重建 ≤22s、常见 ≥3 字搜索 P95 ≤200ms、`checkup` ≤20s；1M 至少完成导入/搜索/分页/体检并记录，不设硬门槛。以最终报告为准。
