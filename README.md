# 微信聊天导出 Skill

把 Windows 微信里的群聊和好友聊天记录导出为 TXT、JSON，也能做成可搜索的离线网页。无需转发到文件传输助手。v4.3 还可以建立本地资料库，按需增量归档、统一阅读与跨会话搜索、分类标签、图片浏览、统计、体检修复，并维护固定网页。[看 B 站演示](https://www.bilibili.com/video/BV1RYns6JERe/)

当前版本：**4.3.1**（资料库格式版本 2）。

## 安装

把这句话发给能在本机运行 PowerShell 的 AI 助手。

```text
帮我安装这个 Skill，完成初始化和环境自检，先不要读取微信。
https://github.com/yeklongdi/wechat-chat-export
```

> **给 AI 助手**　将完整仓库克隆到当前客户端的用户级 Skills 目录，已有同名目录时先检查版本。按[安装指南](references/getting-started.md#首次使用)运行 `./scripts/setup.ps1 -WithTests`，用它输出的 Python 执行 `scripts/check_env.py`。报告结果并提醒用户新开会话。

## 使用

登录电脑微信，把“读书会”换成你的群名或好友备注。

```text
帮我导出“读书会”最近 10 分钟的聊天记录，带上本机图片，生成离线网页。遇到重名先让我选。
```

默认保存在 `%USERPROFILE%\Documents\WeChat Exports`。双击 `聊天记录.html` 就能搜索、按发言人筛选、跳到指定日期。移动网页时请带上同目录的 `images/`。

已有 `聊天记录.json`？直接让 AI 把它转成离线网页，无需登录微信；也可以导入本地资料库长期维护，见下文。

## 本地资料库与增量归档（v4.0–v4.3.1）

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

v4.1–v4.3.1 新增：

- **统一只读阅读器与跨会话搜索（v4.1）**：`archive.py serve` 启动仅监听 `127.0.0.1`、带随机令牌的前台阅读器，Ctrl+C 退出；`archive.py search --query '合同'` 跨会话检索，`reindex` 维护独立、可重建的 `search.sqlite3`。搜索索引不进入备份。
- **分类、标签、图片浏览与统计（v4.2）**：`category`、`tag` 命令管理分类（每会话 0/1 个）和多标签；阅读器新增 `/images` 图片页与 `/stats` 统计页；`archive.py stats` 输出概览和单会话分布。分类/标签进入备份，阅读器仍只读，编辑走 CLI。
- **体检、修复、安全与性能（v4.3）**：`archive.py checkup` 只读体检，`archive.py repair --dry-run` 先看将处理项、`--apply` 只修可重建项；`tests/benchmark_library.py` 生成合成基准报告。体检无 error 退出码 0（可含 warning），有 error 退出码 1。
- **稳定性修复（v4.3.1）**：修复不同来源同秒同文消息误合并（R01）、群聊/私聊类型冲突写入（R02）、多轮图片冲突后“保留原图”回退（R03）、缺图重放误标完整（R04）、旧来源重放覆盖新名称（R05）、声明时间范围越界仍入库（R06）、无变更导入返回悬空恢复点（R07）。新增 R01–R07 自动化回归与离线验收；资料库格式仍为 2。旧库若已有误合并消息，需用原始导出核对，不能承诺自动还原。

**升级 v4.0 资料库**：格式 1 库仍可阅读、搜索、导出和备份，但会修改资料库的写命令（如 `import`、`update`、`rebuild-page`、`category`、`repair`）需先运行 `archive.py migrate`；`migrate --dry-run` 可先看计划。迁移前请先 `backup` 或确认恢复点可用；迁移后旧版 v4.0 程序会以 `format_too_new` 拒绝打开。旧 v4.0 备份/恢复点仍可 `restore`，恢复时自动迁移到格式 2。

完整命令、字段、退出码、迁移、阅读器安全、体检修复与隐私边界见[本地资料库与增量归档操作指南](references/archive.md)。`python -B scripts/check_env.py --version` 应输出 `4.3.1`；自检新增 `fts5`、`fts5_trigram`、`search_mode`，分别表示 FTS5、trigram 分词与当前搜索模式（`fts5-trigram` 或降级 `like`）。`archive_offline_ready` 表示离线归档所需文件与 Python SQLite 已就绪。合成基准报告、复现命令与偏差分析见 [reports/benchmark-v4.3.md](reports/benchmark-v4.3.md)。

## 更新

```text
帮我更新这个 Skill，保留本地改动，更新后告诉我版本和自检结果。
https://github.com/yeklongdi/wechat-chat-export
```

> [!IMPORTANT]
> 仅处理本人或获授权的记录。直接导出需要 Windows 微信 4.x，只能读取这台电脑上已有的消息。账号风险无法排除。导出文件、本地资料库、图片、网页、搜索索引、恢复点和备份均含明文，目录权限不等于加密；交给第三方 AI 分析前请确认隐私设置。v4.3.1 未做真实微信端到端验收，合成测试不等于真机结论；不内置加密，建议使用 BitLocker、EFS 或加密容器保护磁盘。详见[安全与加密边界](references/security.md)。

[手动安装与排错](references/getting-started.md) · [升级与自检](references/operation.md#升级与自检) · [版本兼容性](references/operation.md#账号与版本) · [导出参数](references/operation.md) · [本地资料库与增量归档](references/archive.md) · [安全与加密边界](references/security.md)
