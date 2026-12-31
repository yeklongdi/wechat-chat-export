"""所有图片、数据库、账号编号和密钥均为合成夹具。"""
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
import struct
from types import SimpleNamespace

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
import pytest

import export_wechat as target
import image_export as img
from test_catalog_and_summary import GROUP, OTHER, OWNER, shard, synthetic_account

JPG = b"\xff\xd8\xff" + bytes(range(64)) * 18 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 80 + b"IEND\xaeB\x60\x82"
NUMBER = "123456"
KEY = hashlib.md5((NUMBER + OWNER).encode()).hexdigest()[:16].encode("ascii")
XOR = int(NUMBER) & 255
IDS = [f"{n:032x}" for n in range(12)]


def container(data=JPG, version=img.V2, size=1024, tail=20):
    key = b"cfcd208495d565ef" if version == img.V1 else KEY
    cipher = AES.new(key, AES.MODE_ECB).encrypt(pad(data[:size], 16))
    split = len(data) - tail
    return (version + struct.pack("<IIB", size, tail, 0) + cipher + data[size:split]
            + bytes(x ^ XOR for x in data[split:]))


@pytest.mark.parametrize("data,ext", [(JPG, "jpg"), (PNG, "png"), (b"GIF89aabc", "gif"),
                                      (b"GIF87axyz", "gif"), (b"RIFFxxxxWEBPdata", "webp")])
def test_plain_and_legacy_xor(data, ext):
    assert img.decode_image_bytes(data) == (data, ext)
    assert img.decode_image_bytes(bytes(x ^ 187 for x in data)) == (data, ext)


@pytest.mark.parametrize("version", [img.V1, img.V2])
@pytest.mark.parametrize("size,tail", [(1024, 20), (31, 0), (23, 32)])
def test_pkcs7_and_tail(version, size, tail):
    raw = container(version=version, size=size, tail=tail)
    assert img.decode_image_bytes(raw, KEY if version == img.V2 else None, XOR) == (JPG, "jpg")
    if version == img.V1:
        assert img.decode_image_bytes(raw) == (JPG, "jpg")
    for damaged in (raw[:12], raw[:30], raw[:6] + struct.pack("<I", size + 1) + raw[10:]):
        with pytest.raises(ValueError, match="decode_failed"):
            img.decode_image_bytes(damaged, KEY, XOR)


def test_magic_padding_and_protobuf():
    assert img.extract_resource_id_from_packed_info(b"e" * 32 + b"\x12\x22\x0a\x20" + b"A" * 32) == "a" * 32
    assert img.extract_resource_id_from_packed_info(b"\x00" + b"B" * 32) == "b" * 32
    assert not img.extract_resource_id_from_packed_info(None)
    with pytest.raises(ValueError, match="image_key_unavailable"):
        img.decode_image_bytes(container())
    with pytest.raises(ValueError, match="decode_failed"):
        img.decode_image_bytes(container(), bytes(16), 0)
    for raw in (b"wxgfabc", container(b"wxgf" + JPG)):
        with pytest.raises(ValueError, match="wxgf_unsupported"):
            img.decode_image_bytes(raw, KEY, XOR)


@pytest.mark.parametrize("where", ["account", "appdata"])
def test_local_metadata_only(tmp_path, monkeypatch, where):
    root = tmp_path / "account"
    root.mkdir()
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    sample = root / "input.dat"
    sample.write_bytes(container())
    directory = (root if where == "account" else tmp_path / "appdata/Tencent/xwechat") / "nested/kvcomm"
    directory.mkdir(parents=True)
    (directory / "key_987_wrong").touch()
    assert img.resolve_v2_image_keys(root, OWNER, [sample]) == (None, None)
    (directory / f"key_{NUMBER}_good").touch()
    assert img.resolve_v2_image_keys(root, OWNER, [sample]) == (KEY, XOR)
    assert img.resolve_v2_image_keys(root, "wrong", [sample]) == (None, None)


def xml(n):
    return f'<msg><img md5="{IDS[n]}" aeskey="SECRET_TRANSPORT"/></msg>'


def put(root, name, data, first=None):
    folder = root / "msg/attach" / (first or hashlib.md5(GROUP.encode()).hexdigest()) / "2026-12/Img"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


