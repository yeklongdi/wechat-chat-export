"""归档去重比较的纯函数测试：昵称、图片路径等派生字段不产生冲突。"""
import archive_compare as compare


def base(**extra):
    item = {
        "timestamp": 1700000000, "sender": "小林", "display_sender": "小林",
        "sender_username": "wxid_a", "sender_role": "contact", "type": "文本",
        "local_type": "1", "content": "你好", "server_id": "1001", "local_id": "1",
        "source_database": "message_0.db", "time": "2023-11-15T06:13:20+08:00",
    }
    item.update(extra)
    return item


def test_nickname_and_image_path_are_ignored():
    old = base(sender="小林", display_sender="小林")
    new = base(sender="林哥", display_sender="林哥")
    assert compare.compare_messages(old, new)[0] == "same"
    old_image = base(type="图片", local_type="3", content="[图片(原图): images/0001_aaaaaaaaaaaa.jpg]")
    new_image = base(type="图片", local_type="3", content="[图片(缩略图): images/0002_bbbbbbbbbbbb.png]")
    assert compare.compare_messages(old_image, new_image)[0] == "same"
    assert compare.content_hash(old_image) == compare.content_hash(new_image)


def test_reference_and_identity_enrichment():
    old = base(sender_username="", sender_role="unknown")
    new = base(sender_username="wxid_a", sender_role="contact",
               reference={"sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
                          "sender_role": "contact", "source_status": "resolved_by_svrid",
                          "svrid": "900", "type": "1", "content": "原文"})
    status, merged = compare.compare_messages(old, new)
    assert status == "enrich"
    assert merged["sender_username"] == "wxid_a" and merged["reference"]["content"] == "原文"
    old_ref = base(reference={"sender": "小林", "display_sender": "小林", "sender_username": "",
                              "source_status": "unknown", "svrid": "900", "type": "1",
                              "content": "[原消息内容缺失]"})
    new_ref = base(reference={"sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
                              "source_status": "resolved_by_svrid", "svrid": "900", "type": "1",
                              "content": "原文"})
    status, merged = compare.compare_messages(old_ref, new_ref)
    assert status == "enrich" and merged["reference"]["content"] == "原文"
    assert merged["reference"]["sender_username"] == "wxid_a"


def test_content_sender_and_reference_conflicts():
    assert compare.compare_messages(base(), base(content="改文"))[0] == "conflict"
    assert compare.compare_messages(base(), base(sender_username="wxid_b"))[0] == "conflict"
    assert compare.compare_messages(base(), base(sender_role="self"))[0] == "conflict"
    assert compare.compare_messages(base(timestamp=1700000000), base(timestamp=1700000001))[0] == "conflict"
    old = base(reference={"sender": "小林", "svrid": "900", "type": "1", "content": "原文"})
    new = base(reference={"sender": "小林", "svrid": "900", "type": "1", "content": "另一段"})
    assert compare.compare_messages(old, new)[0] == "conflict"


def test_forward_and_card_conflicts():
    old = base(forwarded_messages=[{"time": "t", "sender": "小林", "type": "文字", "content": "一"}])
    new = base(forwarded_messages=[{"time": "t", "sender": "小林", "type": "文字", "content": "二"}])
    assert compare.compare_messages(old, new)[0] == "conflict"
    old_card = base(app_message={"kind": "link", "label": "链接分享", "title": "标题一", "url": "https://example.invalid/a"})
    new_card = base(app_message={"kind": "link", "label": "链接分享", "title": "标题二", "url": "https://example.invalid/a"})
    assert compare.compare_messages(old_card, new_card)[0] == "conflict"
    # summary / quoted_content 属于派生摘要，不参与冲突
    old_quote = base(app_message={"kind": "quote", "label": "引用消息", "title": "回复", "summary": "旧摘要"})
    new_quote = base(app_message={"kind": "quote", "label": "引用消息", "title": "回复", "summary": "新摘要"})
    assert compare.compare_messages(old_quote, new_quote)[0] == "same"


def test_server_id_validation_and_normalization():
    assert compare.valid_server_id("900719925474099312345678901234567890") == "900719925474099312345678901234567890"
    assert compare.valid_server_id("0") is None and compare.valid_server_id("") is None
    assert compare.valid_server_id("abc") is None and compare.valid_server_id(-1) is None
    item = base(image_export={"status": "exported", "relative_path": "images/0001_aaaaaaaaaaaa.jpg"},
                media_exported=True, chat_username="g1@chatroom", _image_md5="abc")
    normalized = compare.normalize_message(item)
    assert "image_export" not in normalized and "media_exported" not in normalized
    assert "chat_username" not in normalized and "_image_md5" not in normalized
    assert normalized["local_id"] == "1"
