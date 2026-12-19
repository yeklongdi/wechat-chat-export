"""格式 3 媒体归档原型：引用、版本、播放副本、重试、备份恢复。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

from .media_probe import probe_media
from .media_store import (
    MediaStore, MediaStoreError, estimate_storage, export_attachment, sha256_file,
)
from .schema3_probe import now_iso, open_v3, verify_v3


class MediaArchiveError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class MediaArchive:
    def __init__(self, lib_dir: Path):
        self.lib_dir = Path(lib_dir)
        self.store = MediaStore(self.lib_dir)
        self.con = open_v3(self.lib_dir)

    def close(self) -> None:
        self.con.close()

    def find_message_id(self, chat_username: str, *, server_id: str | None = None,
                        source_database: str | None = None, local_id: str | None = None) -> int:
        if server_id:
            row = self.con.execute(
                "SELECT m.id FROM messages m JOIN chats c ON c.id=m.chat_id "
                "WHERE c.username=? AND m.server_id=?", (chat_username, str(server_id))).fetchone()
        else:
            row = self.con.execute(
                "SELECT m.id FROM messages m JOIN chats c ON c.id=m.chat_id "
                "WHERE c.username=? AND m.source_database=? AND m.local_id=?",
                (chat_username, source_database or "", str(local_id or ""))).fetchone()
        if row is None:
            raise MediaArchiveError("message_not_found", "找不到要关联的原消息")
        return int(row[0])

    def _object_row(self, path: Path, probe: dict) -> dict:
        relative = path.relative_to(self.lib_dir).as_posix()
        return {"path": relative, "media_type": probe.get("media_type", ""),
                "container": probe.get("container", ""), "codec": probe.get("probe", {}).get("video_codec")
                or probe.get("probe", {}).get("audio_codec", "")}

    def add_reference(self, message_id: int, kind: str, slot: int, original_name: str, *,
                      source_path: Path | None = None, expected_sha256: str | None = None,
                      expected_bytes: int | None = None, duration_ms: int | None = None,
                      reason: str = "", status: str | None = None) -> dict:
        now = now_iso()
        if source_path is not None and Path(source_path).is_file():
            source = Path(source_path)
            stored = self.store.store_file(source, expected_sha256=expected_sha256,
                                           expected_bytes=expected_bytes)
            probe = probe_media(source)
            obj = self._object_row(stored["path"], probe)
            self.con.execute(
                "INSERT OR IGNORE INTO media_objects (sha256,bytes,media_type,container,codec,object_path,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (stored["sha256"], stored["bytes"], obj["media_type"], obj["container"], obj["codec"],
                 obj["path"], now))
            self.con.execute(
                "INSERT INTO message_media (message_id,kind,slot,original_name,archive_status,reason,"
                "preferred_sha256,bytes,duration_ms,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(message_id,kind,slot) DO UPDATE SET original_name=excluded.original_name,"
                "archive_status='saved',reason='',preferred_sha256=excluded.preferred_sha256,"
                "bytes=excluded.bytes,duration_ms=excluded.duration_ms,updated_at=excluded.updated_at",
                (message_id, kind, slot, original_name, "saved", "", stored["sha256"], stored["bytes"],
                 duration_ms if duration_ms is not None else probe.get("duration_ms"), now, now))
            row = self.con.execute(
                "SELECT id FROM message_media WHERE message_id=? AND kind=? AND slot=?",
                (message_id, kind, slot)).fetchone()
            self.con.execute(
                "INSERT INTO media_versions (message_media_id,sha256,source_evidence,selected,created_at) "
                "VALUES (?,?,?,?,?)", (row["id"], stored["sha256"], "synthetic_fixture", 1, now))
            self.con.commit()
            return {"message_media_id": int(row["id"]), "status": "saved", "sha256": stored["sha256"],
                    "bytes": stored["bytes"], "deduplicated": stored["deduplicated"]}
        state = status or ("missing" if source_path is None else "failed")
        if state not in {"missing", "failed", "review", "not_requested"}:
            state = "failed"
        self.con.execute(
            "INSERT INTO message_media (message_id,kind,slot,original_name,archive_status,reason,"
            "bytes,duration_ms,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(message_id,kind,slot) DO UPDATE SET original_name=excluded.original_name,"
            "archive_status=excluded.archive_status,reason=excluded.reason,updated_at=excluded.updated_at",
            (message_id, kind, slot, original_name, state, reason or "source_missing",
             expected_bytes or 0, duration_ms, now, now))
        self.con.commit()
        row = self.con.execute(
            "SELECT id FROM message_media WHERE message_id=? AND kind=? AND slot=?",
            (message_id, kind, slot)).fetchone()
        return {"message_media_id": int(row["id"]), "status": state, "reason": reason or "source_missing"}

    def add_derivative(self, source_sha256: str, spec: str, tool_version: str,
                       output_path: Path, *, status: str = "ready", reason: str = "") -> dict:
        now = now_iso()
        if status == "ready":
            stored = self.store.store_file(output_path)
            probe = probe_media(output_path)
            obj = self._object_row(stored["path"], probe)
            self.con.execute(
                "INSERT OR IGNORE INTO media_objects (sha256,bytes,media_type,container,codec,object_path,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (stored["sha256"], stored["bytes"], obj["media_type"], obj["container"], obj["codec"],
                 obj["path"], now))
            self.con.execute(
                "INSERT INTO media_derivatives (source_sha256,spec,tool_version,sha256,object_path,status,reason,created_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source_sha256,spec,tool_version) DO UPDATE SET "
                "sha256=excluded.sha256,object_path=excluded.object_path,status=excluded.status,"
                "reason=excluded.reason,created_at=excluded.created_at",
                (source_sha256, spec, tool_version, stored["sha256"], obj["path"], status, reason, now))
            self.con.commit()
            return {"status": "ready", "sha256": stored["sha256"], "bytes": stored["bytes"]}
        self.con.execute(
            "INSERT INTO media_derivatives (source_sha256,spec,tool_version,sha256,object_path,status,reason,created_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source_sha256,spec,tool_version) DO UPDATE SET "
            "sha256=excluded.sha256,object_path=excluded.object_path,status=excluded.status,"
            "reason=excluded.reason,created_at=excluded.created_at",
            (source_sha256, spec, tool_version, source_sha256, "", status, reason, now))
        self.con.commit()
        return {"status": status, "reason": reason}

    def playback_for(self, kind: str, sha256: str | None, container: str) -> dict:
        if kind == "file":
            return {"playback_status": "not_applicable", "playback_sha256": None,
                    "playback_container": "", "derivative_spec": ""}
        if not sha256:
            return {"playback_status": "missing", "playback_sha256": None,
                    "playback_container": "", "derivative_spec": ""}
        if kind == "voice" and container in {"amr", "amr-wb"}:
            row = self.con.execute(
                "SELECT d.sha256,d.spec,o.container FROM media_derivatives d "
                "JOIN media_objects o ON o.sha256=d.sha256 "
                "WHERE d.source_sha256=? AND d.status='ready' AND d.spec LIKE 'audio/wav%' "
                "ORDER BY d.id DESC LIMIT 1", (sha256,)).fetchone()
            if row is not None:
                return {"playback_status": "playable", "playback_sha256": row["sha256"],
                        "playback_container": row["container"], "derivative_spec": row["spec"]}
            return {"playback_status": "unsupported", "playback_sha256": None,
                    "playback_container": "", "derivative_spec": ""}
        if kind == "voice" and container in {"wav", "mp3", "ogg"}:
            return {"playback_status": "playable", "playback_sha256": sha256,
                    "playback_container": container, "derivative_spec": ""}
        if kind == "video" and container == "mp4":
            return {"playback_status": "playable", "playback_sha256": sha256,
                    "playback_container": container, "derivative_spec": ""}
        return {"playback_status": "unsupported", "playback_sha256": None,
                "playback_container": "", "derivative_spec": ""}

    def records(self) -> list[dict]:
        rows = self.con.execute(
            "SELECT mm.*,m.server_id,m.timestamp,c.name AS chat,c.username AS chat_username,"
            "mo.container,mo.media_type,mo.codec FROM message_media mm "
            "JOIN messages m ON m.id=mm.message_id JOIN chats c ON c.id=m.chat_id "
            "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
            "ORDER BY mm.id").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.update(self.playback_for(item["kind"], item.get("preferred_sha256"), item.get("container") or ""))
            result.append(item)
        return result

    def retry_missing(self, attempts: dict[int, Path]) -> dict:
        rows = self.con.execute(
            "SELECT * FROM message_media WHERE archive_status IN ('missing','failed') ORDER BY id").fetchall()
        recovered = failed = 0
        for row in rows:
            source = attempts.get(int(row["id"]))
            if source is not None and Path(source).is_file():
                self.add_reference(int(row["message_id"]), row["kind"], int(row["slot"]),
                                   row["original_name"], source_path=Path(source))
                recovered += 1
            else:
                self.con.execute(
                    "UPDATE message_media SET archive_status='failed',reason='retry_source_missing',updated_at=? WHERE id=?",
                    (now_iso(), row["id"]))
                failed += 1
        self.con.commit()
        return {"attempted": len(rows), "recovered": recovered, "failed": failed}

    def export_files(self, out_dir: Path) -> list[dict]:
        rows = self.con.execute(
            "SELECT id,original_name,preferred_sha256 FROM message_media "
            "WHERE kind='file' AND archive_status='saved' AND preferred_sha256 IS NOT NULL ORDER BY id").fetchall()
        used: set[str] = set()
        exported = []
        for row in rows:
            item = export_attachment(self.store, row["preferred_sha256"], row["original_name"], out_dir, used)
            item["message_media_id"] = int(row["id"])
            exported.append(item)
        return exported

    def storage_estimate(self) -> dict:
        rows = self.con.execute(
            "SELECT mm.kind,mm.preferred_sha256,mm.bytes,mo.container FROM message_media mm "
            "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
            "WHERE mm.archive_status='saved'").fetchall()
        entries = []
        for row in rows:
            needs = row["kind"] == "voice" and row["container"] in {"amr", "amr-wb"}
            derivative_bytes = 0
            if needs:
                d = self.con.execute(
                    "SELECT o.bytes FROM media_derivatives d JOIN media_objects o ON o.sha256=d.sha256 "
                    "WHERE d.source_sha256=? AND d.status='ready' LIMIT 1", (row["preferred_sha256"],)).fetchone()
                derivative_bytes = int(d[0]) if d else 0
            entries.append({"sha256": row["preferred_sha256"], "bytes": row["bytes"],
                            "kind": row["kind"], "needs_derivative": needs,
                            "derivative_bytes": derivative_bytes, "page_copy": True})
        return estimate_storage(entries)

    def verify(self) -> dict:
        base = verify_v3(self.lib_dir)
        problems = []
        for row in self.con.execute("SELECT sha256,bytes,object_path FROM media_objects"):
            path = self.lib_dir / row["object_path"]
            if not path.is_file():
                problems.append("media_object_missing:" + row["sha256"][:12])
                continue
            sha, size = sha256_file(path)
            if sha != row["sha256"] or size != row["bytes"]:
                problems.append("media_object_mismatch:" + row["sha256"][:12])
        for row in self.con.execute(
                "SELECT mm.id FROM message_media mm LEFT JOIN media_objects mo "
                "ON mo.sha256=mm.preferred_sha256 WHERE mm.archive_status='saved' AND mo.sha256 IS NULL"):
            problems.append("message_media_missing_object:" + str(row["id"]))
        for row in self.con.execute(
                "SELECT d.id FROM media_derivatives d LEFT JOIN media_objects mo ON mo.sha256=d.sha256 "
                "WHERE d.status='ready' AND mo.sha256 IS NULL"):
            problems.append("derivative_missing_object:" + str(row["id"]))
        base["problems"] = problems
        base["status"] = "passed" if base["status"] == "passed" and not problems else "failed"
        return base

    def backup(self, dest: Path) -> dict:
        dest = Path(dest)
        if dest.exists() and any(dest.iterdir()):
            raise MediaArchiveError("output_exists", "备份目录已存在且非空")
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "objects").mkdir(exist_ok=True)
        snapshot = dest / "archive.sqlite3"
        target = sqlite3.connect(str(snapshot))
        try:
            self.con.backup(target)
        finally:
            target.close()
        objects = []
        for row in self.con.execute("SELECT * FROM media_objects ORDER BY sha256"):
            source = self.lib_dir / row["object_path"]
            if not source.is_file() or sha256_file(source)[0] != row["sha256"]:
                raise MediaArchiveError("object_corrupt", "备份前发现媒体对象损坏")
            target_path = dest / "objects" / row["sha256"][:2] / f"{row['sha256']}.bin"
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target_path)
            objects.append({"sha256": row["sha256"], "bytes": row["bytes"],
                            "object_path": row["object_path"], "media_type": row["media_type"],
                            "container": row["container"]})
        manifest = {
            "kind": "v5_media_backup", "format_version": 3,
            "library_id": self.con.execute("SELECT library_id FROM library WHERE id=1").fetchone()[0],
            "created_at": now_iso(), "db_sha256": sha256_file(snapshot)[0],
            "db_bytes": snapshot.stat().st_size,
            "counts": {"messages": self.con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                       "media_objects": len(objects),
                       "message_media": self.con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0]},
            "objects": objects,
        }
        (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    @staticmethod
    def restore(backup_dir: Path, dest: Path) -> dict:
        backup_dir, dest = Path(backup_dir), Path(dest)
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.is_file():
            raise MediaArchiveError("backup_invalid", "备份清单缺失")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("kind") != "v5_media_backup" or manifest.get("format_version") != 3:
            raise MediaArchiveError("backup_invalid", "备份类型或格式不匹配")
        db = backup_dir / "archive.sqlite3"
        if not db.is_file() or sha256_file(db)[0] != manifest.get("db_sha256"):
            raise MediaArchiveError("backup_invalid", "备份数据库摘要不一致")
        for item in manifest.get("objects", []):
            path = backup_dir / "objects" / item["sha256"][:2] / f"{item['sha256']}.bin"
            if not path.is_file() or sha256_file(path)[0] != item["sha256"]:
                raise MediaArchiveError("backup_invalid", "备份媒体对象缺失或损坏")
        if dest.exists():
            raise MediaArchiveError("destination_exists", "恢复目标已存在")
        dest.mkdir(parents=True)
        shutil.copy2(db, dest / "archive.sqlite3")
        for item in manifest.get("objects", []):
            source = backup_dir / "objects" / item["sha256"][:2] / f"{item['sha256']}.bin"
            target = dest / "objects" / "media" / item["sha256"][:2] / f"{item['sha256']}.bin"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if sha256_file(target)[0] != item["sha256"]:
                raise MediaArchiveError("restore_verify_failed", "恢复后的媒体对象摘要不一致")
        archive = MediaArchive(dest)
        try:
            verification = archive.verify()
        finally:
            archive.close()
        if verification["status"] != "passed":
            raise MediaArchiveError("restore_verify_failed", "恢复后的媒体资料库校验失败")
        return {"status": "restored", "verified": True, "library_dir": str(dest),
                "counts": manifest.get("counts", {}), "objects": len(manifest.get("objects", [])),
                "verification": verification}
