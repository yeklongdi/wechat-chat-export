"""新导出和旧 JSON 离线阅读共用的结构化消息摘要。仅用标准库。"""
import html
import re
import xml.etree.ElementTree as ET

LABELS = {"50": "通话记录", "42": "名片", "48": "位置", "10000": "系统消息", "10002": "撤回"}
TYPES = {label: code for code, label in LABELS.items()}
TYPES.update({"文字": "1", "文本": "1", "通话": "50", "语音通话": "50", "视频通话": "50"})
TAG = re.compile(r"<(?:[a-zA-Z_][\w:.-]*\b|[!?])")


def clean(value):
    value = (value or "").strip()
    return "" if TAG.search(value) else value


def readable(content: str, code: str = "", label: str = "") -> str:
    """只展示协议明确给出的文字，不从房间编号推断通话类型或时长。"""
    if code.isdecimal() and len(code) < 24:
        code = str(int(code) & 0xffff)
    code = code or TYPES.get(label, "")
    if code == "1":
        return content
    text = content.strip("\ufeff\x00 \t\r\n")
    if text.startswith("&lt;"):
        text = html.unescape(text)
    text = re.sub(r"^[^\s<>:]{1,128}:\s*\n\s*", "", text)
    text = re.sub(r"^<\?xml.*?\?>\s*", "", text, count=1, flags=re.S)
    if not TAG.match(text):
        return content or ("[通话记录]" if code == "50" else "")
    if not code and not label and not re.match(r"<(?:voipmsg|VoIPBubbleMsg|msg|sysmsg|location)\b", text, re.I):
        return content
    if re.match(r"<(?:voipmsg|VoIPBubbleMsg)\b", text, re.I):
        code = "50"
    fallback = f"[{LABELS.get(code, '其他消息')}]"
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        return fallback
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError, LookupError):
        return fallback
    bubble = root if root.tag == "VoIPBubbleMsg" else root.find(".//VoIPBubbleMsg")
    if bubble is not None or code == "50" or root.tag == "voipmsg":
        node = bubble if bubble is not None else root
        status = clean(node.findtext("msg"))
        return f"[通话] {status}" if status else "[通话记录]"
    location = root if root.tag == "location" else root.find(".//location")
    if code == "48" or location is not None:
        node = location if location is not None else root
        parts = [clean(node.get(key)) for key in ("poiname", "label")]
        return " ".join(["[位置]", *dict.fromkeys(filter(None, parts))])
    if code == "42" or (root.tag == "msg" and root.get("nickname")):
        return ("[名片] " + clean(root.get("nickname"))).rstrip()
    if root.tag == "sysmsg" or code in {"10000", "10002"}:
        for tag in ("replacemsg", "template", "content", "title"):
            value = clean(root.findtext(".//" + tag))
            if value:
                return value
        return "[系统消息]"
    return fallback
