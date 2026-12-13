"""仅归档当前会话选中的普通图片。源路径、图片 XML 和解码参数不进入导出记录。"""
from __future__ import annotations

from collections import defaultdict
from itertools import chain
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import xml.etree.ElementTree as ET

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from chat_catalog import seconds
from vendor import message

INDEX_FILES = ("message/message_resource.db", "hardlink/hardlink.db")
IMAGE_SUFFIXES = (".dat", ".jpg", ".jpeg", ".png", ".gif", ".webp")
V1, V2 = b"\x07\x08V1\x08\x07", b"\x07\x08V2\x08\x07"
MAGIC = ((b"\xff\xd8\xff", "jpg"), (b"\x89PNG\r\n\x1a\n", "png"),
         (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"RIFF", "webp"))
HEX_ID = re.compile(r"[a-fA-F0-9]{32}")


def safe_path(root: Path, source: Path) -> bool:
    """逐级拒绝链接、Windows 联接点、上级目录和备用数据流，再检查实际位置。"""
    try:
        current = root
        for part in source.relative_to(root).parts:
            if part == ".." or part.endswith((" ", ".")) or ":" in part:
                return False
            current /= part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
        return source.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False


def extract_resource_id_from_packed_info(blob) -> str:
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return ""
    data = bytes(blob)
    match = (re.search(rb"\x12\x22\x0a\x20([a-fA-F0-9]{32})", data)
             or re.search(rb"(?<![a-fA-F0-9])([a-fA-F0-9]{32})(?![a-fA-F0-9])", data))
    return match[1].decode("ascii").lower() if match else ""


def xml_resource_id(content: str) -> str:
    try:
        root = ET.fromstring(content[content.index("<"):])
    except (ET.ParseError, ValueError):
        return ""
    for node in root.iter("img"):
        value = node.get("md5") or node.findtext("md5") or ""
        if HEX_ID.fullmatch(value):
            return value.lower()
    return ""


def _extension(raw):
    if raw.startswith(b"wxgf"):
        raise ValueError("wxgf_unsupported")
    for header, ext in MAGIC:
        if raw.startswith(header) and (ext != "webp" or raw[8:12] == b"WEBP"):
            return ext
    return ""


def _xor(data, key):
    return data.translate(bytes(i ^ key for i in range(256)))


