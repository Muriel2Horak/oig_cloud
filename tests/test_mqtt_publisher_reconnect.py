"""Reconnect behaviour of the cloud telemetry MQTT publisher.

The paho callbacks run on the library's network thread and come in two shapes
(callback API version 1 and 2). A callback that takes the wrong number of
arguments ends that thread, so the publisher never reconnects.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "custom_components" / "oig_cloud" / "shared" / "mqtt_publisher.py"
_MODULE_COUNTER = 0


def _load_module():
    global _MODULE_COUNTER
    _MODULE_COUNTER += 1
    name = f"test_mqtt_publisher_reconnect_module_{_MODULE_COUNTER}"
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Info:
    rc = 0


class _Client:
    def __init__(self) -> None:
        self.on_connect = None
        self.on_disconnect = None
        self.on_connect_fail = None
        self.pauses: list[tuple[float, float]] = []
        self.loop_stop_thread: int | None = None

    def connect_async(self, *_args: Any) -> None:
        return None

    def loop_start(self) -> None:
        return None

    def loop_stop(self) -> None:
        self.loop_stop_thread = threading.get_ident()

    def disconnect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def publish(self, *_args: Any, **_kwargs: Any) -> _Info:
        return _Info()

    def reconnect_delay_set(self, min_delay: float, max_delay: float) -> None:
        self.pauses.append((min_delay, max_delay))


async def _started(module, client: _Client, delays: tuple[float, float] | None = None):
    publisher = module.CloudMqttPublisher(
        entry_id="entry-1",
        host="127.0.0.1",
        port=1883,
        topic_prefix="oig/cloud-telemetry",
        client_factory=lambda: client,
    )
    if delays is not None:
        publisher._reconnect_min_delay, publisher._reconnect_max_delay = delays
    assert await publisher.async_start() is True
    return publisher


# What paho passes to on_disconnect: version 1 (MQTT 3), version 1 (MQTT 5),
# version 2.
_DISCONNECT_SHAPES = {
    "v1": (7,),
    "v1_mqtt5": (7, None),
    "v2": (object(), object(), None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", _DISCONNECT_SHAPES)
async def test_disconnect_callback_takes_what_paho_passes_and_clears_connected(shape):
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)
    client.on_connect(client, None, {}, 0)
    assert publisher._connected.is_set()

    client.on_disconnect(client, None, *_DISCONNECT_SHAPES[shape])

    assert not publisher._connected.is_set()
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_connected_only_after_confirmed_connection():
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)

    assert not publisher._connected.is_set()
    client.on_connect(client, None, {}, 5)  # refused by the broker
    assert not publisher._connected.is_set()
    client.on_connect(client, None, {}, 0)
    assert publisher._connected.is_set()
    client.on_disconnect(client, None, object(), object(), None)
    assert not publisher._connected.is_set()
    client.on_connect(client, None, {}, 0)
    assert publisher._connected.is_set()
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_connect_callback_accepts_paho_reason_code():
    paho_reasoncodes = pytest.importorskip("paho.mqtt.reasoncodes")
    paho_packettypes = pytest.importorskip("paho.mqtt.packettypes")
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)

    refused = paho_reasoncodes.ReasonCode(
        paho_packettypes.PacketTypes.CONNACK, "Not authorized"
    )
    client.on_connect(client, None, {}, refused, None)
    assert not publisher._connected.is_set()

    success = paho_reasoncodes.ReasonCode(
        paho_packettypes.PacketTypes.CONNACK, "Success"
    )
    client.on_connect(client, None, {}, success, None)
    assert publisher._connected.is_set()
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_state_changes_from_the_network_thread_reach_the_event_loop():
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)

    worker = threading.Thread(target=client.on_connect, args=(client, None, {}, 0))
    worker.start()
    await asyncio.wait_for(publisher._connected.wait(), timeout=2)
    worker.join()

    worker = threading.Thread(
        target=client.on_disconnect, args=(client, None, object(), object(), None)
    )
    worker.start()
    await asyncio.sleep(0.05)
    worker.join()
    await asyncio.sleep(0)
    assert not publisher._connected.is_set()
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_reconnect_pause_grows_is_capped_and_is_not_the_same_for_everybody():
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client, delays=(2.0, 30.0))

    for _ in range(8):
        client.on_connect_fail(client, None)
    pauses = [low for low, high in client.pauses if low == high]
    ceilings = [2, 4, 8, 16, 30, 30, 30, 30, 30]
    assert len(pauses) == len(ceilings)
    for pause, ceiling in zip(pauses, ceilings):
        assert ceiling * 0.5 <= pause <= ceiling

    # Many households that lost the same broker must not pick the same pause.
    samples = set()
    for _ in range(50):
        publisher._reconnect_failures = 3
        publisher._schedule_reconnect_pause(client)
        samples.add(client.pauses[-1][0])
    assert len(samples) > 20

    # A confirmed connection starts the growth over.
    client.on_connect(client, None, {}, 0)
    client.on_disconnect(client, None, object(), object(), None)
    assert 1.0 <= client.pauses[-1][0] <= 2.0
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_refused_connection_lengthens_the_pause():
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)
    start = len(client.pauses)

    client.on_connect(client, None, {}, 5)
    client.on_connect(client, None, {}, 5)

    first, second = (client.pauses[start][0], client.pauses[start + 1][0])
    assert 2.0 <= first <= 4.0
    assert 4.0 <= second <= 8.0
    await publisher.async_shutdown()


@pytest.mark.asyncio
async def test_shutdown_stops_the_client_off_the_event_loop():
    module = _load_module()
    client = _Client()
    publisher = await _started(module, client)

    await publisher.async_shutdown()

    assert client.loop_stop_thread is not None
    assert client.loop_stop_thread != threading.get_ident()
