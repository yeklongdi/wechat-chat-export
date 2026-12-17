"""离线核对 Skill 文件、Python 和运行依赖，不读取微信或聊天记录。"""
import argparse
import json
from pathlib import Path
import sys

VERSION = "4.3.0"
ROOT = Path(__file__).resolve().parent
VIEWER = ("render_html.py", "viewer.html", "export_paths.py", "message_display.py")
EXPORT = ("export_wechat.py", "chat_catalog.py", "image_export.py", "vendor/message.py",
          "vendor/appmsg.py", "vendor/crypto_backend.py", "vendor/wal_snapshot.py",
          "vendor/wcdb_key_tool_windows.py")
ARCHIVE = ("archive.py", "archive_compare.py", "archive_schema.py", "archive_state.py",
           "archive_ingest.py", "archive_web.py", "archive_search.py", "archive_reader.py",
           "archive_taxonomy.py", "archive_stats.py", "archive_checkup.py")


def check():
    try:
        import sqlite3
        sqlite_ok = hasattr(sqlite3.Connection, "deserialize")
    except ImportError:
        sqlite_ok = False
    fts5 = trigram = False
    try:
        import sqlite3
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE probe_fts USING fts5(text)")
            fts5 = True
        except sqlite3.DatabaseError:
            pass
        try:
            if fts5:
                probe.execute("CREATE VIRTUAL TABLE probe_tri USING fts5(text, tokenize='trigram')")
                trigram = True
        except sqlite3.DatabaseError:
            pass
        probe.close()
    except (ImportError, sqlite3.DatabaseError):
        pass
    missing = []
    for module in ("Crypto.Cipher.AES", "Crypto.Util.Padding", "zstandard"):
        try:
            __import__(module)
        except (ImportError, OSError, RuntimeError):
            missing.append(module)
    files = [name for name in VIEWER + EXPORT + ARCHIVE if not (ROOT / name).is_file()]
    python_ok = sys.version_info >= (3, 11)
    viewer_ok = python_ok and not set(VIEWER).intersection(files)
    archive_ok = python_ok and sqlite_ok and not set(ARCHIVE).intersection(files)
    export_ok = sys.platform == "win32" and sqlite_ok and python_ok and not (files or missing)
    hints = []
    if files:
        hints.append("请补齐完整的 Skill 目录。")
    if not python_ok or not sqlite_ok:
        hints.append("请使用带 sqlite3.deserialize 的 Python 3.11 或更高版本。")
    if missing:
        hints.append("请运行 scripts/setup.ps1 并使用它输出的 Python 路径重试。")
    if sys.platform != "win32":
        hints.append("从微信直接导出需使用 Windows。")
    return {"skill_version": VERSION, "python": sys.version.split()[0], "platform": sys.platform,
            "sqlite_deserialize": sqlite_ok, "missing_files": files, "missing_modules": missing,
            "fts5": fts5, "fts5_trigram": trigram,
            "search_mode": "fts5-trigram" if fts5 and trigram else "like",
            "offline_html_ready": viewer_ok, "archive_offline_ready": archive_ok,
            "export_environment_ready": export_ok, "hints": hints}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.parse_args()
    result = check()
    print(json.dumps(result))
    sys.exit(0 if result["export_environment_ready"] else 1)
