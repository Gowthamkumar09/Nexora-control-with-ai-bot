
import os

# Use a test-only token before importing the application.
os.environ["REMOTE_TOKEN"] = "test-token-for-unit-tests"
os.environ.pop("GEMINI_API_KEY", None)

from fastapi.testclient import TestClient
from server import app

client = TestClient(app)

TEST_HEADERS = {
    "Authorization": "Bearer test-token-for-unit-tests"
}


def test_home_returns_server_status():
    response = client.get("/")

    assert response.status_code == 200
    data = response.json()
    assert data["message"] == "Remote Control AI server is running"
    assert "laptops_online" in data
    assert data["ai_enabled"] is False


def test_laptops_rejects_missing_token():
    response = client.get("/laptops")

    assert response.status_code == 401


def test_laptops_accepts_test_token():
    response = client.get("/laptops", headers=TEST_HEADERS)

    assert response.status_code == 200
    assert isinstance(response.json(), dict)


def test_command_rejects_missing_token():
    response = client.post(
        "/command/my-laptop",
        json={"command": "open_chrome"},
    )

    assert response.status_code == 401


def test_command_rejects_unknown_command():
    response = client.post(
        "/command/my-laptop",
        headers=TEST_HEADERS,
        json={"command": "run_arbitrary_shell_command"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Command is not allowed"


def test_laptops_rejects_invalid_token():
    response = client.get(
        "/laptops",
        headers={"Authorization": "Bearer wrong-token"},
    )

    assert response.status_code == 401


def test_command_rejects_invalid_token():
    response = client.post(
        "/command/my-laptop",
        headers={"Authorization": "Bearer wrong-token"},
        json={"command": "open_chrome"},
    )

    assert response.status_code == 401


def test_restart_requires_confirmation_token():
    response = client.post(
        "/command/my-laptop",
        headers=TEST_HEADERS,
        json={"command": "restart"},
    )

    assert response.status_code == 428
    assert response.json()["detail"] == (
        "A valid, unexpired confirmation token is required"
    )


def test_shutdown_rejects_invalid_confirmation_token():
    response = client.post(
        "/command/my-laptop",
        headers=TEST_HEADERS,
        json={
            "command": "shutdown",
            "confirmation_token": "invalid-confirmation-token",
        },
    )

    assert response.status_code == 428
    assert response.json()["detail"] == (
        "A valid, unexpired confirmation token is required"
    )


def test_confirmation_token_cannot_be_reused_for_another_laptop():
    from server import create_confirmation

    token = create_confirmation("laptop-A", "restart")

    response = client.post(
        "/command/laptop-B",
        headers=TEST_HEADERS,
        json={
            "command": "restart",
            "confirmation_token": token,
        },
    )

    assert response.status_code == 428


def test_confirmation_token_cannot_be_used_for_another_command():
    from server import create_confirmation

    token = create_confirmation("my-laptop", "restart")

    response = client.post(
        "/command/my-laptop",
        headers=TEST_HEADERS,
        json={
            "command": "shutdown",
            "confirmation_token": token,
        },
    )

    assert response.status_code == 428


def test_confirmation_token_cannot_be_reused():
    from server import consume_confirmation, create_confirmation

    token = create_confirmation("my-laptop", "restart")

    first_use = consume_confirmation(
        token, "my-laptop", "restart"
    )
    second_use = consume_confirmation(
        token, "my-laptop", "restart"
    )

    assert first_use is True
    assert second_use is False


# ============================================================
# Power controls + screenshot (merged from
# laptop-control-and-tracking-system). All laptop interaction
# is faked; no real power command is ever sent anywhere.
# ============================================================

import base64
from contextlib import contextmanager
from datetime import datetime, timezone

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"


class FakeLaptopWebSocket:
    """Records sent commands; answers screenshot requests in-memory."""

    def __init__(self, screenshot_payload=None):
        self.sent = []
        self.screenshot_payload = screenshot_payload

    async def send_json(self, payload):
        self.sent.append(payload)
        if payload.get("type") == "screenshot_request":
            import server

            future = server.pending_screenshot_requests.get(
                payload["request_id"]
            )
            if future is not None and not future.done():
                future.set_result(
                    self.screenshot_payload
                    or {
                        "type": "screenshot_result",
                        "request_id": payload["request_id"],
                        "image_base64": base64.b64encode(
                            PNG_BYTES
                        ).decode("ascii"),
                    }
                )


@contextmanager
def fake_online_laptop(websocket=None):
    import server

    websocket = websocket or FakeLaptopWebSocket()
    server.connected_laptops["my-laptop"] = {
        "websocket": websocket,
        "status": "online",
        "last_seen": datetime.now(timezone.utc),
    }
    try:
        yield websocket
    finally:
        server.connected_laptops.pop("my-laptop", None)


def test_lock_and_sleep_require_confirmation():
    for command in ("lock", "sleep"):
        response = client.post(
            "/command/my-laptop",
            headers=TEST_HEADERS,
            json={"command": command},
        )
        assert response.status_code == 428


def test_power_commands_reject_missing_token():
    for command in ("lock", "sleep", "restart", "shutdown"):
        response = client.post(
            "/command/my-laptop", json={"command": command}
        )
        assert response.status_code == 401


def test_power_command_injection_attempt_is_not_allowed():
    response = client.post(
        "/command/my-laptop",
        headers=TEST_HEADERS,
        json={"command": "shutdown; rm -rf /"},
    )
    assert response.status_code == 400


def test_get_cannot_trigger_power_or_screenshot():
    assert client.get(
        "/command/my-laptop", headers=TEST_HEADERS
    ).status_code == 405
    assert client.get(
        "/screenshot/my-laptop", headers=TEST_HEADERS
    ).status_code == 405
    assert client.get(
        "/command/my-laptop/confirmation", headers=TEST_HEADERS
    ).status_code == 405


def test_confirmation_endpoint_requires_auth():
    response = client.post(
        "/command/my-laptop/confirmation", json={"command": "lock"}
    )
    assert response.status_code == 401


def test_confirmation_endpoint_rejects_non_power_command():
    with fake_online_laptop():
        response = client.post(
            "/command/my-laptop/confirmation",
            headers=TEST_HEADERS,
            json={"command": "open_chrome"},
        )
    assert response.status_code == 400


def test_confirmation_flow_sends_command_once():
    with fake_online_laptop() as websocket:
        issued = client.post(
            "/command/my-laptop/confirmation",
            headers=TEST_HEADERS,
            json={"command": "sleep"},
        )
        assert issued.status_code == 200
        token = issued.json()["confirmation_token"]

        sent = client.post(
            "/command/my-laptop",
            headers=TEST_HEADERS,
            json={"command": "sleep", "confirmation_token": token},
        )
        assert sent.status_code == 200
        assert websocket.sent == [
            {"type": "command", "command": "sleep"}
        ]

        # The same token cannot be replayed.
        replay = client.post(
            "/command/my-laptop",
            headers=TEST_HEADERS,
            json={"command": "sleep", "confirmation_token": token},
        )
        assert replay.status_code == 428
        assert len(websocket.sent) == 1


def test_screenshot_rejects_missing_and_invalid_token():
    assert client.post("/screenshot/my-laptop").status_code == 401
    assert client.post(
        "/screenshot/my-laptop",
        headers={"Authorization": "Bearer wrong-token"},
    ).status_code == 401


def test_screenshot_returns_png_for_authenticated_caller():
    with fake_online_laptop() as websocket:
        response = client.post(
            "/screenshot/my-laptop", headers=TEST_HEADERS
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store"
    assert response.content == PNG_BYTES
    assert websocket.sent[0]["type"] == "screenshot_request"


def test_screenshot_offline_laptop_is_404():
    response = client.post(
        "/screenshot/no-such-laptop", headers=TEST_HEADERS
    )
    assert response.status_code == 404


def test_screenshot_rejects_non_png_agent_payload():
    bad = FakeLaptopWebSocket(
        screenshot_payload={
            "type": "screenshot_result",
            "image_base64": base64.b64encode(b"not a png").decode(),
        }
    )
    with fake_online_laptop(bad):
        response = client.post(
            "/screenshot/my-laptop", headers=TEST_HEADERS
        )
    assert response.status_code == 502
