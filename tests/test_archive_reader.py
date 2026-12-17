"""v4.1–v4.3 本地只读阅读服务：API、令牌/回环/路径安全、图片与浏览器交互。"""
import hashlib
import http.client
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
from urllib.parse import quote, urlencode

import pytest

import archive
import archive_reader as reader
import archive_schema as schema
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, png_bytes, run,
)


def _make_library(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path, alias="阅读器测试库")
    data = png_bytes()
    image, relative = image_message(2, data)
    product = make_export(tmp_path / "product", [
        msg(1, "合同已签署，请查收附件", server=1001),
        image,
        msg(3, "hello world release", server=1003, sender="小王", username="wxid_b"),
        msg(4, "</script><img src=x onerror=alert(1)> 合同安全测试", server=1004, sender="小王", username="wxid_b"),
    ], name="产品研发群", username="g1@chatroom", images_requested=True)
    add_image(product, data, relative)
    family = make_export(tmp_path / "family", [
        msg(10, "周末回家吃饭", server=2001, sender="妈妈", username="wxid_mom"),
        msg(11, "合同放在书房了", server=2002, sender="妈妈", username="wxid_mom"),
    ], name="家庭群", username="g2@chatroom")
    ops = make_export(tmp_path / "ops", [
        msg(20, "运营合同模板更新", server=3001, sender="小陈", username="wxid_c"),
    ], name="运营群", username="g3@chatroom")
    code, result = run(capsys, "import", "--root", tmp_path / "libs",
                       "--input", product, "--input", family, "--input", ops, "--apply")
    assert code == 0 and result["status"] == "complete"
    code, _ = run(capsys, "category", "create", "公司工作", "--root", tmp_path / "libs")
    assert code == 0
    code, _ = run(capsys, "category", "set", "--chat", "产品研发群", "--category", "公司工作",
                  "--root", tmp_path / "libs")
    assert code == 0
    code, _ = run(capsys, "tag", "create", "重要资料", "--root", tmp_path / "libs")
    assert code == 0
    code, _ = run(capsys, "tag", "attach", "--chat", "产品研发群", "--tag", "重要资料",
                  "--root", tmp_path / "libs")
    assert code == 0
    return lib_dir, data


