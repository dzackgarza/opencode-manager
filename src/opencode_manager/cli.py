"""Cyclopts CLI for proof-first OpenCode workflows."""

from __future__ import annotations

import json as json_lib
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import gettempdir
from typing import Annotated

import httpx
from cyclopts import App, Parameter

from .client import (
    JsonDict,
    OpenCodeManagerClient,
    SubmissionRequest,
    WaitConfig,
    assistant_texts,
    latest_message_role,
)
from .config import auth_headers, base_url, default_session_context
from .contracts import (
    BeginSessionCommand,
    ContinuedPromptCommand,
    DeleteCommand,
    DoctorCheck,
    DoctorCommand,
    DoctorReport,
    FinalCommand,
    OneShotCommand,
    TranscriptCommand,
    WaitCommand,
    validate_base_url,
)
from .errors import OpxError
from .transcript import RenderOptions, render_transcript_json, render_transcript_markdown
from .transcript_source import fetch_transcript
from .v2 import SessionAPI

app = App(
    name="ocm",
    help=("Proof-first workflow CLI for managing real OpenCode sessions and proving continued-session behavior from live state."),
)


def _configure_logging() -> None:
    if logging.getLogger().handlers:
        return
    level_name = os.environ.get("OPX_LOG", "").strip().upper()
    level = getattr(logging, level_name, logging.WARNING)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _session_handle(session: dict[str, object]) -> dict[str, object]:
    return {
        "directory": session.get("directory"),
        "sessionID": session["id"],
        "workspaceID": session.get("workspaceID"),
    }


def _write_stdout_line(value: str) -> None:
    sys.stdout.write(f"{value}\n")


def _write_stderr_line(value: str) -> None:
    sys.stderr.write(f"{value}\n")


def _project_config_path(start: Path | None = None) -> Path | None:
    current = (start or Path.cwd()).expanduser().resolve()
    while True:
        candidate = current / "opencode.json"
        if candidate.is_file():
            return candidate
        if (current / ".git").exists() or current.parent == current:
            return None
        current = current.parent


def _proof_workspace_path(start: Path | None = None) -> Path:
    project_config = _project_config_path(start)
    if project_config is not None:
        return project_config.parent
    return (start or Path.cwd()).expanduser().resolve()


def _global_config_path() -> Path:
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config_home:
        return Path(xdg_config_home).expanduser().resolve() / "opencode" / "opencode.json"
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _resolved_config_path(start: Path | None = None) -> tuple[str, Path]:
    project_config = _project_config_path(start)
    if project_config is not None:
        return "project", project_config
    explicit = os.environ.get("OPENCODE_CONFIG", "").strip()
    if explicit:
        return "custom", Path(explicit).expanduser().resolve()
    return "global", _global_config_path()


def _project_default_agent(start: Path | None = None) -> str | None:
    project_config = _project_config_path(start)
    if project_config is None:
        return None
    try:
        payload = json_lib.loads(project_config.read_text(encoding="utf-8"))
    except (OSError, json_lib.JSONDecodeError) as exc:
        raise OpxError(f"Failed to parse project OpenCode config at {project_config}: {exc}") from exc
    if not isinstance(payload, dict):
        return None
    default_agent = payload.get("default_agent")
    if not isinstance(default_agent, str):
        return None
    value = default_agent.strip()
    return value or None


def _doctor_checks(resolved_base_url: str, config_origin: str, config_path: Path, proof_workspace: Path) -> list[DoctorCheck]:
    config_label = {
        "project": "project",
        "custom": "custom override",
        "global": "global",
    }[config_origin]
    return [
        DoctorCheck(
            name="base_url",
            ok=True,
            detail=f"Using OpenCode base URL {resolved_base_url}.",
        ),
        DoctorCheck(
            name="config_path",
            ok=config_path.is_file(),
            detail=(
                f"Resolved {config_label} OpenCode config at {config_path}." if config_path.is_file() else f"Resolved {config_label} OpenCode config is missing: {config_path}."
            ),
        ),
        DoctorCheck(
            name="proof_workspace",
            ok=proof_workspace.is_dir(),
            detail=f"Proof workspace resolves to {proof_workspace}.",
        ),
    ]


