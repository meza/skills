import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.evaluate.providers import PermissionMode
from scripts.evaluate.providers import opencode as opencode_provider
from scripts.evaluate.providers.opencode import OpenCodeProvider

FAKE_OPENCODE = "/fake/bin/opencode"


def _patched_executable():
    return mock.patch.object(
        opencode_provider.shutil, "which", return_value=FAKE_OPENCODE
    )


class OpenCodeProviderCommandTests(unittest.TestCase):
    def test_build_command_starts_archived_json_run_on_private_server(self):
        with _patched_executable():
            command = OpenCodeProvider().build_command(
                session_id=None,
                session_name="session",
                turn_index=0,
                model="serenity/model-x",
            )

        self.assertEqual(
            command,
            [
                FAKE_OPENCODE,
                "run",
                "--format",
                "json",
                "--standalone",
                "--archived",
                "-m",
                "serenity/model-x",
            ],
        )

    def test_build_command_omits_model_when_unspecified(self):
        with _patched_executable():
            command = OpenCodeProvider().build_command(
                session_id=None,
                session_name="session",
                turn_index=0,
                model=None,
            )

        self.assertNotIn("-m", command)

    def test_build_command_resumes_observed_session(self):
        with _patched_executable():
            command = OpenCodeProvider().build_command(
                session_id="ses_abc123",
                session_name="session",
                turn_index=1,
                model="serenity/model-x",
            )

        self.assertIn("-s", command)
        self.assertEqual(command[command.index("-s") + 1], "ses_abc123")

    def test_build_command_rejects_resume_without_session_id(self):
        with _patched_executable(), self.assertRaisesRegex(
            ValueError,
            "opencode resume requires a session_id after turn 0",
        ):
            OpenCodeProvider().build_command(
                session_id=None,
                session_name="session",
                turn_index=1,
                model=None,
            )

    def test_restricted_mode_does_not_auto_approve(self):
        with _patched_executable():
            command = OpenCodeProvider().build_command(
                session_id=None,
                session_name="session",
                turn_index=0,
                model=None,
                permission_mode=PermissionMode.RESTRICTED,
            )

        self.assertNotIn("--auto", command)

    def test_unrestricted_mode_auto_approves_every_command(self):
        with _patched_executable():
            provider = OpenCodeProvider()
            commands = [
                provider.build_command(
                    session_id=None,
                    session_name="session",
                    turn_index=0,
                    model=None,
                    permission_mode=PermissionMode.UNRESTRICTED,
                ),
                provider.build_command(
                    session_id="ses_abc123",
                    session_name="session",
                    turn_index=1,
                    model=None,
                    permission_mode=PermissionMode.UNRESTRICTED,
                ),
                provider.build_grading_command(
                    model=None,
                    effort=None,
                    working_dir="/tmp/run",
                    output_schema="/tmp/schema.json",
                    permission_mode=PermissionMode.UNRESTRICTED,
                ),
            ]

        for command in commands:
            self.assertIn("--auto", command)

    def test_grading_command_has_no_session_and_forwards_model(self):
        with _patched_executable():
            command = OpenCodeProvider().build_grading_command(
                model="serenity/model-x",
                effort="high",
                working_dir="/tmp/run",
                output_schema="/tmp/schema.json",
            )

        self.assertNotIn("-s", command)
        self.assertIn("-m", command)
        self.assertEqual(command[command.index("-m") + 1], "serenity/model-x")

    def test_provider_metadata_matches_opencode_skill_layout(self):
        provider = OpenCodeProvider()

        self.assertEqual(provider.skill_root, ".opencode")
        self.assertTrue(provider.requires_first_turn_session_id)

    def test_find_opencode_executable_prefers_path_then_windows_names(self):
        with mock.patch.object(
            opencode_provider.shutil,
            "which",
            side_effect=[FAKE_OPENCODE, None],
        ):
            self.assertEqual(
                opencode_provider._find_opencode_executable(), FAKE_OPENCODE
            )

        with mock.patch.object(
            opencode_provider.shutil,
            "which",
            side_effect=[None, "C:\\opencode.cmd", None],
        ):
            self.assertEqual(
                opencode_provider._find_opencode_executable(), "C:\\opencode.cmd"
            )

        with mock.patch.object(opencode_provider.shutil, "which", return_value=None):
            self.assertEqual(opencode_provider._find_opencode_executable(), "opencode")


