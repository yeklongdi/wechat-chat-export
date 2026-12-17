"""归档去重与冲突判定：只比较消息本身，不接触数据库或文件。

比较时忽略昵称、图片导出路径、导出序号等派生字段；同一服务端 ID 的正文、
已知发送方、引用或转发内容出现矛盾时返回 conflict，交给待核对区处理。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re

MISSING_REFERENCE = "引用来源未知"
MISSING_CONTENT = "[原消息内容缺失]"
TRANSIENT_KEYS = {"_image_md5", "chat_username", "image_export", "media_exported"}
MISSING_ROLE = {"", "unknown"}


def text(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def normalize_local_type(value) -> str:
    raw = text(value).strip()
    if raw.isdigit():
        try:
            return str(int(raw) & 0xFFFF)
        except (ValueError, OverflowError):
            return raw
    return raw


def valid_server_id(value) -> str | None:
    """有效正数服务端 ID 以字符串返回；其余一律视为没有可靠 ID。"""
    if value is None or isinstance(value, bool):
        return None
    raw = text(value).strip()
    if not raw or not raw.isdigit():
        return None
    try:
        if int(raw) <= 0:
            return None
    except (ValueError, OverflowError):
        return None
    return raw


def normalize_message(item: dict) -> dict:
    """深拷贝并规范阅读所需字段，不保留图片导出路径等派生信息。"""
    if not isinstance(item, dict):
        raise ValueError("消息应为对象")
    # 只复制需要改写的嵌套对象；普通标量/未知字段保持浅拷贝，避免逐条 deepcopy 的固定开销。
    out = {key: value for key, value in item.items()
           if key not in TRANSIENT_KEYS and not str(key).startswith("_")}
    ts = out.get("timestamp")
    if isinstance(ts, str) and ts.strip().isdigit():
        ts = int(ts.strip())
    if not isinstance(ts, int) or isinstance(ts, bool):
        raise ValueError("消息缺少有效时间戳")
    out["timestamp"] = ts
    out["sender"] = text(out.get("sender"))
    out["sender_username"] = text(out.get("sender_username"))
    out["sender_role"] = text(out.get("sender_role"))
    out["display_sender"] = text(out.get("display_sender")) or out["sender"]
    out["type"] = text(out.get("type"))
    out["local_type"] = text(out.get("local_type"))
    out["content"] = text(out.get("content"))
    out["time"] = text(out.get("time"))
    out["source_database"] = text(out.get("source_database"))
    out["server_id"] = text(out.get("server_id")).strip()
    if out["server_id"] and not out["server_id"].isdigit():
        raise ValueError("消息服务端 ID 应为数字字符串")
    if out["server_id"] and int(out["server_id"]) <= 0:
        out["server_id"] = ""
    if "local_id" in out and out["local_id"] is not None:
        out["local_id"] = text(out["local_id"])
    else:
        out["local_id"] = ""
    reference = out.get("reference")
    if reference is not None:
        if not isinstance(reference, dict):
            raise ValueError("引用字段应为对象")
        reference = dict(reference)
        for key in ("sender", "display_sender", "sender_username", "sender_role",
                    "source_status", "svrid", "type", "content"):
            reference[key] = text(reference.get(key))
        out["reference"] = reference
    forwarded = out.get("forwarded_messages")
    if forwarded is not None:
        if not isinstance(forwarded, list):
            raise ValueError("合并转发字段应为列表")
        cleaned = []
        for entry in forwarded:
            if not isinstance(entry, dict):
                raise ValueError("合并转发明细应为对象")
            entry = dict(entry)
            for key in ("sender", "display_sender", "sender_username", "type", "content", "time"):
                entry[key] = text(entry.get(key))
            entry["display_sender"] = entry["display_sender"] or entry["sender"]
            if isinstance(entry.get("reference"), dict):
                ref = dict(entry["reference"])
                for key in ("sender", "display_sender", "sender_username", "sender_role",
                            "source_status", "svrid", "type", "content"):
                    ref[key] = text(ref.get(key))
                entry["reference"] = ref
            cleaned.append(entry)
        out["forwarded_messages"] = cleaned
        out["forwarded_message_count"] = len(cleaned)
    card = out.get("app_message")
    if isinstance(card, dict):
        card = dict(card)
        card.pop("thumb_url", None)
        out["app_message"] = card
    return out


def _content_for_compare(item: dict) -> str:
    if text(item.get("type")) == "图片" or normalize_local_type(item.get("local_type")) == "3":
        return ""
    content = text(item.get("content"))
    return re.sub(r"\[图片\((?:原图|缩略图)\): [^\]]+\]", "[图片]", content)


content_for_compare = _content_for_compare


def _missing_ref_content(value) -> bool:
    raw = text(value)
    return raw in {"", MISSING_CONTENT}


def _reference_core(reference) -> dict | None:
    if not isinstance(reference, dict) or not reference:
        return None
    return {
        "sender_username": text(reference.get("sender_username")),
        "svrid": text(reference.get("svrid")),
        "type": text(reference.get("type")),
        "content": text(reference.get("content")),
    }


def _forward_core(entry: dict) -> dict:
    return {
        "timestamp": entry.get("timestamp"),
        "time": text(entry.get("time")),
        "sender": text(entry.get("sender")),
        "type": text(entry.get("type")),
        "content": _content_for_compare(entry),
        "reference": _reference_core(entry.get("reference")),
        "original_message_id": text(entry.get("original_message_id")),
        "record_datatype": text(entry.get("record_datatype")),
    }


CARD_KEYS = ("app_type", "kind", "label", "title", "description", "source", "url",
             "file_name", "file_size", "file_ext", "file_md5", "quoted_svrid", "quoted_type",
             "quoted_chatusr", "quoted_fromusr")


def _card_core(card) -> dict | None:
    if not isinstance(card, dict) or not card:
        return None
    return {key: card.get(key) for key in CARD_KEYS if card.get(key) not in (None, "")}


def message_core(item: dict) -> dict:
    """用于内容摘要的稳定投影；不含昵称、路径、来源分片等派生字段。"""
    return {
        "timestamp": item.get("timestamp"),
        "sender_username": text(item.get("sender_username")),
        "sender_role": text(item.get("sender_role")),
        "type": text(item.get("type")),
        "local_type": normalize_local_type(item.get("local_type")),
        "content": _content_for_compare(item),
        "reference": _reference_core(item.get("reference")),
        "forwarded": [_forward_core(entry) for entry in item.get("forwarded_messages") or []],
        "app_message": _card_core(item.get("app_message")),
    }


def content_hash(item: dict) -> str:
    # 普通文本消息占绝大多数；直接构造与 message_core 完全相同的投影，避免多层辅助调用。
    if (not item.get("reference") and not item.get("forwarded_messages")
            and not item.get("app_message")):
        type_ = text(item.get("type"))
        local_type = normalize_local_type(item.get("local_type"))
        content = text(item.get("content"))
        if type_ == "图片" or local_type == "3":
            content = ""
        elif "[图片(" in content:
            content = re.sub(r"\[图片\((?:原图|缩略图)\): [^\]]+\]", "[图片]", content)
        core = {
            "timestamp": item.get("timestamp"),
            "sender_username": text(item.get("sender_username")),
            "sender_role": text(item.get("sender_role")),
            "type": type_,
            "local_type": local_type,
            "content": content,
            "reference": None,
            "forwarded": [],
            "app_message": None,
        }
    else:
        core = message_core(item)
    raw = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compare_reference(existing, candidate) -> str:
    if not isinstance(existing, dict) or not existing:
        return "enrich" if isinstance(candidate, dict) and candidate else "same"
    if not isinstance(candidate, dict) or not candidate:
        return "same"
    for key in ("svrid", "type"):
        ev, cv = text(existing.get(key)), text(candidate.get(key))
        if ev and cv and ev != cv:
            return "conflict"
    ec, cc = text(existing.get("content")), text(candidate.get("content"))
    if not _missing_ref_content(ec) and not _missing_ref_content(cc) and ec != cc:
        return "conflict"
    eu, cu = text(existing.get("sender_username")), text(candidate.get("sender_username"))
    if eu and cu and eu != cu:
        return "conflict"
    if _missing_ref_content(ec) and not _missing_ref_content(cc):
        return "enrich"
    if not eu and cu:
        return "enrich"
    if text(existing.get("source_status")) in {"", "unknown", "displayname_only", "ambiguous_displayname"}:
        if text(candidate.get("source_status")) in {"resolved_by_svrid", "resolved_by_username"} and (
                cu or text(candidate.get("display_sender")) not in {"", MISSING_REFERENCE}):
            return "enrich"
    if text(existing.get("display_sender")) in {"", MISSING_REFERENCE} and text(candidate.get("display_sender")) not in {"", MISSING_REFERENCE}:
        return "enrich"
    if text(existing.get("sender")) in {"", MISSING_REFERENCE} and text(candidate.get("sender")) not in {"", MISSING_REFERENCE}:
        return "enrich"
    return "same"


def _compare_forward_entry(existing: dict, candidate: dict) -> str:
    if _forward_core(existing) == _forward_core(candidate):
        return "same"
    enrich = False
    for key in ("time", "sender", "type", "content"):
        ev = _content_for_compare(existing) if key == "content" else text(existing.get(key))
        cv = _content_for_compare(candidate) if key == "content" else text(candidate.get(key))
        if ev and cv and ev != cv:
            return "conflict"
        if cv and not ev:
            enrich = True
    et, ct = existing.get("timestamp"), candidate.get("timestamp")
    if et is not None and ct is not None and et != ct:
        return "conflict"
    if ct is not None and et is None:
        enrich = True
    ref = _compare_reference(existing.get("reference"), candidate.get("reference"))
    if ref == "conflict":
        return "conflict"
    if ref == "enrich":
        enrich = True
    eo, co = text(existing.get("original_message_id")), text(candidate.get("original_message_id"))
    if eo and co and eo != co:
        return "conflict"
    if co and not eo:
        enrich = True
    return "enrich" if enrich else "conflict"


def _compare_forward(existing, candidate) -> str:
    existing = existing if isinstance(existing, list) else []
    candidate = candidate if isinstance(candidate, list) else []
    if not existing:
        return "enrich" if candidate else "same"
    if not candidate:
        return "same"
    if len(existing) != len(candidate):
        return "conflict"
    result = "same"
    for left, right in zip(existing, candidate):
        if not isinstance(left, dict) or not isinstance(right, dict):
            return "conflict"
        item = _compare_forward_entry(left, right)
        if item == "conflict":
            return "conflict"
        if item == "enrich":
            result = "enrich"
    return result


def _compare_card(existing, candidate) -> str:
    left, right = _card_core(existing), _card_core(candidate)
    if left is None:
        return "enrich" if right else "same"
    if right is None:
        return "same"
    if left == right:
        return "same"
    enrich = False
    for key in set(left) | set(right):
        ev, cv = left.get(key), right.get(key)
        if ev in (None, "") and cv not in (None, ""):
            enrich = True
        elif ev not in (None, "") and cv in (None, ""):
            continue
        elif ev != cv:
            return "conflict"
    return "enrich" if enrich else "same"


def compare_messages(existing: dict, candidate: dict) -> tuple[str, object]:
    """返回 (same, None) / (enrich, 合并后的消息) / (conflict, 原因)。"""
    reasons: list[str] = []
    enrich = False

    et, ct = existing.get("timestamp"), candidate.get("timestamp")
    if isinstance(et, int) and isinstance(ct, int) and et != ct:
        reasons.append("timestamp")
    elif ct is not None and et is None:
        enrich = True

    for key in ("sender_username", "sender_role", "type", "local_type"):
        ev, cv = text(existing.get(key)), text(candidate.get(key))
        if key == "sender_role" and ev in MISSING_ROLE:
            ev = ""
        if key == "sender_role" and cv in MISSING_ROLE:
            cv = ""
        if ev and cv and ev != cv:
            reasons.append(key)
        elif cv and not ev:
            enrich = True

    ec, cc = _content_for_compare(existing), _content_for_compare(candidate)
    if ec and cc and ec != cc:
        reasons.append("content")
    elif cc and not ec:
        enrich = True

    ref = _compare_reference(existing.get("reference"), candidate.get("reference"))
    if ref == "conflict":
        reasons.append("reference")
    elif ref == "enrich":
        enrich = True

    fwd = _compare_forward(existing.get("forwarded_messages"), candidate.get("forwarded_messages"))
    if fwd == "conflict":
        reasons.append("forwarded")
    elif fwd == "enrich":
        enrich = True

    card = _compare_card(existing.get("app_message"), candidate.get("app_message"))
    if card == "conflict":
        reasons.append("app_message")
    elif card == "enrich":
        enrich = True

    for key in ("sender", "display_sender", "time", "source_database", "local_id", "server_id",
                "source_xml_sha256", "sender_local_id"):
        if not text(existing.get(key)) and text(candidate.get(key)):
            enrich = True

    if reasons:
        return "conflict", ",".join(dict.fromkeys(reasons))
    if enrich:
        return "enrich", merge_enrichment(existing, candidate)
    return "same", None


def _merge_reference(existing, candidate):
    if not isinstance(existing, dict) or not existing:
        return copy.deepcopy(candidate) if isinstance(candidate, dict) else existing
    if not isinstance(candidate, dict) or not candidate:
        return copy.deepcopy(existing)
    out = copy.deepcopy(existing)
    for key in ("sender", "display_sender", "sender_username", "sender_role", "source_status",
                "svrid", "type", "content"):
        ev, cv = out.get(key), candidate.get(key)
        if key == "content":
            if _missing_ref_content(ev) and not _missing_ref_content(cv):
                out[key] = cv
        elif key == "source_status":
            if text(ev) in {"", "unknown", "displayname_only", "ambiguous_displayname"} and text(cv) in {
                    "resolved_by_svrid", "resolved_by_username"}:
                out[key] = cv
        elif key in {"sender", "display_sender"}:
            if text(ev) in {"", MISSING_REFERENCE} and text(cv) not in {"", MISSING_REFERENCE}:
                out[key] = cv
        elif key == "sender_role":
            if text(ev) in MISSING_ROLE and text(cv) not in MISSING_ROLE:
                out[key] = cv
        elif not text(ev) and text(cv):
            out[key] = cv
    return out


def _merge_forward(existing, candidate):
    if not isinstance(existing, list) or not existing:
        return copy.deepcopy(candidate) if isinstance(candidate, list) else existing
    if not isinstance(candidate, list) or not candidate or len(existing) != len(candidate):
        return copy.deepcopy(existing)
    merged = []
    for left, right in zip(existing, candidate):
        out = copy.deepcopy(left)
        if not isinstance(right, dict):
            merged.append(out)
            continue
        for key in ("time", "sender", "display_sender", "type", "content", "timestamp",
                    "original_message_id", "record_datatype"):
            if key == "content":
                if not _content_for_compare(out) and _content_for_compare(right):
                    out[key] = right.get(key)
            elif out.get(key) in (None, "") and right.get(key) not in (None, ""):
                out[key] = copy.deepcopy(right.get(key))
        if right.get("reference") is not None:
            out["reference"] = _merge_reference(out.get("reference"), right.get("reference"))
        merged.append(out)
    return merged


def merge_enrichment(existing: dict, candidate: dict) -> dict:
    """只补全缺失信息，不覆盖已有正文、发送方和显示名。"""
    merged = copy.deepcopy(existing)
    for key in ("timestamp", "time", "sender", "display_sender", "sender_username", "sender_role",
                "type", "local_type", "content", "source_database", "local_id", "server_id",
                "source_xml_sha256", "sender_local_id", "forwarded_message_count"):
        ev, cv = merged.get(key), candidate.get(key)
        if key == "sender_role":
            if text(ev) in MISSING_ROLE and text(cv) not in MISSING_ROLE:
                merged[key] = cv
        elif key == "content":
            if not text(ev) and text(cv):
                merged[key] = cv
        elif ev in (None, "") and cv not in (None, ""):
            merged[key] = copy.deepcopy(cv)
    if candidate.get("reference") is not None:
        merged["reference"] = _merge_reference(merged.get("reference"), candidate.get("reference"))
    if candidate.get("forwarded_messages") is not None:
        merged["forwarded_messages"] = _merge_forward(merged.get("forwarded_messages"), candidate.get("forwarded_messages"))
        merged["forwarded_message_count"] = len(merged["forwarded_messages"])
    if candidate.get("app_message") is not None:
        if not isinstance(merged.get("app_message"), dict) or not merged.get("app_message"):
            merged["app_message"] = copy.deepcopy(candidate["app_message"])
        else:
            card = merged["app_message"]
            for key, value in candidate["app_message"].items():
                if card.get(key) in (None, "") and value not in (None, ""):
                    card[key] = copy.deepcopy(value)
    return merged