@pytest.fixture
def reader_server(capsys, tmp_path):
    lib_dir, data = _make_library(capsys, tmp_path)
    server = reader.create_server(lib_dir, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, lib_dir, data
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(server, path, *, token=True, headers=None, method="GET", body=None):
    port = server.server_address[1]
    headers = dict(headers or {})
    if token is True:
        sep = "&" if "?" in path else "?"
        path += sep + "token=" + quote(server.token)
    elif isinstance(token, str):
        sep = "&" if "?" in path else "?"
        path += sep + "token=" + quote(token)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        return response.status, dict(response.getheaders()), payload
    finally:
        conn.close()


def _json(server, path, **kwargs):
    status, headers, body = _request(server, path, **kwargs)
    return status, headers, json.loads(body.decode("utf-8"))


def test_reader_meta_chats_filters_and_search(reader_server):
    server, lib_dir, _data = reader_server
    status, headers, meta = _json(server, "/api/meta")
    assert status == 200 and meta["status"] == "ok"
    assert meta["alias"] == "阅读器测试库" and meta["format_version"] == 2
    assert meta["overview"]["chat_count"] == 3 and meta["overview"]["message_count"] == 7
    assert meta["overview"]["image_available"] == 1
    assert [item["name"] for item in meta["categories"]] == ["公司工作"]
    assert [item["name"] for item in meta["tags"]] == ["重要资料"]
    assert meta["search_index"]["state"] == "ready"
    assert headers.get("Content-Security-Policy", "").startswith("default-src 'none'")
    assert "Access-Control-Allow-Origin" not in headers

    status, _, chats = _json(server, "/api/chats")
    assert status == 200 and chats["total"] == 3
    product = next(item for item in chats["chats"] if item["name"] == "产品研发群")
    assert product["category"]["name"] == "公司工作"
    assert [tag["name"] for tag in product["tags"]] == ["重要资料"]
    assert product["image_available"] == 1 and product["message_count"] == 4
    status, _, filtered = _json(server, "/api/chats?category=" + quote("公司工作"))
    assert filtered["total"] == 1 and filtered["chats"][0]["name"] == "产品研发群"
    status, _, uncategorized = _json(server, "/api/chats?category=uncategorized")
    assert uncategorized["total"] == 2
    status, _, tagged = _json(server, "/api/chats?tag=" + quote("重要资料"))
    assert tagged["total"] == 1
    status, _, by_name = _json(server, "/api/chats?sort=name")
    assert [item["name"] for item in by_name["chats"]] == sorted([item["name"] for item in by_name["chats"]])
    status, _, by_messages = _json(server, "/api/chats?sort=messages")
    assert by_messages["chats"][0]["message_count"] >= by_messages["chats"][-1]["message_count"]

    status, _, found = _json(server, "/api/search?q=" + quote("合同"))
    assert status == 200 and found["total"] == 4
    assert {item["chat"] for item in found["results"]} == {"产品研发群", "家庭群", "运营群"}
    assert all(item["focus"] for item in found["results"])
    assert all("category" in item and "tags" in item for item in found["results"])
    assert any(item["category"] and item["category"]["name"] == "公司工作" for item in found["results"])
    status, _, filtered = _json(server, "/api/search?q=" + quote("合同") + "&category=" + quote("公司工作"))
    assert filtered["total"] == 2
    status, _, by_chat = _json(server, "/api/search?q=" + quote("合同") + "&chat=" + quote(product["chat_id"]))
    assert by_chat["total"] == 2
    status, _, by_sender = _json(server, "/api/search?q=" + quote("合同") + "&sender=" + quote("小王"))
    assert by_sender["total"] == 1
    status, _, by_type = _json(server, "/api/search?q=" + quote("合同") + "&type=image")
    assert by_type["total"] == 0
    status, _, by_date = _json(server, "/api/search?q=" + quote("合同") + "&start=2023-11-15&end=2023-11-15")
    assert by_date["total"] == 4  # 仅日期结束值按北京时间次日零点（含当天）
    status, _, empty = _json(server, "/api/search?q=")
    assert status == 200 and empty["total"] == 0
    # 恶意文本只作为文本返回，不产生可执行 HTML
    status, _, attack = _json(server, "/api/search?q=" + quote("安全测试"))
    assert status == 200 and attack["total"] == 1
    assert "<script>" not in json.dumps(attack["results"], ensure_ascii=False)
    assert "onerror" in attack["results"][0]["snippet"]


def test_reader_images_chat_page_and_stats(reader_server):
    server, lib_dir, data = reader_server
    status, _, images = _json(server, "/api/images")
    assert status == 200 and images["total"] == 1 and len(images["items"]) == 1
    item = images["items"][0]
    assert item["variant"] == "original" and item["focus"] == "1002"
    status, headers, body = _request(server, "/api/image/" + item["sha256"])
    assert status == 200 and body == data and headers["Content-Type"] == "image/png"
    assert "Access-Control-Allow-Origin" not in headers
    status, _, bad = _json(server, "/api/image/" + "0" * 64)
    assert status == 404
    status, _, filtered = _json(server, "/api/images?variant=thumbnail")
    assert status == 200 and filtered["total"] == 0
    status, _, filtered = _json(server, "/api/images?start=2023-11-15&end=2023-11-15")
    assert filtered["total"] == 1
    status, _, filtered = _json(server, "/api/images?start=2023-11-16&end=2023-11-16")
    assert filtered["total"] == 0
    status, _, paged = _json(server, "/api/images?limit=1&page=1")
    assert paged["total"] == 1 and paged["pages"] == 1 and paged["has_more"] is False

    status, _, chats = _json(server, "/api/chats")
    product = next(item for item in chats["chats"] if item["name"] == "产品研发群")
    status, headers, page = _request(server, f"/chat/{product['chat_id']}/?reader=1&q=" + quote("合同"))
    assert status == 200 and b'id="chat-data"' in page
    assert headers.get("Content-Security-Policy", "").startswith("default-src 'none'")
    status, headers, _ = _request(server, f"/chat/{product['chat_id']}?reader=1")
    assert status == 308 and headers["Location"].startswith(f"/chat/{product['chat_id']}/")
    page_path = lib_dir / "pages" / product["chat_id"] / schema.PAGE_NAME
    rows = json.loads(page.decode("utf-8").split('<script id="chat-data" type="application/json">', 1)[1].split("</script>", 1)[0])["messages"]
    relative = next(row["relative_path"] for row in rows if row.get("kind") == "image")
    status, headers, image_body = _request(server, f"/chat/{product['chat_id']}/{relative}")
    assert status == 200 and image_body == data and headers["Content-Type"] == "image/png"
    status, _, _ = _request(server, f"/chat/{product['chat_id']}/images/0001_000000000000.png")
    assert status == 404

    status, _, overview = _json(server, "/api/stats")
    assert status == 200 and overview["overview"]["message_count"] == 7
    status, _, detail = _json(server, "/api/stats?chat=" + quote(product["chat_id"]))
    assert status == 200 and detail["chat"]["message_count"] == 4
    assert detail["chat"]["image_available"] == 1
    assert detail["chat"]["monthly"] and detail["chat"]["speakers"]
    assert detail["chat"]["active_hours"] and len(detail["chat"]["active_hours"]) == 24
    assert len(detail["chat"]["weekdays"]) == 7


def test_reader_security_controls_and_readonly(reader_server):
    server, lib_dir, _data = reader_server
    db = lib_dir / "archive.sqlite3"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    status, _, _ = _json(server, "/api/meta", token=False)
    assert status == 403
    status, _, _ = _json(server, "/api/meta", token="wrong-token")
    assert status == 403
    status, _, _ = _json(server, "/api/meta", headers={"Host": "evil.example:80"})
    assert status == 403
    status, _, _ = _json(server, "/api/meta", headers={"Origin": "http://evil.example"})
    assert status == 403
    status, _, _ = _json(server, "/api/meta", headers={"Origin": f"http://127.0.0.1:{server.server_address[1]}"})
    assert status == 200
    status, _, _ = _json(server, "/api/meta", method="POST", body=b"{}")
    assert status == 405
    status, _, _ = _json(server, "/api/search?q=" + "a" * 5000)
    assert status == 414
    status, _, _ = _json(server, "/api/image/../../archive.sqlite3")
    assert status in {400, 404}
    status, _, _ = _json(server, "/chat/../archive.sqlite3")
    assert status in {400, 404}
    status, headers, _ = _request(server, "/")
    assert status == 200 and "Access-Control-Allow-Origin" not in headers
    assert headers.get("Content-Security-Policy", "").startswith("default-src 'none'")
    assert b"http://" not in _request(server, "/")[2] and b"https://" not in _request(server, "/")[2]
    # 阅读与搜索不修改 archive.sqlite3；search.sqlite3 是独立派生缓存
    _json(server, "/api/chats")
    _json(server, "/api/search?q=" + quote("合同"))
    _json(server, "/api/stats")
    _json(server, "/api/images")
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert (lib_dir / "search.sqlite3").is_file()


def test_reader_v1_library_is_readable_but_taxonomy_needs_migration(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "旧库阅读测试")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    con = sqlite3.connect(lib_dir / "archive.sqlite3")
    for table in ("chat_tags", "tags", "chat_categories", "categories"):
        con.execute(f"DROP TABLE {table}")
    con.execute("UPDATE library SET format_version=1")
    con.execute("PRAGMA user_version=1")
    con.commit()
    con.close()
    server = reader.create_server(lib_dir, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, _, meta = _json(server, "/api/meta")
        assert status == 200 and meta["migration_required"] is True
        assert meta["categories"] == [] and meta["tags"] == []
        status, _, found = _json(server, "/api/search?q=" + quote("旧库阅读"))
        assert status == 200 and found["total"] == 1
        status, _, chats = _json(server, "/api/chats")
        assert status == 200 and chats["total"] == 1
        status, _, error = _json(server, "/api/chats?category=uncategorized")
        assert status == 400 and error["error_code"] == "migration_required"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reader_reuses_existing_server_state(reader_server):
    server, lib_dir, _data = reader_server
    state_path = lib_dir / reader.STATE_FILE
    state_path.write_text(json.dumps({"pid": 1, "port": server.server_address[1], "token": server.token,
                                      "url": server.url, "library_id": "lib_test"}), encoding="utf-8")
    existing = reader._existing_server(lib_dir)
    assert existing and existing["url"] == server.url
    args = type("Args", (), {"root": lib_dir.parent, "library": str(lib_dir), "port": 0, "no_open": True})()
    result = reader.cmd_serve(args)
    assert result["status"] == "already_running" and result["url"] == server.url


def test_reader_browser(tmp_path, capsys):
    if not shutil.which("node") or subprocess.run(
            ["node", "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("可选的阅读器浏览器测试需要 Node 和 Playwright")
    lib_dir, _data = _make_library(capsys, tmp_path)
    server = reader.create_server(lib_dir, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        result = subprocess.run(["node", Path(__file__).with_name("reader_browser.cjs"), server.url], timeout=120)
        if result.returncode == 77:
            pytest.skip("可选的阅读器浏览器测试需要本机 Chrome")
        assert result.returncode == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
