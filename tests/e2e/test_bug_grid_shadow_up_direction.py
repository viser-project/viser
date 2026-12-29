"""Grid shadows must land on the side facing the scene's up direction (#775)."""

from __future__ import annotations

from typing import Literal

import numpy as np
import pytest
from playwright.sync_api import Page

import viser
import viser.transforms as vtf

from .utils import center_mean, get_client_handle, wait_for_mesh_children

JS_UP_IS_THREE_Y = """
(up) => {
    const root = window.__viserSceneTree.getState()[''];
    if (!root || !root.wxyz) return false;
    const [w, x, y, z] = root.wxyz;
    const mappedY = 2 * (x * y + w * z) * up[0]
        + (1 - 2 * (x * x + z * z)) * up[1]
        + 2 * (y * z - w * x) * up[2];
    return mappedY > 0.999;
}
"""


def _center_brightness(client: viser.ClientHandle, position: np.ndarray) -> float:
    forward = -position / np.linalg.norm(position)
    right = np.roll(forward, 1)
    rotation = np.stack([right, np.cross(forward, right), forward], axis=1)
    img = client.get_render(
        height=96,
        width=128,
        wxyz=vtf.SO3.from_matrix(rotation).wxyz,
        position=position,
        fov=0.6,
        timeout=30.0,
    )
    return float(center_mean(img).mean())


@pytest.mark.parametrize(
    "direction,up,plane",
    [
        ("+z", (0, 0, 1), "xy"),
        ("-z", (0, 0, -1), "xy"),
        ("+y", (0, 1, 0), "xz"),
        ("-y", (0, -1, 0), "xz"),
        ("+x", (1, 0, 0), "yz"),
    ],
)
def test_grid_shadow_is_on_the_up_side(
    viser_server: viser.ViserServer,
    viser_page: Page,
    direction: Literal["+z", "-z", "+y", "-y", "+x"],
    up: tuple[int, int, int],
    plane: Literal["xy", "xz", "yz"],
) -> None:
    client = get_client_handle(viser_server)
    up_vec = np.array(up, dtype=np.float64)

    viser_server.scene.set_up_direction(direction)
    viser_server.scene.add_grid(
        "/grid",
        plane=plane,
        cell_thickness=0.0,
        section_thickness=0.0,
        plane_opacity=1.0,
        shadow_opacity=1.0,
    )
    viser_server.scene.add_box("/box", dimensions=(4.0, 4.0, 4.0), position=up_vec * 6)

    # Render requests can overtake the broadcast scene updates, so wait for them.
    viser_page.wait_for_function(JS_UP_IS_THREE_Y, arg=list(up), timeout=10_000)
    wait_for_mesh_children(viser_page, "/grid")
    wait_for_mesh_children(viser_page, "/box")

    above = _center_brightness(client, up_vec * 3)
    below = _center_brightness(client, -up_vec * 3)
    assert below - above > 100, (
        f"expected the shadow only from above; got {above=:.1f}, {below=:.1f}"
    )
