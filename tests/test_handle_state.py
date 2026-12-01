"""State of handles: what's stored, what user code can read, and what's sent should
always match. This includes in-place edits and concurrent assignments."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
from typing import Any

import numpy as np
import pytest

import viser
from viser import _assignable_props_api
from viser import _messages as vm
from viser._assignable_props_api import array_snapshot, arrays_equal, state_lock
from viser.infra._async_message_buffer import AsyncMessageBuffer

from .infra_utils import broadcast_messages


@pytest.fixture()
def server():
    out = viser.ViserServer(port=0, verbose=False)
    yield out
    out.stop()


def _updates(server: viser.ViserServer, name: str, prop: str) -> list[Any]:
    return [
        m.updates[prop]
        for m in broadcast_messages(server)
        if isinstance(m, vm.SceneNodeUpdateMessage)
        and m.name == name
        and prop in m.updates
    ]


def _positions(server: viser.ViserServer, name: str) -> list[Any]:
    return [
        m.position
        for m in broadcast_messages(server)
        if isinstance(m, vm.SetPositionMessage) and m.name == name
    ]


# --- Poses -------------------------------------------------------------------


def test_inplace_pose_update_is_sent(server: viser.ViserServer) -> None:
    """``handle.position += x`` mutates what the getter returned, and then assigns
    it back."""
    frame = server.scene.add_frame("/f", position=(1.0, 2.0, 3.0))
    frame.position += np.array([1.0, 0.0, 0.0])
    assert tuple(frame.position) == (2.0, 2.0, 3.0)
    assert _positions(server, "/f") == [(2.0, 2.0, 3.0)]

    position = frame.position
    position[2] = 10.0
    assert tuple(frame.position) == (2.0, 2.0, 3.0)  # Not assigned yet.
    frame.position = position
    assert _positions(server, "/f") == [(2.0, 2.0, 10.0)]


def test_inplace_bone_update_is_sent(server: viser.ViserServer) -> None:
    mesh = server.scene.add_mesh_skinned(
        "/m",
        np.zeros((3, 3)),
        np.array([[0, 1, 2]]),
        bone_wxyzs=((1.0, 0.0, 0.0, 0.0),),
        bone_positions=((0.0, 0.0, 0.0),),
        skin_weights=np.ones((3, 1)),
    )
    mesh.bones[0].position += 1.0
    assert [
        m.position
        for m in broadcast_messages(server)
        if isinstance(m, vm.SetBonePositionMessage)
    ] == [(1.0, 1.0, 1.0)]


def test_vectors_from_unusual_arrays(server: viser.ViserServer) -> None:
    frame = server.scene.add_frame("/frame")
    with pytest.warns(Warning):
        frame.position = np.array([1 + 1j, 2, 3])
    np.testing.assert_array_equal(frame.position, (1.0, 2.0, 3.0))


def test_readd_after_remove_resets_pose(server: viser.ViserServer) -> None:
    """A create coalesces with a removal of the same name. Clients that haven't
    received the removal treat the create as a replacement and keep the old pose,
    unless it's explicitly reset."""
    buffer = server._websock_server._broadcast_buffer
    for client_is_behind in (True, False):
        handle = server.scene.add_frame("/f", position=(1.0, 2.0, 3.0))
        handle.wxyz = (0.0, 1.0, 0.0, 0.0)
        buffer.generator_cursors[0] = buffer.message_counter - 1
        handle.remove()
        if not client_is_behind:
            buffer.generator_cursors[0] = buffer.message_counter - 1
        server.scene.add_frame("/f")
        assert _positions(server, "/f") == [(0.0, 0.0, 0.0)] * client_is_behind
        assert [
            m.wxyz
            for m in broadcast_messages(server)
            if isinstance(m, vm.SetOrientationMessage) and m.name == "/f"
        ] == [(1.0, 0.0, 0.0, 0.0)] * client_is_behind
        server.scene.remove_by_name("/f")
        buffer.generator_cursors.clear()
        server._run_garbage_collector(force=True)


