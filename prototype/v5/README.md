# v5.0 语音、视频与文件归档技术预研原型

本目录是阶段 B 的可运行原型，不接入稳定版 `scripts/archive.py` 的默认运行路径，不改变资料库 `FORMAT_VERSION=2`。所有验证只使用脚本生成的合成 WAV/AMR/MP3、MP4/AVI、合成附件、合成消息清单和临时资料库；不读取真实微信聊天记录，不修改微信客户端，不上传任何数据。

## 运行

在仓库根目录执行（`<仓库外目录>` 请换成临时目录）：

```powershell
$py = Join-Path $env:LOCALAPPDATA 'wechat-chat-export\venv\Scripts\python.exe'
& $py -B -m prototype.v5.run_validation --work-dir '<仓库外目录>\v5_validation'
& $py -B -m prototype.v5.large_file_probe --work-dir '<仓库外目录>\v5_large'
& $py -B -m pytest -q tests\test_v5_prototype.py
```

`run_validation` 需要本机 `ffmpeg`/`ffprobe`（生成与探测合成媒体）以及 Node + Playwright + Chrome（离线浏览器检查）。缺少浏览器时浏览器检查会标记跳过；缺少 FFmpeg 时合成媒体生成会失败，不会退化为理论报告。`large_file_probe` 默认生成 1 GiB 与 4.1 GiB 合成文件，运行前后会清理临时文件，需要约 10 GiB 临时空间。

## 输出

- `run_validation` 在 `--work-dir` 下新建 `run_*` 目录，写入 `report.json`、静态网页、媒体副本、备份、恢复副本和浏览器结果 JSON。
- `large_file_probe` 写入 `large_file_report.json`。
- 这些产物都在仓库外，不应提交；仓库只保留源代码、测试和文档。

## 模块

| 文件 | 作用 |
|---|---|
| `media_manifest.py` | 按会话 + 可靠消息标识关联媒体；文件只认 appmsg 的 file 子类；输出匹配/缺失/冲突/待核对矩阵 |
| `media_probe.py` | 魔数初判 + 可选 FFprobe；识别容器、编码、时长与浏览器提示 |
| `media_store.py` | 1 MiB 分块复制、SHA-256 流式校验、原子落盘、按摘要去重、空间预估、安全导出名 |
| `schema3_probe.py` | 格式 2 → 3 的增量表迁移原型、失败事务回滚、旧版隔离检查 |
| `media_archive.py` | 格式 3 媒体引用、版本、播放副本、缺失重试、备份恢复与校验 |
| `viewer_probe.py` | 断网静态网页与本机阅读器网页；相对路径、按需播放、文件下载入口 |
| `media_reader.py` | 本机只读 HTTP 原型：令牌、HEAD、单区间 Range/206/416、受控下载 |
| `generate_fixtures.py` | 合成媒体、消息清单、附件与关联候选生成 |
| `browser_check.cjs` | Playwright + Chrome 离线播放、暂停、跳转、单播放、下载名与无外部请求检查 |
| `run_validation.py` | 端到端验证编排与报告输出 |
| `large_file_probe.py` | 大文件流式复制、校验、去重与峰值内存实测 |

## 原型边界

- 真实微信语音编码（例如 SILK 及其容器）尚未用真实样本验证；本原型只证明 WAV 可直接播放、合成 AMR 可由 FFmpeg 解码为 WAV 后离线播放，以及 MP4(H.264/AAC) 可播放和跳转、AVI 不被 Chrome 内播。
- 真实微信媒体目录、数据库对象标识与导出清单尚未接入；关联矩阵只验证合成清单上的规则。
- 格式 3 只验证了 2 → 3 的增量迁移、失败回滚、旧版拒绝和备份恢复；尚未启用正式迁移命令，也未实现完整产品 UI。
- FFmpeg 是可选外部工具，不随仓库分发；许可证与分发边界见阶段 B 可行性报告。
