"""Loopback launcher. Browser access is scoped to this process and tab."""
import argparse
import ctypes
import http.client
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import archive_ops as ops
import archive_reader
import archive_schema
from check_env import VERSION
from export_paths import resource_file


def chrome():
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.getenv(key):
            path = Path(os.environ[key]) / "Google/Chrome/Application/chrome.exe"
            if path.is_file():
                return str(path)
    return shutil.which("google-chrome")


def diagnostics(root):
    with sqlite3.connect(":memory:") as db:
        try:
            db.execute("CREATE VIRTUAL TABLE f USING fts5(t, tokenize='trigram')")
            fts = True
        except sqlite3.Error:
            fts = False
    return {"version": VERSION, "checks": {
        "templates": all(resource_file(x).is_file() for x in ("viewer.html", "reader.html", "manage.html", "manage.js", "manage.css")),
        "sqlite": hasattr(sqlite3.Connection, "deserialize"),
        "writable": os.access(root, os.W_OK), "fts": fts},
        "optional": {"chrome": bool(chrome()), "ffmpeg": bool(shutil.which("ffmpeg")),
                     "ffprobe": bool(shutil.which("ffprobe"))},
        "free": shutil.disk_usage(root).free}


def choose_directory():
    """Only a user-selected local folder crosses the browser boundary."""
    ptr = ctypes.c_void_p
    class Browse(ctypes.Structure):
        _fields_ = [("owner", ptr), ("root", ptr), ("display", ptr),
                    ("title", ctypes.c_wchar_p), ("flags", ctypes.c_uint),
                    ("callback", ptr), ("data", ptr), ("image", ctypes.c_int)]
    shell, ole = ctypes.windll.shell32, ctypes.windll.ole32
    shell.SHBrowseForFolderW.restype = ptr
    if ole.OleInitialize(None) < 0:
        raise RuntimeError("无法打开目录选择器。")
    try:
        display = ctypes.create_unicode_buffer(260)
        opts = Browse(None, None, ctypes.addressof(display), "选择本地聊天记录或备份文件夹", 0x51)
        item = shell.SHBrowseForFolderW(ctypes.byref(opts))
        if not item:
            return None
        try:
            folder = ctypes.create_unicode_buffer(32768)
            if not shell.SHGetPathFromIDListEx(ptr(item), folder, len(folder), 0):
                raise ValueError
            path = Path(folder.value)
            if not path.drive.endswith(":") or path.is_symlink() or path.is_junction():
                raise ValueError
            return path
        finally:
            ole.CoTaskMemFree(ptr(item))
    finally:
        ole.OleUninitialize()


def title(data):
    value = data["name"].strip()
    if not value or value.startswith("-") or len(value) > 80 or not value.isprintable():
        raise RuntimeError("名称需为 1–80 个可见字符，不能以 - 开头。")
    return value


def managed(parent, name):
    path = parent / name
    if (path.resolve().parent != parent.resolve() or path.is_symlink()
            or getattr(path, "is_junction", lambda: False)()):
        raise ValueError
    return path


