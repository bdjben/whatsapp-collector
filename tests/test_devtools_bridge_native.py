from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import socketserver
import struct
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest

from whatsapp_collector import devtools_bridge
from whatsapp_collector.devtools_bridge import ChromeDevToolsBridge


class _FakeDevToolsState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.port = 0
        self.window_state = "normal"


class _FakeDevToolsHandler(BaseHTTPRequestHandler):
    state: _FakeDevToolsState

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/json/version":
            self._send_json({"Browser": "FakeChrome/1", "Protocol-Version": "1.3",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.state.port}/devtools/browser/test"})
            return
        if self.path == "/json/list":
            self._send_json(
                [
                    {
                        "id": "marker-1",
                        "type": "page",
                        "title": "WhatsApp Collector",
                        "url": "data:text/html,WhatsApp Collector",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.state.port}/devtools/page/marker-1",
                    },
                    {
                        "id": "page-1",
                        "type": "page",
                        "title": "WhatsApp",
                        "url": "https://web.whatsapp.com/",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.state.port}/devtools/page/page-1",
                    },
                ]
            )
            return
        if self.path.startswith("/devtools/") and self.headers.get("Upgrade", "").lower() == "websocket":
            self._handle_websocket()
            return
        self.send_error(404)

    def _send_json(self, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_websocket(self) -> None:
        key = self.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()

        while True:
            message = _read_ws_text(self.connection)
            if message is None:
                return
            request = json.loads(message)
            self.state.requests.append(request)
            response = self._response_for(request)
            _write_ws_text(self.connection, json.dumps(response))

    def _response_for(self, request: dict[str, Any]) -> dict[str, Any]:
        method = request.get("method")
        request_id = request["id"]
        if method == "Browser.getWindowForTarget":
            return {"id": request_id, "result": {"windowId": 17, "bounds": {"windowState": self.state.window_state}}}
        if method == "Browser.setWindowBounds":
            return {"id": request_id, "result": {}}
        if method == "Target.activateTarget":
            return {"id": request_id, "result": {}}
        if method == "Target.createTarget":
            return {"id": request_id, "result": {"targetId": "page-1"}}
        if method == "Runtime.evaluate":
            expression = request.get("params", {}).get("expression")
            if isinstance(expression, str) and "hasChatPane" in expression:
                return {
                    "id": request_id,
                    "result": {
                        "result": {
                            "type": "string",
                            "value": json.dumps(
                                {
                                    "url": "https://web.whatsapp.com/",
                                    "title": "WhatsApp",
                                    "hasChatPane": True,
                                    "chatRowCount": 12,
                                    "loginRequired": False,
                                    "loading": False,
                                    "ready": True,
                                    "bodyPreview": "WhatsApp chats",
                                }
                            ),
                        }
                    },
                }
            if expression == "document.title":
                return {"id": request_id, "result": {"result": {"type": "string", "value": "WhatsApp"}}}
            if expression == "({x: 12, y: 34})":
                return {"id": request_id, "result": {"result": {"type": "object", "value": {"x": 12, "y": 34}}}}
            if isinstance(expression, str) and "WA_COLLECTOR_SEARCH_INPUT_POINT" in expression:
                return {"id": request_id, "result": {"result": {"type": "object", "value": {"x": 20, "y": 30}}}}
            if isinstance(expression, str) and "WA_COLLECTOR_SEARCH_ACTIVE_POINT" in expression:
                return {"id": request_id, "result": {"result": {"type": "object", "value": {"x": 20, "y": 30}}}}
            if isinstance(expression, str) and "WA_COLLECTOR_SEARCH_RESULT_POINT" in expression:
                return {"id": request_id, "result": {"result": {"type": "object", "value": {"x": 40, "y": 50}}}}
            if isinstance(expression, str) and "WA_COLLECTOR_CLEAR_SEARCH_POINT" in expression:
                return {"id": request_id, "result": {"result": {"type": "object", "value": {"x": 20, "y": 30}}}}
            if isinstance(expression, str) and "download-completed-without-cache-entry" in expression:
                return {
                    "id": request_id,
                    "result": {
                        "result": {
                            "type": "string",
                            "value": json.dumps({"ok": False, "error": "message-not-visible"}),
                        }
                    },
                }
            return {"id": request_id, "result": {"result": {"type": "undefined"}}}
        if method == "Input.dispatchMouseEvent":
            return {"id": request_id, "result": {}}
        if method in {"Input.insertText", "Input.dispatchKeyEvent"}:
            return {"id": request_id, "result": {}}
        return {"id": request_id, "error": {"message": f"Unsupported fake method: {method}"}}


def _read_exact(sock: socket.socket, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = sock.recv(length - len(chunks))
        if not chunk:
            raise ConnectionError("socket closed")
        chunks.extend(chunk)
    return bytes(chunks)


def _read_ws_text(sock: socket.socket) -> str | None:
    try:
        first, second = _read_exact(sock, 2)
    except ConnectionError:
        return None
    opcode = first & 0x0F
    if opcode == 0x8:
        return None
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(sock, 8))[0]
    mask = _read_exact(sock, 4) if second & 0x80 else b""
    payload = bytearray(_read_exact(sock, length))
    if mask:
        for index in range(length):
            payload[index] ^= mask[index % 4]
    return payload.decode("utf-8")


def _write_ws_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    header = bytearray([0x81])
    if len(payload) < 126:
        header.append(len(payload))
    elif len(payload) < 65536:
        header.append(126)
        header.extend(struct.pack("!H", len(payload)))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", len(payload)))
    sock.sendall(bytes(header) + payload)


@pytest.fixture
def fake_devtools_server() -> tuple[int, _FakeDevToolsState]:
    state = _FakeDevToolsState()

    class Handler(_FakeDevToolsHandler):
        pass

    Handler.state = state
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    state.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state.port, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_devtools_bridge_timeout_allows_slow_whatsapp_indexeddb_evaluations() -> None:
    assert devtools_bridge._DEFAULT_TIMEOUT_SECONDS >= 120


def test_devtools_bridge_version_and_list_use_native_http_without_node(fake_devtools_server, monkeypatch) -> None:
    port, _state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)

    bridge = ChromeDevToolsBridge(port=port)

    assert bridge.version()["Browser"] == "FakeChrome/1"
    assert [target["id"] for target in bridge.list_targets()] == ["marker-1", "page-1"]


