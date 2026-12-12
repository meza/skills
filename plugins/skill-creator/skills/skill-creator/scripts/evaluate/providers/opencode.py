"""opencode provider for skill evaluation.

Runs turns via `opencode run --format json` against a private standalone
server. The runner pipes each turn's prompt on stdin and opencode treats
stdin as the message when no positional message is given. opencode creates
the session on turn 0 and refuses unknown session ids, so later turns resume
with `-s <session-id>` observed from turn 0's events.

Skills are discovered by opencode from the project-local `.opencode/skills/`
directory the runner prepares in the working directory. Isolation comes from
the process environment: an isolated HOME, an XDG-isolated data/cache tree,
and an OPENCODE_CONFIG restricted to the operator's provider definitions, so
no user-level skills, plugins, MCP servers, or credentials reach the run.

opencode has no filesystem sandbox and no reasoning-effort flag. Restricted
mode therefore means opencode's default permissions with permission requests
auto-rejected (never prompting); unrestricted mode adds `--auto` to approve
anything not explicitly denied.
"""

import json
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import PermissionMode, Provider, TurnResult, minimized_process_env
from ..prompt_format import extract_prompt_sections
from ..telemetry import redact_sensitive_telemetry

OPENCODE_CONFIG_ENV = "OPENCODE_CONFIG"
OPENCODE_DISABLE_EXTERNAL_SKILLS_ENV = "OPENCODE_DISABLE_EXTERNAL_SKILLS"
OPENCODE_CONFIG_SCHEMA = "https://opencode.ai/config.json"
PROVIDERS_CONFIG_KEY = "providers"
SENSITIVE_ACTIONS_FILENAME = "sensitive_actions.jsonl"
_TEXT_EVENT = "text"
_TOOL_USE_EVENT = "tool_use"
_STEP_FINISH_EVENT = "step_finish"
_TRANSCRIPT_SKIPPED_EVENT_TYPES = frozenset(
    {"step_start", _STEP_FINISH_EVENT, "retry", "system", "step-start"}
)


def _find_opencode_executable() -> str:
    """Resolve the opencode executable path for subprocess use on Windows."""
    return (
        shutil.which("opencode")
        or shutil.which("opencode.cmd")
        or shutil.which("opencode.exe")
        or "opencode"
    )


class OpenCodeProvider(Provider):
    """Provider that uses the opencode CLI in non-interactive run mode."""

    def build_command(
        self,
        session_id: str | None,
        session_name: str,
        turn_index: int,
        model: str | None,
        effort: str | None = None,
        working_dir: str | None = None,
        additional_writable_dirs: list[str] | None = None,
        permission_mode: PermissionMode = PermissionMode.RESTRICTED,
    ) -> list[str]:
        # The runner starts the process in the prepared run directory, which
        # is opencode's project root; effort has no opencode run flag.
        del session_name, effort, working_dir, additional_writable_dirs
        cmd = [
            _find_opencode_executable(),
            "run",
            "--format",
            "json",
            "--standalone",
            "--archived",
        ]
        if permission_mode == PermissionMode.UNRESTRICTED:
            cmd.append("--auto")
        if model:
            cmd.extend(["-m", model])
        if turn_index > 0:
            if not session_id:
                raise ValueError("opencode resume requires a session_id after turn 0")
            cmd.extend(["-s", session_id])
        return cmd

    def build_grading_command(
        self,
        model: str | None,
        effort: str | None,
        working_dir: str,
        output_schema: str,
        permission_mode: PermissionMode = PermissionMode.RESTRICTED,
    ) -> list[str]:
        # opencode cannot enforce an output schema; the caller validates the
        # grader's final text against the schema, same contract as Claude.
        del effort, working_dir, output_schema
        return self.build_command(
            session_id=None,
            session_name="grading",
            turn_index=0,
            model=model,
            permission_mode=permission_mode,
        )

    def parse_output(self, stdout: str, prompt: str) -> TurnResult:
        events = _parse_ndjson(stdout)
        return TurnResult(
            response=_extract_response(events),
            transcript=_extract_transcript(events, prompt),
            events=events,
            session_id=_extract_session_id(events),
            duration_ms=_duration_ms(events),
            input_tokens=_sum_tokens(events, "input"),
            output_tokens=_sum_tokens(events, "output"),
            cost_usd=_sum_cost(events),
        )

    @property
    def skill_root(self) -> str:
        return ".opencode"

    @property
    def requires_first_turn_session_id(self) -> bool:
        return True

    @contextmanager
    def process_environment(
        self,
        base_env: dict[str, str],
        run_dir: str,
        artifact_dir,
    ) -> Iterator[dict[str, str]]:
        del run_dir  # skills are prepared in the working directory by the runner
        with tempfile.TemporaryDirectory(prefix="skill-creator-opencode-") as temp_dir:
            root = Path(temp_dir)
            isolated_home = root / "home"
            isolated_home.mkdir()
            config_dir = root / "config"
            config_dir.mkdir()

            source_config = _source_opencode_config(base_env)
            config_text = _providers_only_config_json(source_config)
            config_path = config_dir / "opencode.json"
            config_path.write_text(config_text, encoding="utf-8")
            _write_sensitive_action_event(
                Path(artifact_dir),
                {
                    "type": "opencode.config_staged",
                    "source": str(source_config),
                    "target": str(config_path),
                },
            )

            process_env = _filtered_process_env(base_env, config_text)
            process_env[OPENCODE_CONFIG_ENV] = str(config_path)
            process_env["HOME"] = str(isolated_home)
            for xdg_var, xdg_name in (
                ("XDG_CONFIG_HOME", "xdg-config"),
                ("XDG_DATA_HOME", "xdg-data"),
                ("XDG_CACHE_HOME", "xdg-cache"),
            ):
                xdg_dir = root / xdg_name
                xdg_dir.mkdir()
                process_env[xdg_var] = str(xdg_dir)
            process_env[OPENCODE_DISABLE_EXTERNAL_SKILLS_ENV] = "1"
            try:
                yield process_env
            finally:
                _write_sensitive_action_event(
                    Path(artifact_dir),
                    {"type": "opencode.config_removed", "target": str(config_path)},
                )


