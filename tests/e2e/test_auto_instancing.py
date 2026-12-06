"""Large groups of similar scene nodes are automatically drawn as batches. This
shouldn't be observable."""

from __future__ import annotations

import threading
from typing import Any, Callable

import numpy as np
import pytest
from playwright.sync_api import Page

import viser

from .utils import canvas_center, get_client_handle, wait_for_scene_node

Q = (0.9238795, 0.3826834, 0.0, 0.0)

# Groups need at least 64 members to be batched.
NUM_NODES = 80

# Groups for batches are children of a group with this name.
JS_NUM_BATCHES = """
() => window.__viserMutable.scene.getObjectByName("autoInstancer").children.length
"""


JS_DRAWN_MATERIALS = """
(prefix) => {
  const out = [];
  for (const [name, node] of Object.entries(window.__viserMutable.nodeRefFromName)) {
    if (!name.startsWith(prefix)) continue;
    node.traverse((o) => {
      if (o.isMesh && o.layers.isEnabled(0))
        out.push([o.material.type, o.material.color.getHex()]);
    });
  }
  return out;
}
"""


def _position(i: int) -> tuple[float, float, float]:
    return ((i % 10) * 0.6 - 2.7, (i // 10) * 0.6 - 2.1, 0.0)


# Adds a node. The final argument is used to create groups that can't be batched
# together, without any changes to appearance.
AddFn = Callable[[viser.ViserServer, str, int, int], Any]


def _add_box(server: viser.ViserServer, name: str, i: int, group: int) -> Any:
    return server.scene.add_box(
        name,
        dimensions=(0.3, 0.2, 0.1),
        color=(i * 3, 255 - i * 3, 100),
        material="unlit",
        cast_shadow=False,
        receive_shadow=False,
        flat_shading=group == 1,
        wxyz=Q,
        position=_position(i),
    )


def _add_cylinder(server: viser.ViserServer, name: str, i: int, group: int) -> Any:
    return server.scene.add_cylinder(
        name,
        radius=0.1,
        height=0.4,
        scale=(1.0, 2.0, 0.5),
        color=(i * 3, 255 - i * 3, 100),
        material="unlit",
        cast_shadow=False,
        receive_shadow=False,
        flat_shading=group == 1,
        wxyz=Q,
        position=_position(i),
    )


def _add_frame(server: viser.ViserServer, name: str, i: int, group: int) -> Any:
    return server.scene.add_frame(
        name,
        axes_length=0.3,
        axes_radius=0.02 + group * 1e-6,
        wxyz=Q,
        position=_position(i),
    )


def _render(client: viser.ClientHandle) -> np.ndarray:
    # Explicit camera: looking down along -Z, with X to the right, and tilted.
    tilt = 0.5
    return client.get_render(
        height=200,
        width=300,
        wxyz=(np.cos((np.pi + tilt) / 2), np.sin((np.pi + tilt) / 2), 0.0, 0.0),
        position=(0.0, -3.5, 6.0),
        fov=1.0,
        transport_format="png",
    ).astype(np.int32)


@pytest.mark.parametrize("add", [_add_box, _add_cylinder, _add_frame])
def test_batched_matches_individual(
    viser_server: viser.ViserServer, viser_page: Page, add: AddFn
) -> None:
    client = get_client_handle(viser_server)
    # Adaptive resolution would affect renders.
    viser_page.evaluate("window.__viserTestpoints.devSettings.set({ fixedDpr: 1 })")

    def scenario(batched: bool) -> list[np.ndarray]:
        prefix = f"/batched_{batched}"
        root = viser_server.scene.add_frame(prefix, show_axes=False)
        handles = [
            add(viser_server, f"{prefix}/{i}", i, 0 if batched else i % 2)
            for i in range(NUM_NODES)
        ]
        wait_for_scene_node(viser_page, f"{prefix}/{NUM_NODES - 1}")
        out = [_render(client)]
        assert (viser_page.evaluate(JS_NUM_BATCHES) > 0) == batched

        for i, handle in enumerate(handles):
            if i % 3 == 0:
                handle.visible = False
            if i % 3 == 1:
                handle.position = (*_position(i)[:2], 0.5)
            if i % 5 == 0 and hasattr(handle, "color"):
                handle.color = (0, 0, 255)
            if i % 5 == 1:
                handle.scale = 1.5
        out.append(_render(client))

        root.wxyz = Q
        root.position = (0.5, 0.0, 0.0)
        for i, handle in enumerate(handles):
            if i % 3 == 0:
                handle.visible = True
            if i % 7 == 0:
                handle.remove()
        out.append(_render(client))

        root.visible = False
        out.append(_render(client))
        root.visible = True
        # Added below a parent with a non-identity pose.
        for i in range(0, NUM_NODES, 7):
            add(viser_server, f"{prefix}/extra_{i}", i, 0 if batched else 1)
        out.append(_render(client))

        # Too few for batching.
        for i, handle in enumerate(handles):
            if i % 7 != 0 and i > 20:
                handle.remove()
        out.append(_render(client))
        assert viser_page.evaluate(JS_NUM_BATCHES) == 0
        root.remove()
        out.append(_render(client))
        return out

    batched = scenario(True)
    individual = scenario(False)
    assert (batched[0][..., 3] > 0).mean() > 0.01
    assert (batched[0] != batched[1]).any()
    for step, (a, b) in enumerate(zip(batched, individual)):
        # Allow for differences in how ties in depth are resolved.
        assert (np.abs(a - b).max(axis=-1) > 16).mean() < 0.002, step


def test_point_light_shadows(viser_server: viser.ViserServer, viser_page: Page) -> None:
    """Point lights draw shadows in six directions, with different objects in view."""
    client = get_client_handle(viser_server)
    viser_page.evaluate("window.__viserTestpoints.devSettings.set({ fixedDpr: 1 })")
    viser_server.scene.configure_default_lights(False)
    viser_server.scene.configure_environment_map(None)
    viser_server.scene.add_light_point(
        "/light", position=(0.0, 0.0, 2.0), intensity=60.0, cast_shadow=True
    )
    viser_server.scene.add_box(
        "/floor",
        dimensions=(12.0, 12.0, 0.1),
        position=(0.0, 0.0, -0.1),
        color=(255, 255, 255),
        cast_shadow=False,
    )

    def render(batched: bool) -> np.ndarray:
        prefix = f"/batched_{batched}"
        root = viser_server.scene.add_frame(prefix, show_axes=False)
        for i in range(NUM_NODES):
            viser_server.scene.add_box(
                f"{prefix}/{i}",
                dimensions=(0.2, 0.2, 0.5),
                color=(255, 0, 0),
                position=_position(i),
                flat_shading=not batched and i % 2 == 0,
            )
        wait_for_scene_node(viser_page, f"{prefix}/{NUM_NODES - 1}")
        out = _render(client)
        assert (viser_page.evaluate(JS_NUM_BATCHES) > 0) == batched
        root.remove()
        return out

    a, b = render(True), render(False)
    # In the shadow of a box, but not covered by one.
    shadows = (b.max(axis=-1) == b[..., 3]) & (b[..., :3].max(axis=-1) < 50)
    assert shadows.mean() > 0.01
    assert (np.abs(a - b).max(axis=-1) > 16).mean() < 0.005


def test_context_loss(viser_server: viser.ViserServer, viser_page: Page) -> None:
    """For example, after a GPU is reset or a laptop wakes up."""
    client = get_client_handle(viser_server)
    viser_page.evaluate("window.__viserTestpoints.devSettings.set({ fixedDpr: 1 })")
    for i in range(NUM_NODES):
        _add_box(viser_server, f"/boxes/{i}", i, 0)
    wait_for_scene_node(viser_page, f"/boxes/{NUM_NODES - 1}")
    before = _render(client)
    assert viser_page.evaluate(JS_NUM_BATCHES) > 0
    assert (before[..., 3] > 0).mean() > 0.01

    viser_page.evaluate(
        """async () => {
          const { canvas } = window.__viserMutable;
          const extension = canvas.getContext("webgl2").getExtension(
            "WEBGL_lose_context"
          );
          for (const [event, action] of [
            ["webglcontextlost", () => extension.loseContext()],
            ["webglcontextrestored", () => extension.restoreContext()],
          ]) {
            const done = new Promise((resolve) =>
              canvas.addEventListener(event, resolve, { once: true })
            );
            action();
            await done;
            await new Promise((resolve) => setTimeout(resolve, 500));
          }
        }"""
    )
    np.testing.assert_array_equal(_render(client), before)
    # Batches that grow afterwards.
    for i in range(NUM_NODES):
        _add_box(viser_server, f"/more/{i}", i, 0)
    wait_for_scene_node(viser_page, f"/more/{NUM_NODES - 1}")
    viser_server.scene.remove_by_name("/boxes")
    np.testing.assert_array_equal(_render(client), before)


def test_visibility_does_not_change_draw_order(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """The order that coincident objects are drawn in determines which is visible."""
    client = get_client_handle(viser_server)
    # Adaptive resolution would affect renders.
    viser_page.evaluate("window.__viserTestpoints.devSettings.set({ fixedDpr: 1 })")
    handles = [
        viser_server.scene.add_box(
            f"/boxes/{i}",
            color=(i * 3, 255 - i * 3, 100),
            material="unlit",
            cast_shadow=False,
        )
        for i in range(NUM_NODES)
    ]
    wait_for_scene_node(viser_page, f"/boxes/{NUM_NODES - 1}")
    before = _render(client)
    assert viser_page.evaluate(JS_NUM_BATCHES) > 0
    for hidden in (handles[:40], handles[40:], handles[::3]):
        for handle in hidden:
            handle.visible = False
        _render(client)
        for handle in hidden:
            handle.visible = True
        np.testing.assert_array_equal(_render(client), before)


@pytest.mark.parametrize(
    "kind", ["subdivisions", "scale", "opacity", "wireframe", "far"]
)
def test_unsuitable_nodes_are_not_batched(
    viser_server: viser.ViserServer, viser_page: Page, kind: str
) -> None:
    client = get_client_handle(viser_server)

    for suitable in (False, True):
        viser_server.scene.add_frame(f"/{suitable}", show_axes=False)
        for i in range(NUM_NODES):
            x, y, z = _position(i)
            handle = viser_server.scene.add_icosphere(
                f"/{suitable}/{i}", radius=0.1, position=(x, y, z)
            )
            if suitable:
                continue
            if kind == "subdivisions":
                handle.subdivisions = 9
            elif kind == "scale":
                handle.scale = 1e-13
            elif kind == "opacity":
                handle.opacity = 0.5
            elif kind == "wireframe":
                handle.wireframe = True
            elif kind == "far":
                # Too far for single precision.
                handle.position = (x + 1e6, y, z)
        wait_for_scene_node(viser_page, f"/{suitable}/{NUM_NODES - 1}")
        for _ in range(3):
            _render(client)
        num_drawn = viser_page.evaluate(JS_DRAWN_MATERIALS, f"/{suitable}/")
        assert (len(num_drawn) == 0) == suitable
        assert (viser_page.evaluate(JS_NUM_BATCHES) > 0) == suitable
        viser_server.scene.remove_by_name(f"/{suitable}")


def _click_until(
    page: Page, position: tuple[float, float], event: threading.Event
) -> None:
    for _ in range(20):
        page.mouse.move(*position)
        page.wait_for_timeout(300)
        page.mouse.click(*position)
        if event.wait(0.5):
            return
    raise AssertionError("Click wasn't received.")


def test_batched_nodes_are_clickable(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    clicked: list[str] = []
    event = threading.Event()

    def on_click(e: viser.SceneNodePointerEvent) -> None:
        clicked.append(e.target.name)
        event.set()

    for i in range(NUM_NODES):
        _add_box(viser_server, f"/box_{i}", i, 0)
    big = viser_server.scene.add_box(
        "/center",
        dimensions=(2.0, 2.0, 0.5),
        position=(0.0, 0.0, 2.0),
        material="unlit",
        cast_shadow=False,
        receive_shadow=False,
        flat_shading=False,
    )
    big.on_click(on_click)
    wait_for_scene_node(viser_page, "/center")
    _render(client)
    # Let the camera settle.
    viser_page.wait_for_timeout(500)
    assert viser_page.evaluate(JS_NUM_BATCHES) == 1

    center = canvas_center(viser_page)
    _click_until(viser_page, center, event)
    assert set(clicked) == {"/center"}

    # Hidden nodes shouldn't receive events.
    event.clear()
    big.visible = False
    _render(client)
    viser_page.mouse.click(*center)
    assert not event.wait(0.5)


def test_children_of_batched_nodes_bubble_clicks(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Clicks on non-interactive descendants are handled by interactive
    ancestors, so batched descendants still need to be raycast against."""
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    event = threading.Event()

    parent = viser_server.scene.add_icosphere("/parent", radius=0.01)
    parent.position = (30.0, 0.0, 0.0)  # Offscreen.
    parent.on_click(lambda _: event.set())
    for i in range(NUM_NODES):
        x, y, z = _position(i)
        child = _add_box(viser_server, f"/parent/{i}", i, 0)
        child.position = (x - 30.0, y, z)
    viser_server.scene.add_box(
        "/parent/center",
        dimensions=(2.0, 2.0, 0.5),
        position=(-30.0, 0.0, 2.0),
        material="unlit",
        cast_shadow=False,
        receive_shadow=False,
        flat_shading=False,
    )
    wait_for_scene_node(viser_page, "/parent/center")
    _render(client)
    # Let the camera settle.
    viser_page.wait_for_timeout(500)
    assert viser_page.evaluate(JS_NUM_BATCHES) == 1

    center = canvas_center(viser_page)
    _click_until(viser_page, center, event)


def test_removed_nodes_are_not_retained(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Including by the initial state of R3F's store."""
    client = get_client_handle(viser_server)
    num_points = 300_000
    viser_server.scene.add_point_cloud(
        "/points",
        np.zeros((num_points, 3), dtype=np.float32),
        np.zeros((num_points, 3), dtype=np.uint8),
        precision="float32",
        point_size=1e-5,
    )
    wait_for_scene_node(viser_page, "/points")
    _render(client)
    cdp = viser_page.context.new_cdp_session(viser_page)

    def heap_mb() -> float:
        for _ in range(3):
            cdp.send("HeapProfiler.collectGarbage")
            viser_page.wait_for_timeout(100)
        usage = cdp.send("Runtime.getHeapUsage")
        return (usage["usedSize"] + usage["backingStorageSize"]) / 1e6

    before = heap_mb()
    viser_server.scene.remove_by_name("/points")
    viser_page.wait_for_function(
        "() => !('/points' in window.__viserMutable.nodeRefFromName)"
    )
    expected = 0.8 * num_points * 15 / 1e6
    for i in range(20):
        # Flush dispose callbacks, React's alternate fibers, etc.
        viser_server.scene.add_frame(f"/frame_{i}")
        viser_page.wait_for_timeout(300)
        if before - heap_mb() > expected:
            return
    raise AssertionError("Buffers are still retained.")


def test_clickable_nodes_keep_their_materials(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Clickable from the first render, and then falling out of a batch."""
    client = get_client_handle(viser_server)
    with viser_server.atomic():
        for i in range(3):
            viser_server.scene.add_box(f"/few/{i}", color=(255, 0, 0)).on_click(
                lambda _: None
            )
        handles = []
        for i in range(NUM_NODES):
            handle = viser_server.scene.add_icosphere(f"/many/{i}", color=(255, 0, 0))
            handle.on_click(lambda _: None)
            handles.append(handle)
    wait_for_scene_node(viser_page, f"/many/{NUM_NODES - 1}")
    _render(client)
    red = ["MeshStandardMaterial", 0xFF0000]
    assert viser_page.evaluate(JS_DRAWN_MATERIALS, "/few/") == [red] * 3
    assert viser_page.evaluate(JS_DRAWN_MATERIALS, "/many/") == []
    for handle in handles[10:]:
        handle.remove()
    _render(client)
    assert viser_page.evaluate(JS_DRAWN_MATERIALS, "/many/") == [red] * 10


def _move_until_hovered(page: Page, x: float, y: float, hovered: bool) -> None:
    for i in range(100):
        page.mouse.move(x + i % 2, y)
        page.wait_for_timeout(200)
        if hovered == page.evaluate(
            "() => document.body.style.cursor === 'pointer'"
            " || window.__viserMutable.canvas.style.cursor === 'pointer'"
        ):
            return
    raise AssertionError(f"Expected {hovered=}.")


@pytest.mark.parametrize("change", ["material", "side", "activate", "deactivate"])
def test_hover_ends_after_changes(
    viser_server: viser.ViserServer, viser_page: Page, change: str
) -> None:
    """Meshes shouldn't be remounted while they're hovered: the end of the hover
    would be missed."""
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    box = viser_server.scene.add_box("/center", dimensions=(3.0, 3.0, 0.1))
    box.on_click(lambda _: None)
    others = []

    def add(count: int) -> None:
        for _ in range(count):
            others.append(
                viser_server.scene.add_box(
                    f"/others/{len(others)}", position=(50.0, 0.0, 0.0)
                )
            )

    add({"activate": 60, "deactivate": 80}.get(change, 0))
    wait_for_scene_node(viser_page, "/center")
    _render(client)
    x, y = canvas_center(viser_page)
    _move_until_hovered(viser_page, x, y, True)

    num_batches = viser_page.evaluate(JS_NUM_BATCHES)
    if change == "material":
        box.material = "toon3"
    elif change == "side":
        box.side = "double"
    elif change == "activate":
        add(20)
    else:
        for other in others[:70]:
            other.remove()
    viser_page.wait_for_timeout(500)
    _render(client)
    if change in ("activate", "deactivate"):
        assert viser_page.evaluate(JS_NUM_BATCHES) != num_batches
    _move_until_hovered(viser_page, 5, y, False)


def test_batched_nodes_have_outlines(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    box = viser_server.scene.add_box("/center", dimensions=(3.0, 3.0, 0.1))
    box.on_click(lambda _: None)
    for i in range(NUM_NODES):
        viser_server.scene.add_box(f"/others/{i}", position=(50.0, 0.0, 0.0))
    wait_for_scene_node(viser_page, f"/others/{NUM_NODES - 1}")
    _render(client)
    assert viser_page.evaluate(JS_NUM_BATCHES) > 0
    num_outlines = """() => {
      let count = 0;
      window.__viserMutable.scene.traverseVisible((o) => {
        if (o.isMesh && o.material.uniforms?.screenspace !== undefined) count++;
      });
      return count;
    }"""
    num_before = viser_page.evaluate(num_outlines)
    x, y = canvas_center(viser_page)
    _move_until_hovered(viser_page, x, y, True)
    viser_page.wait_for_function(f"() => ({num_outlines})() === {num_before + 1}")
    _move_until_hovered(viser_page, 5, y, False)
    viser_page.wait_for_function(f"() => ({num_outlines})() === {num_before}")


def test_point_clouds_bubble_clicks(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    event = threading.Event()
    parent = viser_server.scene.add_icosphere("/parent", radius=1e-3)
    parent.position = (30.0, 0.0, 0.0)  # Offscreen.
    parent.on_click(lambda _: event.set())
    viser_server.scene.add_point_cloud(
        "/parent/points",
        np.random.default_rng(0).uniform(-1, 1, (1000, 3)),
        (255, 0, 0),
        position=(-30.0, 0.0, 0.0),
    )
    wait_for_scene_node(viser_page, "/parent/points")
    _click_until(viser_page, canvas_center(viser_page), event)


def test_batched_axes_outline_follows_instance(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    client = get_client_handle(viser_server)
    client.camera.position = (0.0, 0.01, 10.0)
    client.camera.look_at = (0.0, 0.0, 0.0)
    axes = viser_server.scene.add_batched_axes(
        "/axes",
        batched_wxyzs=np.tile([1.0, 0.0, 0.0, 0.0], (2, 1)),
        batched_positions=np.array([[0.0, 0.0, 0.0], [30.0, 0.0, 0.0]]),
        axes_length=1.0,
        axes_radius=0.5,
        position=(0.0, 0.0, 0.5),
    )
    axes.on_click(lambda _: None)
    wait_for_scene_node(viser_page, "/axes")
    x, y = canvas_center(viser_page)
    for i in range(100):
        viser_page.mouse.move(x + i % 2, y)
        viser_page.wait_for_timeout(200)
        stale = viser_page.evaluate(
            """() => {
              let hovered = 0, stale = 0;
              window.__viserMutable.nodeRefFromName["/axes"].traverse((o) => {
                if (!o.isMesh || o.isInstancedMesh || !o.visible) return;
                hovered++;
                const expected = o.matrix.clone().compose(
                  o.position, o.quaternion, o.scale
                ).premultiply(o.parent.matrixWorld);
                if (o.matrixWorld.elements.some(
                    (v, i) => Math.abs(v - expected.elements[i]) > 1e-4))
                  stale++;
              });
              return hovered === 0 ? null : stale;
            }"""
        )
        if stale is not None:
            assert stale == 0
            return
    raise AssertionError("Never hovered.")
