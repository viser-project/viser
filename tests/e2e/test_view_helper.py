"""E2E tests for the view helper (``SceneApi.configure_view_helper``): the axes
gizmo in a corner of the viewport that turns the camera to axis-aligned views."""

from __future__ import annotations

import time

import numpy as np
from playwright.sync_api import Page

import viser

from .utils import get_client_handle

# Page-space position of the head at the end of a viser-world axis, computed
# like ViewHelper.tsx places it: 80 px from the corner, axes 40 px long, and
# rotated by R_camera^-1 * R_threeworld_world.
JS_AXIS_HEAD_XY = """
([direction, placement]) => {
    const mutable = window.__viserMutable;
    const camera = mutable.camera;
    const Q = camera.quaternion.constructor;
    const V = camera.position.constructor;
    const wxyz = window.__viserSceneTree.getState()[''].wxyz;
    const rotation = camera.quaternion.clone().invert().multiply(
        new Q(wxyz[1], wxyz[2], wxyz[3], wxyz[0]));
    const v = new V(direction[0], direction[1], direction[2]).applyQuaternion(rotation);
    const rect = mutable.canvas.getBoundingClientRect();
    const cx = placement.endsWith('left') ? rect.left + 80 : rect.right - 80;
    const cy = placement.startsWith('top') ? rect.top + 80 : rect.bottom - 80;
    return [cx + 40 * v.x, cy - 40 * v.y];
}
"""


def _view_direction(client: viser.ClientHandle) -> np.ndarray:
    """Unit vector from the orbit target to the camera, in viser world."""
    offset = np.asarray(client.camera.position) - np.asarray(client.camera.look_at)
    return offset / np.linalg.norm(offset)


def _wait_for_view_direction(
    client: viser.ClientHandle, expected: tuple[float, float, float] | np.ndarray
) -> None:
    """Wait until the camera looks along ``expected`` and has come to rest."""
    deadline = time.monotonic() + 5.0
    previous = None
    while time.monotonic() < deadline:
        pose = np.concatenate([client.camera.position, client.camera.look_at])
        if (
            np.allclose(_view_direction(client), expected, atol=1e-3)
            and previous is not None
            and np.allclose(pose, previous, atol=1e-6)
        ):
            return
        previous = pose
        time.sleep(0.1)
    raise AssertionError(
        f"camera view direction {_view_direction(client)} never reached {expected}"
    )


def _click_axis_head(
    page: Page, direction: tuple[float, float, float], placement: str
) -> None:
    x, y = page.evaluate(JS_AXIS_HEAD_XY, [list(direction), placement])
    # Nothing (e.g. a notification or panel) covers the head.
    assert (
        page.evaluate("([x, y]) => document.elementFromPoint(x, y).tagName", [x, y])
        == "CANVAS"
    )
    page.mouse.click(x, y)


def _start_from_generic_view(page: Page, client: viser.ClientHandle) -> None:
    client.camera.position = (2.0, -3.0, 1.5)
    client.camera.look_at = (0.5, 0.0, 0.0)
    _wait_for_view_direction(client, np.array([1.5, -3.0, 1.5]) / np.sqrt(13.5))
    # Let the gizmo pick up the new camera orientation.
    page.wait_for_timeout(200)


def test_click_axis_heads_turns_camera(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Clicking an axis head moves the camera onto that axis, keeping the orbit
    target and distance."""
    viser_server.scene.configure_view_helper()
    client = get_client_handle(viser_server)

    for direction in [(1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, 1.0)]:
        _start_from_generic_view(viser_page, client)
        distance = np.linalg.norm(
            np.asarray(client.camera.position) - np.asarray(client.camera.look_at)
        )
        _click_axis_head(viser_page, direction, "bottom-right")
        _wait_for_view_direction(client, direction)
        np.testing.assert_allclose(client.camera.look_at, (0.5, 0.0, 0.0), atol=1e-3)
        np.testing.assert_allclose(
            np.linalg.norm(
                np.asarray(client.camera.position) - np.asarray(client.camera.look_at)
            ),
            distance,
            rtol=1e-3,
        )


def test_follows_up_direction_and_placement(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """The axes are viser-world axes, also when the up direction is changed."""
    viser_server.scene.set_up_direction("+y")
    viser_server.scene.configure_view_helper(placement="bottom-left")
    client = get_client_handle(viser_server)
    # Let the camera finish turning to the new up direction.
    viser_page.wait_for_timeout(1000)

    _start_from_generic_view(viser_page, client)
    _click_axis_head(viser_page, (0.0, 0.0, 1.0), "bottom-left")
    _wait_for_view_direction(client, (0.0, 0.0, 1.0))


def test_click_is_not_a_scene_pointer_event(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """A click on the view helper does not reach scene pointer callbacks."""
    viser_server.scene.configure_view_helper()
    client = get_client_handle(viser_server)
    events: list[viser.ScenePointerEvent] = []
    client.scene.on_pointer_event("click")(events.append)
    _start_from_generic_view(viser_page, client)

    _click_axis_head(viser_page, (1.0, 0.0, 0.0), "bottom-right")
    _wait_for_view_direction(client, (1.0, 0.0, 0.0))

    # A click elsewhere on the canvas still reaches the callback.
    box = viser_page.locator("canvas").first.bounding_box()
    assert box is not None
    viser_page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    deadline = time.monotonic() + 5.0
    while not events and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(events) == 1


def test_disabled_view_helper_does_nothing(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Disabling the view helper removes it."""
    viser_server.scene.configure_view_helper()
    viser_server.scene.configure_view_helper(enabled=False)
    client = get_client_handle(viser_server)
    _start_from_generic_view(viser_page, client)
    before = _view_direction(client)

    _click_axis_head(viser_page, (1.0, 0.0, 0.0), "bottom-right")
    viser_page.wait_for_timeout(1000)
    np.testing.assert_allclose(_view_direction(client), before, atol=1e-3)
