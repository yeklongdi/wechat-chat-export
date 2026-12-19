"""Manage only synthetic, isolated libraries; exercise real loopback POSTs."""
import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import web_launcher as web


@pytest.fixture
def server(tmp_path):
    with web.Server(tmp_path) as app:
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        try:
            yield app
        finally:
            app.shutdown()
            thread.join()


def call(app, token, path="/api", origin=None, host=None, **data):
    conn = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=10)
    conn.request("POST", path, json.dumps(data), {"Host": host or app.host,
                 "Origin": origin or app.origin, "Content-Type": "application/json", "X-Session": token})
    response = conn.getresponse()
    body = json.loads(response.read())
    conn.close()
    return response.status, body


def test_one_time_launch_and_origin(server):
    key = server.ticket().split("#")[1]
    assert call(server, key, "/session")[0] == 200
    assert call(server, key, "/session")[0] == 403
    for token, extra in [("", {}), (server.session, {"host": "other.test"}),
                         (server.session, {"origin": "null"})]:
        assert call(server, token, action="init", name="不允许", **extra)[0] == 403
    assert not server.root.exists()
    assert call(server, server.session, action="import", library="../", key="C:/")[0] == 400
    assert call(server, server.session, action="stop-other")[0] == 400


def test_web_roundtrip(server, tmp_path, monkeypatch):
    app = server
    def api(action, **args):
        status, body = call(app, app.session, action=action, **args)
        assert status == 200, body
        return body
    def run(action, **args):
        task = api(action, **args)["id"]
        assert app.queue.wait(task, timeout=30)
        done = api("task", id=task)
        assert done["ok"], done
        return task, done
    run("init", name="测试")
    lib = api("libraries")["libraries"][0]["id"]
    demo = api("demo")["key"]
    for expected in (6, 0):
        task, preview = run("import", library=lib, key=demo)
        assert preview["confirm"]
        assert preview["detail"]["chats"][0]["counts"]["new"] == expected
        run("apply", library=lib, id=task)
        assert api("status", library=lib)["chats"][0]["message_count"] == 6
    chat = api("status", library=lib)["chats"][0]["chat_id"]
    assert call(app, app.session, action="reader", library=lib, page="/../../")[0] == 400
    run("tag", library=lib, mode="create", name="存档")
    run("tag", library=lib, mode="attach", name="存档", chat=chat)
    run("category", library=lib, mode="create", name="项目")
    run("category", library=lib, mode="set", name="项目", chat=chat)
    run("retry-media", library=lib, key=demo)
    run("checkup", library=lib)
    task, _ = run("repair", library=lib)
    run("apply", library=lib, id=task)
    _, exported = run("export", library=lib, chat=chat, media=True)
    files = {p.suffix for p in Path(exported["output"]).rglob("*")}
    assert {".txt", ".html", ".json", ".wav", ".pdf"} <= files
    _, backup = run("backup", library=lib)
    monkeypatch.setattr(web, "choose_directory", lambda: Path(backup["output"]))
    run("restore", key=api("pick")["key"])
    orig, restored = api("libraries")["libraries"]
    assert orig["id"] != restored["id"] and restored["restored"]
    assert api("status", library=restored["id"]) == api("status", library=lib)
