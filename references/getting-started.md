# 微信聊天导出使用指南

让 AI 把 **Windows 微信 4.x 在这台电脑上已有的群聊、好友记录**默认导出为精简 Markdown（`聊天记录.md`，适合传输与 AI 对话分析）和离线 HTML（`聊天记录.html` 及根目录总览 `全部聊天.html`），可按会话和时间筛选，保留引用并展开合并转发；需要结构化 JSON 或纯文本 TXT 时可按需传入 `--json` / `--txt`。无需转发到文件传输助手。手机独有、已删除的记录无法补回。默认不复制媒体，可按需试用普通图片归档。

仅处理本人或明确获准处理的记录。脚本在本机只读处理，密钥和解密后的数据库只留在内存中，**不承诺零封号风险**。导出的 Markdown、HTML、TXT、JSON 均含明文。客户端可能将指令、候选账号、会话名和运行结果传给第三方 AI。让 AI 打开、分析或上传导出文件时，服务商也可能接触聊天正文。请先核对客户端的数据处理设置。

## 首次使用

已安装旧版的用户可直接查看[升级与自检](operation.md#升级与自检)。v3.1 支持将已有 JSON 转换为离线网页；v4.3 另提供本地资料库、只读阅读器与搜索、分类标签、图片浏览、统计、体检修复和备份恢复。

准备 Windows 10/11、Git、Python 3.11+（支持 `sqlite3.deserialize`）和允许在本机运行 Skill 与 PowerShell 的 AI 客户端。首次安装依赖需要联网。导出前保持电脑微信已登录，确认测试会话的记录在这台电脑上可见。[查看版本核验情况](operation.md#账号与版本)。

1. **获取并安装。** 无 Releases 独立安装包，通过 git clone 获取 Skill 目录。在 PowerShell 中按客户端选一行执行，已有同名目录时先核对安装版本。

   ```powershell
   # Codex
   git clone https://github.com/yeklongdi/wechat-chat-export.git "$HOME\.codex\skills\wechat-chat-export"
   # Claude Code
   git clone https://github.com/yeklongdi/wechat-chat-export.git "$HOME\.claude\skills\wechat-chat-export"
   # 使用用户级 .agents/skills 的客户端
   git clone https://github.com/yeklongdi/wechat-chat-export.git "$HOME\.agents\skills\wechat-chat-export"
   ```

2. **初始化。** 确认目录里直接有 `SKILL.md` 和 `scripts`，重新打开客户端会话。把下面的话发给 AI。初始化只创建或复用独立 Python 环境、安装依赖并运行合成测试，不访问微信。

   > 请使用 $wechat-chat-export，在该 Skill 根目录运行 `./scripts/setup.ps1 -WithTests`。只做初始化，报告测试结果，先不要导出。

3. **试导出最近 10 分钟。** 选一个最近 10 分钟内有测试消息的非敏感会话，将“测试群”换成它的准确名称。测试通过后发给 AI。

   > 使用 $wechat-chat-export，导出“测试群”最近 10 分钟的记录。遇到多个账号或会话时先让我选择。只告诉我消息数、验证结果和导出文件的位置，不要打开聊天正文。

默认保存到 `%USERPROFILE%\Documents\WeChat Exports\<会话>_<时间戳>_<随机后缀>\`，默认产出 **`聊天记录.md`**（精简对话流 Markdown）、**`聊天记录.html`**（离线交互网页，同时更新根目录 **`全部聊天.html`** 总览）和轻量的脱敏 **`验证报告.json`**。默认不再生成大体积的 `聊天记录.json` 和 `聊天记录.txt`；如果后续需要导入本地资料库或使用离线转换脚本，导出时加上 `--json`（需要纯文本时加 `--txt`）。若消息数为 0，先核对本机记录及时间。可继续让 AI 按好友备注、会话 ID、指定时段或本机全部历史导出，多个会话分别保存。

## 在浏览器里离线阅读

默认实时导出已包含离线 HTML 和 Markdown（不需要网页或 Markdown 时可传 `--no-html` / `--no-md`；如需同时归档普通图片加 `--include-images`；如需额外保存结构化数据加 `--json` / `--txt`）。所有格式参数均与 `--list-chats` 互斥。

导出多个会话后，打开导出根目录（默认 `Documents\WeChat Exports`）的 **`全部聊天.html`**：左侧列出全部导出会话并支持跨会话搜索，「导出检查」显示条数、校验结果、完整度、图片和其他未提取媒体，点会话后即可阅读。每个会话目录中的独立 `聊天记录.html` 与 `聊天记录.md` 仍保留。已有导出可在 Skill 根目录仅用标准库重建总览（自动兼容含 `聊天记录.json` 或仅含 `聊天记录.html` 的目录），无需登录或启动微信，不读取微信数据库、进程内存，也不联网：

```powershell
python -B scripts/render_overview.py "$env:USERPROFILE\Documents\WeChat Exports"
```

对于已包含 `聊天记录.json` 的旧导出（或使用 `--json` 导出的目录），也可单独离线转换为 `聊天记录.html` 或精简 `聊天记录.md`，或用 `--output` 另存新文件：

```powershell
python -B scripts/render_html.py 'D:\导出\测试群'
python -B scripts/render_html.py 'D:\导出\测试群\聊天记录.json' --output 'D:\导出\测试群\阅读.html'
python -B scripts/render_markdown.py 'D:\导出\测试群'
```

单会话网页可搜索、按发言人或类型筛选、跳转日期、查看引用和合并转发；`全部聊天.html` 还提供跨会话搜索与导出检查。网页内嵌样式与脚本，使用严格 CSP，不加载外部资源。仅主动点击有效的 HTTP 或 HTTPS 链接时才会打开外部网页。**HTML 及总览页都含明文聊天记录**，图片仍在各会话目录的 `images/` 中，移动或分享时请把整个导出根目录一起保管。

独立脚本默认拒绝覆盖，确认要替换目标网页时加 `--overwrite`。导出时的 `验证报告.json` 用 `html_exported` 标记当次是否生成网页，生成时另记 `html_bytes` 和 `html_sha256`。事后转换与总览重建不改写原报告。

## 本地资料库与增量归档（v4.0–v4.3）

如果希望把同一会话长期保存、反复更新，而不是每次新建导出目录，可以使用本地资料库。v4.0 提供离线导入旧 JSON、绑定当前微信会话后按需增量归档、固定离线网页、冲突核对、图片补齐、恢复点与独立备份；v4.1 增加只读阅读器与跨会话搜索；v4.2 增加分类/标签、图片统一浏览、统计与格式 2 迁移；v4.3 增加体检/修复、安全加固与性能基准；v5.0 正式归档语音、视频和文件附件，支持按需播放、媒体检索、补录、备份恢复与体检修复。v3.1 的单次导出和 `render_html.py` 继续可用，且不会自动入库；只有明确要求归档时才建库。

在 Skill 根目录执行（路径为示意）：

```powershell
python -B scripts/archive.py init --alias 读书会
python -B scripts/archive.py import --input 'D:\导出\读书会' --preview
python -B scripts/archive.py import --input 'D:\导出\读书会' --apply --preview-id '<预览返回的 preview_id>'
```

旧 JSON 导入不需要登录微信。要接入当前微信会话的持续更新，再执行 `bind --chat '读书会' --from 2026-12-01`，之后用 `update --chat '读书会'`；打开 `status --chat '读书会'` 返回的 `page_file` 即可阅读（多库时加 `--library`）。默认资料库在 `%LOCALAPPDATA%\wechat-chat-export\libraries\`，可用 `--root` 指定其他私有目录。资料库、图片、网页、搜索索引、恢复点和备份都是本机明文，目录权限不等于加密；只处理本人或获授权的记录，不承诺零账号风险。

升级后可在 Skill 根目录运行 `python -B scripts/check_env.py --version` 确认版本为 `5.3.1`；`archive_offline_ready` 表示离线归档所需文件及 Python SQLite 已就绪，`fts5`、`fts5_trigram`、`search_mode` 表示全文检索能力与当前模式（`fts5-trigram` 或降级 `like`）；`optional.ffmpeg`/`optional.ffprobe` 表示可选的媒体探测与播放副本工具是否可用。完整命令、预览确认、冲突处理、备份恢复和退出码见[本地资料库与增量归档操作指南](archive.md)。

### 阅读器、搜索、分类标签、统计与体检（v4.1–v4.3）

- **只读阅读器**：`python -B scripts/archive.py serve --library 读书会` 启动仅监听 `127.0.0.1`、带随机令牌的前台阅读器；默认自动打开浏览器，`--no-open` 不打开；按 Ctrl+C 退出。启动第一行 JSON 的 `url` 已带 `token`，请直接使用该地址。阅读器不常驻、不读取微信、不提供写入接口；分类/标签编辑仍走 CLI。已有健康服务会复用 URL。
- **跨会话搜索**：`python -B scripts/archive.py search --query '合同' --limit 20`；3 字及以上走 FTS5 trigram，1–2 字或环境不支持时降级 LIKE。`reindex` 可增量同步或重建独立索引 `search.sqlite3`；索引不进入备份，恢复后首次搜索会重建。
- **分类与标签**：`category create '公司工作'`、`category set --chat '读书会' --category '公司工作'`、`tag create '重要资料'`、`tag attach --chat '读书会' --tag '重要资料'`。一个会话最多一个分类、可有多个标签；删除需 `--yes` 或交互确认，只解除关联。`list`、`search`、`status` 会显示分类/标签。
- **图片与统计**：阅读器 `/images` 只列已归档可用图片（原图优先，否则缩略图），支持会话/日期/版本筛选、加载更多、灯箱和跳原消息；缺失/失败图片只在统计中显示。`python -B scripts/archive.py stats --chat '读书会'` 输出概览与月度、发言人、活跃时段、星期、类型等统计。
- **体检与修复**：`python -B scripts/archive.py checkup` 只读体检；无 error 退出码 0（可含 warning），有 error 退出码 1。`repair --dry-run` 先看将处理项，`repair --apply` 只修可重建项（网页、搜索索引、过期预览/临时文件、孤立页图），不删除正式消息、图片对象、冲突、恢复点或备份。
- **旧库迁移**：v4.0/v4.3 的格式 1/2 库仍可阅读、搜索、导出和备份；会修改资料库的写命令需先 `python -B scripts/archive.py migrate`。先 `migrate --dry-run` 查看，迁移前建议 `backup`；迁移后旧版 v4.x 程序会以 `format_too_new` 拒绝打开。旧 v4.0/v4.3 备份/恢复点仍可 `restore` 并自动迁移到格式 3。

安全边界、BitLocker/EFS、加密容器与数据库加密的取舍见[安全与加密边界](security.md)。v4.3 未做真实微信端到端验收，合成测试不等于真机结论；浏览器测试为可选。

## 找群、带图和核对结果

- **重名群或退群后找不到原名**时，让 AI 用 `--list-chats` 列出候选。用 `@chatroom` 查群，或搜“群聊”找无名群。按最近消息时间、消息数和会话 ID 核对，由你确认 ID 后导出。目录按分片累计，导出按时间筛选并去重，两处条数可能不同。若提示本机无聊天记录表，仅有联系人或会话信息无法导出正文。
- **需要图片**时，可告诉 AI “导出测试群最近 10 分钟的记录，带上本机图片，使用 `--include-images`”。先试原图或高清图，再试缩略图。成功后图片在同一目录的 `images/` 中，TXT 标注相对路径，重复内容只存一份。图片是明文，请一并保管。缺图、解码失败或无法离线取得图片解码参数时仍保留文字。合并转发内嵌图片、语音、视频、表情和文件本体暂不导出。
- **核验结果**看 `验证报告.json` 的 `completeness`。时间窗内无消息为 `empty`，有未确认发送方、引用或请求的图片缺失、失败为 `partial`，其余有消息的结果为 `complete`。未请求图片、仅取得缩略图或跳过范围外媒体不会单独造成 `partial`。报告记录版本、时间窗、条数、媒体统计和文件摘要，不含正文、会话名、姓名、账号和绝对路径。命令返回的交付信息另含会话与路径，勿直接公开。

## 卡在哪一步

| 场景 | 识别方式 | 接下来怎么做 |
|---|---|---|
| 1. 尚未安装或环境未就绪 | AI 找不到 Skill，或初始化时报 Python、依赖错误 | 核对安装目录和 `SKILL.md`，检查 `python --version`、网络及依赖，重试第 2 步。 |
| 2. 客户端拒绝执行 | 客户端因隐私、安全策略或没有本地 Shell 权限而拒绝 | **在拒绝处停止，不继续导出。** 当前宿主不支持该操作。不要关闭防护或绕过策略，仅在获准运行本地 Skill 的环境使用。 |
| 3. 运行后失败 | 脚本已执行，返回 `status=failed` | 记下 `stage`、`error_code` 和 `hint`，按[阶段表排查](operation.md#阶段诊断)，反馈前删除路径、姓名和账号信息。 |

`needs_account_selection` 或 `needs_selection` 表示等待选择。仅向当前客户端确认目标账号或准确会话 ID，勿公开候选列表、真实聊天、数据库、密钥或未脱敏截图。
