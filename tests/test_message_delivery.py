"""Delivery of messages: everything should arrive in order, promptly, and only once.
Costs are checked by counting operations; timing lives in ``benchmarks/``."""

from __future__ import annotations

import asyncio
import contextlib
import struct
import threading
import time
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

import msgspec
import numpy as np
import pytest
import zstandard

import viser
from viser import _messages as vm
from viser.infra import _async_message_buffer, _infra
from viser.infra._async_message_buffer import AsyncMessageBuffer, MessageWindow
from viser.infra._messages import _prepare_for_serialization

from .thread_isolation import run_isolated


def _decode(payload: bytes) -> list[dict]:
    size, compressed_size = struct.unpack("<QQ", payload[:16])
    data = msgspec.msgpack.decode(
        zstandard.ZstdDecompressor().decompress(
            payload[16 : 16 + compressed_size], max_output_size=size
        )
    )
    offset = 16 + compressed_size
    arrays = []
    for length in data["binaryBufferLengths"]:
        offset += -offset % 8
        arrays.append(payload[offset : offset + length])
        offset += length
    assert offset == len(payload)

    def restore(obj: Any) -> Any:
        if isinstance(obj, dict):
            if "__binary_index" in obj:
                return np.frombuffer(arrays[obj["__binary_index"]], dtype=obj["dtype"])
            return {k: restore(v) for k, v in obj.items()}
        return [restore(v) for v in obj] if isinstance(obj, list) else obj

    return [restore(m) for m in data["messages"]]


def _connect(server: viser.ViserServer) -> Any:
    from websockets.sync.client import connect

    return connect(
        f"ws://localhost:{server.get_port()}",
        max_size=None,
        compression=None,
        close_timeout=0.5,
        subprotocols=[f"viser-v{viser.__version__}"],  # type: ignore
    )


def _recv(ws: Any, timeout: float = 10.0) -> list[dict[str, Any]]:
    payload = ws.recv(timeout=timeout)
    assert isinstance(payload, bytes)
    return _decode(payload)


def _wait_for_replay(ws: Any) -> None:
    while not any(m["type"] == "ReplayDoneMessage" for m in _recv(ws)):
        pass


@pytest.fixture()
def server():
    out = viser.ViserServer(port=0, verbose=False)
    yield out
    out.stop()


class _FakeWebsocket:
    def __init__(self) -> None:
        self.payloads: list[bytes] = []

    async def send(self, payload: bytes) -> None:
        self.payloads.append(payload)
        await asyncio.sleep(0)  # Let other producers run.


@contextlib.asynccontextmanager
async def _producers(
    buffer: AsyncMessageBuffer,
    sockets: list[_FakeWebsocket],
    marker: Any = None,
    first_client_id: int = 0,
) -> AsyncGenerator[None, None]:
    """Run a producer for each socket."""
    tasks = [
        asyncio.create_task(
            _infra._message_producer(
                ws,
                buffer,
                i,
                _infra._BroadcastProgress(buffer, i),
                marker,
            )  # type: ignore
        )
        for i, ws in enumerate(sockets, start=first_client_id)
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for(ws: _FakeWebsocket, name: str | None) -> None:
    """Wait for a message. The end-of-replay marker doesn't have a name."""
    deadline = time.monotonic() + 10.0
    while not any(m.get("name") == name for p in ws.payloads[-1:] for m in _decode(p)):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)


def _run_producers(
    push: Any, num_clients: int, marker: Any
) -> tuple[list[_FakeWebsocket], list[list[dict]]]:
    async def scenario():
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        push(buffer)
        sockets = [_FakeWebsocket() for _ in range(num_clients)]
        async with _producers(buffer, sockets, marker):
            for ws in sockets:
                await _wait_for(ws, None)
            buffer.push(vm.SetPositionMessage("/live", (1.0, 2.0, 3.0)))
            buffer.push(vm.SetPositionMessage("/live2", (1.0, 2.0, 3.0)))
            for ws in sockets:
                await _wait_for(ws, "/live2")
        return sockets

    sockets = run_isolated(lambda: asyncio.run(scenario()))
    return sockets, [[m for p in ws.payloads for m in _decode(p)] for ws in sockets]