@pytest.fixture
def group(tmp_path, monkeypatch):
    resource = sqlite3.connect(":memory:")
    resource.executescript("""
        CREATE TABLE ChatName2Id(user_name,update_time);
        CREATE TABLE MessageResourceInfo(chat_id,message_local_type,message_local_id,
                                         message_svr_id,message_create_time,packed_info);
    """)
    resource.executemany("INSERT INTO ChatName2Id VALUES(?,0)", [(GROUP,), (OTHER,)])
    for chat, n, server, rid in [(1, 1, 101, 1), (1, 2, 0, 2), (2, 3, 103, 1), (1, 3, 203, 2)]:
        resource.execute("INSERT INTO MessageResourceInfo VALUES(?,3,?,?,?,?)",
                         (chat, n, server, 100 + n, b"\x12\x22\x0a\x20" + IDS[rid].encode()))
    links = sqlite3.connect(":memory:")
    links.executescript("""
        CREATE TABLE dir2id(username);
        INSERT INTO dir2id VALUES('linked'),('2026-12'),('..');
        CREATE TABLE image_hardlink_info_v4(md5,file_name,dir1,dir2);
    """)
    links.executemany("INSERT INTO image_hardlink_info_v4 VALUES(?,?,?,2)", [
        (IDS[1], "high_h.dat", 1), (IDS[3], "../high_h.dat", 1), (IDS[3], "high_h.dat", 3),
    ])
    history = ('<msg><appmsg><title>转发</title><type>19</type><recorditem><![CDATA[<recordinfo>'
               '<datalist count="2"><dataitem datatype="2"/><dataitem datatype="8"/></datalist>'
               '</recordinfo>]]></recorditem></appmsg></msg>')
    rows = [(n, 100+n, 100+n, 3, 1, "<msg/>" if n <= 2 else xml(n)) for n in range(1, 7)]
    rows += [(7, 107, 107, 1, 1, "始终保留文字"), (8, 108, 108, 49, 1, history),
             (9, 109, 109, 34, 1, ""), (10, 110, 120, 3, 1, xml(10))]
    storage, scanned = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: rows, OTHER: [(1, 101, 101, 3, 1, xml(10))]}),
        img.INDEX_FILES[0]: resource, img.INDEX_FILES[1]: links,
    })
    root = storage.parent
    put(root, "high_h.dat", container(), "linked")
    put(root, IDS[1] + "_t.dat", PNG)
    put(root, IDS[2] + "_t.dat", PNG)
    put(root, IDS[4] + ".dat", b"wxgfunknown")
    put(root, IDS[5] + ".dat", JPG)
    put(root, IDS[6] + ".dat", b"bad")
    put(root, IDS[6] + "_t.dat", PNG)
    put(root, IDS[10] + ".dat", b"GIF89aOUTSIDE")
    (root / "kvcomm").mkdir()
    (root / "kvcomm" / f"key_{NUMBER}_fixture").touch()
    return storage, scanned


def run_group(group, out, enabled=True):
    storage, _ = group
    result = target.export(100, 120, out, storage, [GROUP], include_images=enabled,
                           include_html=False, include_md=False, include_json=True, include_txt=True)
    folder = Path(result["json_file"]).parent
    text = Path(result["text_file"]).read_text(encoding="utf-8")
    data = Path(result["json_file"]).read_text(encoding="utf-8")
    assert "始终保留文字" in text and "SECRET_TRANSPORT" not in data and "_image_md5" not in data
    assert "OUTSIDE" not in text and str(storage.parent) not in json.dumps(json.loads(data), ensure_ascii=False).replace("\\\\", "\\")
    assert json.loads(Path(result["validation_file"]).read_text(encoding="utf-8"))["media_summary"] == result["media_summary"]
    return result, folder, text, json.loads(data)["messages"]


def test_hardlink_matches_filename_and_registers_both_ids(tmp_path):
    index = img.ImageIndex(tmp_path, GROUP)
    filename = IDS[10].upper() + "_h.JpEg"
    path = put(tmp_path, filename, JPG, "linked")
    links = sqlite3.connect(":memory:")
    links.executescript("""
        CREATE TABLE dir2id(username);
        INSERT INTO dir2id VALUES('linked'),('2026-12');
        CREATE TABLE image_hardlink_info_v4(md5,file_name,dir1,dir2);
    """)
    links.execute("INSERT INTO image_hardlink_info_v4 VALUES(?,?,1,2)", (IDS[11].upper(), filename))
    index.read_hardlinks(links, {IDS[10]})
    links.close()
    assert index.paths[IDS[10]] == index.paths[IDS[11]] == {path}