def _container(raw, aes_key, xor_key):
    if len(raw) < 15:
        raise ValueError("decode_failed")
    size, tail = struct.unpack_from("<II", raw, 6)
    end = 15 + (size // 16 + 1) * 16
    split = len(raw) - tail
    if end > split:
        raise ValueError("decode_failed")
    if raw.startswith(V1):
        aes_key = b"cfcd208495d565ef"
    if not aes_key or len(aes_key) != 16:
        raise ValueError("image_key_unavailable")
    try:
        head = unpad(AES.new(aes_key, AES.MODE_ECB).decrypt(raw[15:end]), 16)
    except ValueError:
        raise ValueError("decode_failed") from None
    if len(head) != size:
        raise ValueError("decode_failed")
    if head.startswith(b"wxgf"):
        raise ValueError("wxgf_unsupported")
    if tail and xor_key is None and raw.startswith(V1):
        # 旧容器可通过已知文件结束标记恢复尾段。
        marker = {"jpg": b"\xff\xd9", "png": b"IEND\xaeB\x60\x82", "gif": b";"}.get(_extension(head))
        if marker:
            marker = marker[-tail:]
            xor_key = raw[-1] ^ marker[-1]
            if _xor(raw[-len(marker):], xor_key) != marker:
                raise ValueError("decode_failed")
    if tail and (xor_key is None or not 0 <= xor_key <= 255):
        raise ValueError("image_key_unavailable")
    return head + raw[end:split] + (_xor(raw[split:], xor_key) if tail else b"")


def decode_image_bytes(raw: bytes, aes_key: bytes | None = None,
                       xor_key: int | None = None) -> tuple[bytes, str]:
    if raw.startswith((V1, V2)):
        plain = _container(raw, aes_key, xor_key)
        if ext := _extension(plain):
            return plain, ext
    elif raw:
        if ext := _extension(raw):
            return raw, ext
        for header, _ in MAGIC:
            key = raw[0] ^ header[0]
            if ext := _extension(_xor(raw[:12], key)):
                return _xor(raw, key), ext
    raise ValueError("decode_failed")


def _account_numbers(root):
    """只使用 kvcomm 文件名中的账号编号，不打开文件，不进入聊天附件目录。"""
    if not root.is_dir() or root.is_symlink():
        return
    for directory, dirs, files in os.walk(root):
        folder = Path(directory)
        dirs[:] = [d for d in dirs if d.lower() not in {"db_storage", "msg", "cache"}
                   and safe_path(root, folder / d)]
        if folder.name.lower() != "kvcomm":
            continue
        dirs.clear()
        for name in files:
            if match := re.match(r"key_([0-9]{1,20})_", name):
                yield match[1]


def resolve_v2_image_keys(account_root, own_username, sample_v2_files):
    """按本地图片格式从账号编号和用户名计算解码参数，只接受样本校验通过的组合。"""
    roots = [Path(account_root)]
    if appdata := os.environ.get("APPDATA"):
        roots.append(Path(appdata) / "Tencent" / "xwechat")
    numbers = dict.fromkeys(number for root in roots for number in _account_numbers(root))
    if not numbers or not own_username:
        return None, None
    for path in sample_v2_files:
        if not safe_path(roots[0], path):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if not raw.startswith(V2):
            continue
        for number in numbers:
            key = hashlib.md5(f"{number}{own_username}".encode()).hexdigest()[:16].encode("ascii")
            xor = int(number) & 255
            try:
                decode_image_bytes(raw, key, xor)
            except ValueError as exc:
                # 已通过填充、长度和已知容器头校验。格式不支持与缺少参数分别报告。
                if str(exc) != "wxgf_unsupported":
                    continue
            return key, xor
    return None, None


def _batches(values):
    ordered = sorted(values)
    for offset in range(0, len(ordered), 400):
        batch = ordered[offset:offset + 400]
        yield batch, ",".join("?" for _ in batch)


class ImageIndex:
    """按会话、消息 ID 和时间匹配，数字本地 ID 可能在不同分片中重复。"""

    def __init__(self, account_root: Path, username: str):
        self.root = Path(account_root)
        self.username = username
        self.attach = self.root / "msg" / "attach"
        self.by_server = defaultdict(set)
        self.by_local = defaultdict(set)
        self.paths = defaultdict(set)

    def read_resources(self, con, images):
        local_ids = {item["local_id"] for item in images}
        server_ids = {int(item["server_id"]) for item in images
                      if item["server_id"].isdigit() and 0 < int(item["server_id"]) < 2**63}
        for column, ids in (("message_svr_id", server_ids), ("message_local_id", local_ids)):
            for batch, params in _batches(ids):
                rows = con.execute(f"""
                    SELECT message_svr_id,message_local_id,message_create_time,packed_info
                    FROM MessageResourceInfo AS r JOIN ChatName2Id AS c ON r.chat_id=c.rowid
                    WHERE c.user_name=? AND (r.message_local_type & 65535)=3 AND r.{column} IN ({params})
                """, [self.username, *batch])
                for server, local, created, blob in rows:
                    if rid := extract_resource_id_from_packed_info(blob):
                        if server and str(server) != "0":
                            self.by_server[str(server)].add(rid)
                        self.by_local[local, seconds(created)].add((str(server or "0"), rid))

    def ids(self, item):
        server = str(item["server_id"] or "0")
        ids = self.by_server.get(server, set())
        if not ids:
            ids = {rid for sid, rid in self.by_local.get((item["local_id"], item["timestamp"]), ())
                   if server == "0" or sid in ("0", server)}
        result = list(ids) if len(ids) == 1 else []
        if xml_id := item.get("_image_md5"):
            result.append(xml_id)
        return result

    def read_hardlinks(self, con, ids):
        for batch, params in _batches(ids):
            rows = con.execute(f"""
                SELECT h.md5,h.file_name,d1.username,d2.username
                FROM image_hardlink_info_v4 AS h
                JOIN dir2id AS d1 ON d1.rowid=h.dir1 JOIN dir2id AS d2 ON d2.rowid=h.dir2
                WHERE lower(substr(h.file_name, 1, 32)) IN ({params}) OR h.md5 COLLATE NOCASE IN ({params})
            """, [*batch, *batch])
            for rid, filename, first, second in rows:
                if not all(isinstance(part, str) and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", part)
                           for part in (first, second, filename)):
                    continue
                if filename.lower().endswith(IMAGE_SUFFIXES):
                    path = self.attach / first / second / "Img" / filename
                    self.paths[filename[:32].lower()].add(path)
                    if rid:
                        self.paths[rid.lower()].add(path)

    def find_files(self, ids):
        # 一次遍历会话下的月份目录，避免每条消息重复枚举所有文件。
        base = self.attach / hashlib.md5(self.username.encode()).hexdigest()
        if not ids or not safe_path(self.root, base):
            return
        for month in base.iterdir():
            folder = month / "Img"
            if not safe_path(self.root, folder) or not folder.is_dir():
                continue
            try:
                for path in folder.iterdir():
                    rid = path.name[:32].lower()
                    if (rid in ids and path.suffix.lower() in IMAGE_SUFFIXES
                            and re.fullmatch(r"[a-zA-Z0-9_-]*", path.stem[32:])):
                        self.paths[rid].add(path)
            except OSError:
                continue

    def candidates(self, item):
        paths = {path for rid in self.ids(item) for path in self.paths[rid]}
        def rank(path):
            stem = path.stem.lower()
            return (2 if stem.endswith("_t") else 0 if stem.endswith("_h") else 1, str(path))
        return [p for p in sorted(paths, key=rank) if safe_path(self.root, p) and p.is_file()]

    def _read_index(self, account, name, read, selection):
        path = account.root / name
        try:
            if safe_path(account.root, path) and path.is_file():
                with account.database(path) as con:
                    read(con, selection)
        except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
            pass  # 可选索引不可用时仍可使用消息 XML 和受控目录。

    def load(self, account, images):
        self._read_index(account, INDEX_FILES[0], self.read_resources, images)
        ids = {rid for item in images for rid in self.ids(item)}
        if not ids:
            return
        self._read_index(account, INDEX_FILES[1], self.read_hardlinks, ids)
        try:
            self.find_files(ids)
        except OSError:
            pass


def image_label(info):
    if info["status"] == "missing":
        return "[图片(本地缺失)]"
    if info["status"] == "failed":
        return f"[图片(导出失败: {info['reason']})]"
    variant = "原图" if info["variant"] == "original" else "缩略图"
    return f"[图片({variant}): {info['relative_path']}]"


def _v2_samples(root, paths):
    for path in dict.fromkeys(paths):
        try:
            if safe_path(root, path):
                with path.open("rb") as handle:
                    header = handle.read(6)
                if header == V2:
                    yield path
        except OSError:
            continue


def is_image_message(item):
    return message.normalize_type(str(item.get("local_type", ""))) == "3"


def archive_images(account, username, messages, folder, make_private):
    images = [item for item in messages if is_image_message(item)]
    if not images:
        return
    index = ImageIndex(account.root.parent, username)
    index.load(account, images)
    candidates = [index.candidates(item) for item in images]
    saved = {}
    keys = (None, None)
    samples = _v2_samples(index.root, chain.from_iterable(candidates))
    if first := next(samples, None):
        try:
            keys = resolve_v2_image_keys(index.root, account.own_username, chain((first,), samples))
        except (OSError, ValueError, RuntimeError):
            pass
    try:
        for item, paths in zip(images, candidates):
            item.pop("_image_md5", None)
            result = {"status": "missing", "reason": "file_missing"}
            for path in paths:
                if not safe_path(index.root, path):
                    continue
                try:
                    plain, ext = decode_image_bytes(path.read_bytes(), *keys)
                except (ValueError, OSError) as exc:
                    reason = str(exc) if str(exc) in {"image_key_unavailable", "wxgf_unsupported"} else "decode_failed"
                    result = {"status": "failed", "reason": reason}
                    continue
                digest = hashlib.sha256(plain).hexdigest()
                duplicate = digest in saved
                if not duplicate:
                    if not saved:
                        make_private(folder / "images")
                    relative = f"images/{len(saved)+1:04d}_{digest[:12]}.{ext}"
                    with (folder / relative).open("xb") as stream:
                        stream.write(plain)
                    saved[digest] = relative
                result = {"status": "exported", "relative_path": saved[digest], "bytes": len(plain),
                          "sha256": digest, "deduplicated": duplicate,
                          "variant": "thumbnail" if path.stem.lower().endswith("_t") else "original"}
                break
            item.update(image_export=result, media_exported=result["status"] == "exported",
                        content=image_label(result))
    finally:
        keys = None


def validate_image(folder, item, verified):
    info = item.get("image_export", {})
    status = info.get("status")
    if status not in ("exported", "failed", "missing") or item.get("media_exported") is not (status == "exported"):
        raise ValueError("图片状态不一致")
    if status == "exported":
        relative = info.get("relative_path", "")
        if not re.fullmatch(r"images/[0-9]{4,}_[a-f0-9]{12}\.(jpg|png|gif|webp)", relative):
            raise ValueError("图片路径不合法")
        path = folder / relative
        if not safe_path(folder, path) or not path.is_file() or not path.stat().st_size:
            raise ValueError("图片文件缺失或为空")
        digest = info.get("sha256", "")
        if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
                or path.stem.split("_")[1] != digest[:12]
                or info.get("variant") not in ("original", "thumbnail") or info.get("bytes") != path.stat().st_size
                or info.get("deduplicated") is not (digest in verified)
                or (digest in verified and verified[digest] != relative)
                or (digest not in verified and hashlib.sha256(path.read_bytes()).hexdigest() != digest)):
            raise ValueError("图片摘要或属性不一致")
        verified[digest] = relative
    elif not info.get("reason"):
        raise ValueError("图片缺少失败原因")
    if item["content"] != image_label(info):
        raise ValueError("图片标注不一致")

