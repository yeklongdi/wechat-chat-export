"""v4.2 分类与标签：查询辅助、过滤与写命令。

本模块只依赖 archive_schema / archive_state，不导入 archive.py（避免循环导入）。
写命令沿用 archive.py 的写路径：写锁 -> 变化前整库恢复点 -> 单事务提交 ->
library.revision 递增 -> runs 审计 -> 成功后保留最近 3 个恢复点。
分类/标签不属于会话正文，因此不会修改 chats.content_version。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import unicodedata
import uuid
from pathlib import Path

import archive_schema as schema
import archive_state as state
from archive_schema import ArchiveError, now_iso

CATEGORY_ACTIONS = ("create", "list", "set", "clear", "rename", "delete")
TAG_ACTIONS = ("create", "list", "attach", "detach", "delete")
MAX_NAME_LENGTH = 80
RECOVERY_KEEP = 3

_CATEGORY_SELECT = (
    "SELECT c.id,c.name,c.sort_order,c.created_at,c.updated_at,"
    "(SELECT COUNT(*) FROM chat_categories cc WHERE cc.category_id=c.id) AS chat_count "
    "FROM categories c"
)
_TAG_SELECT = (
    "SELECT t.id,t.name,t.created_at,t.updated_at,"
    "(SELECT COUNT(*) FROM chat_tags ct WHERE ct.tag_id=t.id) AS chat_count "
    "FROM tags t"
)


# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------

def _category_dict(row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "sort_order": int(row["sort_order"]),
        "chat_count": int(row["chat_count"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _tag_dict(row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "chat_count": int(row["chat_count"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_categories(con: sqlite3.Connection) -> list[dict]:
    """列出全部分类（含空分类），按 sort_order、名称（NOCASE）排序。"""
    rows = con.execute(_CATEGORY_SELECT + " ORDER BY c.sort_order, c.name COLLATE NOCASE, c.id").fetchall()
    return [_category_dict(row) for row in rows]


def list_tags(con: sqlite3.Connection) -> list[dict]:
    """列出全部标签（含未使用标签），按名称（NOCASE）排序。"""
    rows = con.execute(_TAG_SELECT + " ORDER BY t.name COLLATE NOCASE, t.id").fetchall()
    return [_tag_dict(row) for row in rows]


def _category_by_id(con: sqlite3.Connection, category_id: int) -> dict | None:
    row = con.execute(_CATEGORY_SELECT + " WHERE c.id=?", (int(category_id),)).fetchone()
    return _category_dict(row) if row is not None else None


def _tag_by_id(con: sqlite3.Connection, tag_id: int) -> dict | None:
    row = con.execute(_TAG_SELECT + " WHERE t.id=?", (int(tag_id),)).fetchone()
    return _tag_dict(row) if row is not None else None


def _category_by_name(con: sqlite3.Connection, name: str) -> dict | None:
    # 先走 DB COLLATE NOCASE；SQLite 的 NOCASE 只折叠 ASCII，再用 Python casefold 扫一遍。
    row = con.execute(_CATEGORY_SELECT + " WHERE c.name=? COLLATE NOCASE", (name,)).fetchone()
    if row is not None:
        return _category_dict(row)
    folded = name.casefold()
    for row in con.execute(_CATEGORY_SELECT):
        if str(row["name"]).casefold() == folded:
            return _category_dict(row)
    return None


def _tag_by_name(con: sqlite3.Connection, name: str) -> dict | None:
    row = con.execute(_TAG_SELECT + " WHERE t.name=? COLLATE NOCASE", (name,)).fetchone()
    if row is not None:
        return _tag_dict(row)
    folded = name.casefold()
    for row in con.execute(_TAG_SELECT):
        if str(row["name"]).casefold() == folded:
            return _tag_dict(row)
    return None


def category_by_name_or_id(con: sqlite3.Connection, selector) -> dict | None:
    """按分类 ID（整数或数字字符串）或名称（casefold 不区分大小写）查找；找不到返回 None。"""
    if selector is None or isinstance(selector, bool):
        return None
    if isinstance(selector, int):
        return _category_by_id(con, selector)
    text = str(selector).strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]+", text):
        found = _category_by_id(con, int(text))
        if found is not None:
            return found
    return _category_by_name(con, text)


def tag_by_name_or_id(con: sqlite3.Connection, selector) -> dict | None:
    """按标签 ID（整数或数字字符串）或名称（casefold 不区分大小写）查找；找不到返回 None。"""
    if selector is None or isinstance(selector, bool):
        return None
    if isinstance(selector, int):
        return _tag_by_id(con, selector)
    text = str(selector).strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]+", text):
        found = _tag_by_id(con, int(text))
        if found is not None:
            return found
    return _tag_by_name(con, text)


def _chat_tags(con: sqlite3.Connection, chat_row_id: int) -> list[dict]:
    rows = con.execute(
        "SELECT t.id,t.name FROM chat_tags ct JOIN tags t ON t.id=ct.tag_id "
        "WHERE ct.chat_id=? ORDER BY t.name COLLATE NOCASE, t.id",
        (int(chat_row_id),),
    ).fetchall()
    return [{"id": int(row["id"]), "name": row["name"]} for row in rows]


def chat_taxonomy_map(con: sqlite3.Connection) -> dict[int, dict]:
    """返回全部会话的分类/标签；没有分类或标签的会话也有一项空值。"""
    result: dict[int, dict] = {
        int(row["id"]): {"category": None, "tags": []}
        for row in con.execute("SELECT id FROM chats ORDER BY id")
    }
    for row in con.execute(
        "SELECT cc.chat_id,c.id AS category_id,c.name AS category_name "
        "FROM chat_categories cc JOIN categories c ON c.id=cc.category_id ORDER BY cc.chat_id"
    ):
        entry = result.get(int(row["chat_id"]))
        if entry is not None:
            entry["category"] = {"id": int(row["category_id"]), "name": row["category_name"]}
    for row in con.execute(
        "SELECT ct.chat_id,t.id AS tag_id,t.name AS tag_name "
        "FROM chat_tags ct JOIN tags t ON t.id=ct.tag_id ORDER BY t.name COLLATE NOCASE, t.id"
    ):
        entry = result.get(int(row["chat_id"]))
        if entry is not None:
            entry["tags"].append({"id": int(row["tag_id"]), "name": row["tag_name"]})
    return result


def chat_taxonomy(con: sqlite3.Connection, chat_id: int) -> dict:
    """返回单个会话的分类/标签；会话不存在时抛 taxonomy/chat_not_found。"""
    if isinstance(chat_id, bool):
        raise ArchiveError("taxonomy", "invalid_arguments", "会话 ID 必须是整数", "使用 status 查看会话 ID")
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        raise ArchiveError("taxonomy", "invalid_arguments", "会话 ID 必须是整数", "使用 status 查看会话 ID") from None
    if con.execute("SELECT 1 FROM chats WHERE id=?", (cid,)).fetchone() is None:
        raise ArchiveError("taxonomy", "chat_not_found", "找不到这个会话", "使用 status 查看已有会话")
    row = con.execute(
        "SELECT c.id AS category_id,c.name AS category_name FROM chat_categories cc "
        "JOIN categories c ON c.id=cc.category_id WHERE cc.chat_id=?",
        (cid,),
    ).fetchone()
    category = {"id": int(row["category_id"]), "name": row["category_name"]} if row is not None else None
    return {"category": category, "tags": _chat_tags(con, cid)}


def chat_ids_for_filters(con: sqlite3.Connection, category=None, tag=None) -> list[int] | None:
    """按分类/标签筛选会话，返回 chats.id 列表（升序）。

    category：None/""/"all" 不筛；"uncategorized"/"未分类"/"none" 筛未分类；
    其余按分类 ID（数字字符串或整数）或名称（casefold）解析。
    tag：None/"" 不筛；其余按标签 ID 或名称（casefold）解析。
    没有任何有效筛选时返回 None；无匹配返回 []；分类与标签同时存在时取交集。
    """
    category_mode: int | str | None = None
    if category is not None and not isinstance(category, bool):
        text = category.strip() if isinstance(category, str) else str(category).strip()
        if text and text.casefold() != "all":
            if text.casefold() in {"uncategorized", "未分类", "none"}:
                category_mode = "uncategorized"
            else:
                found = category_by_name_or_id(con, category)
                if found is None:
                    raise ArchiveError("taxonomy", "category_not_found", "找不到这个分类",
                                       "使用 category list 查看已有分类")
                category_mode = int(found["id"])

    tag_id: int | None = None
    if tag is not None and not isinstance(tag, bool):
        text = tag.strip() if isinstance(tag, str) else str(tag).strip()
        if text:
            found = tag_by_name_or_id(con, tag)
            if found is None:
                raise ArchiveError("taxonomy", "tag_not_found", "找不到这个标签",
                                   "使用 tag list 查看已有标签")
            tag_id = int(found["id"])

    if category_mode is None and tag_id is None:
        return None

    sql = "SELECT c.id FROM chats c"
    conditions: list[str] = []
    params: list = []
    if category_mode == "uncategorized":
        conditions.append("NOT EXISTS (SELECT 1 FROM chat_categories cc WHERE cc.chat_id=c.id)")
    elif isinstance(category_mode, int):
        sql += " JOIN chat_categories cc ON cc.chat_id=c.id"
        conditions.append("cc.category_id=?")
        params.append(category_mode)
    if tag_id is not None:
        conditions.append("EXISTS (SELECT 1 FROM chat_tags ct WHERE ct.chat_id=c.id AND ct.tag_id=?)")
        params.append(tag_id)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY c.id"
    return [int(row[0]) for row in con.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# 名称、解析与错误
# ---------------------------------------------------------------------------

def _label(kind: str) -> str:
    return "分类" if kind == "category" else "标签"


def _list_hint(kind: str) -> str:
    return "使用 category list 查看已有分类" if kind == "category" else "使用 tag list 查看已有标签"


def _duplicate_error(kind: str) -> ArchiveError:
    return ArchiveError("taxonomy", "duplicate_name", f"已存在同名{_label(kind)}", _list_hint(kind))


def _is_unique_error(exc: sqlite3.IntegrityError) -> bool:
    return "UNIQUE" in str(exc).upper()


def _selector_text(selector) -> str:
    if selector is None or isinstance(selector, bool):
        return ""
    if isinstance(selector, int):
        return str(selector)
    return str(selector).strip()


def _clean_name(value, kind: str) -> str:
    label = _label(kind)
    if value is None:
        raise ArchiveError("taxonomy", "invalid_name", f"{label}名称不能为空", f"名称需为 1–{MAX_NAME_LENGTH} 个字符")
    name = str(value).strip()
    if not name:
        raise ArchiveError("taxonomy", "invalid_name", f"{label}名称不能为空", f"名称需为 1–{MAX_NAME_LENGTH} 个字符")
    if len(name) > MAX_NAME_LENGTH:
        raise ArchiveError("taxonomy", "invalid_name", f"{label}名称不能超过 {MAX_NAME_LENGTH} 个字符", "请缩短名称")
    if any(unicodedata.category(ch).startswith("C") for ch in name):
        raise ArchiveError("taxonomy", "invalid_name", f"{label}名称不能包含控制字符",
                           "请去掉换行、制表符或不可见字符")
    return name


def _ensure_unique_name(con: sqlite3.Connection, table: str, name: str, kind: str,
                        *, exclude_id: int | None = None) -> None:
    """Python casefold 扫描为主，DB COLLATE NOCASE 查询为双保险。table 仅取内部常量。"""
    folded = name.casefold()
    for row in con.execute(f"SELECT id,name FROM {table}"):
        if exclude_id is not None and int(row["id"]) == int(exclude_id):
            continue
        if str(row["name"]).casefold() == folded:
            raise _duplicate_error(kind)
    row = con.execute(f"SELECT id FROM {table} WHERE name=? COLLATE NOCASE", (name,)).fetchone()
    if row is not None and (exclude_id is None or int(row["id"]) != int(exclude_id)):
        raise _duplicate_error(kind)


def _require_category(con: sqlite3.Connection, selector) -> dict:
    if not _selector_text(selector):
        raise ArchiveError("taxonomy", "invalid_arguments", "请指定分类", "使用分类名称或 ID")
    found = category_by_name_or_id(con, selector)
    if found is None:
        raise ArchiveError("taxonomy", "category_not_found", "找不到这个分类", "使用 category list 查看已有分类")
    return found


def _require_tag(con: sqlite3.Connection, selector) -> dict:
    if not _selector_text(selector):
        raise ArchiveError("taxonomy", "invalid_arguments", "请指定标签", "使用标签名称或 ID")
    found = tag_by_name_or_id(con, selector)
    if found is None:
        raise ArchiveError("taxonomy", "tag_not_found", "找不到这个标签", "使用 tag list 查看已有标签")
    return found


def _resolve_chat(con: sqlite3.Connection, args):
    selector = getattr(args, "chat", None)
    if selector is None:
        selector = ""
    elif not isinstance(selector, str):
        selector = str(selector)
    return state.resolve_chat(con, selector)


# ---------------------------------------------------------------------------
# 写命令：参数解析与计划（apply=False）/ 执行（apply=True）
# ---------------------------------------------------------------------------

def _sort_order(con: sqlite3.Connection, raw) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        row = con.execute("SELECT COALESCE(MAX(sort_order),0) FROM categories").fetchone()
        return int(row[0]) + 1
    if isinstance(raw, bool):
        raise ArchiveError("taxonomy", "invalid_arguments", "排序值必须是整数", "使用 --sort-order 传入整数")
    if isinstance(raw, float) and not raw.is_integer():
        raise ArchiveError("taxonomy", "invalid_arguments", "排序值必须是整数", "使用 --sort-order 传入整数")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ArchiveError("taxonomy", "invalid_arguments", "排序值必须是整数", "使用 --sort-order 传入整数") from None


def _category_create(con, args, now, *, apply):
    name = _clean_name(getattr(args, "name", None), "category")
    _ensure_unique_name(con, "categories", name, "category")
    sort_order = _sort_order(con, getattr(args, "sort_order", None))
    if not apply:
        return {"changed": True, "name": name, "sort_order": sort_order}
    try:
        cur = con.execute(
            "INSERT INTO categories (name,sort_order,created_at,updated_at) VALUES (?,?,?,?)",
            (name, sort_order, now, now),
        )
    except sqlite3.IntegrityError as exc:
        if _is_unique_error(exc):
            raise _duplicate_error("category") from None
        raise
    return {"changed": True, "name": name, "sort_order": sort_order,
            "category": _category_by_id(con, cur.lastrowid)}


def _category_set(con, args, now, *, apply):
    chat = _resolve_chat(con, args)
    category = _require_category(con, getattr(args, "category", None))
    current = con.execute("SELECT category_id FROM chat_categories WHERE chat_id=?", (chat["id"],)).fetchone()
    changed = current is None or int(current["category_id"]) != int(category["id"])
    if apply and changed:
        if current is None:
            con.execute("INSERT INTO chat_categories (chat_id,category_id,assigned_at) VALUES (?,?,?)",
                        (chat["id"], category["id"], now))
        else:
            con.execute("UPDATE chat_categories SET category_id=?,assigned_at=? WHERE chat_id=?",
                        (category["id"], now, chat["id"]))
    if apply:
        category = _category_by_id(con, category["id"]) or category
    return {"changed": changed, "chat": chat, "chat_row_id": chat["id"], "category": category}


def _category_clear(con, args, now, *, apply):
    chat = _resolve_chat(con, args)
    current = con.execute("SELECT category_id FROM chat_categories WHERE chat_id=?", (chat["id"],)).fetchone()
    changed = current is not None
    if apply and changed:
        con.execute("DELETE FROM chat_categories WHERE chat_id=?", (chat["id"],))
    return {"changed": changed, "chat": chat, "chat_row_id": chat["id"], "category": None}


def _category_rename(con, args, now, *, apply):
    old = _require_category(con, getattr(args, "old", None))
    new_name = _clean_name(getattr(args, "new", None), "category")
    if new_name.casefold() == str(old["name"]).casefold():
        changed = new_name != old["name"]
    else:
        _ensure_unique_name(con, "categories", new_name, "category", exclude_id=old["id"])
        changed = True
    if apply and changed:
        try:
            con.execute("UPDATE categories SET name=?,updated_at=? WHERE id=?", (new_name, now, old["id"]))
        except sqlite3.IntegrityError as exc:
            if _is_unique_error(exc):
                raise _duplicate_error("category") from None
            raise
    category = _category_by_id(con, old["id"]) if apply else old
    return {"changed": changed, "target": old, "category": category,
            "previous_name": old["name"], "new_name": new_name}


def _category_delete(con, args, now, *, apply):
    category = _require_category(con, getattr(args, "name", None))
    affected = con.execute("SELECT COUNT(*) FROM chat_categories WHERE category_id=?",
                           (category["id"],)).fetchone()[0]
    if apply:
        con.execute("DELETE FROM chat_categories WHERE category_id=?", (category["id"],))
        con.execute("DELETE FROM categories WHERE id=?", (category["id"],))
    return {"changed": True, "target": category, "deleted_category": category,
            "affected_chat_count": int(affected)}


def _tag_create(con, args, now, *, apply):
    name = _clean_name(getattr(args, "name", None), "tag")
    _ensure_unique_name(con, "tags", name, "tag")
    if not apply:
        return {"changed": True, "name": name}
    try:
        cur = con.execute("INSERT INTO tags (name,created_at,updated_at) VALUES (?,?,?)", (name, now, now))
    except sqlite3.IntegrityError as exc:
        if _is_unique_error(exc):
            raise _duplicate_error("tag") from None
        raise
    return {"changed": True, "name": name, "tag": _tag_by_id(con, cur.lastrowid)}


def _tag_attach(con, args, now, *, apply):
    chat = _resolve_chat(con, args)
    tag = _require_tag(con, getattr(args, "tag", None))
    exists = con.execute("SELECT 1 FROM chat_tags WHERE chat_id=? AND tag_id=?",
                         (chat["id"], tag["id"])).fetchone() is not None
    changed = not exists
    if apply and changed:
        con.execute("INSERT INTO chat_tags (chat_id,tag_id,created_at) VALUES (?,?,?)",
                    (chat["id"], tag["id"], now))
    if apply:
        tag = _tag_by_id(con, tag["id"]) or tag
    return {"changed": changed, "chat": chat, "chat_row_id": chat["id"], "tag": tag}


def _tag_detach(con, args, now, *, apply):
    chat = _resolve_chat(con, args)
    tag = _require_tag(con, getattr(args, "tag", None))
    exists = con.execute("SELECT 1 FROM chat_tags WHERE chat_id=? AND tag_id=?",
                         (chat["id"], tag["id"])).fetchone() is not None
    changed = exists
    if apply and changed:
        con.execute("DELETE FROM chat_tags WHERE chat_id=? AND tag_id=?", (chat["id"], tag["id"]))
    if apply:
        tag = _tag_by_id(con, tag["id"]) or tag
    return {"changed": changed, "chat": chat, "chat_row_id": chat["id"], "tag": tag}


def _tag_delete(con, args, now, *, apply):
    tag = _require_tag(con, getattr(args, "name", None))
    affected = con.execute("SELECT COUNT(*) FROM chat_tags WHERE tag_id=?", (tag["id"],)).fetchone()[0]
    if apply:
        con.execute("DELETE FROM chat_tags WHERE tag_id=?", (tag["id"],))
        con.execute("DELETE FROM tags WHERE id=?", (tag["id"],))
    return {"changed": True, "target": tag, "deleted_tag": tag, "affected_chat_count": int(affected)}


def _dispatch(con, kind: str, action: str, args, now: str, *, apply: bool) -> dict:
    if kind == "category":
        handlers = {
            "create": _category_create,
            "set": _category_set,
            "clear": _category_clear,
            "rename": _category_rename,
            "delete": _category_delete,
        }
    else:
        handlers = {
            "create": _tag_create,
            "attach": _tag_attach,
            "detach": _tag_detach,
            "delete": _tag_delete,
        }
    handler = handlers.get(action)
    if handler is None:
        raise ArchiveError("taxonomy", "invalid_action", f"不支持的{_label(kind)}操作",
                           "可用操作：" + "/".join(CATEGORY_ACTIONS if kind == "category" else TAG_ACTIONS))
    return handler(con, args, now, apply=apply)


# ---------------------------------------------------------------------------
# 写路径：锁、恢复点、事务、审计
# ---------------------------------------------------------------------------

def _begin(con: sqlite3.Connection) -> None:
    con.commit()
    con.execute("BEGIN IMMEDIATE")


def _bump_revision(con: sqlite3.Connection, now: str) -> None:
    con.execute("UPDATE library SET revision=revision+1,updated_at=? WHERE id=1", (now,))


def _insert_run(con, operation: str, chat_id, now: str, recovery_id: str, counts: dict, *,
                status: str = "committed", stage: str = "", error_code: str = "",
                message: str = "") -> str:
    run_id = "run_" + uuid.uuid4().hex[:12]
    con.execute(
        "INSERT INTO runs (run_id,operation,chat_id,started_at,finished_at,status,stage,error_code,"
        "range_start,range_end,counts,recovery_id,page_status,message) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, operation, chat_id, now, now, status, stage, error_code, None, None,
         json.dumps(counts, ensure_ascii=False, separators=(",", ":")), recovery_id, "", message),
    )
    return run_id


def _record_failed_run(con, operation: str, chat_id, now: str, error: Exception) -> None:
    """尽量写入一条 failed run；审计失败不得掩盖原始异常。"""
    try:
        con.rollback()
    except sqlite3.Error:
        pass
    try:
        _insert_run(
            con, operation, chat_id, now, "", {"changed": 0}, status="failed",
            stage=getattr(error, "stage", "taxonomy") or "taxonomy",
            error_code=getattr(error, "error_code", "taxonomy_failed") or "taxonomy_failed",
            message=str(error)[:300],
        )
        con.commit()
    except sqlite3.Error:
        try:
            con.rollback()
        except sqlite3.Error:
            pass


def _confirm_delete(kind: str, name: str) -> None:
    """删除确认：--yes 直接通过；交互终端询问 y/yes；否则 confirmation_required（退出码 2）。"""
    label = _label(kind)
    stdin = getattr(sys, "stdin", None)
    try:
        interactive = bool(stdin is not None and stdin.isatty())
    except (AttributeError, OSError, ValueError):
        interactive = False
    if not interactive:
        raise ArchiveError("taxonomy", "confirmation_required", f"删除{label}需要确认",
                           "确认后使用 --yes，或在交互终端输入 y", exit_code=2)
    prompt = f"确认删除{label}「{name}」？只解除关联，不删除聊天或图片 [y/N]: "
    try:
        sys.stderr.write(prompt)
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass
    try:
        answer = stdin.readline()
    except (EOFError, OSError, ValueError):
        answer = ""
    if not isinstance(answer, str) or answer.strip().casefold() not in {"y", "yes"}:
        raise ArchiveError("taxonomy", "confirmation_required", f"已取消删除{label}",
                           "确认后使用 --yes，或在交互终端输入 y", exit_code=2)


def _action(args, kind: str) -> str:
    raw = getattr(args, "action", None)
    action = str(raw).strip().lower() if raw is not None else ""
    allowed = CATEGORY_ACTIONS if kind == "category" else TAG_ACTIONS
    if action not in allowed:
        raise ArchiveError("taxonomy", "invalid_action", f"不支持的{_label(kind)}操作",
                           "可用操作：" + "/".join(allowed))
    return action


def _context(args):
    root = Path(args.root).expanduser() if getattr(args, "root", None) else schema.DEFAULT_LIBRARIES
    lib_dir, info = schema.resolve_library(root, getattr(args, "library", None))
    con = schema.open_library(lib_dir)
    return lib_dir, info, con


def _require_current_format(con: sqlite3.Connection) -> None:
    info = schema.library_info(con)
    if int(info["format_version"]) != schema.FORMAT_VERSION:
        raise ArchiveError("migration", "migration_required", "资料库格式版本较旧，需要先迁移",
                           "先运行 archive.py migrate")


def _audit_chat_id(con: sqlite3.Connection, action: str, args) -> int | None:
    """失败审计用：尽量解析会话内部 ID；解析失败不在这里报错。"""
    if action not in {"set", "clear", "attach", "detach"}:
        return None
    try:
        return int(_resolve_chat(con, args)["id"])
    except Exception:
        return None


def _run_counts(action: str, outcome: dict, changed: bool) -> dict:
    counts = {"changed": 1 if changed else 0}
    if action == "delete":
        counts["affected_chat_count"] = int(outcome.get("affected_chat_count", 0))
    return counts


def _result(con, kind: str, action: str, info: dict, outcome: dict, changed: bool,
            recovery_id: str, run_id: str, counts: dict) -> dict:
    result = {
        "status": "ok",
        "operation": kind,
        "action": action,
        "library_id": info["library_id"],
        "write_status": "committed" if changed else "unchanged",
        "recovery_id": recovery_id,
        "run_id": run_id,
        "counts": counts,
    }
    if kind == "category":
        if action == "create":
            result["category"] = outcome["category"]
        elif action == "set":
            result["chat_id"] = outcome["chat"]["chat_id"]
            result["chat"] = outcome["chat"]["name"]
            result["category"] = outcome["category"]
        elif action == "clear":
            result["chat_id"] = outcome["chat"]["chat_id"]
            result["chat"] = outcome["chat"]["name"]
            result["category"] = None
        elif action == "rename":
            result["category"] = outcome["category"]
        elif action == "delete":
            result["deleted_category"] = outcome["deleted_category"]
            result["affected_chat_count"] = int(outcome["affected_chat_count"])
    else:
        if action == "create":
            result["tag"] = outcome["tag"]
        elif action in {"attach", "detach"}:
            result["chat_id"] = outcome["chat"]["chat_id"]
            result["chat"] = outcome["chat"]["name"]
            result["tag"] = outcome["tag"]
            result["tags"] = _chat_tags(con, outcome["chat"]["id"])
        elif action == "delete":
            result["deleted_tag"] = outcome["deleted_tag"]
            result["affected_chat_count"] = int(outcome["affected_chat_count"])
    return result


def _write_command(args, kind: str, action: str) -> dict:
    operation = f"{kind}-{action}"
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        with schema.LibraryLock(lib_dir):
            _require_current_format(con)
            now = now_iso()
            recovery_id = ""
            recovery_created = False
            committed = False
            chat_row_id = _audit_chat_id(con, action, args)
            try:
                plan = _dispatch(con, kind, action, args, now, apply=False)
                chat_row_id = plan.get("chat_row_id", chat_row_id)
                if action == "delete" and not bool(getattr(args, "yes", False)):
                    _confirm_delete(kind, plan["target"]["name"])
                if plan["changed"] and schema.has_data(con):
                    recovery_id = schema.create_recovery_point(con, lib_dir, operation)
                    recovery_created = True
                _begin(con)
                outcome = _dispatch(con, kind, action, args, now, apply=True)
                changed = bool(outcome["changed"])
                chat_row_id = outcome.get("chat_row_id", chat_row_id)
                counts = _run_counts(action, outcome, changed)
                if changed:
                    _bump_revision(con, now)
                run_id = _insert_run(con, operation, chat_row_id, now,
                                     recovery_id if changed else "", counts, status="committed")
                con.commit()
                committed = True
            except BaseException as exc:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
                if isinstance(exc, Exception):
                    _record_failed_run(con, operation, chat_row_id, now, exc)
                raise
            finally:
                # 未提交（含 KeyboardInterrupt/SystemExit）时清理本次恢复点，避免残留。
                if recovery_created and not committed:
                    try:
                        schema.delete_recovery_point(lib_dir, recovery_id)
                    except OSError:
                        pass
            if recovery_created:
                if changed:
                    try:
                        schema.prune_recovery_points(lib_dir, keep=RECOVERY_KEEP)
                    except OSError:
                        pass
                else:
                    try:
                        schema.delete_recovery_point(lib_dir, recovery_id)
                    except OSError:
                        pass
            return _result(con, kind, action, info, outcome, changed,
                           recovery_id if changed else "", run_id, counts)
    finally:
        con.close()


def _list_command(args, kind: str) -> dict:
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        result = {"status": "ok", "operation": kind, "action": "list", "library_id": info["library_id"]}
        if kind == "category":
            result["categories"] = list_categories(con)
        else:
            result["tags"] = list_tags(con)
        return result
    finally:
        con.close()


def cmd_category(args) -> dict:
    """分类命令入口：create/list/set/clear/rename/delete。"""
    action = _action(args, "category")
    if action == "list":
        return _list_command(args, "category")
    return _write_command(args, "category", action)


def cmd_tag(args) -> dict:
    """标签命令入口：create/list/attach/detach/delete。"""
    action = _action(args, "tag")
    if action == "list":
        return _list_command(args, "tag")
    return _write_command(args, "tag", action)


def migrate_connection(con: sqlite3.Connection, *, commit: bool = True) -> None:
    """迁移辅助：把旧格式连接升级到当前格式；恢复点、写锁与事务由调用方负责。"""
    schema.migrate_schema(con, commit=commit)


__all__ = [
    "CATEGORY_ACTIONS",
    "TAG_ACTIONS",
    "MAX_NAME_LENGTH",
    "list_categories",
    "list_tags",
    "chat_taxonomy_map",
    "chat_taxonomy",
    "chat_ids_for_filters",
    "category_by_name_or_id",
    "tag_by_name_or_id",
    "cmd_category",
    "cmd_tag",
    "migrate_connection",
]