def _array_update(i: int, num_bytes: int) -> vm.SceneNodeUpdateMessage:
    return vm.SceneNodeUpdateMessage(f"/{i}", {"x": np.zeros(num_bytes, np.uint8)})


# --- Serialization -----------------------------------------------------------


@pytest.mark.parametrize(
    "value, annotation, expected",
    [
        (1, float, 1.0),
        (True, int, 1),
        (np.float32(1.5), int, 1.5),
        (np.bool_(True), Any, True),
        (np.str_("s"), str, "s"),
        ((1, np.float32(2.0)), Tuple[float, float], (1.0, 2.0)),
        ({"k": (1, np.float32(2.0))}, Dict[str, Any], {"k": (1, 2.0)}),
        (None, Optional[float], None),
    ],
)
def test_scalars_are_cast(value: Any, annotation: Any, expected: Any) -> None:
    actual = _prepare_for_serialization(value, annotation)
    assert actual == expected
    assert repr(actual) == repr(expected)


# --- Buffers -----------------------------------------------------------------


class _CountingDict(dict):
    """Counts how many entries are visited."""

    visited = 0

    def get(self, key, default=None):
        self.visited += 1
        return super().get(key, default)

    def __iter__(self):
        for key in super().__iter__():
            self.visited += 1
            yield key

    def __reversed__(self):
        for key in super().__reversed__():
            self.visited += 1
            yield key


def test_replay_cost_is_independent_of_history() -> None:
    """Replays only visit messages that are still buffered."""

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        for i in range(3_000):
            buffer.push(vm.SetPositionMessage("/a", (i, 0.0, 0.0)))
        buffer.push(vm.SetPositionMessage("/b", (0.0, 0.0, 0.0)))
        buffer.message_counter += 10_000_000
        buffer.push(vm.SetPositionMessage("/c", (0.0, 0.0, 0.0)))

        counting = buffer.message_from_id = _CountingDict(buffer.message_from_id)
        marker = vm.ReplayDoneMessage()
        gen = buffer.window_generator(0, backlog_done_message=marker)
        out: list[Any] = []
        while marker not in out:
            out.extend(await asyncio.wait_for(gen.__anext__(), timeout=5.0))
        await gen.aclose()
        assert [getattr(m, "name", None) for m in out] == ["/a", "/b", "/c", None]
        assert 0 < counting.visited < 100

    run_isolated(lambda: asyncio.run(scenario()))


def test_updates_do_not_rescan_older_state() -> None:
    """Large updates only visit the messages in them."""
    num_static, num_updates = 20_000, 3_000

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        for i in range(num_static):
            buffer.push(vm.SetPositionMessage(f"/{i}", (0.0, 0.0, 0.0)))
        gen = buffer.window_generator(0)

        async def receive(count: int) -> list[str]:
            names: list[str] = []
            while len(names) < count:
                window = await asyncio.wait_for(gen.__anext__(), timeout=5.0)
                names.extend(m.name for m in window)  # type: ignore
            return names

        await receive(num_static)
        counting = buffer.message_from_id = _CountingDict(buffer.message_from_id)
        for i in range(num_updates):
            buffer.push(vm.SetPositionMessage(f"/{i}", (1.0, 0.0, 0.0)))
        counting.visited = 0
        assert await receive(num_updates) == [f"/{i}" for i in range(num_updates)]
        assert 0 < counting.visited < 3 * num_updates
        await gen.aclose()

    run_isolated(lambda: asyncio.run(scenario()))


def test_replay_preserves_order_with_concurrent_changes() -> None:
    """Messages pushed or superseded while a large backlog is being replayed are
    delivered exactly once and in order."""

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        n = 5_000
        for i in range(n):
            buffer.push(vm.SetPositionMessage(f"/{i}", (0.0, 0.0, 0.0)))
        marker = vm.ReplayDoneMessage()
        gen = buffer.window_generator(0, backlog_done_message=marker)
        seen: list[Any] = list(await gen.__anext__())
        buffer.push(vm.SetPositionMessage(f"/{n - 1}", (1.0, 0.0, 0.0)))  # Supersede.
        buffer.push(vm.SetPositionMessage("/0", (1.0, 0.0, 0.0)))  # Already sent.
        buffer.push(vm.SetPositionMessage("/new", (1.0, 0.0, 0.0)))
        while getattr(seen[-1], "name", None) != "/new":
            seen.extend(await asyncio.wait_for(gen.__anext__(), timeout=5.0))
        await gen.aclose()

        names = [getattr(m, "name", "MARKER") for m in seen]
        assert names == [f"/{i}" for i in range(n - 1)] + [
            "MARKER",
            f"/{n - 1}",
            "/0",
            "/new",
        ]

    run_isolated(lambda: asyncio.run(scenario()))