def _source_opencode_config(base_env: dict[str, str]) -> Path:
    """Locate the operator's opencode config without reading secret values."""
    configured = (base_env.get(OPENCODE_CONFIG_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser()
    home = base_env.get("HOME") or base_env.get("USERPROFILE")
    if home:
        return Path(home).expanduser() / ".config" / "opencode" / "opencode.json"
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _providers_only_config_json(source_config: Path) -> str:
    """Return a config containing only the operator's provider definitions.

    Every other config section (default model, skills paths, MCP servers,
    agents, permissions) is dropped so the eval run cannot inherit operator
    environment beyond model endpoints and credentials.
    """
    if not source_config.is_file():
        raise RuntimeError(
            f"opencode configuration not found at {source_config}; set "
            f"{OPENCODE_CONFIG_ENV} to an opencode.json that defines a "
            f"{PROVIDERS_CONFIG_KEY} section"
        )
    try:
        config = json.loads(source_config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Unable to read opencode configuration from {source_config}"
        ) from error
    providers = config.get(PROVIDERS_CONFIG_KEY) if isinstance(config, dict) else None
    if not isinstance(providers, dict) or not providers:
        raise RuntimeError(
            f"opencode configuration at {source_config} must define a "
            f"non-empty {PROVIDERS_CONFIG_KEY} section"
        )
    return json.dumps(
        {"$schema": OPENCODE_CONFIG_SCHEMA, PROVIDERS_CONFIG_KEY: providers},
        indent=2,
    )


def _declared_credential_env_names(config_text: str) -> tuple[str, ...]:
    """Env var names the staged config's providers declare as credentials."""
    try:
        config = json.loads(config_text)
    except json.JSONDecodeError:
        return ()
    providers = config.get(PROVIDERS_CONFIG_KEY)
    if not isinstance(providers, dict):
        return ()
    names: list[str] = []
    for provider in providers.values():
        names.extend(_provider_env_names(provider))
    return tuple(names)


def _provider_env_names(provider: object) -> list[str]:
    if not isinstance(provider, dict):
        return []
    declared = provider.get("env")
    if not isinstance(declared, list):
        return []
    return [name for name in declared if isinstance(name, str)]


def _filtered_process_env(base_env: dict[str, str], config_text: str) -> dict[str, str]:
    """Minimized env plus exactly the credential vars the providers declare."""
    process_env = minimized_process_env(base_env)
    for name in _declared_credential_env_names(config_text):
        value = base_env.get(name)
        if value is not None:
            process_env[name] = value
    return process_env


def _write_sensitive_action_event(artifact_dir: Path, event: dict[str, str]) -> None:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    with (artifact_dir / SENSITIVE_ACTIONS_FILENAME).open(
        "a",
        encoding="utf-8",
    ) as audit_file:
        audit_file.write(json.dumps(event))
        audit_file.write("\n")


def _parse_ndjson(raw_output: str) -> list[dict]:
    """Parse newline-delimited opencode JSON events into a list of dicts."""
    events = []
    for line_number, line in enumerate(raw_output.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append(_parse_warning_event(line_number, line))
    return events


def _parse_warning_event(line_number: int, content: str) -> dict:
    return {
        "type": "provider.parse_warning",
        "provider": "opencode",
        "line": line_number,
        "message": "Malformed JSON event",
        "content": redact_sensitive_telemetry(content),
    }


def _extract_session_id(events: list[dict]) -> str | None:
    for event in events:
        session_id = event.get("sessionID")
        if session_id:
            return str(session_id)
    return None


def _text_parts_by_message(events: list[dict]) -> dict[str, list[str]]:
    """Group text-event parts by message id, preserving event order."""
    grouped: dict[str, list[str]] = {}
    for event in events:
        record = _text_event_record(event)
        if record is None:
            continue
        message_id, text = record
        grouped.setdefault(message_id, []).append(text)
    return grouped


def _text_event_record(event: dict) -> tuple[str, str] | None:
    """Return (message id, text) for a text event, or None when not one."""
    if event.get("type") != _TEXT_EVENT:
        return None
    part = event.get("part")
    if not isinstance(part, dict):
        return None
    text = part.get("text")
    if not text:
        return None
    message_id = event.get("messageID") or part.get("messageID") or ""
    return str(message_id), str(text)


def _extract_response(events: list[dict]) -> str:
    """Return the final assistant message text for the turn.

    Intermediate narration between tool calls stays in the transcript; the
    response is the last message that carried text, matching what the
    grader's 'final response' expectations read.
    """
    grouped = _text_parts_by_message(events)
    if not grouped:
        return ""
    last_message_id = list(grouped)[-1]
    return "\n\n".join(grouped[last_message_id])


def _duration_ms(events: list[dict]) -> int:
    timestamps = [
        event["timestamp"]
        for event in events
        if isinstance(event.get("timestamp"), int)
    ]
    if len(timestamps) < 2:
        return 0
    return max(timestamps) - min(timestamps)


def _step_finish_parts(events: list[dict]) -> list[dict]:
    parts = []
    for event in events:
        if event.get("type") != _STEP_FINISH_EVENT:
            continue
        part = event.get("part")
        if isinstance(part, dict):
            parts.append(part)
    return parts


def _sum_tokens(events: list[dict], kind: str) -> int:
    return sum(_step_token_values(part, kind) for part in _step_finish_parts(events))


def _step_token_values(part: dict, kind: str) -> int:
    tokens = part.get("tokens")
    if not isinstance(tokens, dict):
        return 0
    if kind == "input":
        return _int_or_zero(tokens.get("input")) + _cache_read_tokens(tokens)
    if kind == "output":
        return _int_or_zero(tokens.get("output"))
    return 0


def _cache_read_tokens(tokens: dict) -> int:
    cache = tokens.get("cache")
    if not isinstance(cache, dict):
        return 0
    return _int_or_zero(cache.get("read"))


def _int_or_zero(value: int | float | str | None) -> int:
    return int(value) if value else 0


def _sum_cost(events: list[dict]) -> float:
    total = 0.0
    for part in _step_finish_parts(events):
        cost = part.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total += float(cost)
    return total


def _extract_transcript(events: list[dict], prompt: str) -> str:
    """Build a readable transcript from opencode JSON events.

    Format matches what the grader expects:
    [USER INPUT], [TOOL CALL], [TOOL RESULT], [ASSISTANT TEXT]
    """
    sections = [
        f"{label}\n{content}" for label, content in extract_prompt_sections(prompt)
    ]

    for event in events:
        sections.extend(_event_transcript_sections(event))

    return "\n\n".join(sections)


def _event_transcript_sections(event: dict) -> list[str]:
    event_type = event.get("type")
    if event_type in _TRANSCRIPT_SKIPPED_EVENT_TYPES:
        return []
    if event_type == _TEXT_EVENT:
        return _text_sections(event)
    if event_type == _TOOL_USE_EVENT:
        return _tool_use_sections(event)
    return [json.dumps(event, indent=2)]


def _text_sections(event: dict) -> list[str]:
    part = event.get("part")
    if not isinstance(part, dict):
        return []
    text = part.get("text")
    if not text:
        return []
    return [f"[ASSISTANT TEXT]\n{text}"]


def _tool_use_sections(event: dict) -> list[str]:
    part = event.get("part")
    if not isinstance(part, dict):
        return []
    tool = part.get("tool") or part.get("name") or "unknown"
    state = part.get("state")
    state = state if isinstance(state, dict) else {}
    tool_input = state.get("input")
    sections = [f"[TOOL CALL] {tool}\n{json.dumps(tool_input, indent=2, default=str)}"]
    output = state.get("output")
    if output:
        sections.append(f"[TOOL RESULT]\n{output}")
    return sections
