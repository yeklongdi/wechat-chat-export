# 微信聊天导出 Skill

按群聊、好友和时间整理 Windows 微信记录，导出 TXT、JSON 或可搜索的离线网页。用 Chrome 跨会话查找消息、浏览图片、播放兼容语音和视频，也能给会话打标签、备份整个资料库。

[B 站演示](https://www.bilibili.com/video/BV1RYns6JERe/) · [v5.3.0 预发布版](https://github.com/yeklongdi/wechat-chat-export/releases/tag/v5.3.0) · [使用指南](references/web.md) · [反馈问题](https://github.com/yeklongdi/wechat-chat-export/issues)

> [!IMPORTANT]
> **聊天记录还在微信里？** 确认 Windows 微信版本受支持后，先看 [Skill 安装](#安装-skill)。Chrome 管理页不能直接从微信获取记录。
>
> **已有 `聊天记录.json`？** 直接下载下面的便携版。只需 Windows x64 和 Chrome，无需 AI 工具、API Key 或另装 Python。

## Chrome 本地管理页

[下载便携版 ZIP · 17.57 MB](https://github.com/yeklongdi/wechat-chat-export/releases/download/v5.3.0/WeChatChatExport-Portable-5.3.0-x64.zip)　|　[下载安装版 EXE · 15.59 MB](https://github.com/yeklongdi/wechat-chat-export/releases/download/v5.3.0/WeChatChatExport-Setup-5.3.0-x64.exe)　|　[SHA-256 校验值](https://github.com/yeklongdi/wechat-chat-export/releases/download/v5.3.0/SHA256SUMS-v5.3.0.txt)

两个包任选一个。**预发布版尚未正式签名**，建议先用演示数据体验。

1. 完整解压便携包，双击 `WeChatChatExport.exe`；安装版从开始菜单启动。
2. 在 Chrome 里新建资料库。点「演示数据」试用，或点「导入或更新」选择包含 `聊天记录.json` 和配套媒体的文件夹。
3. 核对消息数量和差异，再点「确认写入」。以后导入同一会话的新记录，固定网页会随之更新。
4. 用完点「停止服务」。导出的 HTML 仍能离线打开，复制时请带上配套媒体目录。

![用合成记录演示 Chrome 会话管理、搜索、分类和导出](references/web-demo.png)

## 安装 Skill

把这句话发给能在本机运行 PowerShell 的 AI 助手。

```text
帮我安装这个 Skill，完成初始化和环境自检，先不要读取微信。
https://github.com/yeklongdi/wechat-chat-export
```

> **给 AI 助手**　将完整仓库克隆到当前客户端的用户级 Skills 目录，已有同名目录时先检查版本。按[安装指南](references/getting-started.md#首次使用)运行 `./scripts/setup.ps1 -WithTests`，用它输出的 Python 执行 `scripts/check_env.py`。报告结果并提醒用户新开会话。

### 使用示例

登录电脑微信，把“读书会”换成你的群名或好友备注。

```text
帮我导出“读书会”最近 10 分钟的聊天记录，带上本机图片，生成离线网页。遇到重名先让我选。
```

默认保存在 `%USERPROFILE%\Documents\WeChat Exports`。双击 `聊天记录.html` 就能搜索、按发言人筛选、跳到指定日期。移动网页时请带上同目录的 `images/`。

导出完成后，选择包含 `聊天记录.json` 的文件夹即可导入 [Chrome 本地管理页](#chrome-本地管理页)。只处理本人或获授权的记录，导出和备份均为明文。

<details>
<summary>进阶用法：命令行与增量归档</summary>

v4.0 新增本地资料库：可离线导入旧 JSON，或绑定当前微信会话后按需增量更新；每个会话只维护一份固定离线网页。v3.1 的单次导出方式保持不变，不会自动入库；只有明确要求归档时才建库。

在 Skill 根目录执行（路径为示意）：

```powershell
python -B scripts/archive.py init --alias 读书会
python -B scripts/archive.py import --input 'D:\导出\读书会' --preview
python -B scripts/archive.py import --input 'D:\导出\读书会' --apply --preview-id '<预览返回的 preview_id>'
python -B scripts/archive.py bind --chat '读书会' --from 2026-12-01
python -B scripts/archive.py update --chat '读书会'
```

只做离线阅读时，到 `import --apply` 即可；需要持续更新时再 `bind`，之后用 `update`。默认资料库在 `%LOCALAPPDATA%\wechat-chat-export\libraries\`，可用 `--root` 指定其他私有目录。打开 `status --chat '读书会'` 返回的 `page_file`（固定为 `pages/chat_<8位ID>/聊天记录.html`；多库时加 `--library`）即可阅读；移动网页时带上同目录的 `images/`。旧 JSON 导入无需登录微信；`bind` 和 `update` 需要本机微信 4.x 已登录。

v4.1–v4.3.2 新增：

- **统一只读阅读器与跨会话搜索（v4.1）**：`archive.py serve` 启动仅监听 `127.0.0.1`、带随机令牌的前台阅读器，Ctrl+C 退出；`archive.py search --query '合同'` 跨会话检索，`reindex` 维护独立、可重建的 `search.sqlite3`。搜索索引不进入备份。
- **分类、标签、图片浏览与统计（v4.2）**：`category`、`tag` 命令管理分类（每会话 0/1 个）和多标签；阅读器新增 `/images` 图片页与 `/stats` 统计页；`archive.py stats` 输出概览和单会话分布。分类/标签进入备份，阅读器仍只读，编辑走 CLI。
- **体检、修复、安全与性能（v4.3）**：`archive.py checkup` 只读体检，`archive.py repair --dry-run` 先看将处理项、`--apply` 只修可重建项；`tests/benchmark_library.py` 生成合成基准报告。体检无 error 退出码 0（可含 warning），有 error 退出码 1。
- **稳定性修复（v4.3.1）**：修复不同来源同秒同文消息误合并（R01）、群聊/私聊类型冲突写入（R02）、多轮图片冲突后“保留原图”回退（R03）、缺图重放误标完整（R04）、旧来源重放覆盖新名称（R05）、声明时间范围越界仍入库（R06）、无变更导入返回悬空恢复点（R07）。新增 R01–R07 自动化回归与离线验收；资料库格式仍为 2。旧库若已有误合并消息，需用原始导出核对，不能承诺自动还原。
- **补录名称稳定性（v4.3.2）**：修复 R08。补齐旧导出中的图片后重导、或先导入新记录再首次补入历史记录时，不再把当前群名和网页标题改回旧名；旧名保留为去重别名，真正更晚且唯一的名称仍会更新。名称判定与消息/媒体写入分开，同时间依据异名、无可靠时间或已绑定会话保留当前名称并提示复核。新增 8 项合成回归；资料库格式仍为 2。
- **媒体正式入库（v5.0）**：在导出 JSON 中附带 `media[]`（`kind` 为 `voice`/`video`/`file`，含 `relative_path`、`sha256`、`bytes`、`message_ref`）即可随导入归档。只按会话 + 服务端 ID 或 `source_database` + `local_id` 关联，禁止仅凭同名/同秒/大小猜测；缺失、摘要不符、冲突、无可靠引用分别呈现。原件按 SHA-256 去重分块存储，网页与独立导出使用相对路径；只读阅读器支持 HEAD、Range、中文附件名下载、按类型/状态检索与定位原消息；语音/视频按需播放，原件状态与内播状态分开。`retry-media` 只补缺失/失败/待核对引用或重建语音播放副本，不新增消息、不改会话名。`migrate` 支持格式 1/2 → 3；备份/恢复/体检/修复/校验均覆盖媒体对象与网页副本。缺 FFmpeg 时可归档原件，AMR 播放副本与部分视频内播不可用。
- **网页管理**：Chrome 负责管理操作，阅读器保持只读。v5.1 桌面原型仅保留在源码中，不随包启动。

**升级旧资料库**：格式 1/2 库仍可阅读、搜索、导出和备份，但会修改资料库的写命令（如 `import`、`update`、`rebuild-page`、`category`、`repair`）需先运行 `archive.py migrate`；`migrate --dry-run` 可先看计划。迁移前请先 `backup` 或确认恢复点可用；迁移后旧版 v4.x 程序会以 `format_too_new` 拒绝打开。旧 v4.0 备份/恢复点仍可 `restore`，恢复时自动迁移到格式 3。

详细命令和迁移说明见[本地资料库与增量归档操作指南](references/archive.md)。`python -B scripts/check_env.py --version` 应输出 `5.3.0`。缺 FFmpeg 不影响媒体原件归档。见[合成基准](reports/benchmark-v5.0.md)。

</details>

## 更新 Skill

```text
帮我更新这个 Skill，保留本地改动，更新后告诉我版本和自检结果。
https://github.com/yeklongdi/wechat-chat-export
```

## Windows 安装包与便携版（v5.3）

`packaging/` 提供 Windows x64 构建配置。包含 Python、SQLite 和网页资源，不含本地模型、推理组件、FFmpeg 或桌面管理窗口。

```powershell
powershell -NoProfile -File packaging\build_windows.ps1 -OutDir "$env:TEMP\wce-build"
```

- 安装位置：`%LOCALAPPDATA%\Programs\WeChatChatExport`；资料在 `%LOCALAPPDATA%\wechat-chat-export`，**卸载默认保留**。
- 自检：`WeChatChatExport.exe --self-test --self-test-out 自检.json`（临时目录 + 合成数据，核心检查全过退出码 0）。
- **测试构建未做正式代码签名，未启用自动更新**；摘要只能核对完整性，不能代替签名。未在干净 Windows 虚拟机/无 Python 机器上验收（见发布记录）。
- 升级：运行新版本安装包覆盖安装；不会静默迁移资料库。程序回退与资料库恢复分别演练。详见 [packaging/README.md](packaging/README.md)。

> [!IMPORTANT]
> 仅处理本人或获授权的记录。直接导出需要 Windows 微信 4.x，只能读取这台电脑上已有的消息。账号风险无法排除。导出文件、本地资料库、图片、语音、视频、附件、网页、搜索索引、恢复点和备份均含明文，目录权限不等于加密；交给第三方 AI 分析前请确认隐私设置。v5.0 的媒体清单与格式来自合成样本，未做真实微信媒体端到端验收；不内置加密，建议使用 BitLocker、EFS 或加密容器保护磁盘。详见[安全与加密边界](references/security.md)。

[手动安装与排错](references/getting-started.md) · [升级与自检](references/operation.md#升级与自检) · [版本兼容性](references/operation.md#账号与版本) · [导出参数](references/operation.md) · [本地资料库与增量归档](references/archive.md) · [安全与加密边界](references/security.md)