def test_live_pushes_during_sparse_replay() -> None:
    """Large gaps in message ids, on both sides of the replay boundary."""

    async def scenario() -> list[Any]:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )

        def push(prefix: str, n: int) -> None:
            for i in range(n):
                buffer.push(vm.SetPositionMessage(f"/{prefix}{i}", (0.0, 0.0, 0.0)))
                buffer.message_counter += 5000

        push("a", 1500)
        marker = vm.ReplayDoneMessage()
        gen = buffer.window_generator(0, backlog_done_message=marker)
        push("b", 10)  # Live, but pushed before the first window.
        seen = list(await gen.__anext__())
        push("c", 1500)
        while getattr(seen[-1], "name", None) != "/c1499":
            seen.extend(await asyncio.wait_for(gen.__anext__(), timeout=5.0))
        await gen.aclose()
        return [getattr(m, "name", None) for m in seen]

    assert run_isolated(lambda: asyncio.run(scenario())) == (
        [f"/a{i}" for i in range(1500)]
        + [None]
        + [f"/b{i}" for i in range(10)]
        + [f"/c{i}" for i in range(1500)]
    )


def test_messages_without_redundancy_keys_are_kept() -> None:
    class NeverRedundant(vm.SetPositionMessage):
        def redundancy_key(self) -> Any:
            return None

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        for i in range(3):
            buffer.push(NeverRedundant("/a", (float(i), 0.0, 0.0)))
        assert len(buffer.message_from_id) == 3

    run_isolated(lambda: asyncio.run(scenario()))


def test_tombstone_index(server: viser.ViserServer) -> None:
    buffer = server._websock_server._broadcast_buffer

    def check() -> None:
        assert buffer.tombstone_ids == {
            i
            for i, m in buffer.message_from_id.items()
            if m.lifecycle_phase == "remove"
        }

    for i in range(5):
        server.scene.add_frame(f"/{i}")
    for i in range(5):
        server.scene.remove_by_name(f"/{i}")
    check()
    assert len(buffer.tombstone_ids) >= 5
    server.scene.add_frame("/0")  # Supersedes a tombstone.
    check()
    server._run_garbage_collector(force=True)
    check()
    assert len(buffer.tombstone_ids) == 0


def test_children_bookkeeping_does_not_leak(server: viser.ViserServer) -> None:
    before = dict(server.scene._children_from_node_name)
    for _ in range(3):
        parent = server.scene.add_frame("/p")
        child = server.scene.add_frame("/p/c")
        server.scene.add_frame("/p/c/d")
        child.remove()
        server.scene.add_frame("/p/c/d")
        parent.remove()
    assert server.scene.get_handle_by_name("/p/c/d") is None
    assert server.scene._children_from_node_name == before


# --- Waking up consumers -----------------------------------------------------


