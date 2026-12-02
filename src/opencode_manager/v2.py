"""Wire adapter for OpenCode's v2 session API (verified with 2.3.2)."""

from __future__ import annotations

from enum import Enum
from typing import cast

import httpx

from .errors import PromptDeliveryError, SessionLookupError

JsonDict = dict[str, object]


class SubmissionMode(Enum):
    QUEUED = "queued"
    DETACHED = "detached"
    CONTINUED = "continued"


def object_payload(value: object, label: str) -> JsonDict:
    if not isinstance(value, dict):
        raise PromptDeliveryError(f"{label}: expected a JSON object.")
    return cast(JsonDict, value)


def response_object(response: httpx.Response) -> JsonDict:
    response.raise_for_status()
    try:
        return object_payload(response.json(), str(response.request.url))
    except ValueError as exc:
        raise PromptDeliveryError(f"{response.request.url}: expected JSON.") from exc


def data_object(response: httpx.Response) -> JsonDict:
    return object_payload(response_object(response).get("data"), "Session API data")


def normalize_session(session: JsonDict) -> JsonDict:
    location = object_payload(session.get("location"), "Session location")
    if not isinstance(location.get("directory"), str):
        raise PromptDeliveryError("Session location has no directory.")
    return {**session, "directory": location["directory"]}


def _normalize_part(part: JsonDict) -> JsonDict:

    result = dict(part)
    timing = part.get("time")
    if isinstance(timing, dict):
        result["time"] = {**timing, "start": timing.get("created"), "end": timing.get("completed")}
    if part.get("type") == "tool":
        state = object_payload(part.get("state"), "Tool state")
        result["tool"] = part.get("name")
        result["state"] = {
            **state,
            "output": state["content"] if "content" in state else state.get("error"),
            "time": {
                "start": (timing["ran"] if "ran" in timing else timing.get("created"))
                if isinstance(timing, dict)
                else None,
                "end": timing.get("completed") if isinstance(timing, dict) else None,
            },
        }
    return result


def normalize_message(message: JsonDict) -> JsonDict:
    kind = message.get("type")
    if not isinstance(kind, str) or not isinstance(message.get("id"), str):
        raise PromptDeliveryError("Session message has no type or id.")
    info = {**message, "role": kind}
    parts: list[JsonDict] = []
    if kind == "assistant":
        content = message.get("content")
        if not isinstance(content, list):
            raise PromptDeliveryError("Assistant message has no content array.")
        parts = [_normalize_part(object_payload(part, "Assistant content")) for part in content]
    elif kind == "user":
        text = message.get("text")
        if not isinstance(text, str):
            raise PromptDeliveryError("User message has no text.")
        parts = [{"type": "text", "text": text}]

    return {"info": info, "parts": parts}


def observed_selection(messages: list[JsonDict]) -> tuple[str | None, JsonDict | None]:
    """Resolve the last actually selected agent and model, not CLI defaults."""
    agent: str | None = None
    model: JsonDict | None = None
    for message in messages:
        info = object_payload(message.get("info"), "Message info")
        kind = info.get("type")
        if kind in ("agent-switched", "assistant"):
            selected = info.get("agent")
            if isinstance(selected, str):
                agent = selected
        if kind in ("model-switched", "assistant"):
            selected = info.get("model")
            if isinstance(selected, dict):
                model = cast(JsonDict, selected)
    return agent, model


class SessionAPI:
    def __init__(self, http: httpx.Client) -> None:
        self.http = http

    @staticmethod
    def detect(http: httpx.Client) -> bool:

        response = http.get("/api/session/active", headers={"Accept": "application/json"})
        if response.status_code == 404:
            return False
        response.raise_for_status()
        content_type = response.headers.get("content-type")
        if content_type is not None and content_type.startswith("text/html"):
            return False
        data_object(response)
        legacy = http.get("/session", headers={"Accept": "application/json"})
        if legacy.status_code == 404:
            return True
        legacy.raise_for_status()
        content_type = legacy.headers.get("content-type")
        if content_type is not None and content_type.startswith("text/html"):
            return True
        if isinstance(legacy.json(), list):
            return False
        raise PromptDeliveryError("Legacy session probe returned neither a session array nor UI.")

    def session(self, session_id: str) -> JsonDict:
        response = self.http.get(f"/api/session/{session_id}")
        if response.status_code == 404:
            raise SessionLookupError(f"Session not found: {session_id}")
        return normalize_session(data_object(response))

    def create(self, title: str, directory: str | None) -> JsonDict:
        payload: JsonDict = {"title": title}
        if directory is not None:
            payload["location"] = {"directory": directory}
        return normalize_session(data_object(self.http.post("/api/session", json=payload)))

    def delete(self, session_id: str) -> None:
        response = self.http.delete(f"/api/session/{session_id}")
        if response.status_code == 404:
            raise SessionLookupError(f"Session not found: {session_id}")
        response.raise_for_status()

    def messages(self, session_id: str) -> list[JsonDict]:
        path = f"/api/session/{session_id}/message"
        params = {"order": "asc", "limit": "50"}
        messages: list[JsonDict] = []
        seen: set[str] = set()
        while True:
            response = self.http.get(path, params=params)
            if response.status_code == 404:
                raise SessionLookupError(f"Session not found: {session_id}")
            page = response_object(response)
            records = page.get("data")
            if not isinstance(records, list):
                raise PromptDeliveryError("Session message response has no data array.")
            messages.extend(
                normalize_message(object_payload(record, "Session message")) for record in records
            )
            cursor = object_payload(page.get("cursor"), "Session message cursor").get("next")
            if cursor is None:
                return messages
            if not isinstance(cursor, str) or not cursor or cursor in seen or not records:
                raise PromptDeliveryError("Invalid or repeated session message cursor.")
            seen.add(cursor)

            params = {"cursor": cursor, "limit": "50"}

    def status(self, session_id: str) -> str:
        active = data_object(self.http.get("/api/session/active"))
        return "running" if session_id in active else "idle"

    def prompt(
        self,
        session_id: str,
        text: str,
        *,
        agent: str | None,
        model: JsonDict | None,
        mode: SubmissionMode,
    ) -> str:
        path = f"/api/session/{session_id}"
        if agent is not None:
            self.http.post(f"{path}/agent", json={"agent": agent}).raise_for_status()
        if model is not None:
            self.http.post(f"{path}/model", json={"model": model}).raise_for_status()
        data = data_object(
            self.http.post(
                f"{path}/prompt", json={"text": text, "resume": mode is not SubmissionMode.QUEUED}
            )
        )
        message_id = data.get("id")
        if not isinstance(message_id, str):
            raise PromptDeliveryError("Server admitted a prompt without a message id.")
        return message_id

    def wait(self, session_id: str) -> None:
        self.http.post(f"/api/experimental/session/{session_id}/wait").raise_for_status()

    def pending(self, session_id: str) -> list[JsonDict]:
        response = self.http.get(f"/api/session/{session_id}/inbox")
        payload = response_object(response).get("data")
        if not isinstance(payload, list):
            raise PromptDeliveryError("Session inbox has no data array.")
        return [object_payload(record, "Session inbox entry") for record in payload]