def test_devtools_bridge_waits_for_target_url(fake_devtools_server, monkeypatch) -> None:
    port, _state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)

    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")

    assert [target["id"] for target in bridge.wait_until_target_url_exists(attempts=1, delay_seconds=0)] == ["page-1"]


def test_devtools_bridge_target_url_wait_fails_when_only_other_pages_exist(fake_devtools_server, monkeypatch) -> None:
    port, _state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)

    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://example.invalid/")

    with pytest.raises(RuntimeError, match="Timed out waiting for Chrome target URL"):
        bridge.wait_until_target_url_exists(attempts=1, delay_seconds=0)


def test_devtools_bridge_evaluates_and_clicks_via_native_websocket_without_node(fake_devtools_server, monkeypatch) -> None:
    port, state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)
    bridge = ChromeDevToolsBridge(
        port=port,
        marker_title="WhatsApp Collector",
        target_url_substring="https://web.whatsapp.com/",
    )

    assert bridge.evaluate("document.title") == "WhatsApp"
    assert bridge.click_point("({x: 12, y: 34})") == {"x": 12, "y": 34}

    methods = [request["method"] for request in state.requests]
    assert "Runtime.evaluate" in methods
    assert methods.count("Input.dispatchMouseEvent") == 3
    assert "Page.bringToFront" not in methods


