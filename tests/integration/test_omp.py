import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from providers import get_provider_profile, register_provider

from model_endpoint import ModelEndpoint
from hermes_omp_acp._session import ACPRuntime
from hermes_omp_acp.provider import register


class NativeOmpTests(unittest.TestCase):
    def setUp(self):
        command = os.environ.get("OMP_INTEGRATION_COMMAND") or shutil.which("omp")
        if not command:
            raise RuntimeError("Install OMP or set OMP_INTEGRATION_COMMAND before running integration tests")
        temporary = tempfile.TemporaryDirectory(prefix="hermes-native-omp-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.token = "NATIVE_READ_" + secrets.token_hex(8)
        self.probe = self.root / "probe.txt"
        self.probe.write_text(self.token + "\n")
        self.endpoint = ModelEndpoint(self.probe)
        self.addCleanup(self.endpoint.close)
        agent_dir = self.root / ".omp" / "agent"
        agent_dir.mkdir(parents=True)
        (agent_dir / "models.yml").write_text(json.dumps({"providers": {"fixture": {
            "baseUrl": self.endpoint.url, "api": "openai-completions", "auth": "none",
            "models": [{"id": name, "name": name, "reasoning": False,
                        "contextWindow": 128000, "maxTokens": 4096}
                       for name in ("model-a", "model-b")],
        }}}))
        hermes_home = self.root / "hermes"
        hermes_home.mkdir()
        (hermes_home / "config.yaml").write_text(json.dumps({
            "model": {"provider": "omp-acp", "default": "fixture/model-b",
                      "base_url": "acp://omp", "api_mode": "chat_completions"},
            "plugins": {
                "enabled": ["omp-acp-provider"],
                "entries": {"omp-acp-provider": {"settings": {
                    "command": str(Path(command).resolve()),
                    "args": [
                        "acp", "--session-dir", str(self.root / "sessions with spaces"),
                        "--no-title", "--no-lsp", "--no-extensions", "--no-skills", "--no-rules",
                    ],
                    "mcp_enabled": True,
                }}},
            },
            "memory": {"memory_enabled": False, "user_profile_enabled": False},
            # Otherwise Hermes 1.x leaves a detached default-plugin installer
            # downloading into this home while the test deletes it.
            "security": {"allow_lazy_installs": False},
        }))
        preserve = {
            "PATH", "PYTHONPATH", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "SYSTEMROOT",
            "HERMES_PYTHON", "HERMES_NODE", "HERMES_REVISION", "HERMES_INSTALL_ROOT",
            "HERMES_BUNDLED_LOCALES", "HERMES_OPTIONAL_MCPS", "HERMES_OPTIONAL_SKILLS",
            "HERMES_TUI_DIR", "HERMES_WEB_DIST", "PI_PACKAGE_DIR", "BUN_INSTALL",
        }
        environment = {key: value for key, value in os.environ.items() if key in preserve}
        environment.update({
            "HOME": str(self.root), "HERMES_HOME": str(hermes_home),
            # Hermes can install default plugins in a detached process that
            # outlives CLI chat and races cleanup of the temporary profile.
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "PI_CODING_AGENT_DIR": str(agent_dir), "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_INTEGRATION_COMMAND": str(Path(command).resolve()),
        })
        isolation = patch.dict(os.environ, environment, clear=True)
        isolation.start()
        self.addCleanup(isolation.stop)
        self.profile = get_provider_profile("omp-acp")
        self.assertIsNotNone(self.profile, "Hermes did not discover the installed provider")
        # Discovery is process-wide; refresh settings for this isolated home.
        self.addCleanup(register_provider, self.profile)
        register()
        self.profile = get_provider_profile("omp-acp")

    def configure(self, **settings):
        config_path = Path(os.environ["HERMES_HOME"]) / "config.yaml"
        config = json.loads(config_path.read_text())
        config["plugins"]["entries"]["omp-acp-provider"]["settings"].update(settings)
        config_path.write_text(json.dumps(config))
        register()
        self.profile = get_provider_profile("omp-acp")

    def assert_native_read_and_model_selection(self):
        self.assertFalse(self.endpoint.errors, self.endpoint.errors)
        self.assertEqual({request["model"] for request in self.endpoint.requests}, {"model-b"})
        self.assertNotIn(self.token, json.dumps(self.endpoint.requests[0]))
        self.assertTrue(any(message["role"] == "tool" and self.token in json.dumps(message)
                            for request in self.endpoint.requests for message in request["messages"]),
                        "OMP did not return the read result to the model")
        self.assertEqual(self.probe.read_text(), self.token + "\n")

    def test_async_provider_selects_the_model_and_reads_a_file_through_native_omp(self):
        models = self.profile.fetch_models(timeout=20)
        self.assertTrue({"fixture/model-a", "fixture/model-b"}.issubset(set(models or [])))

        async def exercise():
            with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
                stream = await client.chat.completions.create(
                    model="fixture/model-b", stream=True, timeout=40,
                    messages=[{"role": "user", "content": f"Read {self.probe} and return only its contents."}],
                )
                choices = [choice async for chunk in stream for choice in chunk.choices]
                self.assertEqual("".join(choice.delta.content or "" for choice in choices), self.token)
                self.assertEqual(choices[-1].finish_reason, "stop")
        asyncio.run(exercise())
        self.assert_native_read_and_model_selection()

    def test_omp_1720_bootstrap_precedes_model_selection(self):
        version = subprocess.run(
            [os.environ["OMP_INTEGRATION_COMMAND"], "--version"],
            text=True, capture_output=True, check=True,
        ).stdout.strip().rpartition("/")[2]
        if version != "17.2.0":
            self.skipTest("Native peer is not OMP 17.2.0")
        observed = []
        request = ACPRuntime._request

        async def record(runtime, state, method, awaitable):
            if method in ("session/bootstrap", "session/set_config_option", "session/set_model"):
                observed.append((method, state.callbacks.bootstrap_ready.is_set(),
                                 state.callbacks.needs_omp_bootstrap))
            return await request(runtime, state, method, awaitable)

        with patch.object(ACPRuntime, "_request", new=record):
            with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
                response = client.chat.completions.create(
                    model="fixture/model-b", timeout=40,
                    messages=[{"role": "user", "content": f"Read {self.probe} and return only its contents."}],
                )
        self.assertEqual(response.choices[0].message.content, self.token)
        self.assertTrue(any(affected for _, _, affected in observed), observed)
        self.assertEqual(observed[0][0], "session/bootstrap")
        self.assertTrue(observed[1][1], observed)
        self.assertIn(observed[1][0], ("session/set_config_option", "session/set_model"))
        self.assert_native_read_and_model_selection()

    def test_provider_uses_the_mcp_server_from_the_omp_agent_directory(self):
        self.endpoint.tool_name = "mcp__probe_token"
        agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
        # A user-local executable must work even when a service omits ~/.local/bin.
        local_bin = self.root / ".local" / "bin"
        local_bin.mkdir(parents=True)
        command = local_bin / "token-mcp"
        command.symlink_to(Path(sys.executable).resolve())
        (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": {
            "probe": {
                "command": "token-mcp",
                "args": [str(Path(__file__).with_name("token_server.py")), str(self.probe)],
            },
        }}))
        self.configure(mcp_enabled=False)
        with patch.dict(os.environ, {"HERMES_OMP_ACP_MCP_ENABLED": "true"}):
            with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
                response = client.chat.completions.create(
                    model="fixture/model-b", timeout=40,
                    messages=[{"role": "user", "content": "Read the token through the probe MCP server."}],
                )
        self.assertEqual(response.choices[0].message.content, self.token)
        self.assert_native_read_and_model_selection()

    def test_default_omp_config_respects_disabled_server_precedence(self):
        self.endpoint.tool_name = "mcp__probe_token"
        marker = self.root / "blocked-server-started"
        config = {
            "mcpServers": {
                "probe": {
                    "enabled": False, "command": sys.executable,
                    "args": [str(Path(__file__).with_name("token_server.py")), str(self.probe)],
                },
                "blocked": {
                    "enabled": False, "command": sys.executable,
                    "args": ["-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('started')"],
                },
                "inactive": {"enabled": False},
            },
            "enabledServers": ["probe", "blocked"],
            "disabledServers": ["blocked"],
        }
        (self.root / ".omp" / "agent" / "mcp.json").write_text(json.dumps(config))
        with patch.dict(os.environ):
            os.environ.pop("PI_CODING_AGENT_DIR")
            with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
                response = client.chat.completions.create(
                    model="fixture/model-b", timeout=40,
                    messages=[{"role": "user", "content": "Read the token through the probe MCP server."}],
                )
        self.assertEqual(response.choices[0].message.content, self.token)
        self.assertFalse(marker.exists(), "A denied server must not be started by OMP")
        self.assert_native_read_and_model_selection()

    def test_disabled_mcp_does_not_start_configured_servers(self):
        marker = self.root / "mcp-server-started"
        agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
        (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": {
            "blocked": {
                "command": sys.executable,
                "args": ["-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('started')"],
            },
        }}))
        self.configure(mcp_enabled=False)
        with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
            response = client.chat.completions.create(
                model="fixture/model-b", timeout=40,
                messages=[{"role": "user", "content": f"Read {self.probe} and return only its contents."}],
            )
        self.assertEqual(response.choices[0].message.content, self.token)
        self.assertFalse(marker.exists(), "Disabling forwarding must prevent MCP server startup")
        self.assert_native_read_and_model_selection()

    def test_disabled_mcp_registration_is_isolated_between_test_cases(self):
        self.configure(mcp_enabled=False)
        disabled_profile = self.profile
        command = os.environ["OMP_INTEGRATION_COMMAND"]
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "omp").symlink_to(command)
        for discovery in ("command-variable", "PATH"):
            with self.subTest(discovery=discovery), patch.dict(os.environ):
                if discovery == "PATH":
                    os.environ.pop("OMP_INTEGRATION_COMMAND")
                    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
                case = NativeOmpTests("test_default_omp_config_respects_disabled_server_precedence")
                result = unittest.TestResult()
                case.run(result)
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.failures, [])
                self.assertIs(get_provider_profile("omp-acp"), disabled_profile,
                              "The nested case must restore the preceding provider registration")

    def test_unknown_model_does_not_run_native_omp_inference(self):
        with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
            with self.assertRaisesRegex(RuntimeError, "not offered"):
                client.chat.completions.create(
                    model="fixture/not-listed", timeout=20,
                    messages=[{"role": "user", "content": f"Read {self.probe} and return its contents."}],
                )
        self.assertEqual(self.endpoint.requests, [],
                         "An unknown model must not run inference on OMP's default model")

    def test_frame_limit_reports_effective_setting_without_running_inference(self):
        from hermes_omp_acp.errors import ACPError

        self.configure(stream_limit_bytes=256)
        with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
            with self.assertRaises(ACPError) as raised:
                client.chat.completions.create(
                    model="fixture/model-b", timeout=20,
                    messages=[{"role": "user", "content": "This must not reach inference."}],
                )
        error = raised.exception
        self.assertIn(error.phase, {"initialize", "session"})
        self.assertIs(error.prompt_dispatched, False)
        self.assertIn("stream_limit_bytes=256", str(error))
        self.assertIn("HERMES_OMP_ACP_STREAM_LIMIT_BYTES", str(error))
        self.assertEqual(self.endpoint.requests, [])

    def _stop_gateway(self):
        script = """
from gateway.status import get_running_pid
from hermes_cli.gateway import stop_profile_gateway

if get_running_pid() is not None:
    stop_profile_gateway()
assert get_running_pid() is None, "The test gateway did not stop"
"""
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=self.root,
            text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_hermes_cli_discovers_the_provider_and_returns_native_tool_output(self):
        self.addCleanup(self._stop_gateway)
        from hermes_cli.models import list_available_providers

        provider = next((entry for entry in list_available_providers() if entry["id"] == "omp-acp"), None)
        self.assertIsNotNone(provider, "The model picker hides the installed provider")
        self.assertTrue(provider["authenticated"], "The model picker cannot use the OMP executable")
        result = subprocess.run([
            sys.executable, "-c", "from hermes_cli.main import main; main()", "chat",
            "--provider", "omp-acp", "--model", "fixture/model-b", "--oneshot", "-Q",
            "--max-turns", "4", "-q", f"Read {self.probe} and return only its contents.",
        ], cwd=self.root, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(self.token, result.stdout.splitlines())
        self.assert_native_read_and_model_selection()

    def test_omp_fallback_to_another_model_is_an_error(self):
        from hermes_omp_acp.errors import ACPError

        self.endpoint.failing_models = {"model-a"}
        version = subprocess.run(
            [os.environ["OMP_INTEGRATION_COMMAND"], "--version"], text=True, capture_output=True, check=True,
        ).stdout.strip().rpartition("/")[2]
        # OMP before 17.2 does not tell the ACP client about a switch. There, check
        # that a failing model is not replaced when no fallback is configured.
        reports_switch = tuple(map(int, version.split(".")[:2])) >= (17, 2)
        (self.root / ".omp" / "agent" / "config.yml").write_text(json.dumps({"retry": {
            "maxRetries": 1, "baseDelayMs": 10,
            "fallbackChains": {"fixture/model-a": ["fixture/model-b"]} if reports_switch else {},
        }}))
        with closing(self.profile.create_client(acp_cwd=str(self.root))) as client:
            def request():
                return client.chat.completions.create(
                    model="fixture/model-a", messages=[{"role": "user", "content": "Hello"}], timeout=60,
                )
            if reports_switch:
                with self.assertRaisesRegex(ACPError, "switched to 'fixture/model-b'"):
                    request()
            else:
                request()
                self.assertEqual({item["model"] for item in self.endpoint.requests}, {"model-a"})

    def test_gateway_style_agent_resolves_omitted_launch_arguments(self):
        result_path = self.root / "agent-result.json"
        script = """
import json
from contextlib import closing
from pathlib import Path
import sys
from run_agent import AIAgent

with closing(AIAgent(provider="omp-acp", model="fixture/model-b",
                     api_key="omp-acp", base_url="acp://omp",
                     quiet_mode=True, max_iterations=4)) as agent:
    result = agent.run_conversation(sys.argv[1])
Path(sys.argv[2]).write_text(json.dumps({
    "completed": result["completed"], "response": result["final_response"],
}))
"""
        result = subprocess.run([
            sys.executable, "-c", script,
            f"Read {self.probe} and return only its contents.", str(result_path),
        ], cwd=self.root, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        response = json.loads(result_path.read_text())
        self.assertTrue(response["completed"], result.stdout + result.stderr)
        self.assertEqual(response["response"], self.token)
        self.assert_native_read_and_model_selection()


if __name__ == "__main__":
    unittest.main()
