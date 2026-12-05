# opencode-manager

`opencode-manager` is a proof-first Python CLI for OpenCode session orchestration.

The main command is `ocm`.

The active CLI contract is summarized in [proof-contract.md](/home/dzack/opencode-plugins/clis/opencode-manager/docs/proof-contract.md).

## Why This Exists

OpenCode already has primitives for creating sessions, continuing sessions, queueing prompts, and exporting transcripts. What it does not provide by itself is a narrow, proof-oriented operator CLI that makes continued-session orchestration explicit and testable.

`opencode-manager` exists to solve that exact gap:

- turn session continuation into a small, documented CLI surface instead of ad hoc HTTP calls
- preserve the real continued-session contract: default prompts resume the agent, while `--no-reply` is the explicit queue-only edge case
- make queued system prompts observable in transcript/session state and prove their later effect on the next real turn
- give plugin and workflow authors a canonical way to prove behavior against an isolated OpenCode instance instead of helper-heavy simulations

In short: this tool is for managing real OpenCode sessions in a way that can be proven from live state, not guessed from mocked transcripts or inferred from optimistic success messages.

It is intentionally narrow:

- prove real session continuation against the canonical isolated OpenCode server
- derive continued-turn identity from live session history
- carry queued system prompts into the next real continued turn

## Install

```bash
uv sync --all-groups
```

## Commands

Prompt-bearing commands take positional arguments.

```bash
ocm one-shot "Reply with ONLY OK."
ocm begin-session "Reply with ONLY READY." --agent opencode-manager-proof
ocm chat ses_123 "Reply with ONLY SECOND_OK."
ocm chat ses_123 "Stay terse." --system
ocm doctor --json
ocm wait ses_123 --json
ocm transcript ses_123 --json
ocm final ses_123 "Reply with ONLY DONE."
ocm delete ses_123
opencode-transcript ses_123
opencode-transcript --input tests/fixtures/transcript-multiturn.json
```

## Workflow Contract

- Public command inputs are validated through strict Pydantic models before orchestration work begins.
- Default continued-session behavior resumes the agent turn.
- `chat --no-reply` is the explicit queue-only edge case.
- `chat --system` records an agent-only system prompt in the transcript; it is carried in session state but is not shown to the user as a visible prompt line.
- A recorded user message without a new assistant turn is not considered success for default continuation.
- Continued turns re-send the observed agent/model identity from the live session transcript.
- `chat --system --no-reply` records an idle queued system message, and the next continued turn carries that queued system prompt into the live `/message` request.
- `doctor` verifies config resolution under standard OpenCode precedence, reports the resolved proof workspace, and optionally checks server reachability.

## Test Runtime

CI runs the legacy live proofs against a checksum-pinned OpenCode 1.18.18 server and the API regression against a separately pinned OpenCode 2.3.2 server. The repo-local `just test` contract assumes a prepared proof environment instead of creating its own sandbox.

```bash
just test
```

`just test` will:

1. lint and typecheck the CLI
2. run the shared Python QC gate from `~/ai-review-ci/justfiles/python.just`
3. execute live proofs if `OPENCODE_BASE_URL` points at a managed proof server while the repo-root [`opencode.json`](/home/dzack/opencode-plugins/clis/opencode-manager/opencode.json) remains in place for standard project config discovery

## Testing Surface

- Legacy live orchestration proofs run against the authenticated, isolated 1.18.18 CI server; the 2.3.2 regression uses its own isolated server.

## Verification

```bash
just test
```

### OpenCode 2.3.2 transcript compatibility

The client detects the v2 session API without mutating server state. On 2.3.2
it reads session and message envelopes at `/api/session/{id}` and
`/api/session/{id}/message`, follows opaque cursors oldest-first, and retains
the server's session-event records separately from user/assistant turns.
Ordinary continued chat uses the selected server-side agent and model and
verifies a new recorded assistant reply after the admitted prompt. Legacy
servers and historical export files continue to use their previous format.
V2 queue-only chat is admitted to the server inbox, rather than projected as
a historical message before execution. The legacy per-turn `--system`
submission contract is not available through the 2.3.2 prompt API.

To reproduce the pinned compatibility test locally, use the official
[2.3.2 release](https://github.com/anomalyco/opencode/releases/tag/v2.3.2):

```bash
OPENCODE_232_BIN=/absolute/path/to/opencode uv run --locked pytest tests/test_v2_live.py -q
```

The test starts an isolated, authenticated OpenCode server and a deterministic
local model provider; it does not use account credentials. It compares the
complete multi-page history with the server's independent export and exercises
the production CLI's transcript and continuation commands.


### Transcripts with no running server

`ocm transcript SESSION_ID` and `opencode-transcript SESSION_ID` first use
the normal configured API. If the implicit local endpoint
(`http://127.0.0.1:4096`) refuses the initial connection, the command runs
the `opencode` executable on your PATH with a private, authenticated
loopback listener, reads the session through the same API, and shuts down
its own server before rendering or writing the output.

Use the same OpenCode installation, working directory and storage
environment as the original session. OpenCode itself resolves its database
(e.g. `OPENCODE_DB`, XDG directories and release-specific defaults); the
command does not search other databases or copy their contents.
`OPENCODE_DB=:memory:` cannot recover sessions after their server stops.

An explicitly set `OPENCODE_BASE_URL` selects that server only, including
when the endpoint is local. Unset it to enable local offline recovery.
Authentication errors, missing sessions, and failures after connecting
are not reasons to open another store. Other workflow commands do not
auto-start a server.
