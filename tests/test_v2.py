from __future__ import annotations

import httpx
import pytest

from opencode_manager.client import observed_identity
from opencode_manager.errors import PromptDeliveryError, SessionLookupError
from opencode_manager.v2 import SessionAPI, normalize_message, object_payload


def test_detection_distinguishes_legacy_ui_from_v2_and_propagates_auth_errors() -> None:
    for response, expected in (
        (httpx.Response(200, text="<html>UI</html>", headers={"Content-Type": "text/html"}), False),
        (httpx.Response(404), False),
        (httpx.Response(200, json={"data": {}}), True),
    ):
        with httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(lambda _, response=response: response),
        ) as http:
            assert SessionAPI.detect(http) is expected
    with (
        httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(lambda _: httpx.Response(401))
        ) as http,
        pytest.raises(httpx.HTTPStatusError),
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
        httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(lambda _: httpx.Response(404))
        ) as http,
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
