"""Agent power/screenshot tests with every OS call mocked.

Importing the agent normally pulls in psutil/pyautogui/websockets,
which need a Windows desktop; stub them before loading the module.
No test here can lock, sleep, restart, or shut down anything.
"""

import asyncio
import base64
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

# Stub only for loading the agent, then restore sys.modules so the
# stubs cannot leak into other test modules (e.g. google-genai
# importing the real websockets package).
_saved_modules = {
    name: sys.modules.get(name)
    for name in ("psutil", "pyautogui", "websockets",
                 "websockets.exceptions")
}
for name in ("psutil", "pyautogui", "websockets"):
    sys.modules[name] = types.ModuleType(name)
exceptions = types.ModuleType("websockets.exceptions")
exceptions.ConnectionClosed = type("ConnectionClosed", (Exception,), {})
exceptions.InvalidStatus = type("InvalidStatus", (Exception,), {})
sys.modules["websockets.exceptions"] = exceptions
sys.modules["websockets"].exceptions = exceptions

AGENT_PATH = (
    Path(__file__).resolve().parents[1] / "laptop_agent" / "agent.py"
)
spec = importlib.util.spec_from_file_location("nexora_agent", AGENT_PATH)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

for _name, _module in _saved_modules.items():
    if _module is None:
        sys.modules.pop(_name, None)
    else:
        sys.modules[_name] = _module


def test_power_allowlist_is_exactly_the_four_commands():
    assert set(agent.POWER_COMMAND_ARGV) == {
        "lock", "sleep", "restart", "shutdown",
    }
    for argv in agent.POWER_COMMAND_ARGV.values():
        assert all(isinstance(part, str) for part in argv)


def test_unknown_power_command_never_runs_anything():
    with patch.object(agent.subprocess, "run") as run:
        result = agent.run_power_command(
            "shutdown; rm -rf /", system="Windows"
        )
    run.assert_not_called()
    assert result.startswith("Unknown command")


def test_power_commands_refused_off_windows():
    for command in agent.POWER_COMMAND_ARGV:
        with patch.object(agent.subprocess, "run") as run:
            result = agent.run_power_command(command, system="Linux")
        run.assert_not_called()
        assert "only supported on Windows" in result


def test_power_command_uses_fixed_argv_without_shell():
    with patch.object(agent.subprocess, "run") as run:
        result = agent.run_power_command("shutdown", system="Windows")
    run.assert_called_once_with(
        ["shutdown", "/s", "/t", "10"], shell=False, check=False
    )
    assert "shut down in 10 seconds" in result


def test_execute_command_routes_power_through_guard():
    with patch.object(
        agent, "run_power_command", return_value="guarded"
    ) as guard:
        result = asyncio.run(agent.execute_command("lock"))
    guard.assert_called_once_with("lock")
    assert result == "guarded"


def test_screenshot_payload_is_base64_png():
    fake_image = MagicMock()
    fake_image.save.side_effect = (
        lambda buffer, format: buffer.write(b"\x89PNG\r\n\x1a\nbody")
    )
    with patch.object(
        agent.pyautogui, "screenshot", return_value=fake_image,
        create=True,
    ), patch.object(agent, "save_screenshot_copy"):
        payload = agent.handle_screenshot_request()
    assert base64.b64decode(payload["image_base64"]).startswith(
        b"\x89PNG"
    )
