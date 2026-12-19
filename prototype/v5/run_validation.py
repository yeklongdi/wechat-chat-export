"""v5.0 阶段 B 合成数据端到端验证入口。

运行：python -B -m prototype.v5.run_validation --work-dir <仓库外临时目录>
只读取本脚本生成的合成媒体与临时资料库，不接触真实微信数据。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

from .generate_fixtures import (
    build_association_case, build_synthetic_messages, generate_media, write_export,
)
from .media_archive import MediaArchive, MediaArchiveError
from .media_manifest import match_media
from .media_reader import MediaReaderServer
from .media_store import MediaStoreError, sha256_file
from .schema3_probe import format_version, migrate_v2_to_v3, table_exists, verify_v3
from .viewer_probe import render_reader_viewer, render_static_viewer


REPO_ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = REPO_ROOT / "scripts" / "archive.py"
BROWSER_SCRIPT = Path(__file__).with_name("browser_check.cjs")


def _env() -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if not env.get("NODE_PATH"):
        candidate = Path(env.get("LOCALAPPDATA", "")) / "wechat-chat-export" / "browser-tools" / "node_modules"
        if candidate.is_dir():
            env["NODE_PATH"] = str(candidate)
    return env


def _run_archive_raw(args: list) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", str(ARCHIVE), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=_env(), timeout=180)


def _parse_json(text: str) -> dict:
    text = text.strip()
    if not text:
        raise ValueError("empty json output")
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise ValueError("no json object in output: " + text[:200])


def run_archive(args: list) -> dict:
    result = _run_archive_raw(args)
    if result.returncode != 0:
        raise RuntimeError(f"archive failed ({result.returncode}): {result.stderr[:500]}")
    return _parse_json(result.stdout)


def _db_counts(lib_dir: Path) -> dict:
    con = sqlite3.connect(str(Path(lib_dir) / "archive.sqlite3"))
    con.row_factory = sqlite3.Row
    try:
        return {table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("chats", "messages", "assets", "categories", "chat_categories",
                              "tags", "chat_tags")}
    finally:
        con.close()


def _run_node(args: list, timeout: float = 180.0) -> dict:
    node = shutil.which("node")
    if not node:
        return {"skipped": True, "reason": "node_not_found"}
    result = subprocess.run([node, str(BROWSER_SCRIPT), *map(str, args)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", env=_env(), timeout=timeout)
    if result.returncode == 77:
        return {"skipped": True, "reason": "chrome_not_found"}
    if result.returncode != 0:
        raise RuntimeError(f"browser check failed ({result.returncode}): {result.stderr[-1000:]}")
    return _parse_json(result.stdout)


def _http_request(port: int, method: str, path: str) -> tuple[int, dict, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        body = response.read()
        headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, headers, body
    finally:
        connection.close()


def _http_checks(port: int, token: str, video_sha: str, video_path: Path, report_id: int) -> dict:
    token_q = quote(token, safe="")
    media_path = f"/media/{video_sha}?token={token_q}"
    size = video_path.stat().st_size
    data = video_path.read_bytes()
    checks = {}
    status, headers, body = _http_request(port, "HEAD", media_path)
    checks["head"] = {"status": status, "accept_ranges": headers.get("accept-ranges"),
                      "content_length": headers.get("content-length"), "body_bytes": len(body)}
    status, headers, body = _http_request(port, "GET", media_path)
    checks["full"] = {"status": status, "bytes": len(body), "matches": body == data}
    status, headers, body = _http_request(port, "GET", media_path)
    # 重新请求带 Range 的同一路径；上面 full 请求不带 Range。
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", media_path, headers={"Range": "bytes=0-99"})
        response = connection.getresponse()
        first = response.read()
        checks["range_first"] = {"status": response.status, "bytes": len(first),
                                 "content_range": response.getheader("Content-Range"),
                                 "matches": first == data[:100]}
    finally:
        connection.close()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", media_path, headers={"Range": "bytes=-100"})
        response = connection.getresponse()
        last = response.read()
        checks["range_suffix"] = {"status": response.status, "bytes": len(last),
                                  "content_range": response.getheader("Content-Range"),
                                  "matches": last == data[-100:]}
    finally:
        connection.close()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", media_path, headers={"Range": f"bytes={size + 10}-"})
        response = connection.getresponse()
        response.read()
        checks["range_out_of_bounds"] = {"status": response.status,
                                         "content_range": response.getheader("Content-Range")}
    finally:
        connection.close()
    status, _headers, _body = _http_request(port, "GET", f"/media/{video_sha}")
    checks["no_token"] = {"status": status}
    status, _headers, _body = _http_request(port, "GET", f"/media/../../archive.sqlite3?token={token_q}")
    checks["path_traversal"] = {"status": status}
    status, headers, body = _http_request(port, "GET", f"/download/{report_id}?token={token_q}")
    checks["download"] = {"status": status, "content_type": headers.get("content-type"),
                          "content_disposition": headers.get("content-disposition"),
                          "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    return checks


def _dependency_info(fixture: dict) -> dict:
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    license_text = ""
    try:
        result = subprocess.run([ffmpeg, "-L"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
        license_text = (result.stdout or "").splitlines()[0] if result.stdout else ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    node_version = ""
    try:
        node_version = subprocess.check_output(["node", "--version"], text=True, timeout=10).strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    return {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
            "ffmpeg": fixture.get("ffmpeg_version", ""), "ffmpeg_license": license_text,
            "node": node_version}


def run_validation(work_dir: Path) -> Path:
    work_dir = Path(work_dir).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run_", dir=work_dir))
    timings: dict[str, float] = {}
    started = time.perf_counter()
    fixture = generate_media(run_dir)
    timings["generate_media_s"] = time.perf_counter() - started
    messages = build_synthetic_messages(fixture)
    export = write_export(run_dir, messages)
    root = run_dir / "libs"
    init = run_archive(["init", "--root", root, "--alias", "v5合成库"])
    lib_dir = Path(init["library_dir"])
    imported = run_archive(["import", "--root", root, "--input", export, "--apply"])
    assert imported["status"] == "complete", imported
    chat_id = imported["chats"][0]["chat_id"]
    for args in (
        ["category", "create", "合成分类", "--root", root],
        ["category", "set", "--chat", "合成研发群", "--category", "合成分类", "--root", root],
        ["tag", "create", "合成标签", "--root", root],
        ["tag", "attach", "--chat", "合成研发群", "--tag", "合成标签", "--root", root],
    ):
        run_archive(args)
    v2_counts = _db_counts(lib_dir)
    backup_v2 = run_archive(["backup", "--root", root, "--output", run_dir / "backup_v2"])
    assert backup_v2["verified"] is True
    format_before = format_version(lib_dir)
    assert format_before == 2
    migration_failure = {}
    try:
        migrate_v2_to_v3(lib_dir, simulate_failure=True)
    except RuntimeError as exc:
        migration_failure = {"raised": str(exc), "format_after": format_version(lib_dir),
                             "media_objects_table": table_exists(lib_dir, "media_objects")}
    assert migration_failure.get("format_after") == 2
    assert migration_failure.get("media_objects_table") is False
    migration_started = time.perf_counter()
    migration = migrate_v2_to_v3(lib_dir)
    timings["migrate_s"] = time.perf_counter() - migration_started
    v3_verify = verify_v3(lib_dir)
    assert v3_verify["status"] == "passed"
    # 直接指定库目录，避免旧版 discover_libraries 静默跳过未知格式而只报
    # library_not_found；明确路径会走到 open_library 并返回 format_too_new。
    old_program = _run_archive_raw(["status", "--root", root, "--library", lib_dir])
    old_program_error = _parse_json(old_program.stderr) if old_program.stderr.strip() else {}
    assert old_program.returncode == 1 and old_program_error.get("error_code") == "format_too_new"
    rollback = run_archive(["restore", "--backup", run_dir / "backup_v2", "--root", run_dir / "restored_v2"])
    assert rollback["verified"] is True and rollback["format_version"] == 2
    rollback_lib = Path(rollback["library_dir"])
    rollback_counts = _db_counts(rollback_lib)
    rollback_status = run_archive(["status", "--root", run_dir / "restored_v2"])

    archive = MediaArchive(lib_dir)
    reference_specs = [
        ("voice_wav", "9001", "voice", "语音_WAV.wav", "voice_wav"),
        ("voice_amr", "9002", "voice", "语音_AMR.amr", "voice_amr"),
        ("video_mp4", "9003", "video", "演示视频.mp4", "video_mp4"),
        ("video_avi", "9004", "video", "演示视频.avi", "video_avi"),
        ("report_a", "9005", "file", "报告 2026.pdf", "report_a"),
        ("report_b", "9006", "file", "报告 2026.pdf", "report_b"),
        ("chinese_txt", "9007", "file", "合成附件.txt", "chinese_txt"),
        ("reserved_txt", "9008", "file", "CON.txt", "reserved_txt"),
        ("long_txt", "9009", "file", fixture["files"]["long_txt"]["original_name"], "long_txt"),
        ("report_copy", "9010", "file", "报告副本.pdf", "report_copy"),
        ("missing_retry", "9014", "file", "缺失后补.txt", None),
        ("failed_retry", "9015", "file", "失败重试.txt", None),
    ]
    refs: dict[str, dict] = {}
    media_started = time.perf_counter()
    for key, server_id, kind, original_name, file_key in reference_specs:
        message_id = archive.find_message_id("g1@chatroom", server_id=server_id)
        if file_key is None:
            result = archive.add_reference(message_id, kind, 0, original_name, source_path=None,
                                           status="missing" if key == "missing_retry" else "failed",
                                           reason="source_missing" if key == "missing_retry" else "synthetic_read_error")
        else:
            info = fixture["files"][file_key]
            result = archive.add_reference(message_id, kind, 0, original_name,
                                           source_path=Path(info["path"]), expected_sha256=info["sha256"],
                                           expected_bytes=info["bytes"],
                                           duration_ms=info["probe"].get("duration_ms"))
        refs[key] = result
    timings["store_media_s"] = time.perf_counter() - media_started
    derivative = archive.add_derivative(
        fixture["files"]["voice_amr"]["sha256"], "audio/wav:pcm_s16le:16000:mono",
        fixture["ffmpeg_version"], Path(fixture["files"]["voice_amr_playback"]["path"]))
    assert derivative["status"] == "ready"
    records_before_retry = archive.records()
    retry_fail = archive.retry_missing({refs["failed_retry"]["message_media_id"]: run_dir / "no_such_retry.txt"})
    retry_ok = archive.retry_missing({
        refs["missing_retry"]["message_media_id"]: Path(fixture["files"]["missing_retry"]["path"]),
        refs["failed_retry"]["message_media_id"]: Path(fixture["files"]["failed_retry"]["path"]),
    })
    records_after_retry = archive.records()
    assert retry_ok["recovered"] == 2
    assert archive.verify()["status"] == "passed"
    assert archive.con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == len(messages)
    object_count = archive.con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0]
    reference_count = archive.con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0]
    saved_reference_bytes = archive.con.execute(
        "SELECT COALESCE(SUM(bytes),0) FROM message_media WHERE archive_status='saved'").fetchone()[0]
    unique_original_bytes = archive.con.execute(
        "SELECT COALESCE(SUM(o.bytes),0) FROM media_objects o WHERE o.sha256 IN "
        "(SELECT preferred_sha256 FROM message_media WHERE archive_status='saved')").fetchone()[0]
    storage_estimate = archive.storage_estimate()
    association_messages, association_candidates = build_association_case(fixture)
    association = match_media(association_messages, association_candidates)
    probes = {key: {"container": info["probe"]["container"], "media_type": info["probe"]["media_type"],
                    "duration_ms": info["probe"].get("duration_ms"), "browser_hint": info["probe"]["browser_hint"],
                    "probe_status": info["probe"]["probe_status"],
                    "audio_codec": info["probe"]["probe"].get("audio_codec"),
                    "video_codec": info["probe"]["probe"].get("video_codec")}
              for key, info in fixture["files"].items()}

    backup_started = time.perf_counter()
    manifest = archive.backup(run_dir / "media_backup")
    timings["backup_s"] = time.perf_counter() - backup_started
    restore_started = time.perf_counter()
    restored = MediaArchive.restore(run_dir / "media_backup", run_dir / "restored_v3")
    timings["restore_s"] = time.perf_counter() - restore_started
    restored_archive = MediaArchive(Path(restored["library_dir"]))
    restored_verify = restored_archive.verify()
    restored_archive.close()
    assert restored_verify["status"] == "passed"
    corrupt_backup = run_dir / "corrupt_backup"
    shutil.copytree(run_dir / "media_backup", corrupt_backup)
    corrupt_object = next((corrupt_backup / "objects").glob("*/*.bin"))
    corrupt_object.write_bytes(corrupt_object.read_bytes() + b"X")
    corrupt_result = {}
    try:
        MediaArchive.restore(corrupt_backup, run_dir / "corrupt_restore")
    except MediaArchiveError as exc:
        corrupt_result = {"error_code": exc.code, "destination_exists": (run_dir / "corrupt_restore").exists()}
    assert corrupt_result.get("error_code") == "backup_invalid"
    assert corrupt_result.get("destination_exists") is False

    exported = archive.export_files(run_dir / "exported_files")
    exported_summary = [{"name": item["name"], "bytes": item["bytes"], "sha256": item["sha256"]}
                        for item in exported]
    assert any("合成附件" in item["name"] for item in exported_summary)
    assert any(item["name"].startswith("_CON_") for item in exported_summary)
    assert len({item["name"] for item in exported_summary}) == len(exported_summary)

    static_started = time.perf_counter()
    static_viewer = render_static_viewer(archive, run_dir / "static_viewer")
    timings["render_static_s"] = time.perf_counter() - static_started
    static_browser = _run_node(["static", static_viewer["viewer"], run_dir / "static_browser.json"])
    assert static_browser.get("ok") is True, static_browser

    reader_html = render_reader_viewer(archive, "probe-token")
    server = MediaReaderServer(archive, token="probe-token", viewer_html=reader_html).start()
    try:
        (run_dir / "reader_download").mkdir(exist_ok=True)
        reader_browser = _run_node(["reader", server.url, run_dir / "reader_download",
                                    run_dir / "reader_browser.json"])
        assert reader_browser.get("ok") is True, reader_browser
        http_checks = _http_checks(server.port, "probe-token",
                                   fixture["files"]["video_mp4"]["sha256"],
                                   Path(fixture["files"]["video_mp4"]["path"]),
                                   refs["report_a"]["message_media_id"])
    finally:
        server.stop()
    assert http_checks["head"]["status"] == 200
    assert http_checks["range_first"]["status"] == 206 and http_checks["range_first"]["matches"]
    assert http_checks["range_suffix"]["status"] == 206 and http_checks["range_suffix"]["matches"]
    assert http_checks["range_out_of_bounds"]["status"] == 416
    assert http_checks["no_token"]["status"] == 403
    assert http_checks["path_traversal"]["status"] == 404
    assert http_checks["download"]["status"] == 200
    assert "filename*=UTF-8''" in (http_checks["download"]["content_disposition"] or "")
    assert reader_browser["download"]["sha256"] == fixture["files"]["report_a"]["sha256"]
    assert reader_browser["download"]["name"].startswith("报告 2026_")

    report = {
        "status": "passed", "run_dir": str(run_dir), "synthetic_only": True,
        "library": {"library_id": init["library_id"], "chat_id": chat_id,
                    "format_before": format_before, "format_after": format_version(lib_dir),
                    "v2_counts": v2_counts, "v3_verify": v3_verify,
                    "migration_failure_rollback": migration_failure,
                    "old_program": {"returncode": old_program.returncode,
                                    "error_code": old_program_error.get("error_code")},
                    "rollback": {"format_version": rollback["format_version"], "counts": rollback_counts,
                                 "status_after_restore": rollback_status.get("status")}},
        "association": association,
        "probes": probes,
        "media": {"references": refs, "derivative": derivative,
                  "records_before_retry": records_before_retry, "records_after_retry": records_after_retry,
                  "retry_fail": retry_fail, "retry_ok": retry_ok,
                  "object_count": object_count, "reference_count": reference_count,
                  "saved_reference_bytes": saved_reference_bytes,
                  "unique_original_bytes": unique_original_bytes,
                  "dedup_saved_bytes": saved_reference_bytes - unique_original_bytes,
                  "storage_estimate": storage_estimate},
        "backup": {"manifest": manifest, "restore": restored, "verify": restored_verify,
                   "corrupt_restore": corrupt_result},
        "export": exported_summary,
        "viewer": {"static": static_viewer, "static_browser": static_browser,
                   "reader_browser": reader_browser, "http": http_checks},
        "dependencies": _dependency_info(fixture),
        "timings": timings,
    }
    report_path = run_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    archive.close()
    return report_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, help="仓库外临时工作目录")
    args = parser.parse_args()
    report = run_validation(Path(args.work_dir))
    print(json.dumps({"status": "passed", "report": str(report)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