def test_no_lost_wakeups_from_threads() -> None:
    """Pushes coalesce their event loop wakeups; none may be lost."""

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=False
        )
        buffer.window_duration_sec = 0.0
        n = 2_000

        def push(t: int) -> None:
            for i in range(n):
                buffer.push(vm.SetPositionMessage(f"/{t}/{i}", (0.0, 0.0, 0.0)))
                if i % 500 == 0:
                    buffer.atomic_start()
                    buffer.push(vm.SetPositionMessage(f"/{t}/a{i}", (0.0, 0.0, 0.0)))
                    buffer.atomic_end()

        threads = [threading.Thread(target=push, args=(t,)) for t in range(4)]
        expected = 4 * (n + n // 500)
        gen = buffer.window_generator(0)
        count = 0
        for thread in threads:
            thread.start()
        while count < expected:
            count += len(await asyncio.wait_for(gen.__anext__(), timeout=5.0))
        assert count == expected
        await gen.aclose()
        for thread in threads:
            thread.join()

    run_isolated(lambda: asyncio.run(scenario()))


def test_wakeup_may_run_before_scheduling_returns() -> None:
    """The event loop thread can run a wakeup while the pushing thread is still
    inside call_soon_threadsafe(). The flag for it should be cleared afterwards."""

    class EagerLoop:
        num_calls = 0

        def call_soon_threadsafe(self, fn: Any) -> None:
            self.num_calls += 1
            fn()

    async def scenario() -> None:
        loop = EagerLoop()
        buffer = AsyncMessageBuffer(loop, persistent_messages=True)  # type: ignore
        buffer.generator_cursors[0] = -1
        for i in range(3):
            buffer.push(vm.SetPositionMessage(f"/{i}", (0.0, 0.0, 0.0)))
            assert not buffer._wake_scheduled
            assert loop.num_calls == i + 1

    run_isolated(lambda: asyncio.run(scenario()))


def test_interrupts_do_not_stop_delivery() -> None:
    """For example, Ctrl+C while a handle is being assigned to."""

    class InterruptedLoop:
        interrupt = True

        def call_soon_threadsafe(self, callback: Any) -> None:
            if self.interrupt:
                raise KeyboardInterrupt
            self.scheduled = callback

    async def scenario() -> None:
        loop = InterruptedLoop()
        buffer = AsyncMessageBuffer(loop, persistent_messages=True)  # type: ignore
        buffer.generator_cursors[0] = -1
        with pytest.raises(KeyboardInterrupt):
            buffer.push(vm.SetPositionMessage("/a", (0.0, 0.0, 0.0)))
        loop.interrupt = False
        buffer.push(vm.SetPositionMessage("/b", (0.0, 0.0, 0.0)))
        loop.scheduled()
        assert buffer.message_event.is_set()

    run_isolated(lambda: asyncio.run(scenario()))


def test_short_atomic_blocks_yield_eventually(monkeypatch: pytest.MonkeyPatch) -> None:
    """If all wakeups land in atomic blocks, we should wait for one that doesn't."""

    class FakeLoop:
        def call_soon_threadsafe(self, callback: Any) -> None:
            self.scheduled = callback

    class FakeTime:
        now = 0.0
        num_sleeps = 0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, _: float) -> None:
            self.num_sleeps += 1

    async def make_buffer() -> AsyncMessageBuffer:
        return AsyncMessageBuffer(loop, persistent_messages=True)  # type: ignore

    loop, fake_time = FakeLoop(), FakeTime()
    buffer = run_isolated(lambda: asyncio.run(make_buffer()))
    buffer.generator_cursors[0] = -1
    monkeypatch.setattr(_async_message_buffer, "time", fake_time)
    for i in range(10):
        buffer.atomic_start()
        buffer.push(vm.SetPositionMessage("/a", (float(i), 0.0, 0.0)))
        fake_time.now += 0.001
        if i > 0:
            loop.scheduled()
        buffer.atomic_end()
    assert 1 <= fake_time.num_sleeps <= 5


@pytest.mark.parametrize(
    "atomic, work", [(False, None), (True, None), (True, 0.0), (True, 0.001)]
)
def test_tight_loops_are_delivered(
    server: viser.ViserServer, atomic: bool, work: float | None
) -> None:
    """Loops that never wait shouldn't starve the event loop."""
    frames = [server.scene.add_frame(f"/frame{i}") for i in range(10)]
    stop = threading.Event()

    def animate() -> None:
        i = 0
        while not stop.is_set():
            i += 1
            with server.atomic() if atomic else contextlib.nullcontext():
                for frame in frames:
                    frame.position = (i, 0.0, 0.0)
                if work is not None:
                    time.sleep(work)

    with _connect(server) as ws:
        _wait_for_replay(ws)
        thread = threading.Thread(daemon=True, target=animate)
        thread.start()
        start_time = time.monotonic()
        for _ in range(50):
            _recv(ws)
        # Usually takes one second.
        assert time.monotonic() - start_time < 5.0
        stop.set()
        thread.join()


