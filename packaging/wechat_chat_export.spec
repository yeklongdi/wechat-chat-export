import os
from pathlib import Path

scripts = Path(SPECPATH).parent / "scripts"
resources = ["viewer.html", "reader.html", "manage.html", "manage.css", "manage.js"]
extra = [p for p in os.getenv("WECHAT_BUILD_EXTRA_PATHS", "").split(os.pathsep) if p]
a = Analysis([str(scripts / "web_launcher.py")],
    pathex=[str(scripts), str(scripts / "vendor"), *extra],
    datas=[(str(scripts / file), "scripts") for file in resources],
    hiddenimports=["appmsg", "message", "zstandard"],
    excludes=["tkinter", "_tkinter", "desktop_app", "desktop_ai_panel", "ai_service",
              "ai_store", "ai_llm", "ai_asr", "ai_ops", "faster_whisper", "ctranslate2",
              "torch", "numpy", "onnxruntime", "av", "playwright", "pytest", "wcdb_key_tool_windows"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="WeChatChatExport",
          console=False, upx=False, version=os.getenv("WECHAT_BUILD_VERSION_FILE") or None)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="WeChatChatExport")