# --- Array props -------------------------------------------------------------


@pytest.mark.parametrize(
    "shape", [(), (0,), (0, 3), (1,), (5, 3), (100_000, 3), (3, 100_000), (1, 1 << 20)]
)
def test_arrays_equal_matches_numpy(shape: tuple[int, ...]) -> None:
    rng = np.random.default_rng(0)
    a = rng.uniform(size=shape)
    assert arrays_equal(a, a.copy())
    assert not arrays_equal(a, np.zeros(shape + (2,)))
    if a.size == 0:
        return
    for index in {0, a.size // 2, a.size - 1}:
        b = np.array(a)
        b.reshape(-1)[index] += 1.0
        assert not arrays_equal(a, b)
    b = np.array(a)
    b.reshape(-1)[-1] = np.nan
    assert not arrays_equal(b, b)  # Same as np.array_equal.


def test_array_snapshot() -> None:
    a = np.asfortranarray(np.arange(6).reshape(2, 3))
    snapshot = array_snapshot(a)
    assert snapshot.flags.c_contiguous and not snapshot.flags.writeable
    assert not np.shares_memory(a, snapshot)
    np.testing.assert_array_equal(a, snapshot)


def test_array_props_are_shared_until_read(server: viser.ViserServer) -> None:
    """Handles and their queued messages share a single, immutable array."""
    points = np.random.uniform(size=(10, 3)).astype(np.float32)
    cloud = server.scene.add_point_cloud("/p", points, (1, 2, 3), precision="float32")
    (create,) = [
        m for m in broadcast_messages(server) if isinstance(m, vm.PointCloudMessage)
    ]
    assert create.props.points is cloud._impl.props.points
    assert not create.props.points.flags.writeable

    # Reads return something writable that doesn't alias the message.
    read = cloud.points
    assert read.flags.writeable
    assert cloud.points is read
    read[:] = -1.0
    np.testing.assert_array_equal(create.props.points, points)

    # Same for updates.
    cloud.points = points * 2.0
    (update,) = _updates(server, "/p", "points")
    assert update is cloud._impl.props.points
    cloud.points[:] = 0.0
    np.testing.assert_array_equal(update, points * 2.0)


@pytest.mark.parametrize("dtype", [np.float16, np.float32, np.float64])
@pytest.mark.parametrize("order", ["C", "F"])
def test_array_update_never_aliases_caller(
    server: viser.ViserServer, dtype: Any, order: Any
) -> None:
    cloud = server.scene.add_point_cloud(
        "/p", np.zeros((10, 3)), (1, 2, 3), precision="float32"
    )
    points = np.ones((10, 3), dtype=dtype, order=order)
    cloud.points = points  # type: ignore
    points[:] = 5.0
    assert (cloud._impl.props.points == 1.0).all()
    (update,) = _updates(server, "/p", "points")
    assert (update == 1.0).all()
    assert update.dtype == np.float32


def test_all_inplace_patterns_are_sent(server: viser.ViserServer) -> None:
    cloud = server.scene.add_point_cloud(
        "/p", np.zeros((4, 3)), (1, 2, 3), precision="float32"
    )

    def latest() -> np.ndarray:
        return _updates(server, "/p", "points")[-1]

    view = cloud.points[:]
    view += 1
    cloud.points = view
    assert (latest() == 1).all()
    cloud.points[:] = 7  # Not assigned; has no effect on clients.
    assert (latest() == 1).all()
    cloud.points = np.full((4, 3), 7.0)
    assert (latest() == 7).all()
    cloud.points[0] = 9
    cloud.points = cloud.points.copy()
    assert (latest()[0] == 9).all()
    # Reads reflect assignments made through any path.
    cloud.points = np.zeros((4, 3))
    assert (cloud.points == 0).all()


def test_precision_keeps_inplace_edits(server: viser.ViserServer) -> None:
    cloud = server.scene.add_point_cloud("/p", np.zeros((4, 3)), (1, 2, 3))
    cloud.points[:] = 5
    cloud.precision = "float32"
    assert (cloud.points == 5).all()
    assert (_updates(server, "/p", "points")[-1] == 5).all()


def test_redundant_assignment_discards_inplace_edits(
    server: viser.ViserServer,
) -> None:
    cloud = server.scene.add_point_cloud(
        "/p", np.zeros((4, 3)), (1, 2, 3), precision="float32"
    )
    cloud.points[:] = 5
    cloud.points = np.zeros((4, 3), np.float32)
    assert not cloud.points.any()
    assert not _updates(server, "/p", "points")


def test_array_props_accept_sequences(server: viser.ViserServer) -> None:
    """Sequences are cast when they're assigned to array props."""
    cloud = server.scene.add_point_cloud("/p", np.zeros((10, 3)), (1, 2, 3))
    cloud.colors = (255, 128, 0)  # type: ignore
    (update,) = _updates(server, "/p", "colors")
    assert update.dtype == np.uint8 and update.tolist() == [255, 128, 0]

    mesh = server.scene.add_mesh_simple("/m", np.zeros((4, 3)), np.array([[0, 1, 2]]))
    mesh.faces = [[1, 2, 3]]  # type: ignore
    (update,) = _updates(server, "/m", "faces")
    assert isinstance(update, np.ndarray) and update.dtype == np.uint32


def test_optional_array_prop_is_cast(server: viser.ViserServer) -> None:
    axes = server.scene.add_batched_axes(
        "/a", np.tile([1.0, 0.0, 0.0, 0.0], (2, 1)), np.zeros((2, 3))
    )
    axes.batched_scales = np.ones(2, dtype=np.float64)  # type: ignore
    (update,) = _updates(server, "/a", "batched_scales")
    assert update.dtype == np.float32
    axes.batched_scales = None
    (update,) = _updates(server, "/a", "batched_scales")
    assert update is None


def test_splat_count_change_sends_one_update(server: viser.ViserServer) -> None:
    """Assigning a different number of centers should send one complete buffer."""
    splats = server.scene.add_gaussian_splats(
        "/s",
        centers=np.zeros((2, 3)),
        covariances=np.tile(np.eye(3), (2, 1, 1)),
        rgbs=np.zeros((2, 3)),
        opacities=np.ones((2, 1)),
    )
    buffer = server._websock_server._broadcast_buffer
    counter = buffer.message_counter
    splats.centers = np.full((5, 3), 2.0)
    assert buffer.message_counter == counter + 1
    (update,) = _updates(server, "/s", "buffer")
    assert update.shape == (5, 8)
    np.testing.assert_array_equal(splats.centers, np.full((5, 3), 2.0))
    assert (splats.rgbs == 255).all()


def test_partial_splat_updates_include_inplace_edits(
    server: viser.ViserServer,
) -> None:
    splats = server.scene.add_gaussian_splats(
        "/splats",
        centers=np.zeros((4, 3)),
        covariances=np.tile(np.eye(3), (4, 1, 1)),
        rgbs=np.zeros((4, 3)),
        opacities=np.ones((4, 1)),
    )
    splats.centers[1] = 3.0
    splats.opacities = np.full((4, 1), 0.5)
    np.testing.assert_array_equal(splats.centers[1], 3.0)
    buffer = _updates(server, "/splats", "buffer")[-1]
    np.testing.assert_array_equal(buffer[1, :3].view(np.float32), 3.0)


# --- Concurrency -------------------------------------------------------------


def _last_sent(buffer: AsyncMessageBuffer, kind: str) -> Any:
    out = None
    for m in list(buffer.message_from_id.values()):
        if kind == "position" and isinstance(m, vm.SetPositionMessage):
            out = m.position[0]
        elif kind == "visible" and isinstance(m, vm.SetSceneNodeVisibilityMessage):
            out = m.visible
        elif kind == "color" and isinstance(m, vm.SceneNodeUpdateMessage):
            out = m.updates["color"]
        elif kind == "value" and isinstance(m, vm.GuiUpdateMessage):
            out = m.updates["value"]
    return out


@pytest.mark.parametrize("kind", ["position", "visible", "color", "value"])
def test_concurrent_assignments_match_what_is_sent(
    server: viser.ViserServer, kind: str
) -> None:
    """Otherwise, later assignments of the stored value would be dropped as
    redundant."""
    buffer = server._websock_server._broadcast_buffer
    if kind == "value":
        handle: Any = server.gui.add_number("x", 0)
    else:
        handle = server.scene.add_box("/box")

    def to_value(i: int) -> Any:
        if kind == "position":
            return (float(i), 0.0, 0.0)
        if kind == "visible":
            return bool(i % 2)
        if kind == "color":
            return (i % 256, i // 256 % 256, 0)
        return i

    def work(offset: int) -> None:
        barrier.wait()
        for i in range(30):
            setattr(handle, kind, to_value(offset + i))

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        for _ in range(60):
            barrier = threading.Barrier(4)
            threads = [
                threading.Thread(target=work, args=(i * 37 + 1,)) for i in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            stored = getattr(handle, kind)
            if kind == "position":
                stored = stored[0]
            assert stored == _last_sent(buffer, kind)
    finally:
        sys.setswitchinterval(interval)


def test_concurrent_client_updates_match_what_is_sent(
    server: viser.ViserServer,
) -> None:
    handle = server.gui.add_number("x", 0)
    buffer = server._websock_server._broadcast_buffer
    message = vm.GuiUpdateMessage(handle._impl.uuid, {"value": 0})

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        for i in range(1000):
            message.updates = {"value": 2 * i + 1}
            thread = threading.Thread(target=setattr, args=(handle, "value", 2 * i + 2))
            thread.start()
            asyncio.run_coroutine_threadsafe(
                server.gui._handle_gui_updates(0, message),  # type: ignore
                server.get_event_loop(),
            ).result()
            thread.join()
            assert handle.value == _last_sent(buffer, "value")
    finally:
        sys.setswitchinterval(interval)


def test_concurrent_splat_attributes(server: viser.ViserServer) -> None:
    n = 5000
    splats = server.scene.add_gaussian_splats(
        "/s",
        centers=np.zeros((n, 3)),
        covariances=np.tile(np.eye(3), (n, 1, 1)),
        rgbs=np.zeros((n, 3)),
        opacities=np.ones((n, 1)),
    )
    for i in range(1, 60):
        barrier = threading.Barrier(2)

        def set_centers() -> None:
            barrier.wait()
            splats.centers = np.full((n, 3), i, dtype=np.float32)

        def set_rgbs() -> None:
            barrier.wait()
            splats.rgbs = np.full((n, 3), i, dtype=np.uint8)

        threads = [threading.Thread(target=f) for f in (set_centers, set_rgbs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert (splats.centers == i).all() and (splats.rgbs == i).all()


def test_reads_do_not_revert_assignments(server: viser.ViserServer) -> None:
    cloud = server.scene.add_point_cloud(
        "/p", np.zeros((10, 3)), (1, 2, 3), precision="float32"
    )
    before = cloud._impl.props.points

    class AssignDuringCopy(np.ndarray):
        def copy(self, *args: Any, **kwargs: Any) -> np.ndarray:
            cloud.points = np.ones((10, 3))
            return np.array(self)

    stored = before.view(AssignDuringCopy)
    cloud._impl.props.points = stored  # type: ignore
    cloud.points  # A write lands in the middle of this read.
    assert (cloud._impl.props.points == 1).all()
    assert (cloud.points == 1).all()


def test_assignment_during_redundant_assignment(
    server: viser.ViserServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It's no longer redundant if there's another assignment after comparing."""
    cloud = server.scene.add_point_cloud(
        "/p", np.zeros((4, 3)), (1, 2, 3), precision="float32"
    )

    def compare(*args: Any) -> bool:
        monkeypatch.undo()
        cloud.points = np.ones((4, 3), np.float32)
        return arrays_equal(*args)

    monkeypatch.setattr(_assignable_props_api, "arrays_equal", compare)
    cloud.points = np.zeros((4, 3), np.float32)
    assert not cloud.points.any()
    assert not _updates(server, "/p", "points")[-1].any()


def test_updates_are_not_queued_after_removal(server: viser.ViserServer) -> None:
    def work() -> None:
        barrier.wait()
        with contextlib.suppress(RuntimeError):
            for j in range(6):
                handle.position = (j + 1.0, 0.0, 0.0)
                handle.axes_length = j + 1.0

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for i in range(300):
            handle = server.scene.add_frame(f"/{i}")
            barrier = threading.Barrier(2)
            thread = threading.Thread(target=work)
            thread.start()
            barrier.wait()
            handle.remove()
            thread.join()
            assert not any(
                getattr(m, "name", None) == f"/{i}"
                and isinstance(m, (vm.SetPositionMessage, vm.SceneNodeUpdateMessage))
                for m in broadcast_messages(server)
            )
    finally:
        sys.setswitchinterval(interval)


def test_assignments_in_callbacks_do_not_deadlock(server: viser.ViserServer) -> None:
    """Locks are shared between handles, so callbacks can't run while one's held."""
    handles = [server.gui.add_number(str(i), 0) for i in range(200)]
    for i, handle in enumerate(handles):
        other = handles[-1 - i]

        @handle.on_update
        def _(_, other=other) -> None:
            if other.value < 5:
                other.value += 1

    def work(i: int) -> None:
        for j in range(len(handles)):
            handles[(j * 7 + i) % len(handles)].value = 1 + i

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20.0)
        assert not thread.is_alive()


def test_locks_are_not_held_for_slow_operations(
    server: viser.ViserServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like comparing and copying arrays, or converting values from users. The event
    loop may be waiting for the lock."""
    called = []

    def check(name: str, result: Any) -> Any:
        assert not state_lock(handle._impl)._is_owned()  # type: ignore
        called.append(name)
        return result

    for name in ("arrays_equal", "array_snapshot"):
        original = getattr(_assignable_props_api, name)
        monkeypatch.setattr(
            _assignable_props_api,
            name,
            lambda *args, name=name, original=original: check(name, original(*args)),
        )

    class Coordinate:
        def __float__(self) -> float:
            return check("float", 1.0)

    handle: Any = server.scene.add_point_cloud(
        "/points", np.zeros((10, 3)), colors=(0, 0, 0), precision="float32"
    )
    called.clear()
    handle.points = np.ones((10, 3), np.float32)
    handle.position = (Coordinate(), 0.0, 0.0)
    handle.wxyz = (Coordinate(), 0.0, 0.0, 0.0)
    assert called == ["arrays_equal", "array_snapshot", "float", "float"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires fork().")
def test_global_locks_are_reset_after_fork() -> None:
    """Locks may be held by a thread that doesn't exist in the child."""
    code = """
import os, threading
from viser import _assignable_props_api
held = threading.Event()
def hold():
    for lock in _assignable_props_api._STATE_LOCKS:
        lock.acquire()
    held.set()
    threading.Event().wait()
threading.Thread(target=hold, daemon=True).start()
held.wait()
pid = os.fork()
if pid == 0:
    ok = all(
        lock.acquire(timeout=1.0)
        for lock in _assignable_props_api._STATE_LOCKS
    )
    os._exit(0 if ok else 1)
os._exit(os.WEXITSTATUS(os.waitpid(pid, 0)[1]))
"""
    subprocess.run([sys.executable, "-W", "ignore", "-c", code], check=True)
