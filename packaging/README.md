# Windows 本地网页构建

在仓库根目录使用 Windows x64 Python 3.12、PyInstaller 6、项目运行依赖与 Inno Setup 6：

```powershell
powershell -NoProfile -File packaging/build_windows.ps1 -OutDir "$env:TEMP\wce-build"
```

`release` 输出当前用户安装包及便携 ZIP，另含版本清单、SHA-256、合成自检。仅需一个包。停止后台、备份资料后升级；回退可解压旧版至新目录，资料库降级须另用对应版本备份恢复到新目录。禁止直接覆盖较新格式的库。

`verify_install.ps1` 仅供隔离环境安装演练。`update_drill.ps1` 使用临时测试密钥；摘要不能证明来源。正式发行必须另行签名、从可信渠道取得公钥并强制验签。未签名构建不提供自动更新。