class OpenCodeProviderParseTests(unittest.TestCase):
    def _full_stream(self) -> str:
        return "\n".join(
            [
                "",
                "not json TOKEN=***",
                json.dumps(
                    {
                        "type": "step_start",
                        "timestamp": 1000,
                        "sessionID": "ses_1",
                        "part": {"type": "step-start"},
                    }
                ),
                json.dumps(
                    {
                        "type": "text",
                        "timestamp": 1100,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "text",
                            "messageID": "msg_1",
                            "text": "Let me inspect that.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1200,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "tool",
                            "messageID": "msg_1",
                            "tool": "bash",
                            "state": {
                                "status": "completed",
                                "input": {"command": "git diff --staged"},
                                "output": "diff --git a/x b/x",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "timestamp": 1300,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "step-finish",
                            "reason": "tool-calls",
                            "cost": 0.01,
                            "tokens": {
                                "input": 100,
                                "output": 20,
                                "cache": {"read": 30, "write": 5},
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "text",
                        "timestamp": 1400,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "text",
                            "messageID": "msg_2",
                            "text": "refactor: final answer",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "timestamp": 1500,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "step-finish",
                            "reason": "stop",
                            "cost": 0.02,
                            "tokens": {
                                "input": 50,
                                "output": 10,
                                "cache": {"read": 0, "write": 0},
                            },
                        },
                    }
                ),
            ]
        )

    def test_parse_output_extracts_response_transcript_session_and_usage(self):
        result = OpenCodeProvider().parse_output(self._full_stream(), "Do it")

        # The response is the final message; intermediate narration stays in
        # the transcript only.
        self.assertEqual(result.response, "refactor: final answer")
        self.assertEqual(result.session_id, "ses_1")
        self.assertEqual(result.input_tokens, 180)  # (100+30) + (50+0)
        self.assertEqual(result.output_tokens, 30)  # 20 + 10
        self.assertAlmostEqual(result.cost_usd, 0.03)
        self.assertEqual(result.duration_ms, 500)  # 1500 - 1000

        self.assertIn("[USER INPUT]\nDo it", result.transcript)
        self.assertIn("[ASSISTANT TEXT]\nLet me inspect that.", result.transcript)
        self.assertIn("[TOOL CALL] bash\n", result.transcript)
        self.assertIn('"command": "git diff --staged"', result.transcript)
        self.assertIn("[TOOL RESULT]\ndiff --git a/x b/x", result.transcript)
        self.assertIn("[ASSISTANT TEXT]\nrefactor: final answer", result.transcript)
        # Lifecycle events stay out of the transcript but remain in events.
        self.assertNotIn("step-finish", result.transcript)
        self.assertEqual(
            result.events[0],
            {
                "type": "provider.parse_warning",
                "provider": "opencode",
                "line": 2,
                "message": "Malformed JSON event",
                "content": "not json TOKEN=[REDACTED]",
            },
        )

    def test_parse_output_joins_multi_part_final_message(self):
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "text",
                        "timestamp": 1,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "text",
                            "messageID": "msg_1",
                            "text": "first part",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "text",
                        "timestamp": 2,
                        "sessionID": "ses_1",
                        "part": {
                            "type": "text",
                            "messageID": "msg_1",
                            "text": "second part",
                        },
                    }
                ),
            ]
        )

        result = OpenCodeProvider().parse_output(stdout, "Do it")

        self.assertEqual(result.response, "first part\n\nsecond part")

    def test_parse_output_handles_empty_and_partial_streams(self):
        result = OpenCodeProvider().parse_output("", "Do it")

        self.assertEqual(result.response, "")
        self.assertIsNone(result.session_id)
        self.assertEqual(result.input_tokens, 0)
        self.assertEqual(result.output_tokens, 0)
        self.assertEqual(result.cost_usd, 0.0)
        self.assertEqual(result.duration_ms, 0)
        self.assertEqual(result.transcript, "[USER INPUT]\nDo it")

    def test_parse_output_tool_without_result_omits_result_section(self):
        stdout = json.dumps(
            {
                "type": "tool_use",
                "timestamp": 1,
                "sessionID": "ses_1",
                "part": {
                    "type": "tool",
                    "tool": "read",
                    "state": {"status": "pending", "input": {"path": "x"}},
                },
            }
        )

        result = OpenCodeProvider().parse_output(stdout, "Do it")

        self.assertIn("[TOOL CALL] read\n", result.transcript)
        self.assertNotIn("[TOOL RESULT]", result.transcript)

    def test_parse_output_preserves_unknown_event_shape(self):
        event = {"type": "future_event", "detail": {"kept": True}}
        stdout = json.dumps(event)

        result = OpenCodeProvider().parse_output(stdout, "Do it")

        self.assertIn(json.dumps(event, indent=2), result.transcript)


