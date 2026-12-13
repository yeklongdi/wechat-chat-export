# 微信聊天导出 Skill

让 AI 把 **Windows 微信 4.x 在这台电脑上已有的群聊、好友记录**导出为 TXT 和 JSON，可按会话和时间筛选，保留引用并展开合并转发。无需转发到文件传输助手。手机独有、已删除的记录无法补回。默认不复制媒体，可按需试用普通图片归档。

仅处理本人或明确获准处理的记录。脚本在本机只读处理，密钥和解密后的数据库只留在内存中，**不承诺零封号风险**。导出的 TXT、JSON 含明文。客户端可能将指令、候选账号、会话名和运行结果传给第三方 AI。让 AI 打开、分析或上传导出文件时，服务商也可能接触聊天正文。请先核对客户端的数据处理设置。

## 首次使用

准备 Windows 10/11、Git、Python 3.11+（支持 `sqlite3.deserialize`）和允许在本机运行 Skill 与 PowerShell 的 AI 客户端。首次安装依赖需要联网。导出前保持电脑微信已登录，确认测试会话的记录在这台电脑上可见。[查看版本核验情况](references/operation.md#账号与版本)。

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

   > 使用 $wechat-chat-export，导出“测试群”最近 10 分钟的记录，保存 TXT 和 JSON。遇到多个账号或会话时先让我选择。只告诉我消息数、验证结果和三个文件的位置，不要打开聊天正文。

默认保存到 `%USERPROFILE%\Documents\WeChat Exports\<会话>_<时间戳>_<随机后缀>\`。打开 `聊天记录.txt` 对照测试消息和缩进引用，`聊天记录.json` 保留结构化字段，`验证报告.json` 记录回读结果。若消息数为 0，先核对本机记录及时间。可继续让 AI 按好友备注、会话 ID、指定时段或本机全部历史导出，多个会话分别保存。

## 找群、带图和核对结果

- **重名群或退群后找不到原名**时，让 AI 用 `--list-chats` 列出候选。用 `@chatroom` 查群，或搜“群聊”找无名群。按最近消息时间、消息数和会话 ID 核对，由你确认 ID 后导出。目录按分片累计，导出按时间筛选并去重，两处条数可能不同。若提示本机无聊天记录表，仅有联系人或会话信息无法导出正文。
- **需要图片**时，可告诉 AI “导出测试群最近 10 分钟的记录，带上本机图片，使用 `--include-images`”。先试原图或高清图，再试缩略图。成功后图片在同一目录的 `images/` 中，TXT 标注相对路径，重复内容只存一份。图片是明文，请一并保管。缺图、解码失败或无法离线取得图片解码参数时仍保留文字。合并转发内嵌图片、语音、视频、表情和文件本体暂不导出。
- **核验结果**看 `验证报告.json` 的 `completeness`。时间窗内无消息为 `empty`，有未确认发送方、引用或请求的图片缺失、失败为 `partial`，其余有消息的结果为 `complete`。未请求图片、仅取得缩略图或跳过范围外媒体不会单独造成 `partial`。报告记录版本、时间窗、条数、媒体统计和文件摘要，不含正文、会话名、姓名、账号和绝对路径。命令返回的交付信息另含会话与路径，勿直接公开。

## 卡在哪一步

| 场景 | 识别方式 | 接下来怎么做 |
|---|---|---|
| 1. 尚未安装或环境未就绪 | AI 找不到 Skill，或初始化时报 Python、依赖错误 | 核对安装目录和 `SKILL.md`，检查 `python --version`、网络及依赖，重试第 2 步。 |
| 2. 客户端拒绝执行 | 客户端因隐私、安全策略或没有本地 Shell 权限而拒绝 | **在拒绝处停止，不继续导出。** 当前宿主不支持该操作。不要关闭防护或绕过策略，仅在获准运行本地 Skill 的环境使用。 |
| 3. 运行后失败 | 脚本已执行，返回 `status=failed` | 记下 `stage`、`error_code` 和 `hint`，按[阶段表排查](references/operation.md#阶段诊断)，反馈前删除路径、姓名和账号信息。 |

`needs_account_selection` 或 `needs_selection` 表示等待选择。仅向当前客户端确认目标账号或准确会话 ID，勿公开候选列表、真实聊天、数据库、密钥或未脱敏截图。
