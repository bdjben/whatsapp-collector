import base64
import hashlib

import pytest

from test_opened_chat_state_waits import capture
from whatsapp_collector.attachment_store import AttachmentPolicy, AttachmentStore
from whatsapp_collector.collector import WhatsAppCollector
from whatsapp_collector.export_quality import compare_export_history


def test_album_photos_with_hd_copies_do_not_consume_extra_message_slots():
    value = capture("""
        message.type='album'; message.body=''; message.id='false_a@lid_album';
        const photos = ['one','two'].map(n => ({type:'image',id:'false_a@lid_'+n,t:101,
            associationType:'MEDIA_ALBUM',parentMsgKey:message.id,size:100}));
        const uploads = photos.map(p => ({type:'image',id:p.id+'HD',t:102,
            associationType:'HD_IMAGE_DUAL_UPLOAD',parentMsgKey:{$1:p.id},size:1000}));
        const older = {id:'false_a@lid_older',type:'chat',t:99,body:'Earlier text'};
        model.msgs._models=[older,message,...photos,...uploads]; load.noEarlierMsgs=true;
        visible=[container,...[older,photos[0],uploads[1]].map(msg =>
            ({__reactFiber$x:{memoizedProps:{msg}},querySelectorAll:()=>[]}))];
    """, max_messages=2)["value"]
    assert [m["id"] for m in value["messages"]] == ["false_a@lid_album", "false_a@lid_older"]
    photos = value["messages"][0]["attachments"]
    assert len(photos) == 2
    assert all(p["sourceMessageId"] + "HD" == p["hdVariant"]["sourceMessageId"] for p in photos)
    assert value["captureState"]["representedHDPhotoCount"] == 2
    assert value["captureState"]["modelCoverageComplete"]
    assert not value["captureState"]["captureIncomplete"]


def test_later_hd_upload_of_older_photo_does_not_reopen_closed_message_window():
    value = capture("""
        message.type='image'; message.body=''; message.id='false_a@lid_photo';
        const hd = {type:'image',id:'false_a@lid_hd',t:120,size:100,
            associationType:'HD_IMAGE_DUAL_UPLOAD',parentMsgKey:message.id};
        const latest = {id:'false_a@lid_latest',type:'chat',t:110,body:'Latest text'};
        model.msgs._models=[message,latest,hd]; load.noEarlierMsgs=true;
        visible=[container,{__reactFiber$x:{memoizedProps:{msg:latest}},querySelectorAll:()=>[]}];
    """, max_messages=1)["value"]
    assert [m["id"] for m in value["messages"]] == ["false_a@lid_latest"]
    assert not value["captureState"]["captureIncomplete"]


@pytest.mark.parametrize("override, paired", [
    ("", True), ("child.associationType='MEDIA_ALBUM';", False),
    ("child.caption='Different caption';", False), ("child.isViewOnce=true;", False),
    ("child.id='false_b@lid_photoHD';", False), ("child.id='true_a@lid_photoHD';", False),
])
def test_only_explicit_matching_image_variants_are_collapsed(override, paired):
    value = capture("""
        message.type='image'; message.body=''; message.caption='Caption'; message.id='false_a@lid_photo';
        const child={type:'image',t:120,id:'false_a@lid_photoHD',size:123,
            caption:'Caption',associationType:'HD_IMAGE_DUAL_UPLOAD',parentMsgId:message.id};
    """ + override + """
        model.msgs._models=[message,child]; visible=[container]; load.noEarlierMsgs=true;
    """, max_messages=15)["value"]
    assert len(value["messages"]) == (1 if paired else 2)
    assert value["captureState"]["representedHDPhotoCount"] == int(paired)
    if paired:
        msg = value["messages"][0]
        assert (msg["t"], msg["caption"]) == (100, "Caption")
        assert msg["attachments"][0]["hdVariant"]["timestamp"] == 120


def digest(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


@pytest.mark.parametrize("album", [True, False])
@pytest.mark.parametrize("mode", ["hd", "too-large", "unavailable", "bad-hash"])
def test_indexed_hd_uses_exact_bytes_or_verified_standard_fallback(tmp_path, album, mode):
    standard, hd = b"\xff\xd8\xffsmall", b"\xff\xd8\xfflarge"
    class Cache:
        def read_cached_media(self, file_hash, **kwargs):
            if file_hash == digest(standard):
                return {"data": standard}
            assert file_hash == digest(hd) and mode != "too-large"
            return {"data": {"hd": hd, "bad-hash": standard, "unavailable": None}[mode]}
    collector = WhatsAppCollector(Cache())
    photo = {"id":"true_a@lid_photo", "type":"image", "t":100, "size":len(standard),
             "mimetype":"image/jpeg", "filehash":digest(standard)}
    child = {"id":"true_a@lid_hd", "type":"image", "t":120, "mimetype":"image/jpeg",
             "parentMsgKey":photo["id"], "associationType":"HD_IMAGE_DUAL_UPLOAD",
             "size":30_000_000 if mode == "too-large" else len(hd), "filehash":digest(hd)}
    raw = [child, photo]
    if album:
        photo["parentMsgId"] = "true_a@lid_album"
        raw.append({"id":photo["parentMsgId"],"type":"album","t":99})
    collector._attachment_store = AttachmentStore(tmp_path, policy=AttachmentPolicy())
    recent = collector._recent_messages_for_thread(jid="a@lid",display_name="Sample",phone_or_history_id=None,
                                                  messages=raw,preview="",max_messages=15,attachments_dir=tmp_path)
    messages = collector._serialize_recent_messages(recent)
    assert len(messages) == 1 and len(messages[0]["attachments"]) == 1
    item = messages[0]["attachments"][0]
    assert item["photoMessageId"] == photo["id"] and item["hdMessageId"] == child["id"]
    assert item["sourceMessageId"] == (child if mode == "hd" else photo)["id"]
    assert item["verified"] and item["sha256"] == hashlib.sha256(hd if mode == "hd" else standard).hexdigest()
    assert ("hdFallbackReason" in item) == (mode != "hd")
    if mode == "too-large":
        assert item["hdFallbackReason"] == "file-size-limit"
    legacy = {"messageType":"image","messageId":child["id"],"timestamp":item["hdTimestamp"]}
    assert collector._merge_recent_message_exports(messages, [legacy], max_messages=15) == messages
    def export(rows):
        return {"threads":[{"threadKey":"a@lid","messages":rows}],"maxRecentMessages":15}
    comparison = compare_export_history(export(messages), export([legacy, *messages]))
    assert not comparison["unverifiedRegressions"] and not comparison["unexplainedMissingMessageCount"]


def test_merging_standard_and_hd_never_mixes_the_two_files():
    sd = {"attachmentId":"sd", "status":"downloaded", "verified":True,
          "sourceMessageId":"one", "sha256":"small", "localPath":"standard.jpg", "photoMessageId":"one",
          "hdMessageId":"two", "hdFallbackReason":"size"}
    hd = {"attachmentId":"hd", "status":"downloaded", "verified":True,
          "sourceMessageId":"two", "sha256":"large", "localPath":"high.jpg", "photoMessageId":"one", "hdMessageId":"two"}
    for left, right in [(hd, sd), (sd, hd)]:
        assert WhatsAppCollector._merge_attachment_exports([left],[right]) == [hd]