@pytest.mark.parametrize(
    "remote_value,message",
    [(None, "requested WhatsApp interface element was not found"), ({"x": "invalid", "y": 1}, "invalid position")],
)
def test_missing_or_invalid_click_target_has_actionable_error(monkeypatch, remote_value, message):
    bridge = ChromeDevToolsBridge(port=19220)
    monkeypatch.setattr(bridge, "_send", lambda *args: {"result": {"value": remote_value}})

    with pytest.raises(RuntimeError, match=message):
        bridge._evaluate_point({}, "missing target")


def test_devtools_bridge_opens_exact_chat_through_sidebar_search_without_enter(
    fake_devtools_server,
    monkeypatch,
) -> None:
    port, state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)
    monkeypatch.setattr(devtools_bridge.time, "sleep", lambda _seconds: None)
    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")

    result = bridge.open_chat_via_search("Example Offscreen Contact")

    assert result["ok"] is True
    insert_requests = [request for request in state.requests if request["method"] == "Input.insertText"]
    assert [request["params"] for request in insert_requests] == [{"text": "Example Offscreen Contact"}]
    key_requests = [request for request in state.requests if request["method"] == "Input.dispatchKeyEvent"]
    assert [request["params"]["key"] for request in key_requests] == ["Backspace", "Backspace"]
    assert not any(request["params"].get("key") == "Enter" for request in key_requests)
    assert [request["method"] for request in state.requests].count("Input.dispatchMouseEvent") == 6


@pytest.mark.parametrize("expected_jids,expected_x", [([], 10), (["right@lid"], 20), (["absent@lid"], None)])
def test_sidebar_result_matches_formatted_phone_and_prefers_chat_identity(monkeypatch, expected_jids, expected_x):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is used only to execute JavaScript regression fixtures")
    bridge = ChromeDevToolsBridge(port=19220)
    expressions = []
    monkeypatch.setattr(bridge, "_choose_target", lambda **kwargs: {})
    monkeypatch.setattr(bridge, "_send", lambda *args: {})
    monkeypatch.setattr(devtools_bridge.time, "sleep", lambda _: None)

    def point(target, expression):
        expressions.append(expression)
        return {"x": 1, "y": 1}

    monkeypatch.setattr(bridge, "_evaluate_point", point)
    bridge.open_chat_via_search("+447700900123", expected_jids=expected_jids)
    expression = next(js for js in expressions if "WA_COLLECTOR_SEARCH_RESULT_POINT" in js)
    fixture = '''
        const row = (id, x, title) => ({
            offsetParent: {}, innerText: title,
            __reactFiber$test: {memoizedProps:{chat:{id:{_serialized:id}}}},
            querySelector: () => ({getAttribute: () => title}),
            scrollIntoView() {},
            getBoundingClientRect: () => ({left:x, top:0, width:0, height:0})
        });
        const document = {querySelectorAll: () => [
            row('wrong@lid', 10, '+44 7700 900123'),
            row('right@lid', 20, 'Renamed contact')
        ]};
    '''
    result = subprocess.run([node, "-e", fixture + "console.log(JSON.stringify(" + expression + "));"], check=True, capture_output=True, text=True)
    value = json.loads(result.stdout)
    assert (value["x"] if value else None) == expected_x


def test_new_window_is_created_in_background_on_browser_connection(fake_devtools_server):
    port, state = fake_devtools_server
    bridge = ChromeDevToolsBridge(port=port)
    assert bridge.create_background_target_window("https://web.whatsapp.com/")["targetId"] == "page-1"
    assert [r["method"] for r in state.requests] == ["Target.createTarget"]
    assert state.requests[0]["params"] == {"url": "https://web.whatsapp.com/", "newWindow": True, "background": True}


def test_only_explicit_activation_focuses_target_not_readiness(fake_devtools_server, monkeypatch) -> None:
    port, state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)
    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")

    activated = bridge.activate_target_url()
    readiness = bridge.wait_until_whatsapp_ready(attempts=1, delay_seconds=0, require_ready=True)

    assert activated["targetId"] == "page-1"
    assert readiness["ready"] is True
    activate_requests = [request for request in state.requests if request["method"] == "Target.activateTarget"]
    assert len(activate_requests) == 1
    assert activate_requests[0]["params"] == {"targetId": "page-1"}