# --- Payloads ----------------------------------------------------------------


def test_large_replay_is_split_and_lossless() -> None:
    arrays = [
        np.random.default_rng(i).integers(0, 255, (1_500_001,), dtype=np.uint8)
        for i in range(20)
    ]

    def push(buffer: AsyncMessageBuffer) -> None:
        for i, a in enumerate(arrays):
            buffer.push(vm.SceneNodeUpdateMessage(f"/{i}", {"x": a}))
        buffer.push(
            vm.SceneNodeUpdateMessage(
                "/last", {"e": np.zeros((0, 3), np.float32), "x": arrays[0][:8]}
            )
        )

    (ws,), (messages,) = _run_producers(push, 1, vm.ReplayDoneMessage())
    assert [m.get("name") for m in messages] == (
        [f"/{i}" for i in range(20)] + ["/last", None, "/live", "/live2"]
    )
    for m, a in zip(messages, arrays):
        np.testing.assert_array_equal(m["updates"]["x"], a)
    assert messages[20]["updates"]["e"].size == 0
    assert max(map(len, ws.payloads)) < _infra._REPLAY_SPLIT_BYTES + 2_000_000


def test_windows_with_large_files_are_split(server: viser.ViserServer) -> None:
    for i in range(40):
        server.scene.add_glb(f"/glb{i}", bytes(1 << 20))
    sizes = []
    with _connect(server) as ws:
        while True:
            payload = ws.recv()
            assert isinstance(payload, bytes)
            # Payloads are compressed.
            sizes.append(int.from_bytes(payload[:8], "little"))
            if any(m["type"] == "ReplayDoneMessage" for m in _decode(payload)):
                break
    assert sum(sizes) > 40 << 20
    assert max(sizes) < 12 << 20


def test_split_windows_reach_every_client() -> None:
    """Including clients that connect after a window was split for another one."""

    async def scenario() -> list[list[Any]]:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        for i in range(12):
            buffer.push(_array_update(i, 3 << 20))
        marker = vm.ReplayDoneMessage()
        sockets = [_FakeWebsocket() for _ in range(3)]
        async with contextlib.AsyncExitStack() as stack:
            for i, ws in enumerate(sockets):
                await stack.enter_async_context(_producers(buffer, [ws], marker, i))
                await _wait_for(ws, None)
        return [
            [m.get("name") for p in ws.payloads for m in _decode(p)] for ws in sockets
        ]

    received = run_isolated(lambda: asyncio.run(scenario()))
    assert received == [[f"/{i}" for i in range(12)] + [None]] * 3


def test_replays_let_other_tasks_run() -> None:
    class EagerWebsocket(_FakeWebsocket):
        """Like a real one, if there's no backpressure."""

        async def send(self, payload: bytes) -> None:
            self.payloads.append(payload)

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        for i in range(10 * buffer.max_window_size):
            buffer.push(vm.SetPositionMessage(f"/{i}", (0.0, 0.0, 0.0)))
        ws = EagerWebsocket()
        seen = set()
        async with _producers(buffer, [ws], vm.ReplayDoneMessage()):
            while len(ws.payloads) < 10:
                seen.add(len(ws.payloads))
                await asyncio.sleep(0)
        assert len(seen) > 5

    run_isolated(lambda: asyncio.run(scenario()))


def test_client_messages_are_not_starved_by_broadcasts(
    server: viser.ViserServer,
) -> None:
    """Per-client messages don't wait for the whole replay."""

    for i in range(30):
        server.scene.add_mesh_simple(
            f"/m{i}", np.zeros((250_000, 3), np.float32), np.zeros((1, 3), np.uint32)
        )
    num_payloads = 0
    last_client_message = -1
    done = threading.Event()

    def on_connect(client: Any) -> None:
        def push() -> None:
            while not done.wait(0.02):
                client.queue_message(vm.SetPositionMessage("/mine", (0.0, 0.0, 0.0)))

        threading.Thread(target=push, daemon=True).start()

    server._websock_server.on_client_connect(on_connect)
    first_client_message = -1
    with _connect(server) as ws:
        while True:
            payload = ws.recv()
            assert isinstance(payload, bytes)
            messages = _decode(payload)
            num_payloads += 1
            if any(m.get("name") == "/mine" for m in messages):
                last_client_message = num_payloads
                if first_client_message < 0:
                    first_client_message = num_payloads
            if any(m["type"] == "ReplayDoneMessage" for m in messages):
                break
            done.wait(0.05)  # Slow reader.
    done.set()
    # Early, and not just once.
    assert 0 < first_client_message < num_payloads / 2
    assert last_client_message > num_payloads / 2


