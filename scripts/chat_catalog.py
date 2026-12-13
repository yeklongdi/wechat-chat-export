"""会话检索只读取名称、表名、条数和时间。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
import sqlite3

FILEHELPER = "filehelper"
SHANGHAI = timezone(timedelta(hours=8))
NAME_FIELDS = ("remark", "nick_name", "alias")


def message_table(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def display_name(username: str, contacts: dict[str, dict]) -> str:
    if username == FILEHELPER:
        return "文件传输助手"
    contact = contacts.get(username, {})
    return next((contact[key] for key in NAME_FIELDS if contact.get(key)), username)


def _columns(con, table):
    # 表名和列名均来自模块内的固定清单。
    return {row[1].lower() for row in con.execute(f'PRAGMA table_info("{table}")')}


def read_contacts(con: sqlite3.Connection) -> dict[str, dict]:
    contacts = {}
    for table in ("contact", "stranger", "chat_room"):
        columns = _columns(con, table)
        if "username" not in columns:
            if table == "contact":
                raise ValueError("联系人库缺少 contact 表或 username 字段")
            continue
        fields = [] if table == "chat_room" else [key for key in NAME_FIELDS if key in columns]
        for raw in con.execute(f'SELECT {",".join(["username", *fields])} FROM "{table}"'):
            username = str(raw[0] or "").strip()
            if not username:
                continue
            contact = contacts.setdefault(username, {})
            names = {key: str(value or "").strip() for key, value in zip(fields, raw[1:])}
            if any(names.values()):
                if not contact:
                    contact.update(names, name_source=table)
                else:
                    contact.setdefault("extra_aliases", []).extend(filter(None, names.values()))
    return contacts


def seconds(value) -> int:
    try:
        ts = int(value or 0)
    except (ValueError, OverflowError, TypeError):
        return 0
    if ts > 100_000_000_000:
        ts //= 1000
    return ts if 0 < ts <= 100_000_000_000 else 0


def read_session_metadata(con: sqlite3.Connection) -> dict[str, dict]:
    sessions = {}
    for table, field in (("SessionTable", "last_timestamp"),
                         ("SessionNoContactInfoTable", "session_title"),
                         ("SessionDeleteTable", None), ("Name2Id", None)):
        columns = _columns(con, table)
        user = "username" if "username" in columns else "user_name"
        if user not in columns:
            continue
        for name, value in con.execute(f'SELECT {user},{field if field in columns else "NULL"} FROM "{table}"'):
            username = str(name or "").strip()
            if not username:
                continue
            meta = sessions.setdefault(username, {})
            if field == "last_timestamp":
                meta[field] = max(meta.get(field, 0), seconds(value))
            elif field == "session_title" and value:
                meta[field] = str(value).strip()
    return sessions


def message_tables(con: sqlite3.Connection) -> set[str]:
    return {row[0].lower() for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if re.fullmatch(r"Msg_[0-9a-f]{32}", row[0], re.IGNORECASE)}


def shard_usernames(con: sqlite3.Connection) -> set[str]:
    if "user_name" not in _columns(con, "Name2Id"):
        return set()
    return {str(row[0]) for row in con.execute('SELECT user_name FROM Name2Id') if row[0]}


def accumulate_stats(con, tables, stats):
    for table in tables:
        if not re.fullmatch(r"msg_[0-9a-f]{32}", table):
            raise ValueError("无效的消息表名")
        count, latest = con.execute(f'SELECT COUNT(*), MAX(create_time) FROM "{table}"').fetchone()
        previous, last = stats.get(table, (0, 0))
        stats[table] = previous + count, max(last, seconds(latest))


class Catalog(list):
    """无表联系人只用于诊断，不混入可导出的列表。"""

    def __init__(self):
        super().__init__()
        self.without_table = set()


def _sorted(chats):
    ordered = sorted(chats, key=lambda c: (c["name"].casefold(), c["username"]))
    return sorted(ordered, key=lambda c: c.get("last_message_time", ""), reverse=True)


def build_catalog(contacts: dict[str, dict], usernames: set[str], tables: set[str],
                  sessions=None, stats=None) -> Catalog:
    sessions = sessions or {}
    catalog = Catalog()
    for username in set(contacts) | usernames | set(sessions) | {FILEHELPER}:
        contact = contacts.get(username, {})
        session = sessions.get(username, {})
        group = username.endswith("@chatroom")
        names = [contact[k] for k in NAME_FIELDS if contact.get(k)]
        title = session.get("session_title", "")
        aliases = [username, *names, *contact.get("extra_aliases", [])]
        if title:
            aliases.append(title)
        table = message_table(username).lower()
        if table not in tables:
            if username in contacts or username in sessions:
                catalog.without_table.update(value.casefold() for value in aliases)
            continue
        if names:
            name, source = names[0], contact.get("name_source", "contact")
        elif title:
            name, source = title, "session"
        else:
            name, source = ("群聊" if group else username), "fallback_id"
        if username == FILEHELPER:
            name = "文件传输助手"
        count, last = (stats or {}).get(table, (0, 0))
        if count and not last:
            last = session.get("last_timestamp", 0)
        catalog.append({
            "name": name, "username": username, "type": "group" if group else "private",
            "aliases": list(dict.fromkeys([*aliases, name])), "name_source": source,
            "message_count": count,
            "last_message_time": datetime.fromtimestamp(last, SHANGHAI).isoformat() if last else "",
        })
    catalog[:] = _sorted(catalog)
    return catalog


def public_chat(chat: dict) -> dict:
    return {"name": chat["name"], "username": chat["username"], "type": chat["type"],
            "message_count": chat.get("message_count", 0), "last_message_time": chat.get("last_message_time", ""),
            "name_source": chat.get("name_source", "fallback_id")}


def search_chats(catalog: list[dict], keyword: str) -> list[dict]:
    query = keyword.casefold().strip()
    return _sorted(chat for chat in catalog if any(query in value.casefold()
                   for value in [chat["username"], chat["name"], *chat["aliases"]]))


class ChatSelectionError(ValueError):
    def __init__(self, selector: str, candidates: list[dict], reason=None):
        if not reason:
            reason = ("匹配到多个会话" if len(candidates) > 1 else
                      "请从候选中确认会话 ID" if candidates else "未找到该会话")
        super().__init__(f"{reason}：{selector}。请使用 --list-chats 搜索，再用 --chat 传入准确会话 ID")
        self.selector = selector
        self.candidates = [public_chat(chat) for chat in _sorted(candidates)]


def resolve_chats(catalog: list[dict], selectors: list[str]) -> list[dict]:
    selected = {}
    for selector in selectors:
        matches = [chat for chat in catalog if chat["username"] == selector]
        if not matches:
            query = selector.casefold().strip()
            matches = [chat for chat in catalog if query and query in
                       {value.casefold() for value in [chat["name"], *chat["aliases"]]}]
            if not matches and query in getattr(catalog, "without_table", ()):
                raise ChatSelectionError(selector, [], "联系人或会话存在，但本机无聊天记录表")
            if len(matches) != 1 or query == "群聊":
                raise ChatSelectionError(selector, matches or search_chats(catalog, selector))
        selected[matches[0]["username"]] = matches[0]
    return list(selected.values())