def test_devtools_bridge_places_window_via_native_websocket_without_node(fake_devtools_server, monkeypatch) -> None:
    port, state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)
    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")

    result = bridge.place_window(left=1, top=2, width=800, height=600)

    assert result["windowId"] == 17
    assert result["targetId"] == "page-1"
    set_bounds = [request for request in state.requests if request["method"] == "Browser.setWindowBounds"]
    assert set_bounds[0]["params"] == {
        "windowId": 17,
        "bounds": {"left": 1, "top": 2, "width": 800, "height": 600, "windowState": "normal"},
    }
    assert not any(request["method"] == "Target.activateTarget" for request in state.requests)


@pytest.mark.parametrize("window_state", ["minimized", "maximized", "fullscreen"])
@pytest.mark.parametrize("restore", [False, True])
def test_background_placement_preserves_window_state(fake_devtools_server, window_state, restore):
    port, state = fake_devtools_server
    state.window_state = window_state
    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")
    result = bridge.place_window(left=1, top=2, width=800, height=600, restore=restore)
    assert result["windowId"] == 17
    bounds = [r for r in state.requests if r["method"] == "Browser.setWindowBounds"]
    assert len(bounds) == (1 if restore else 0)
    assert not any(r["method"] == "Target.activateTarget" for r in state.requests)


@pytest.mark.parametrize("outcome", ["slow-load", "login", "timeout", "probe-error"])
def test_readiness_retries_never_focus_even_on_failure(monkeypatch, outcome):
    bridge = ChromeDevToolsBridge(port=19220)
    calls = []
    monkeypatch.setattr(bridge, "activate_target_url", lambda: pytest.fail("Readiness must not activate Chrome"))

    def inspect():
        calls.append(True)
        if outcome == "probe-error":
            raise RuntimeError("Temporarily disconnected")
        return {"ready": outcome == "slow-load" and len(calls) == 3, "loginRequired": outcome == "login"}

    monkeypatch.setattr(bridge, "inspect_whatsapp_readiness", inspect)
    if outcome == "slow-load":
        assert bridge.wait_until_whatsapp_ready(attempts=3, delay_seconds=0, require_ready=True)["ready"]
    else:
        expected = devtools_bridge.WhatsAppLoginRequiredError if outcome == "login" else RuntimeError
        with pytest.raises(expected):
            bridge.wait_until_whatsapp_ready(attempts=3, delay_seconds=0, require_ready=True)
    assert len(calls) == 3


@pytest.mark.parametrize("outcome", ["ready", "sync", "login", "ordinary"])
def test_only_active_message_download_gets_one_bounded_grace_period(monkeypatch, outcome):
    bridge = ChromeDevToolsBridge(port=19220)
    calls = []
    def inspect():
        calls.append(True)
        if len(calls) == 4 and outcome in {"ready", "login"}:
            return {"ready": outcome == "ready", "loginRequired": outcome == "login"}
        return {"downloadingMessages": outcome != "ordinary"}
    monkeypatch.setattr(bridge, "inspect_whatsapp_readiness", inspect)
    monkeypatch.setattr(devtools_bridge.time, "sleep", lambda _: None)
    if outcome == "ready":
        assert bridge.wait_until_whatsapp_ready(attempts=3, require_ready=True)["ready"]
    else:
        expected = {"sync": "still downloading", "login": "not logged in", "ordinary": "did not finish rendering"}
        with pytest.raises(RuntimeError, match=expected[outcome]):
            bridge.wait_until_whatsapp_ready(attempts=3, require_ready=True)
    assert len(calls) == {"ready": 4, "login": 4, "ordinary": 3, "sync": 123}[outcome]