class OpenCodeProviderEnvironmentTests(unittest.TestCase):
    def _source_config(self, temp_path: Path) -> Path:
        config_path = temp_path / "opencode.json"
        config_path.write_text(
            json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "model": "operator-default/model",
                    "skills": {"paths": ["~/secret-skills"]},
                    "mcp": {"leak": {"type": "local"}},
                    "providers": {
                        "serenity": {
                            "name": "Serenity",
                            "env": ["TEST_PROVIDER_API_KEY"],
                            "package": "@opencode/ai/providers/openai-compatible",
                            "settings": {"baseURL": "http://proxy.example/v1"},
                            "models": {"model-x": {"name": "Model X"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return config_path

    def test_process_environment_isolates_home_and_stages_providers_only_config(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            source_config = self._source_config(temp_path)
            user_home = temp_path / "user-home"
            user_home.mkdir()
            artifact_dir = temp_path / "artifacts"

            with OpenCodeProvider().process_environment(
                {
                    "HOME": str(user_home),
                    "OPENCODE_CONFIG": str(source_config),
                    "TEST_PROVIDER_API_KEY": "provider-***",
                    "GITHUB_TOKEN": "github-secret",
                    "KEEP": "present",
                },
                str(temp_path / "run"),
                artifact_dir,
            ) as env:
                isolated_home = Path(env["HOME"])
                staged_config = Path(env["OPENCODE_CONFIG"])

                self.assertNotEqual(isolated_home, user_home)
                self.assertTrue(isolated_home.is_dir())
                self.assertFalse(isolated_home.is_relative_to(temp_path / "run"))
                self.assertEqual(env["KEEP"], "present")
                self.assertEqual(env["TEST_PROVIDER_API_KEY"], "provider-***")
                self.assertNotIn("GITHUB_TOKEN", env)
                self.assertEqual(env["OPENCODE_DISABLE_EXTERNAL_SKILLS"], "1")
                for xdg_var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
                    self.assertTrue(Path(env[xdg_var]).is_dir())

                staged = json.loads(staged_config.read_text(encoding="utf-8"))
                self.assertEqual(staged["$schema"], "https://opencode.ai/config.json")
                self.assertIn("serenity", staged["providers"])
                # Operator environment beyond provider definitions never stages.
                self.assertNotIn("model", staged)
                self.assertNotIn("skills", staged)
                self.assertNotIn("mcp", staged)

            self.assertFalse(isolated_home.exists())

    def test_process_environment_writes_config_audit_events(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            source_config = self._source_config(temp_path)
            artifact_dir = temp_path / "artifacts"

            with OpenCodeProvider().process_environment(
                {"OPENCODE_CONFIG": str(source_config)},
                str(temp_path / "run"),
                artifact_dir,
            ):
                pass

            audit_log = artifact_dir / "sensitive_actions.jsonl"
            audit_events = [
                json.loads(line)
                for line in audit_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]

            self.assertEqual(audit_events[0]["type"], "opencode.config_staged")
            self.assertEqual(audit_events[0]["source"], str(source_config))
            self.assertEqual(audit_events[1]["type"], "opencode.config_removed")
            self.assertEqual(audit_events[1]["target"], audit_events[0]["target"])
            self.assertNotIn("provider-***", audit_log.read_text(encoding="utf-8"))

    def test_process_environment_cleans_up_when_run_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            source_config = self._source_config(temp_path)
            artifact_dir = temp_path / "artifacts"

            with self.assertRaises(RuntimeError):
                with OpenCodeProvider().process_environment(
                    {"OPENCODE_CONFIG": str(source_config)},
                    str(temp_path / "run"),
                    artifact_dir,
                ) as env:
                    isolated_home = Path(env["HOME"])
                    self.assertTrue(isolated_home.exists())
                    raise RuntimeError("run failed")

            self.assertFalse(isolated_home.exists())
            audit_log = artifact_dir / "sensitive_actions.jsonl"
            self.assertIn(
                "opencode.config_removed", audit_log.read_text(encoding="utf-8")
            )

    def test_process_environment_requires_operators_provider_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            with self.assertRaisesRegex(RuntimeError, "configuration not found"):
                with OpenCodeProvider().process_environment(
                    {
                        "HOME": str(temp_path / "missing-home"),
                        "OPENCODE_CONFIG": str(temp_path / "missing.json"),
                    },
                    str(temp_path / "run"),
                    temp_path / "artifacts",
                ):
                    pass

    def test_process_environment_rejects_config_without_providers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            config_path = temp_path / "opencode.json"
            config_path.write_text(
                json.dumps({"$schema": "https://opencode.ai/config.json"}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(RuntimeError, "non-empty providers"):
                with OpenCodeProvider().process_environment(
                    {"OPENCODE_CONFIG": str(config_path)},
                    str(temp_path / "run"),
                    temp_path / "artifacts",
                ):
                    pass

    def test_process_environment_reports_unreadable_config_without_content(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            config_path = temp_path / "opencode.json"
            config_path.write_text("not json TOKEN=***", encoding="utf-8")

            with self.assertRaises(RuntimeError) as raised:
                with OpenCodeProvider().process_environment(
                    {"OPENCODE_CONFIG": str(config_path)},
                    str(temp_path / "run"),
                    temp_path / "artifacts",
                ):
                    pass

            self.assertNotIn("secret-value", str(raised.exception))

    def test_source_opencode_config_prefers_env_then_home(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            explicit = temp_path / "explicit.json"

            self.assertEqual(
                opencode_provider._source_opencode_config(
                    {
                        "OPENCODE_CONFIG": str(explicit),
                        "HOME": str(temp_path / "other"),
                    }
                ),
                explicit,
            )
            self.assertEqual(
                opencode_provider._source_opencode_config({"HOME": str(temp_path)}),
                temp_path / ".config" / "opencode" / "opencode.json",
            )


class OpenCodeProviderHelperTests(unittest.TestCase):
    def test_declared_credential_env_names_survives_malformed_config(self):
        self.assertEqual(
            opencode_provider._declared_credential_env_names("not json"), ()
        )
        self.assertEqual(
            opencode_provider._declared_credential_env_names(
                json.dumps({"providers": []})
            ),
            (),
        )

    def test_declared_credential_env_names_filters_malformed_provider_entries(self):
        config_text = json.dumps(
            {
                "providers": {
                    "good": {"env": ["GOOD_API_KEY", 42, None]},
                    "not-a-dict": "skip me",
                    "no-env": {},
                    "env-not-list": {"env": "SINGLE_NAME"},
                }
            }
        )

        self.assertEqual(
            opencode_provider._declared_credential_env_names(config_text),
            ("GOOD_API_KEY",),
        )

    def test_text_event_record_rejects_malformed_events(self):
        self.assertIsNone(opencode_provider._text_event_record({"type": "tool_use"}))
        self.assertIsNone(
            opencode_provider._text_event_record({"type": "text", "part": "not-dict"})
        )
        self.assertIsNone(
            opencode_provider._text_event_record(
                {"type": "text", "part": {"type": "text", "text": ""}}
            )
        )
        self.assertEqual(
            opencode_provider._text_event_record(
                {"type": "text", "messageID": "m1", "part": {"text": "hi"}}
            ),
            ("m1", "hi"),
        )

    def test_step_token_values_handles_missing_and_unknown_shapes(self):
        self.assertEqual(opencode_provider._step_token_values({}, "input"), 0)
        self.assertEqual(
            opencode_provider._step_token_values({"tokens": {"input": 5}}, "unknown"), 0
        )
        self.assertEqual(
            opencode_provider._step_token_values(
                {"tokens": {"input": 5, "cache": "not-dict"}}, "input"
            ),
            5,
        )
        self.assertEqual(
            opencode_provider._step_token_values(
                {"tokens": {"input": 5, "cache": {"read": 2}}}, "input"
            ),
            7,
        )

    def test_sum_cost_ignores_boolean_and_non_numeric_costs(self):
        events = [
            {"type": "step_finish", "part": {"cost": True}},
            {"type": "step_finish", "part": {"cost": "free"}},
            {"type": "step_finish", "part": {"cost": 1.5}},
        ]

        self.assertEqual(opencode_provider._sum_cost(events), 1.5)

    def test_source_opencode_config_falls_back_to_userprofile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            self.assertEqual(
                opencode_provider._source_opencode_config(
                    {"USERPROFILE": str(temp_path)}
                ),
                temp_path / ".config" / "opencode" / "opencode.json",
            )


if __name__ == "__main__":
    unittest.main()