def test_shared_encoding_respects_excluded_client() -> None:
    """Windows are encoded once for clients that are in sync, but clients must
    still not receive messages they're excluded from."""

    def push(buffer: AsyncMessageBuffer) -> None:
        for i in range(10):
            m = vm.SetPositionMessage(f"/{i}", (0.0, 0.0, 0.0))
            if i % 2 == 0:
                m.excluded_self_client = 1  # type: ignore
            buffer.push(m)

    _, received = _run_producers(push, 3, vm.ReplayDoneMessage())
    all_names = [f"/{i}" for i in range(10)] + [None, "/live", "/live2"]
    odd_names = [f"/{i}" for i in range(1, 10, 2)] + [None, "/live", "/live2"]
    for i, messages in enumerate(received):
        assert [m.get("name") for m in messages] == (odd_names if i == 1 else all_names)


def _window(messages: list[Any], ids: list[int]) -> MessageWindow:
    window = MessageWindow()
    window.extend(messages)
    window.ids.extend(ids)
    return window


def test_similar_windows_are_not_shared() -> None:
    """Windows that start with the same message may differ after it."""

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        buffer.generator_cursors = {0: 0, 1: 0}
        a, b, c = [
            vm.SetPositionMessage(n, (0.0, 0.0, 0.0)) for n in ("/a", "/b", "/c")
        ]
        marker = vm.ReplayDoneMessage()
        window = _window([a, b], [0, 1])
        buffer.cache_encoding(window, b"payload")
        assert buffer.get_cached_encoding(_window([a, b], [0, 1])) == b"payload"
        for other in (
            _window([a, c], [0, 2]),
            _window([a], [0]),
            _window([a, b, c], [0, 1, 2]),
            _window([b, a], [1, 0]),
            _window([a, b, marker], [0, 1]),
            # The same message, pushed again.
            _window([a, b], [0, 3]),
        ):
            assert buffer.get_cached_encoding(other) is None
        buffer.cache_encoding(window, b"x" * (5 << 20))
        assert buffer.get_cached_encoding(window) is None

    run_isolated(lambda: asyncio.run(scenario()))


def test_mutated_messages_are_encoded_again() -> None:
    message = vm.SetPositionMessage("/a", (0.0, 0.0, 0.0))

    async def scenario() -> list[_FakeWebsocket]:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        sockets = [_FakeWebsocket(), _FakeWebsocket()]
        async with _producers(buffer, sockets, vm.ReplayDoneMessage()):
            for ws in sockets:
                await _wait_for(ws, None)
            for i in range(3):
                message.position = (float(i), 0.0, 0.0)
                buffer.push(message)
                await asyncio.sleep(0.1)
        return sockets

    for ws in run_isolated(lambda: asyncio.run(scenario())):
        received = [m for p in ws.payloads for m in _decode(p)]
        assert [m["position"][0] for m in received if "position" in m] == [0, 1, 2]


def test_encoding_cache_is_released() -> None:
    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        gens = [buffer.window_generator(i) for i in range(2)]
        buffer.push(_array_update(0, 10))
        window = await gens[0].__anext__()
        await gens[1].__anext__()
        buffer.cache_encoding(window, b"payload")
        assert buffer.get_cached_encoding(window) is not None
        for gen in gens:
            await gen.aclose()
        assert buffer._encoding_cache is None

    run_isolated(lambda: asyncio.run(scenario()))


# --- Atomic blocks -----------------------------------------------------------