def _server_checks(command: DoctorCommand, resolved_base_url: str) -> list[DoctorCheck]:
    if command.skip_server_check:
        return [
            DoctorCheck(
                name="server_checks",
                ok=True,
                detail="Server reachability checks skipped by request.",
            )
        ]
    checks: list[DoctorCheck] = []
    with httpx.Client(
        base_url=resolved_base_url,
        headers=auth_headers(),
        timeout=command.timeout_sec,
        follow_redirects=True,
    ) as client:
        try:
            path = "/api/session/active" if SessionAPI.detect(client) else "/session"
            checks.append(DoctorCheck(name="server_app", ok=True, detail=f"{path} returned valid session data."))
        except (httpx.HTTPError, OpxError) as exc:
            checks.append(DoctorCheck(name="server_app", ok=False, detail=f"Session API check failed: {exc}"))
        try:
            response = client.get("/global/health", headers={"Accept": "application/json"})
            checks.append(DoctorCheck(name="server_health", ok=response.status_code == 200, detail=f"/global/health returned {response.status_code}."))
        except httpx.HTTPError as exc:
            checks.append(DoctorCheck(name="server_health", ok=False, detail=f"/global/health failed: {exc}"))
    return checks


def _doctor_report(command: DoctorCommand) -> DoctorReport:
    cwd = Path.cwd().resolve()
    resolved_base_url = validate_base_url(base_url())
    config_origin, config_path = _resolved_config_path(cwd)
    proof_workspace = _proof_workspace_path(cwd)
    checks = _doctor_checks(resolved_base_url, config_origin, config_path, proof_workspace)
    checks.extend(_server_checks(command, resolved_base_url))

    return DoctorReport(
        base_url=resolved_base_url,
        cwd=str(cwd),
        config_origin=config_origin,
        config_path=str(config_path),
        proof_workspace=str(proof_workspace),
        checks=checks,
    )


def _render_live_transcript(client: OpenCodeManagerClient, command: TranscriptCommand) -> str:
    return _render_export(client.transcript_export(command.session_id), command)


def _render_export(exported: JsonDict, command: TranscriptCommand) -> str:
    if command.json_output:
        return json_lib.dumps(render_transcript_json(exported), indent=2)
    return render_transcript_markdown(exported, RenderOptions(saved_copy_path=command.output))


def _write_transcript_output(content: str, command: TranscriptCommand) -> None:
    if command.tee_temp:
        suffix = ".json" if content.lstrip().startswith("{") else ".md"
        stamp = int(datetime.now(tz=UTC).timestamp())
        temp_path = Path(gettempdir()) / f"opencode-transcript-{stamp}{suffix}"
        temp_path.write_text(content, encoding="utf-8")
        sys.stdout.write(content)
        return

    if command.output:
        resolved = Path(command.output).resolve()
        resolved.write_text(content, encoding="utf-8")
        _write_stdout_line(str(resolved))
        return

    sys.stdout.write(content)


@app.command(name="one-shot")
def one_shot(command: Annotated[OneShotCommand, Parameter(name="*")]) -> None:
    """Create a session, run a complete turn (including tool calls), print result, and delete it."""
    with OpenCodeManagerClient() as client:
        session = client.create_session(title=f"ocm:one-shot:{datetime.now(tz=UTC).isoformat()}")
        session_id = str(session["id"])
        context = client.session_context(session_id)
        selected_agent = command.agent or _project_default_agent(Path.cwd())
        try:
            client.submit_prompt_no_wait(
                session_id,
                SubmissionRequest(
                    prompt=command.prompt,
                    visibility="chat",
                    agent=selected_agent,
                    model=command.model,
                    context=context,
                ),
            )
            result = client.wait_until_idle(
                session_id,
                wait=WaitConfig(require_new_assistant=True),
                context=context,
            )
            if command.transcript:
                sys.stdout.write(_render_live_transcript(client, TranscriptCommand(session_id=session_id)))
                return
            if not result.assistant_message:
                raise OpxError(f"No assistant reply was recorded for one-shot session {session_id}.")
            _write_stdout_line(result.assistant_message)
        finally:
            client.delete_session(session_id, context=context)


@app.command(name="begin-session")
def begin_session(command: Annotated[BeginSessionCommand, Parameter(name="*")]) -> None:
    """Create a session and submit the opening prompt. Use `ocm wait` to block until idle."""
    with OpenCodeManagerClient() as client:
        session = client.create_session(title=f"ocm:session:{datetime.now(tz=UTC).isoformat()}")
        session_id = str(session["id"])
        context = default_session_context()
        selected_agent = command.agent or _project_default_agent(Path.cwd())
        try:
            client.submit_prompt_no_wait(
                session_id,
                SubmissionRequest(
                    prompt=command.prompt,
                    visibility="chat",
                    agent=selected_agent,
                    model=command.model,
                    context=context,
                ),
            )
        except Exception:
            client.delete_session(session_id, context=context)
            raise

        if command.json_output:
            _write_stdout_line(json_lib.dumps(_session_handle(session), indent=2))
            return
        _write_stdout_line(session_id)