def test_plain_jpg_in_img_directory(tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: [(1, 101, 101, 3, 1, xml(1))]}),
    })
    put(storage.parent, IDS[1] + ".jpg", JPG)
    result = target.export(100, 120, tmp_path / "out", storage, [GROUP], include_images=True)
    folder = Path(result["validation_file"]).parent
    assert result["media_summary"]["images_original_exported"] == 1
    assert next((folder / "images").glob("*.jpg")).read_bytes() == JPG


def test_high_bits_image_type_in_resource_index_and_xml(tmp_path, monkeypatch):
    kind = (1 << 16) | 3
    resource = sqlite3.connect(":memory:")
    resource.executescript("""
        CREATE TABLE ChatName2Id(user_name);
        CREATE TABLE MessageResourceInfo(chat_id,message_local_type,message_local_id,
                                         message_svr_id,message_create_time,packed_info);
    """)
    resource.execute("INSERT INTO ChatName2Id VALUES(?)", (GROUP,))
    resource.execute("INSERT INTO MessageResourceInfo VALUES(1,?,1,101,101,?)", (kind, IDS[1].encode()))
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: [(1, 101, 101, kind, 1, "<msg/>"), (2, 102, 102, kind, 1, xml(2))]}),
        img.INDEX_FILES[0]: resource,
    })
    put(storage.parent, IDS[1] + ".dat", JPG)
    put(storage.parent, IDS[2] + ".dat", PNG)
    result = target.export(100, 120, tmp_path / "out", storage, [GROUP], include_images=True)
    summary = result["media_summary"]
    assert summary["images_total"] == summary["images_original_exported"] == 2
    assert result["completeness"] == "complete"


def test_group_export_and_dedup(group, tmp_path):
    result, folder, text, messages = run_group(group, tmp_path / "out")
    assert group[1] == [{"message_0.db", "hardlink.db", "message_resource.db"}]
    assert result["messages"] == 9 and result["completeness"] == "partial"
    assert result["media_summary"] == {
        "images_requested": True, "images_total": 6, "images_original_exported": 2,
        "images_thumbnail_exported": 2, "images_missing": 1, "images_failed": 1, "images_deduplicated": 2,
        "forwarded_images_skipped": 1, "other_media_not_exported": 2,
    }
    assert len(list((folder / "images").iterdir())) == 2
    assert len(list(folder.iterdir())) == 4
    for n, raw, ext, label in [(1, JPG, "jpg", "原图"), (2, PNG, "png", "缩略图")]:
        digest = hashlib.sha256(raw).hexdigest()
        relative = f"images/{n:04d}_{digest[:12]}.{ext}"
        assert (folder / relative).read_bytes() == raw
        assert text.count(f"[图片({label}): {relative}]") == 2
        info = messages[n-1]["image_export"]
        assert info["sha256"] == digest and not info["deduplicated"]
        assert messages[n+3]["image_export"] == dict(info, deduplicated=True)
        assert messages[n-1]["media_exported"] and messages[n+3]["media_exported"]
    assert messages[2]["content"] == "[图片(本地缺失)]"
    assert messages[3]["content"] == "[图片(导出失败: wxgf_unsupported)]"
    assert not any("image_export" in e for e in messages[7]["forwarded_messages"])


def test_default_off_and_cli_conflict(group, tmp_path, monkeypatch):
    monkeypatch.setattr(img, "resolve_v2_image_keys", lambda *_: pytest.fail("不应解析图片参数"))
    monkeypatch.setattr(img.ImageIndex, "load", lambda *_: pytest.fail("不应读取资源库"))
    assert not target.parse_args([])[0].include_images
    assert target.parse_args(["--include-images"])[0].include_images
    with pytest.raises(SystemExit) as exc:
        target.parse_args(["--include-images", "--list-chats"])
    assert exc.value.code == target.main(["--include-images", "--list-chats"]) == 2
    result, folder, text, messages = run_group(group, tmp_path / "out", False)
    assert group[1] == [{"message_0.db"}]
    assert result["completeness"] == "complete" and not result["media_summary"]["images_requested"]
    assert result["media_summary"]["images_total"] == 6 and not (folder / "images").exists()
    assert "images/" not in text and all("image_export" not in m for m in messages)


