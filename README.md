# 微信聊天导出 Skill

把 Windows 微信里的群聊和好友聊天记录导出为 TXT、JSON，也能做成可搜索的离线网页。无需转发到文件传输助手。[看 B 站演示](https://www.bilibili.com/video/BV1RYns6JERe/)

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

已有 `聊天记录.json`？直接让 AI 把它转成离线网页，无需登录微信。

## 更新

```text
帮我更新这个 Skill，保留本地改动，更新后告诉我版本和自检结果。
https://github.com/yeklongdi/wechat-chat-export
```

> [!IMPORTANT]
> 仅处理本人或获授权的记录。直接导出需要 Windows 微信 4.x，只能读取这台电脑上已有的消息。账号风险无法排除。导出文件含明文，交给第三方 AI 分析前请确认隐私设置。

[手动安装与排错](references/getting-started.md) · [升级与自检](references/operation.md#升级与自检) · [版本兼容性](references/operation.md#账号与版本) · [导出参数](references/operation.md)