@app.command
def chat(command: Annotated[ContinuedPromptCommand, Parameter(name="*")]) -> None:
    """Continue a session with a user-visible prompt or an agent-only system prompt."""
    with OpenCodeManagerClient() as client:
        submit = client.queue_prompt if command.no_reply else client.submit_prompt
        result = submit(
            command.session_id,
            SubmissionRequest(
                prompt=command.prompt,
                visibility=command.visibility,
            ),
        )
        if command.json_output:
            _write_stdout_line(
                json_lib.dumps(
                    {
                        "assistantMessage": result.assistant_message,
                        "mode": "queued" if command.no_reply else "continued",
                        "sessionID": result.session_id,
                        "visibility": command.visibility,
                    },
                    indent=2,
                )
            )
            return
        if result.assistant_message:
            _write_stdout_line(result.assistant_message)
            return
        _write_stdout_line(command.session_id)


@app.command
def wait(command: Annotated[WaitCommand, Parameter(name="*")], *, timeout_sec: float = 180.0) -> None:
    """Wait until the session becomes idle and return the latest assistant reply when present."""
    command = WaitCommand.model_validate({**command.model_dump(), "timeout_sec": timeout_sec})
    with OpenCodeManagerClient() as client:
        messages = client.list_messages(command.session_id)
        initial_assistant_count = len(assistant_texts(messages))
        result = client.wait_until_idle(
            command.session_id,
            timeout_sec=command.timeout_sec,
            wait=WaitConfig(initial_assistant_count=initial_assistant_count),
        )
        final_messages = client.list_messages(command.session_id)
        new_assistant_message = None
        if len(assistant_texts(final_messages)) > initial_assistant_count:
            new_assistant_message = assistant_texts(final_messages)[-1]
        elif latest_message_role(final_messages) == "assistant":
            texts = assistant_texts(final_messages)
            new_assistant_message = texts[-1] if texts else None
        if command.json_output:
            _write_stdout_line(
                json_lib.dumps(
                    {
                        "assistantMessage": new_assistant_message,
                        "sessionID": result.session_id,
                        "stableForSeconds": round(result.stable_for_seconds, 3),
                        "updatedAt": result.updated_at,
                    },
                    indent=2,
                )
            )
            return
        if new_assistant_message:
            _write_stdout_line(new_assistant_message)
            return
        _write_stdout_line(f"Session {command.session_id} is idle.")


@app.command
def transcript(command: Annotated[TranscriptCommand, Parameter(name="*")]) -> None:
    """Render the canonical transcript for a live or persisted local session."""
    _write_transcript_output(_render_export(fetch_transcript(command.session_id), command), command)


@app.command
def final(command: Annotated[FinalCommand, Parameter(name="*")]) -> None:
    """Continue one final turn, print the result, and delete the session."""
    with OpenCodeManagerClient() as client:
        context = client.session_context(command.session_id)
        try:
            client.submit_prompt(
                command.session_id,
                SubmissionRequest(
                    prompt=command.prompt,
                    visibility="chat",
                    context=context,
                ),
            )
            if command.transcript:
                sys.stdout.write(_render_live_transcript(client, TranscriptCommand(session_id=command.session_id)))
                return
            messages = client.list_messages(command.session_id, context=context)
            assistant_message = assistant_texts(messages)
            if not assistant_message:
                raise OpxError(f"No assistant reply was recorded before deleting session {command.session_id}.")
            _write_stdout_line(assistant_message[-1])
        finally:
            client.delete_session(command.session_id, context=context)


@app.command
def delete(session_id: str) -> None:
    """Delete a prolonged session explicitly."""
    command = DeleteCommand.model_validate({"session_id": session_id})
    with OpenCodeManagerClient() as client:
        client.delete_session(command.session_id)
    _write_stdout_line(command.session_id)


@app.command
def doctor(command: Annotated[DoctorCommand | None, Parameter(name="*")] = None, *, timeout_sec: float = 5.0) -> None:
    """Verify local CLI setup, config resolution, and optional server reachability."""
    command = DoctorCommand.model_validate({**(command or DoctorCommand()).model_dump(), "timeout_sec": timeout_sec})
    report = _doctor_report(command)
    if command.json_output:
        _write_stdout_line(json_lib.dumps(report.as_json(), indent=2))
    else:
        _write_stdout_line(f"base-url: {report.base_url}")
        _write_stdout_line(f"cwd: {report.cwd}")
        _write_stdout_line(f"config-origin: {report.config_origin}")
        _write_stdout_line(f"config-path: {report.config_path}")
        _write_stdout_line(f"proof-workspace: {report.proof_workspace}")
        for check in report.checks:
            status = "ok" if check.ok else "fail"
            _write_stdout_line(f"{status}: {check.name}: {check.detail}")
    if not report.ok:
        raise OpxError("Doctor found one or more setup problems.")


def main() -> None:
    _configure_logging()
    try:
        app()
    except OpxError as exc:
        _write_stderr_line(f"Error: {exc}")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