@pytest.mark.parametrize("cause", ["absent", "unavailable", "broken"])
def test_no_images_still_delivers_text(tmp_path, monkeypatch, cause):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: [(1, 11, 101, 3, 1, xml(1)), (2, 12, 102, 1, 1, "始终保留文字")]}),
    })
    if cause != "absent":
        put(storage.parent, IDS[1] + ".dat", container() if cause == "unavailable" else b"invalid")
    result, folder, _, messages = run_group((storage, []), tmp_path / "out")
    reason = {"absent": "file_missing", "unavailable": "image_key_unavailable", "broken": "decode_failed"}[cause]
    assert messages[0]["image_export"]["reason"] == reason and not messages[0]["media_exported"]
    assert not (folder / "images").exists() and result["completeness"] == "partial"
    assert result["media_summary"]["images_missing" if cause == "absent" else "images_failed"] == 1


@pytest.mark.parametrize("damage", ["bytes", "missing", "empty", "path", "txt"])
def test_tampering_rejected(group, tmp_path, damage):
    result, folder, text, messages = run_group(group, tmp_path / "out")
    txt, path = Path(result["text_file"]), Path(result["json_file"])
    relative = messages[0]["image_export"]["relative_path"]
    picture = folder / relative
    if damage == "bytes":
        picture.write_bytes(b"X" * len(JPG))
    elif damage == "missing":
        picture.unlink()
    elif damage == "empty":
        picture.write_bytes(b"")
    elif damage == "path":
        path.write_text(path.read_text(encoding="utf-8").replace(relative, "../" + relative), encoding="utf-8")
    else:
        txt.write_text(text.replace(relative, "", 1), encoding="utf-8")
    with pytest.raises(ValueError):
        target.validate_exports(txt, path)


def test_link_and_traversal_rejected(tmp_path, monkeypatch):
    folder = tmp_path / "root"
    folder.mkdir()
    real = folder / "file.dat"
    real.write_bytes(JPG)
    assert img.safe_path(folder, real)
    assert not img.safe_path(folder, folder / ".." / "root" / "file.dat")
    assert not img.safe_path(folder, tmp_path / "file.dat")
    link = folder / "link.dat"
    try:
        link.symlink_to(real)
    except OSError:
        # 没有创建符号链接权限的 Windows 主机上模拟同一条 lstat 结果。
        link.write_bytes(JPG)
        original = Path.lstat
        monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK)
                            if p == link else original(p))
    assert not img.safe_path(folder, link)


def test_encrypted_wxgf_is_not_a_missing_key(tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: [(1, 11, 101, 3, 1, xml(1)), (2, 12, 102, 1, 1, "始终保留文字")]}),
    })
    root = storage.parent
    put(root, IDS[1] + ".dat", container(b"wxgf" + JPG))
    (root / "kvcomm").mkdir()
    (root / "kvcomm" / f"key_{NUMBER}_fixture").touch()
    result, folder, _, messages = run_group((storage, []), tmp_path / "out")
    assert messages[0]["image_export"] == {"status": "failed", "reason": "wxgf_unsupported"}
    assert result["media_summary"]["images_failed"] == 1 and not (folder / "images").exists()


def test_optional_index_errors_preserve_xml_fallback_and_text(group, tmp_path, monkeypatch):
    snapshot = target.read_snapshot

    def unavailable(path):
        if Path(path).name in {"hardlink.db", "message_resource.db"}:
            raise OSError("SECRET_RESOURCE_PATH")
        return snapshot(path)

    monkeypatch.setattr(target, "read_snapshot", unavailable)
    result, folder, text, messages = run_group(group, tmp_path / "out")
    assert result["completeness"] == "partial" and result["media_summary"]["images_missing"] == 3
    assert messages[4]["image_export"]["variant"] == "original"
    assert messages[5]["image_export"]["variant"] == "thumbnail"
    assert "SECRET_RESOURCE_PATH" not in text + json.dumps(messages)
    assert len(list((folder / "images").iterdir())) == 2

