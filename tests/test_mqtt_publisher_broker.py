"""The publisher against a real, local, throw-away MQTT broker.

Needs the ``mosquitto`` program and the ``paho-mqtt`` library; skipped without
them. The broker listens on 127.0.0.1 only and is removed when the test ends.
Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

mqtt = pytest.importorskip("paho.mqtt.client")

pytestmark = [
    pytest.mark.skipif(
        shutil.which("mosquitto") is None, reason="mosquitto is not installed"
    ),
    # The Home Assistant test plugin blocks sockets; this test talks to a
    # broker on 127.0.0.1 only.
    pytest.mark.enable_socket,
    pytest.mark.allow_hosts(["127.0.0.1"]),
]

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "custom_components" / "oig_cloud" / "shared" / "mqtt_publisher.py"
TOPIC = "oig/cloud-telemetry"


def _load_module():
    spec = importlib.util.spec_from_file_location("broker_test_mqtt_publisher", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["broker_test_mqtt_publisher"] = module
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Broker:
    def __init__(self, tmp_path: Path, port: int) -> None:
        self.port = port
        self._config = tmp_path / "mosquitto.conf"
        self._config.write_text(
            f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n"
        )
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(
            ["mosquitto", "-c", str(self._config)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.1).close()
                return
            except OSError:
                threading.Event().wait(0.05)
        raise RuntimeError("mosquitto did not start")

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.terminate()
            process.wait(timeout=10)


class _Subscriber:
    """A plain reader on the broker that records every payload it receives."""

    def __init__(self, port: int) -> None:
        self.received: list[dict[str, Any]] = []
        self.subscribed = threading.Event()
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = lambda *_args: self.subscribed.clear()
        self._client.on_subscribe = lambda *_args: self.subscribed.set()
        self._client.on_message = self._on_message
        self._client.reconnect_delay_set(min_delay=1, max_delay=1)
        self._client.connect_async("127.0.0.1", port, 5)
        self._client.loop_start()

    def _on_connect(self, client: Any, *_args: Any) -> None:
        client.subscribe(f"{TOPIC}/#", qos=1)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        self.received.append(json.loads(message.payload))

    def close(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()


async def _until(condition, timeout: float, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"not reached within {timeout}s: {what}")


def _client_factory(version: str):
    if version == "v1":
        return lambda: mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
    return lambda: mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_api", ["v1", "v2"])
async def test_publisher_returns_by_itself_after_the_broker_was_down(
    tmp_path: Path, callback_api: str
) -> None:
    module = _load_module()
    broker = _Broker(tmp_path, _free_port())
    broker.start()
    subscriber = _Subscriber(broker.port)
    publisher = module.CloudMqttPublisher(
        entry_id="entry-1",
        host="127.0.0.1",
        port=broker.port,
        topic_prefix=TOPIC,
        client_factory=_client_factory(callback_api),
    )
    # Short pauses so that the test does not wait minutes.
    publisher._reconnect_min_delay = 0.2
    publisher._reconnect_max_delay = 1.0
    try:
        assert await publisher.async_start() is True
        await _until(lambda: publisher._connected.is_set(), 10, "first connection")
        await _until(subscriber.subscribed.is_set, 10, "reader subscribed")

        assert publisher.emit_cloud_event({"device_id": "12345", "n": 1})
        await _until(lambda: len(subscriber.received) == 1, 10, "message before outage")

        broker.stop()
        await _until(
            lambda: not publisher._connected.is_set(), 10, "loss of connection noticed"
        )
        await asyncio.sleep(2)  # the broker stays down for a while
        assert not publisher._connected.is_set()

        broker.start()
        await _until(lambda: publisher._connected.is_set(), 20, "reconnection")
        await _until(subscriber.subscribed.is_set, 20, "reader subscribed again")

        assert publisher.emit_cloud_event({"device_id": "12345", "n": 2})
        await _until(
            lambda: [m["n"] for m in subscriber.received] == [1, 2],
            10,
            "message after outage",
        )
    finally:
        await publisher.async_shutdown()
        subscriber.close()
        broker.stop()