def self_test():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        report = diagnostics(base)
        root = base / "libraries"
        sample = base / "sample"
        ops.create_synthetic_demo(sample)
        def run(name, *args):
            res = ops.run_command([*args, "--root", str(root)])
            report["checks"][name] = res["ok"]
            return res["result"]
        run("init", "init")
        preview = run("preview", "import", "--input", str(sample), "--preview")
        run("apply", "import", "--input", str(sample), "--apply", "--preview-id", preview["preview_id"])
        run("search", "search", "--query", "合同")
        run("export", "export", "--chat", run("status", "status")["chats"][0]["chat_id"],
            "--output", str(base / "export"), "--media", "voice,video,file")
        run("checkup", "checkup")
        run("backup", "backup", "--output", str(base / "backup"))
        root = base / "restored"
        run("restore", "restore", "--backup", str(base / "backup"))
        report["ok"] = all(report["checks"].values())
        return report


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass

    def reply(self, code, obj, mime="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get_all("Host") != [self.server.host]:
            return self.reply(403, {})
        assets = {"/": ("manage.html", "text/html"), "/app.js": ("manage.js", "text/javascript"),
                  "/app.css": ("manage.css", "text/css")}
        if self.path == "/favicon.ico":
            return self.reply(204, b"")
        if self.path not in assets:
            return self.reply(404, {})
        name, mime = assets[self.path]
        self.reply(200, resource_file(name).read_bytes(), mime)

    def do_POST(self):
        app = self.server
        if self.headers.get_all("Host") != [app.host]:
            return self.reply(403, {})
        if self.path == "/reopen" and secrets.compare_digest(
                self.headers.get("X-Reopen", "").encode(), app.reopen.encode()):
            app.launch()
            return self.reply(200, {})
        if (self.headers.get_all("Origin") != [app.origin] or
                self.headers.get("Content-Type") != "application/json" or
                self.path not in ("/session", "/api")):
            return self.reply(403, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                return self.reply(413, {})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
            key = self.headers.get("X-Session", "")
            with app.lock:
                if self.path == "/session":
                    if app.tickets.pop(key, 0) < time.monotonic():
                        return self.reply(403, {})
                    return self.reply(200, {"session": app.session})
                if app.stopping or not secrets.compare_digest(key.encode(), app.session.encode()):
                    return self.reply(403, {})
                app.last = time.monotonic()
                result = app.action(data)
            self.reply(200, result)
        except (KeyError, TypeError, ValueError, AttributeError):
            self.reply(400, {"error": "请求已失效，请刷新后重新选择。"})
        except (RuntimeError, OSError, sqlite3.Error) as exc:
            self.reply(409, {"error": str(exc) if isinstance(exc, RuntimeError) else "操作失败，请检查文件、权限与空间。"})


class Server(ThreadingHTTPServer):
    def __init__(self, base):
        super().__init__(("127.0.0.1", 0), Handler)
        self.base = base
        self.root = base / "libraries"
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.session = secrets.token_urlsafe(32)
        self.stopping = False
        self.reopen = secrets.token_urlsafe(32)
        self.tickets = {}
        self.lock = threading.RLock()
        self.last = time.monotonic()
        self.readers = {}
        self.queue = ops.TaskQueue(max_history=30)
        self.sources = {}
        self.outputs = {}
        self.plans = {}

    def ticket(self):
        with self.lock:
            self.last = time.monotonic()
            self.tickets = {k:v for k,v in self.tickets.items() if v > self.last}
            key = secrets.token_urlsafe(32)
            self.tickets[key] = time.monotonic() + 120
            return self.origin + "/#" + key

    def launch(self):
        subprocess.Popen([chrome(), self.ticket()])

    def service_actions(self):
        if time.monotonic() - self.last > 3600:
            with self.lock:
                if not self.stopping and time.monotonic() - self.last > 3600 and not self.queue.is_busy():
                    self.action({"action": "stop"})

    def server_close(self):
        self.queue.shutdown()
        for server in self.readers.values():
            server.shutdown()
            server.server_close()
        super().server_close()

    def reader(self, lib, page):
        if lib not in self.readers:
            server = archive_reader.create_server(self.library_dirs[lib], port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.readers[lib] = server
        url = self.readers[lib].url.replace("/?", page + "?")
        return url + "&reader=1" if page.startswith("/chat/") else url

    def libraries(self):
        roots = [managed(self.base, "libraries")]
        restored = managed(self.base, "restored")
        if restored.is_dir():
            roots.extend(managed(restored, x.name) for x in restored.iterdir()
                         if re.fullmatch("[0-9a-f]{16}", x.name))
        self.library_dirs = {}
        rows = []
        for root in roots:
            for item in ops.discover_libraries(root):
                lib = item["library_id"]
                if not re.fullmatch("lib_[0-9a-f]{8}", lib):
                    continue
                path = managed(root, lib)
                if path.resolve() != Path(item["library_dir"]):
                    continue
                key = lib if root == self.root else root.name + ":" + lib
                self.library_dirs[key] = path
                rows.append({"id": key, "alias": item["alias"] or lib,
                             "restored": root != self.root, "messages": item["message_count"],
                             "chats": item["chat_count"], "format": item["format_version"]})
        return rows

    def task_info(self, task_id):
        task = self.queue.get(task_id)
        if task is None:
            raise ValueError
        info = {k: task[k] for k in ("status", "progress", "stage", "summary", "committed")}
        envelope = task["result"] or {}
        result = envelope.get("result", {})
        info.update(ok=envelope.get("ok"), detail=result, output=str(self.outputs.get(task_id, "")))
        if result.get("preview_id") and task["argv"][-1] == "--preview":
            self.plans[task_id] = (task["library"], task["argv"][:-1] +
                                   ["--apply", "--preview-id", result["preview_id"]])
        if task["argv"][0] == "repair" and task["argv"][-1] == "--dry-run" and envelope.get("ok"):
            self.plans[task_id] = (task["library"], task["argv"][:-1] + ["--apply"])
        info["confirm"] = task_id in self.plans
        return info

    def action(self, data):
        name = data["action"]
        if name == "task":
            return self.task_info(data["id"])
        if name == "cancel":
            return {"cancelled": self.queue.cancel(data["id"])}
        if name == "active":
            return {"tasks": self.queue.active()}
        if self.queue.is_busy():
            raise RuntimeError("任务尚未结束，请等待或取消。")
        if name == "stop":
            self.stopping = True
            threading.Thread(target=self.shutdown, daemon=True).start()
            return {}
        if name == "diagnostics":
            return diagnostics(self.base)
        if name == "open":
            path = self.outputs[data["id"]]
            if path.is_dir() and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)():
                os.startfile(path, "explore")
                return {}
            raise ValueError
        if name in ("pick", "demo"):
            if name == "pick":
                path = choose_directory()
                if not path:
                    return {}
            else:
                path = managed(self.base, "demo")
                if not path.exists():
                    ops.create_synthetic_demo(path)
            key = secrets.token_urlsafe(16)
            self.sources[key] = path
            return {"key": key, "label": path.name}
        libs = self.libraries()
        if name == "libraries":
            return {"libraries": libs}
        if name == "init":
            return {"id": self.queue.submit(name, ["init", "--root", self.root, "--alias", title(data)])}
        if name == "restore":
            parent = managed(self.base, "restored")
            out = parent / secrets.token_hex(8)
            task = self.queue.submit(name, ["restore", "--root", out, "--backup", self.sources[data["key"]]])
            self.outputs[task] = out
            return {"id": task}
        lib = data["library"]
        folder = self.library_dirs[lib]
        base = ["--root", str(folder.parent), "--library", folder.name]
        chat = data.get("chat", "")
        if chat and not re.fullmatch("chat_[0-9a-f]{8}", chat):
            raise ValueError
        scope = ["--chat", chat] if chat else []
        if name == "reader":
            page = data.get("page", "/")
            if page not in ("/", "/stats", "/media", "/images", "/search"):
                raise ValueError
            return {"url": self.reader(lib, f"/chat/{chat}/" if chat else page)}
        if name == "status":
            result = ops.run_command(["status", *base])
            if not result["ok"]:
                raise RuntimeError(ops.summarize_envelope(result))
            return {"chats": result["result"]["chats"]}
        out = None
        if name in ("import", "retry-media"):
            path = self.sources[data["key"]]
            if not path.is_dir() or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise ValueError
            argv = [name, *base, "--input", str(path), "--preview"]
        elif name == "apply":
            source_lib, argv = self.plans.pop(data["id"])
            if lib != source_lib:
                raise ValueError
        elif name in ("checkup", "verify"):
            argv = [name, *base]
        elif name == "repair":
            argv = [name, *base, "--pages", "--media", "--search-index", "--dry-run"]
        elif name == "backup" or (name == "export" and chat):
            parent = managed(self.base, "backups" if name == "backup" else "exports")
            archive_schema.ensure_private_dir(parent)
            out = parent / (time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4))
            argv = [name, *base, "--output", str(out)]
            if name == "export":
                argv += scope
                if data.get("media") is True:
                    argv += ["--media", "voice,video,file"]
        elif name in ("category", "tag"):
            mode = data["mode"]
            if mode == "create":
                argv = [name, mode, *base, title(data)]
            elif chat and mode in (("clear", "set") if name == "category" else ("attach", "detach")):
                argv = [name, mode, *base, *scope]
                if mode != "clear":
                    argv += ["--" + name, title(data)]
            else:
                raise ValueError
        elif name == "rebuild-page" and chat:
            argv = [name, *base, *scope]
        else:
            raise ValueError
        task = self.queue.submit(name, argv, library=lib, root=str(folder.parent))
        if out:
            self.outputs[task] = out
        return {"id": task}


def serve(base, headless=False):
    base.mkdir(parents=True, exist_ok=True)
    state = base / "web-session.json"
    # Windows releases the file lock even if the process crashes.
    import msvcrt
    with (base / "launcher.lock").open("a+b") as guard:
        try:
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            old = json.loads(state.read_text())
            conn = http.client.HTTPConnection("127.0.0.1", int(old["port"]), timeout=5)
            conn.request("POST", "/reopen", headers={"X-Reopen": old["reopen"]})
            if conn.getresponse().status != 200:
                raise RuntimeError("请重启后台服务。")
            return
        with Server(base) as app:
            state.write_text(json.dumps({"port": app.server_port, "reopen": app.reopen}))
            try:
                if headless:
                    if sys.stdout is None:
                        raise RuntimeError("测试模式需要重定向标准输出。")
                    print(app.ticket(), flush=True)
                else:
                    app.launch()
                app.serve_forever()
            finally:
                state.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--self-test-out", type=Path)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.version:
        print(VERSION)
        return 0
    if args.self_test:
        result = self_test()
        text = json.dumps(result)
        if args.self_test_out:
            args.self_test_out.write_text(text, encoding="utf-8")
        print(text)
        return int(not result["ok"])
    if not args.no_browser and not chrome():
        ctypes.windll.user32.MessageBoxW(None, "请先安装 Google Chrome，然后重新启动。", "微信聊天导出", 48)
        return 1
    try:
        serve(args.data_dir or Path(os.environ["LOCALAPPDATA"]) / "wechat-chat-export", args.no_browser)
    except (OSError, ValueError, RuntimeError, KeyError):
        if args.no_browser:
            raise
        ctypes.windll.user32.MessageBoxW(None, "启动失败，请确认数据目录可写、Chrome 可用，稍后重试。", "微信聊天导出", 48)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