def test_atomic_blocks_are_delivered_whole() -> None:
    """Nothing is sent while a block is open, and then everything in it arrives
    in one payload -- including blocks that are larger than replay payloads, and
    when no other message follows to wake up the producer."""

    async def scenario() -> list[list[str]]:
        loop = asyncio.get_running_loop()
        buffer = AsyncMessageBuffer(loop, persistent_messages=True)
        ws = _FakeWebsocket()
        buffer.push(_array_update(-1, 1 << 20))
        # A second consumer, so that encodings are shared.
        async with _producers(buffer, [ws, _FakeWebsocket()], vm.ReplayDoneMessage()):
            await _wait_for(ws, None)
            num_before = len(ws.payloads)

            buffer.atomic_start()
            for i in range(10):
                buffer.push(_array_update(i, 3 << 20))
                await asyncio.sleep(0.02)
            assert len(ws.payloads) == num_before
            buffer.atomic_end()
            await _wait_for(ws, "/9")
        return [[m["name"] for m in _decode(p)] for p in ws.payloads[num_before:]]

    payloads = run_isolated(lambda: asyncio.run(scenario()))
    assert payloads == [[f"/{i}" for i in range(10)]]


def test_open_atomic_block_holds_back_awake_consumers() -> None:
    """Consumers that were woken up by an earlier message shouldn't pick up
    messages from a block that's still open."""

    async def scenario() -> None:
        buffer = AsyncMessageBuffer(
            asyncio.get_running_loop(), persistent_messages=True
        )
        ws = _FakeWebsocket()
        async with _producers(buffer, [ws]):
            await asyncio.sleep(0.05)
            buffer.push(vm.SetPositionMessage("/before", (0.0, 0.0, 0.0)))
            buffer.atomic_start()
            buffer.push(vm.SetPositionMessage("/a", (0.0, 0.0, 0.0)))
            await asyncio.sleep(0.1)
            buffer.push(vm.SetPositionMessage("/b", (0.0, 0.0, 0.0)))
            await asyncio.sleep(0.1)
            assert len(ws.payloads) == 0
            buffer.atomic_end()
            await _wait_for(ws, "/b")
        names = [[m["name"] for m in _decode(p)] for p in ws.payloads]
        assert names == [["/before", "/a", "/b"]]

    run_isolated(lambda: asyncio.run(scenario()))


@pytest.mark.parametrize(
    "work, gap", [(0.025, None), (0.025, 0.005), (0.025, 0.016), (0.0, 0.017)]
)
@pytest.mark.parametrize("num_updates", [1, 1000])
def test_atomic_loops_are_delivered(
    server: viser.ViserServer, work: float, gap: float | None, num_updates: int
) -> None:
    """Delays between windows shouldn't line up with atomic blocks."""

    frames = [
        server.scene.add_frame(f"/frame{i}", show_axes=False)
        for i in range(num_updates)
    ]
    stop = threading.Event()

    def animate() -> None:
        i = 0
        while not stop.is_set():
            i += 1
            with server.atomic():
                for frame in frames:
                    frame.position = (i, 0.0, 0.0)
                time.sleep(work)
            if gap is not None:
                time.sleep(gap)

    received: set[float] = set()
    thread = threading.Thread(daemon=True, target=animate)
    with _connect(server) as ws:
        thread.start()
        start_time = time.monotonic()
        while len(received) < 20:
            xs = {
                m["position"][0]
                for m in _recv(ws)
                if m["type"] == "SetPositionMessage" and m["position"][0] > 0.0
            }
            # Blocks aren't split up.
            assert len(xs) <= 1
            received |= xs
        # Usually takes less than one second.
        assert time.monotonic() - start_time < 5.0
        stop.set()
        thread.join()


# --- Ordering of renders -----------------------------------------------------


def _render_request(uuid: str = "uuid") -> vm.GetRenderRequestMessage:
    return vm.GetRenderRequestMessage(
        "image/png",
        height=1,
        width=1,
        quality=80,
        position=(0.0, 0.0, 0.0),
        wxyz=(1.0, 0.0, 0.0, 0.0),
        fov=1.0,
        render_uuid=uuid,
    )


