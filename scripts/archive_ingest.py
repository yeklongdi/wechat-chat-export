"""把候选消息和图片写入资料库，并保留来源观察与待核对冲突。"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from archive_compare import (
    compare_messages, content_for_compare, content_hash, normalize_local_type, normalize_message,
    valid_server_id,
)
from archive_schema import OBJECT_EXTENSIONS, store_object
from archive_state import message_columns

IMAGE_COUNT_KEYS = {
    "added": "images_added", "upgraded": "images_upgraded", "duplicate": "images_duplicate",
    "conflict": "images_conflict", "missing": "images_missing", "failed": "images_failed",
    "ignored": "images_ignored",
}


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _insert_message(con: sqlite3.Connection, chat_id: int, item: dict, now: str,
                    *, hash_value: str | None = None) -> int:
    cols = message_columns(item)
    cur = con.execute(
        "INSERT INTO messages (chat_id,server_id,timestamp,sender,sender_username,sender_role,display_sender,"
        "type,local_type,content,source_database,local_id,is_image,forwarded_count,unresolved_references,"
        "payload,content_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, cols["server_id"], cols["timestamp"], cols["sender"], cols["sender_username"],
         cols["sender_role"], cols["display_sender"], cols["type"], cols["local_type"], cols["content"],
         cols["source_database"], cols["local_id"], cols["is_image"], cols["forwarded_count"],
         cols["unresolved_references"], _json(item), hash_value or content_hash(item), now, now),
    )
    return cur.lastrowid


def _update_message(con: sqlite3.Connection, message_id: int, item: dict, server_id, now: str,
                    *, hash_value: str | None = None) -> None:
    cols = message_columns(item)
    con.execute(
        "UPDATE messages SET server_id=?,timestamp=?,sender=?,sender_username=?,sender_role=?,display_sender=?,"
        "type=?,local_type=?,content=?,source_database=?,local_id=?,is_image=?,forwarded_count=?,"
        "unresolved_references=?,payload=?,content_hash=?,updated_at=? WHERE id=?",
        (valid_server_id(server_id), cols["timestamp"], cols["sender"], cols["sender_username"],
         cols["sender_role"], cols["display_sender"], cols["type"], cols["local_type"], cols["content"],
         cols["source_database"], cols["local_id"], cols["is_image"], cols["forwarded_count"],
         cols["unresolved_references"], _json(item), hash_value or content_hash(item), now, message_id),
    )


insert_message = _insert_message
update_message = _update_message


def _record_conflict(con, chat_id, message_id, original, candidate, kind, source_id, now):
    ch = content_hash(candidate)
    existing = con.execute(
        "SELECT id FROM conflicts WHERE message_id=? AND candidate_hash=? AND kind=?",
        (message_id, ch, kind),
    ).fetchone()
    if existing:
        return None
    cur = con.execute(
        "INSERT INTO conflicts (chat_id,message_id,kind,reason,original,candidate,candidate_hash,source_id,"
        "status,created_at) VALUES (?,?,?,?,?,?,?,?,'pending',?)",
        (chat_id, message_id, kind, kind, _json(original), _json(candidate), ch, source_id, now),
    )
    return cur.lastrowid


def _find_unidentified(con, chat_id, candidate):
    """候选已有服务端 ID，但库中旧记录没有；只有同一可靠来源行才关联。

    同秒、同人、同内容可能来自两个不同分片，只能作为疑似重复线索，
    不能作为给旧记录补服务端 ID 的依据。
    """
    if not (candidate.get("source_database") and candidate.get("local_id")):
        return "none", None
    rows = con.execute(
        "SELECT * FROM messages WHERE chat_id=? AND server_id IS NULL AND source_database=? AND local_id=? ORDER BY id",
        (chat_id, candidate["source_database"], candidate["local_id"]),
    ).fetchall()
    if len(rows) == 1:
        return "one", rows[0]
    if len(rows) > 1:
        return "ambiguous", rows[0]
    return "none", None


def _find_suspected(con, chat_id, candidate):
    rows = con.execute(
        "SELECT id,payload FROM messages WHERE chat_id=? AND timestamp=? ORDER BY id",
        (chat_id, candidate["timestamp"]),
    ).fetchall()
    for row in rows:
        try:
            other = json.loads(row["payload"])
        except ValueError:
            continue
        if candidate.get("sender_username"):
            if other.get("sender_username") != candidate.get("sender_username"):
                continue
        elif (other.get("sender") or other.get("display_sender")) != (candidate.get("sender") or candidate.get("display_sender")):
            continue
        if other.get("type") != candidate.get("type"):
            continue
        if content_for_compare(other) == content_for_compare(candidate):
            return row["id"]
    return None


def ingest_messages(con: sqlite3.Connection, chat_id: int, candidates: list[dict], *,
                    source_id: int, now: str) -> dict:
    """逐条比较并写入；返回每条候选的结果和本批计数。"""
    counts = {"new": 0, "duplicate": 0, "enriched": 0, "conflict": 0,
              "suspected_duplicates": 0, "conflicts_created": 0}
    results: list[dict] = []
    observations: list[tuple] = []
    has_unidentified = con.execute(
        "SELECT 1 FROM messages WHERE chat_id=? AND server_id IS NULL LIMIT 1", (chat_id,)).fetchone() is not None
    for seq, raw in enumerate(candidates):
        candidate = normalize_message(raw)
        candidate_hash = content_hash(candidate)
        server_id = valid_server_id(candidate.get("server_id"))
        candidate["server_id"] = server_id or ""
        existing = None
        basis = ""
        ambiguous = False
        if server_id:
            row = con.execute("SELECT * FROM messages WHERE chat_id=? AND server_id=?", (chat_id, server_id)).fetchone()
            if row is not None:
                existing, basis = row, "server_id"
            elif has_unidentified:
                status, row = _find_unidentified(con, chat_id, candidate)
                if status == "one":
                    existing, basis = row, "linked_by_source"
                elif status == "ambiguous":
                    existing, basis, ambiguous = row, "ambiguous_link", True
        elif candidate.get("source_database") and candidate.get("local_id"):
            rows = con.execute(
                "SELECT * FROM messages WHERE chat_id=? AND source_database=? AND local_id=? ORDER BY id",
                (chat_id, candidate["source_database"], candidate["local_id"]),
            ).fetchall()
            if len(rows) == 1:
                existing, basis = rows[0], "source_local"
            elif len(rows) > 1:
                existing, basis, ambiguous = rows[0], "ambiguous_source", True

        conflict_id = None
        related_id = None
        if existing is not None:
            existing_payload = json.loads(existing["payload"])
            message_id = existing["id"]
            if ambiguous:
                outcome = "conflict"
                conflict_id = _record_conflict(con, chat_id, message_id, existing_payload, candidate,
                                               basis, source_id, now)
                if conflict_id:
                    counts["conflicts_created"] += 1
            else:
                status, detail = compare_messages(existing_payload, candidate)
                if status == "same":
                    outcome = "duplicate"
                elif status == "enrich":
                    merged = detail
                    _update_message(con, message_id, merged, existing["server_id"] or server_id, now,
                                    hash_value=content_hash(merged))
                    outcome = "enriched"
                else:
                    ch = content_hash(candidate)
                    resolved = con.execute(
                        "SELECT * FROM conflicts WHERE message_id=? AND candidate_hash=? AND status='resolved' "
                        "ORDER BY id DESC LIMIT 1", (message_id, ch),
                    ).fetchone()
                    if resolved is not None:
                        outcome = "duplicate"
                        basis = "resolved_" + (resolved["decision"] or "")
                        if resolved["decision"] == "split" and resolved["resolved_message_id"]:
                            message_id = resolved["resolved_message_id"]
                    else:
                        pending = con.execute(
                            "SELECT id FROM conflicts WHERE message_id=? AND candidate_hash=? AND status='pending'",
                            (message_id, ch),
                        ).fetchone()
                        if pending is not None:
                            conflict_id = pending["id"]
                        else:
                            conflict_id = _record_conflict(con, chat_id, message_id, existing_payload,
                                                           candidate, detail, source_id, now)
                            if conflict_id:
                                counts["conflicts_created"] += 1
                        outcome = "conflict"
        else:
            related_id = _find_suspected(con, chat_id, candidate)
            if not server_id:
                has_unidentified = True
            message_id = _insert_message(con, chat_id, candidate, now, hash_value=candidate_hash)
            outcome = "new"
            basis = "none"
            if related_id is not None:
                basis = "suspected"
                counts["suspected_duplicates"] += 1

        counts[outcome] += 1
        observations.append((
            source_id, seq, candidate.get("local_id", ""), candidate.get("server_id", ""),
            candidate["timestamp"], message_id, related_id, outcome, basis, candidate_hash, now,
        ))
        results.append({"seq": seq, "outcome": outcome, "message_id": message_id,
                        "match_basis": basis, "conflict_id": conflict_id})
    if observations:
        con.executemany(
            "INSERT INTO observations (source_id,seq,local_id,server_id,timestamp,message_id,related_message_id,"
            "outcome,match_basis,content_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            observations,
        )
    return {"counts": counts, "results": results}


def _ensure_asset(con, lib_dir, result, now, dry_run, durable=True):
    sha, ext, data = result["sha256"], result["ext"], result.get("data")
    if dry_run:
        return
    if data is None:
        raise ValueError("缺少图片明文")
    store_object(lib_dir, data, sha, ext, durable=durable)
    con.execute(
        "INSERT OR IGNORE INTO assets (sha256,bytes,ext,object_path,created_at) VALUES (?,?,?,?,?)",
        (sha, len(data), ext, f"objects/{sha[:2]}/{sha}.{ext}", now),
    )


def _record_image_conflict(con, message_id, original_sha, result, now, dry_run, source_id=None):
    if dry_run:
        return
    chat_id = con.execute("SELECT chat_id FROM messages WHERE id=?", (message_id,)).fetchone()[0]
    original = {"image": {"sha256": original_sha, "variant": result["variant"]}}
    candidate = {"image": {"sha256": result["sha256"], "variant": result["variant"],
                           "bytes": result.get("bytes"), "ext": result.get("ext")}}
    candidate_json = json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    ch = hashlib.sha256(candidate_json.encode("utf-8")).hexdigest()
    existing = con.execute(
        "SELECT id FROM conflicts WHERE message_id=? AND candidate_hash=? AND kind='image'",
        (message_id, ch),
    ).fetchone()
    if existing:
        return
    # 同一图片类型出现更新的候选时，旧待核对冲突已过期；保留记录但不再允许处理，
    # 避免用户处理旧冲突时覆盖后来选定的首选图。
    pending = con.execute(
        "SELECT id,candidate FROM conflicts WHERE message_id=? AND kind='image' AND status='pending'",
        (message_id,),
    ).fetchall()
    for row in pending:
        try:
            old_variant = json.loads(row["candidate"]).get("image", {}).get("variant")
        except (ValueError, TypeError, AttributeError):
            continue
        if old_variant == result["variant"]:
            con.execute(
                "UPDATE conflicts SET status='resolved',decision='superseded',resolved_message_id=?,resolved_at=? WHERE id=?",
                (message_id, now, row["id"]),
            )
    con.execute(
        "INSERT INTO conflicts (chat_id,message_id,kind,reason,original,candidate,candidate_hash,source_id,"
        "status,created_at) VALUES (?,?,'image','image_conflict',?,?,?,?,'pending',?)",
        (chat_id, message_id, _json(original), candidate_json, ch, source_id, now),
    )


def apply_image_result(con: sqlite3.Connection, lib_dir, message_id: int, result: dict, *,
                       origin: str, now: str, dry_run: bool = False, source_id=None,
                       durable: bool = True) -> str:
    """按 original > thumbnail > missing/failed 的优先级更新一张图片的状态。"""
    status = result.get("status")
    rows = con.execute("SELECT * FROM message_assets WHERE message_id=? ORDER BY id", (message_id,)).fetchall()
    exported = [row for row in rows if row["asset_sha256"]]
    originals = [row for row in exported if row["variant"] == "original"]
    thumbnails = [row for row in exported if row["variant"] == "thumbnail"]

    if status == "exported":
        sha, ext, variant = result.get("sha256"), result.get("ext"), result.get("variant")
        if variant not in {"original", "thumbnail"} or not sha or ext not in OBJECT_EXTENSIONS:
            return "ignored"
        data = result.get("data")
        if data is not None and hashlib.sha256(data).hexdigest() != sha:
            raise ValueError("图片摘要不一致")
        if variant == "original":
            if any(row["asset_sha256"] == sha for row in originals):
                return "duplicate"
            if originals:
                _ensure_asset(con, lib_dir, result, now, dry_run, durable)
                if not dry_run:
                    con.execute(
                        "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                        "created_at,updated_at) VALUES (?,?,'original','',?,0,?,?)",
                        (message_id, sha, origin, now, now),
                    )
                preferred = [row for row in originals if row["preferred"]] or originals
                _record_image_conflict(con, message_id, preferred[-1]["asset_sha256"], result, now, dry_run, source_id)
                return "conflict"
            had_rows = bool(rows)
            _ensure_asset(con, lib_dir, result, now, dry_run, durable)
            if not dry_run:
                con.execute(
                    "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                    "created_at,updated_at) VALUES (?,?,'original','',?,1,?,?)",
                    (message_id, sha, origin, now, now),
                )
                con.execute("DELETE FROM message_assets WHERE message_id=? AND asset_sha256 IS NULL", (message_id,))
            return "upgraded" if had_rows else "added"
        if originals:
            return "ignored"
        if any(row["asset_sha256"] == sha for row in thumbnails):
            return "duplicate"
        if thumbnails:
            _ensure_asset(con, lib_dir, result, now, dry_run, durable)
            if not dry_run:
                con.execute(
                    "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                    "created_at,updated_at) VALUES (?,?,'thumbnail','',?,0,?,?)",
                    (message_id, sha, origin, now, now),
                )
            preferred = [row for row in thumbnails if row["preferred"]] or thumbnails
            _record_image_conflict(con, message_id, preferred[-1]["asset_sha256"], result, now, dry_run, source_id)
            return "conflict"
        had_rows = bool(rows)
        _ensure_asset(con, lib_dir, result, now, dry_run, durable)
        if not dry_run:
            con.execute(
                "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                "created_at,updated_at) VALUES (?,?,'thumbnail','',?,1,?,?)",
                (message_id, sha, origin, now, now),
            )
            con.execute("DELETE FROM message_assets WHERE message_id=? AND asset_sha256 IS NULL", (message_id,))
        return "upgraded" if had_rows else "added"

    if status in {"missing", "failed"}:
        if exported:
            return "ignored"
        reason = str(result.get("reason") or ("file_missing" if status == "missing" else "decode_failed"))
        states = [row for row in rows if row["asset_sha256"] is None]
        if states and states[-1]["variant"] == status and states[-1]["reason"] == reason:
            return status
        if not dry_run:
            con.execute("DELETE FROM message_assets WHERE message_id=? AND asset_sha256 IS NULL", (message_id,))
            con.execute(
                "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                "created_at,updated_at) VALUES (?,NULL,?,?,?,0,?,?)",
                (message_id, status, reason, origin, now, now),
            )
        return status
    return "ignored"


def _empty_image_counts() -> dict:
    return {key: 0 for key in IMAGE_COUNT_KEYS.values()}


def apply_import_images(con, lib_dir, chat_id, raw_messages, ingest_results, image_files,
                        images_requested: bool, *, origin: str = "import", now: str,
                        dry_run: bool = False, durable: bool = True) -> dict:
    counts = _empty_image_counts()
    for seq, raw in enumerate(raw_messages):
        formal = ingest_results[seq]
        if formal["outcome"] == "conflict":
            continue
        if normalize_local_type(raw.get("local_type")) != "3":
            continue
        info = raw.get("image_export")
        if isinstance(info, dict):
            status = info.get("status")
            if status == "exported":
                meta = image_files.get(info.get("relative_path", ""))
                if meta is None:
                    result = {"status": "missing", "reason": "file_missing"}
                else:
                    data = meta["path"].read_bytes()
                    if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                        raise ValueError("导入图片在预览后发生变化")
                    result = {"status": "exported", "variant": info.get("variant"), "sha256": meta["sha256"],
                              "bytes": len(data), "ext": meta["ext"], "data": data}
            elif status in {"missing", "failed"}:
                result = {"status": status, "reason": str(info.get("reason") or "")}
            else:
                result = {"status": "missing", "reason": "not_recorded"}
        elif images_requested:
            result = {"status": "missing", "reason": "not_recorded"}
        else:
            continue
        code = apply_image_result(con, lib_dir, formal["message_id"], result, origin=origin, now=now,
                                  dry_run=dry_run, durable=durable)
        counts[IMAGE_COUNT_KEYS.get(code, "images_ignored")] += 1
    return counts


def apply_live_images(con, lib_dir, chat_id, account, username, live_messages, ingest_results, *,
                       origin: str = "live", now: str, dry_run: bool = False,
                       durable: bool = True) -> dict:
    import image_export
    counts = _empty_image_counts()
    id_map = {id(item): seq for seq, item in enumerate(live_messages)}
    for item, result in image_export.iter_images(account, username, live_messages):
        seq = id_map.get(id(item))
        if seq is None:
            continue
        formal = ingest_results[seq]
        if formal["outcome"] == "conflict":
            continue
        code = apply_image_result(con, lib_dir, formal["message_id"], result, origin=origin, now=now,
                                  dry_run=dry_run, durable=durable)
        counts[IMAGE_COUNT_KEYS.get(code, "images_ignored")] += 1
    return counts