def test_visible_media_download_uses_stable_whatsapp_message_id(fake_devtools_server, monkeypatch) -> None:
    port, state = fake_devtools_server
    monkeypatch.setenv("PATH", os.devnull)
    bridge = ChromeDevToolsBridge(port=port, target_url_substring="https://web.whatsapp.com/")

    result = bridge.request_visible_media_download("false_chat_message", file_hash="hash", force=False)

    assert result == {"ok": False, "error": "message-not-visible"}
    expressions = [
        request["params"]["expression"]
        for request in state.requests
        if request["method"] == "Runtime.evaluate"
    ]
    assert any("value._serialized || value.$1 || String(value)" in expression for expression in expressions)


@pytest.mark.parametrize("scenario", ["selected", "scrolled", "grouped", "live-model", "wrong-chat", "changed-chat", "wrong-hash"])
def test_media_recovery_javascript_checks_identity_and_loads_exact_message(scenario):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is used only for JavaScript regression fixtures")
    script = []
    bridge = ChromeDevToolsBridge(port=19220)
    bridge.evaluate = lambda expression: script.append(expression) or '{"ok":false}'
    bridge.request_visible_media_download("false_expected@lid_message", file_hash="hash", force=False)
    fixture = '''
        const scenario = SCENARIO;
        let downloads = 0, scrolls = 0, headerReads = 0;
        const setTimeout = callback => callback();
        const message = {id:{_serialized:'false_expected@lid_message'},filehash:scenario==='wrong-hash'?'bad':'hash',
                         downloadMedia:async()=>{downloads++}};
        const container = {__reactFiber$test:{memoizedProps:{msg:message}}};
        const panel = {value:1000,clientHeight:500,get scrollTop(){return this.value},
                       set scrollTop(value){this.value=value;scrolls++}};
        const window = {__waCollectorSelectedMediaChatJid:'expected@lid',
                        __waCollectorSelectedMediaMessages:new Map([['false_expected@lid_message',message]])};
        if(['scrolled','grouped','live-model'].includes(scenario)) window.__waCollectorSelectedMediaMessages.clear();
        if(scenario==='grouped') {
            message.type='image'; message.parentMsgKey='false_expected@lid_parent';
            container.__reactFiber$test.memoizedProps.msg={id:'false_expected@lid_parent',type:'image',
                collection:{byParentMessage:()=>({models:[message]})}};
        }
        if(scenario==='live-model') window.require=()=>({ChatCollection:{get:()=>({id:'expected@lid',msgs:{_models:[message]}})}});
        const document = {
            querySelector(selector){
                if(selector==='#main header'){
                    headerReads++;
                    const id = scenario==='wrong-chat'||(scenario==='changed-chat'&&headerReads>1)?'other@lid':'expected@lid';
                    return {__reactFiber$test:{memoizedProps:{chat:{id}}}};
                }
                if(selector.includes('conversation-panel-messages')) return panel;
                return null;
            },
            querySelectorAll(){return (scenario==='scrolled'&&scrolls>0)||scenario==='grouped'?[container]:[]}
        };
        const caches = {open:async()=>({match:async()=>({blob:async()=>({size:12})})})};
    '''.replace("SCENARIO", json.dumps(scenario))
    result = subprocess.run([node, "-e", fixture + script[0] + ".then(result=>console.log(JSON.stringify({result:JSON.parse(result),downloads,scrolls})));"],
                            check=True, capture_output=True, text=True)
    observed = json.loads(result.stdout)
    if scenario in ("selected", "scrolled", "grouped", "live-model"):
        assert observed["result"]["ok"] is True, observed
        assert observed["downloads"] == 1
        assert observed["scrolls"] == (1 if scenario == "scrolled" else 0)
    else:
        assert observed["result"]["ok"] is False
        assert observed["downloads"] == 0
        assert observed["scrolls"] == 0
        expected = {"wrong-chat": "message-not-visible", "changed-chat": "chat-changed-during-media-recovery", "wrong-hash": "message-filehash-mismatch"}
        assert observed["result"]["error"] == expected[scenario]