def test_renders_wait_for_replay(server: viser.ViserServer) -> None:
    """Renders that are requested when a client connects should have the entire
    scene. Other per-client messages shouldn't wait."""

    for i in range(80):
        server.scene.add_mesh_simple(
            f"/m{i}", np.zeros((250_000, 3), np.float32), np.zeros((1, 3), np.uint32)
        )
    render = _render_request()

    def on_connect(client: Any) -> None:
        def push() -> None:
            time.sleep(0.3)  # During the replay.
            client.queue_message(vm.SetPositionMessage("/before", (0.0, 0.0, 0.0)))
            client.queue_message(render)
            client.queue_message(vm.SetPositionMessage("/after", (0.0, 0.0, 0.0)))

        threading.Thread(daemon=True, target=push).start()

    server._websock_server.on_client_connect(on_connect)
    seen = []
    with _connect(server) as ws:
        while "/after" not in seen:
            seen.extend(m.get("name", m["type"]) for m in _recv(ws))
            if "ReplayDoneMessage" not in seen:
                time.sleep(0.05)  # Slow reader.
    expected = ["/before", "ReplayDoneMessage", "GetRenderRequestMessage", "/after"]
    assert [name for name in seen if name in expected] == expected


@pytest.mark.parametrize("atomic", [False, True])
def test_renders_contain_earlier_updates(
    server: viser.ViserServer, atomic: bool
) -> None:
    """Even when they don't fit in one window."""
    clients = []
    server._websock_server.on_client_connect(clients.append)
    frames = [server.scene.add_frame(f"/frame{i}") for i in range(3000)]
    render = _render_request()
    with _connect(server) as ws:
        _wait_for_replay(ws)
        for step in range(1, 6):
            with server.atomic() if atomic else contextlib.nullcontext():
                for frame in frames:
                    frame.position = (step, 0.0, 0.0)
            clients[0].queue_message(render)
            server.flush()
            clients[0].get_message_buffer().flush()
            updated = set()
            rendered = False
            while not rendered:
                for m in _recv(ws):
                    rendered |= m["type"] == "GetRenderRequestMessage"
                    if m["type"] == "SetPositionMessage" and not rendered:
                        if m["position"][0] == step:
                            updated.add(m["name"])
            assert len(updated) == len(frames)


def test_renders_in_one_window_contain_earlier_updates(
    server: viser.ViserServer,
) -> None:
    clients = []
    server._websock_server.on_client_connect(clients.append)
    points = np.zeros((1_000_000, 3), np.float32)
    frames = [server.scene.add_frame(f"/frame{i}") for i in range(3000)]

    def push() -> None:
        for i, frame in enumerate(frames):
            frame.position = (1.0, 0.0, 0.0)
            if i % 500 != 499:
                continue
            clients[0].queue_message(_render_request(str(i)))
            # Slow to send.
            server.scene.add_point_cloud(f"/points{i}", points, colors=(0, 0, 0))

    with _connect(server) as ws:
        _wait_for_replay(ws)
        # From the event loop, so nothing is sent in between.
        server.get_event_loop().call_soon_threadsafe(push)
        seen = []
        while "2999" not in seen:
            seen.extend(m.get("render_uuid", m.get("name")) for m in _recv(ws))
    assert seen.index("/frame2999") < seen.index("2999")


def test_renders_do_not_wait_for_long_atomic_blocks(server: viser.ViserServer) -> None:
    """The replay can't make progress until the block ends, and the block could be
    waiting for the render."""

    server.scene.add_frame("/frame")
    render = _render_request()
    server._websock_server.on_client_connect(
        lambda client: client.queue_message(render)
    )
    seen: list[str] = []
    with server.atomic():
        with _connect(server) as ws:
            while "GetRenderRequestMessage" not in seen:
                seen.extend(m["type"] for m in _recv(ws))
    assert "ReplayDoneMessage" not in seen


def test_renders_do_not_wait_for_own_atomic_block(server: viser.ViserServer) -> None:
    clients = []
    server._websock_server.on_client_connect(clients.append)
    server.scene.add_frame("/frame")
    with _connect(server) as ws:
        _wait_for_replay(ws)
        for atomic in (True, False):
            render = _render_request()
            with server.atomic() if atomic else contextlib.nullcontext():
                clients[0].queue_message(render)
            assert (render.after_broadcast_id == -1) == atomic
