import json
from copy import deepcopy

import pytest

from whatsapp_collector.export_quality import ExportQualityError, validate_export_quality
from whatsapp_collector.export_safety import assess_export_file, write_atomic_json


@pytest.fixture
def capture():
    latest = "2026-12-13T21:06:16+00:00"
    state = {
        "identityVerified": True, "resolvedThreadKey": "a@lid", "activeLoading": False,
        "connection": {"connected": True}, "contextLoaded": True, "isLoading": True,
        "captureIncomplete": True, "incompleteReasons": ["missing-required-model-messages"],
        "missingRequiredMessageCount": 1, "missingRequiredMessages": [{
            "messageId": "false_a@lid_media", "messageType": "image", "timestamp": "2026-12-13T21:00:00+00:00",
        }],
    }
    diag = {
        "openedChatChecked": True, "openedChatMessageCount": 1, "openedChatLatestAt": latest,
        "openedChatLatestMessageId": "false_a@lid_latest", "sourcesUsed": ["opened-chat"],
        "captureAttempts": 2, "captureIncomplete": True, "captureState": state,
    }
    return {"maxRecentMessages": 15, "threads": [
        {"chatTitle": "First", "threadKey": "a@lid", "sourceDiagnostics": diag,
         "recentMessages": [{"timestamp": latest, "messageId": "false_a@lid_latest", "text": "private contents"}]},
        {"chatTitle": "Second", "threadKey": "b@lid",
         "sourceDiagnostics": {"openedChatChecked": True, "captureState": {"identityVerified": True, "resolvedThreadKey": "b@lid"}},
         "recentMessages": [{"timestamp": latest, "messageId": "false_b@lid_last", "text": "other"}]},
    ]}


def test_settled_partial_capture_saves_once_with_actionable_details(tmp_path, capture):
    diag = capture["threads"][0]["sourceDiagnostics"]
    diag.update(mediaRecoveryAttempted=True, mediaRecoveryCapture=deepcopy(diag))
    validate_export_quality(capture)
    report = validate_export_quality(capture)
    assert report["ok"] and report["issues"] == []
    assert report["metrics"]["partialChatCount"] == 1
    assert capture["exportWarnings"] == ["partial-chat-capture:1"]
    [warning] = report["observations"]
    [chat] = warning["threads"]
    assert warning["code"] == "partial-chat-capture" and chat["chatTitle"] == "First"
    assert chat["messageProblems"][0]["reason"] == "not-verified"
    assert chat["messageProblems"][0]["messageId"] == "false_a@lid_media"
    assert "private contents" not in json.dumps(warning)
    path = write_atomic_json(capture, tmp_path / "test.json")
    assert assess_export_file(path).acceptable
    assert json.loads(path.read_text())["threads"] == capture["threads"]


@pytest.mark.parametrize("change", [
    {"identityVerified": False}, {"resolvedThreadKey": "wrong@lid"}, {"activeLoading": True},
    {"connection": {"connected": False}}, {"contextLoaded": False}, {"disconnectedObserved": True},
    {"waitTimedOut": True}, {"domUnresolvedCount": 1}, {"missingRequiredMessageCount": 2},
    {"incompleteReasons": ["indexed-text-not-verified"]}, {"incompleteReasons": ["unknown-model-coverage"]},
])
def test_unsettled_content_remains_blocking(capture, change):
    capture["threads"][0]["sourceDiagnostics"]["captureState"].update(change)
    with pytest.raises(ExportQualityError, match="live-chat-capture-incomplete"):
        validate_export_quality(capture)


@pytest.mark.parametrize("failure", ["no-peer", "stale", "no-retry", "latest", "no-time", "wrong-id",
                                     "no-live-latest", "same-time-wrong-message", "no-content", "changed-recheck"])
def test_unverified_source_or_latest_remains_blocking(capture, failure):
    thread = capture["threads"][0]
    diag = thread["sourceDiagnostics"]
    missing = diag["captureState"]["missingRequiredMessages"][0]
    if failure == "no-peer":
        capture["threads"].pop()
    elif failure == "stale":
        diag["issues"] = [{"code": "cached-history-still-stale"}]
    elif failure == "no-retry":
        diag["captureAttempts"] = 1
    elif failure == "latest":
        missing["timestamp"] = diag["openedChatLatestAt"]
    elif failure == "no-time":
        missing.pop("timestamp")
    elif failure == "wrong-id":
        missing["messageId"] = "false_b@lid_media"
    elif failure == "no-live-latest":
        diag.pop("openedChatLatestAt")
    elif failure == "same-time-wrong-message":
        diag["openedChatLatestMessageId"] = "false_a@lid_other"
    elif failure == "no-content":
        thread["recentMessages"][0].pop("text")
    else:
        diag.update(mediaRecoveryAttempted=True, mediaRecoveryCapture=deepcopy(diag))
        diag["mediaRecoveryCapture"]["captureState"]["resolvedThreadKey"] = "b@lid"
    with pytest.raises(ExportQualityError, match="live-chat-capture-incomplete"):
        validate_export_quality(capture)


def test_partial_capture_does_not_override_unexplained_loss(capture):
    previous = deepcopy(capture)
    previous["threads"][0]["recentMessages"].append({
        "messageId": "false_a@lid_old", "timestamp": "2026-12-13T20:00:00+00:00", "text": "prior message",
    })
    with pytest.raises(ExportQualityError, match="unverified-history-regression"):
        validate_export_quality(capture, previous_export=previous)
