from __future__ import annotations

import json

import httpx
import pytest

from opencode_manager.client import OpenCodeManagerClient, SubmissionRequest, observed_identity
from opencode_manager.errors import PromptDeliveryError, SessionLookupError
from opencode_manager.v2 import SessionAPI, SubmissionMode, normalize_message, object_payload


def test_detection_distinguishes_legacy_ui_from_v2_and_propagates_auth_errors() -> None:
    for response in (
        httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"}),
        httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "Text/HTML; charset=UTF-8"}),
        httpx.Response(404),
    ):

        def respond(request: httpx.Request, response: httpx.Response = response) -> httpx.Response:
            if request.url.path == "/api/session/active":
                return httpx.Response(200, json={"data": {}})
            assert request.url.path == "/session"
            return response

        with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
            assert SessionAPI.detect(http) is True
    with (
        httpx.Client(base_url="http://test", transport=httpx.MockTransport(lambda _: httpx.Response(401))) as http,
        pytest.raises(httpx.HTTPStatusError),
    ):
        SessionAPI.detect(http)


def test_detection_prefers_legacy_on_transitional_server() -> None:
    """OpenCode 1.18.18 exposes both read endpoints, but not the v2 prompt contract."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/session/active":
            return httpx.Response(200, json={"data": {}})
        assert request.url.path == "/session"
        return httpx.Response(200, json=[])

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
        assert SessionAPI.detect(http) is False


def test_legacy_detection_does_not_require_transitional_active_route() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/session":
            return httpx.Response(200, json=[])
        if request.url.path == "/api/session/active":
            raise httpx.ReadTimeout("transitional route unavailable", request=request)
        pytest.fail(f"Unexpected request: {request.url.path}")

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
        assert SessionAPI.detect(http) is False


@pytest.mark.parametrize(
    "active_response",
    [
        httpx.Response(404),
        httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"}),
    ],
)
def test_detection_requires_a_real_session_api(active_response: httpx.Response) -> None:
    with (
        httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(lambda request: active_response if request.url.path == "/api/session/active" else httpx.Response(404)),
        ) as http,
        pytest.raises((httpx.HTTPStatusError, PromptDeliveryError)),
    ):
        SessionAPI.detect(http)


def test_cursor_is_opaque_and_order_is_only_sent_on_first_page() -> None:
    queries = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(dict(request.url.params))
        if len(queries) == 1:
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "msg_a", "type": "user", "text": "first"}],
                    "cursor": {"next": "a+b/=?"},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [{"id": "msg_b", "type": "user", "text": "second"}],
                "cursor": {"next": None},
            },
        )

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
        messages = SessionAPI(http).messages("ses_test")
    assert queries == [{"order": "asc", "limit": "50"}, {"cursor": "a+b/=?", "limit": "50"}]
    assert [object_payload(m["info"], "info")["id"] for m in messages] == ["msg_a", "msg_b"]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"data": {}},
        {"data": [], "cursor": {"next": "bad"}},
        {"data": [{"id": "msg_a", "type": "user", "text": "x"}], "cursor": {"next": 1}},
        {"data": [{"id": "msg_a", "type": "assistant"}], "cursor": {}},
    ],
)
def test_malformed_history_is_not_silently_truncated(payload: object) -> None:
    with (
        httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
        ) as http,
        pytest.raises(PromptDeliveryError),
    ):
        SessionAPI(http).messages("ses_test")


def test_repeated_cursor_is_rejected() -> None:
    payload = {
        "data": [{"id": "msg_a", "type": "user", "text": "x"}],
        "cursor": {"next": "again"},
    }
    with (
        httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
        ) as http,
        pytest.raises(PromptDeliveryError, match="repeated"),
    ):
        SessionAPI(http).messages("ses_test")


def test_unknown_v2_session_is_not_a_legacy_fallback() -> None:
    with (
        httpx.Client(base_url="http://test", transport=httpx.MockTransport(lambda _: httpx.Response(404))) as http,
        pytest.raises(SessionLookupError),
    ):
        SessionAPI(http).session("ses_missing")


def test_selection_events_after_an_assistant_are_not_ignored() -> None:
    messages = [
        normalize_message(
            {
                "id": "msg_1",
                "type": "assistant",
                "agent": "old",
                "model": {"providerID": "p", "id": "old"},
                "content": [],
            }
        ),
        normalize_message({"id": "msg_2", "type": "agent-switched", "agent": "new"}),
        normalize_message(
            {
                "id": "msg_3",
                "type": "model-switched",
                "model": {"providerID": "q", "id": "new", "variant": "high"},
            }
        ),
    ]
    assert observed_identity(messages) == ("new", "q/new#high")


@pytest.mark.parametrize("expected_reply", ["own reply", None])
def test_v2_submission_does_not_claim_a_later_turn(expected_reply: str | None) -> None:
    records: list[dict[str, object]] = [{"id": "msg_own", "type": "user", "text": "first"}]
    if expected_reply is not None:
        records.extend(
            [
                {"id": "msg_event", "type": "agent-switched", "agent": "new"},
                {
                    "id": "msg_reply",
                    "type": "assistant",
                    "content": [{"type": "text", "text": "own reply"}],
                },
            ]
        )
    records.extend(
        [
            {"id": "msg_later", "type": "user", "text": "second"},
            {
                "id": "msg_other",
                "type": "assistant",
                "content": [{"type": "text", "text": "other reply"}],
            },
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": {}})
        if path == "/session":
            return httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"})
        if path == "/api/session/ses_test/prompt":
            return httpx.Response(200, json={"data": {"id": "msg_own"}})
        if path == "/api/experimental/session/ses_test/wait":
            return httpx.Response(200)
        if path == "/api/session/ses_test/message":
            return httpx.Response(200, json={"data": records, "cursor": {"next": None}})
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    with OpenCodeManagerClient() as client:
        client._http.close()
        client._http = httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond))
        request = SubmissionRequest(prompt="first", visibility="chat")
        if expected_reply is not None:
            assert client.submit_prompt("ses_test", request).assistant_message == expected_reply
        else:
            with pytest.raises(PromptDeliveryError, match="did not record"):
                client.submit_prompt("ses_test", request)


@pytest.mark.parametrize("model", ["proof/#high", "proof/echo#"])
def test_v2_rejects_empty_model_id_before_prompt(model: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/session/active":
            return httpx.Response(200, json={"data": {}})
        if request.url.path == "/session":
            return httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"})
        pytest.fail(f"Malformed model reached the server: {request.method} {request.url.path}")

    with OpenCodeManagerClient() as client:
        client._http.close()
        client._http = httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond))
        request = SubmissionRequest(prompt="first", visibility="chat", model=model)
        with pytest.raises(PromptDeliveryError, match="model"):
            client.submit_prompt("ses_test", request)


@pytest.mark.parametrize("mode", [SubmissionMode.QUEUED, SubmissionMode.DETACHED])
def test_v2_nonblocking_submission_preserves_wire_contract(mode: SubmissionMode) -> None:
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": {}})
        if path == "/session":
            return httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"})
        if path == "/api/session/ses_test/model":
            assert json.loads(request.content) == {"model": {"providerID": "proof", "id": "echo", "variant": "high"}}
            return httpx.Response(200)
        if path == "/api/session/ses_test/prompt":
            assert json.loads(request.content) == {
                "text": "first",
                "resume": mode is SubmissionMode.DETACHED,
            }
            return httpx.Response(200, json={"data": {"id": "msg_own"}})
        if path == "/api/session/ses_test/inbox" and mode is SubmissionMode.QUEUED:
            return httpx.Response(200, json={"data": [{"id": "msg_own"}]})
        pytest.fail(f"Unexpected request: {request.method} {path}")

    with OpenCodeManagerClient() as client:
        client._http.close()
        client._http = httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond))
        request = SubmissionRequest(prompt="first", visibility="chat", model="proof/echo#high")
        if mode is SubmissionMode.QUEUED:
            result = client.queue_prompt("ses_test", request)
        else:
            result = client.submit_prompt_no_wait("ses_test", request)
    assert result.session_id == "ses_test"
    assert result.assistant_message is None
    expected = [
        ("GET", "/session"),
        ("GET", "/api/session/active"),
        ("POST", "/api/session/ses_test/model"),
        ("POST", "/api/session/ses_test/prompt"),
    ]
    if mode is SubmissionMode.QUEUED:
        expected.append(("GET", "/api/session/ses_test/inbox"))
    assert calls == expected
