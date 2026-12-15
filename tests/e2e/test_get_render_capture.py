"""get_render() capture correctness, across transport formats.

The client-side capture path is latency-optimized: a request that arrives
alone captures in the same frame it is processed (after the SceneTree pose
appliers), a request that arrives alongside scene updates waits exactly one
frame for React to commit them, and JPEG/PNG encoding happens off the
message-handling critical path. These tests pin the contract those
optimizations must preserve: a frame returned by get_render() reflects every
scene update made before the call, and both transport formats return sane
pixels.
"""

from __future__ import annotations

import time
from typing import Generator, Literal

import numpy as np
import pytest
from playwright.sync_api import Browser

import viser
import viser._client_autobuild

from .utils import (
    center_mean,
    connect_client,
    find_free_port,
    get_client_handle,
    wait_for_connection,
    wait_for_server_ready,
)


@pytest.fixture()
def own_server() -> Generator[viser.ViserServer, None, None]:
    viser._client_autobuild.ensure_client_is_built = lambda: None
    server: viser.ViserServer | None = None
    for attempt in range(3):
        try:
            server = viser.ViserServer(port=find_free_port(), verbose=False)
            break
        except OSError:
            if attempt == 2:
                raise
    assert server is not None
    wait_for_server_ready(server.get_port())
    yield server
    server.stop()


def test_get_render_reflects_prior_scene_updates(
    own_server: viser.ViserServer, browser: Browser
) -> None:
    """A capture requested immediately after a scene mutation must show that
    mutation. This exercises the "commit_wait" path (update + request race
    down two different server buffers and the client needs a React commit
    before capturing) repeatedly, alternating colors so ANY stale frame
    fails the dominant-channel check."""
    client, page, context = connect_client(own_server, browser)
    try:
        # A box that fills the view center from the default camera pose.
        box = own_server.scene.add_box(
            "/box", color=(255, 0, 0), dimensions=(2.0, 2.0, 2.0)
        )
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)] * 2
        for i, color in enumerate(colors):
            box.color = color
            img = client.get_render(
                height=96, width=128, transport_format="png", timeout=30.0
            )
            center = center_mean(img)
            expected_channel = int(np.argmax(color))
            assert int(np.argmax(center)) == expected_channel, (
                f"iteration {i}: set color {color} but captured center "
                f"{center} -- get_render() returned a stale frame"
            )
    finally:
        page.close()  # type: ignore[attr-defined]
        context.close()  # type: ignore[attr-defined]


def test_get_render_reflects_fresh_node_poses(
    own_server: viser.ViserServer, browser: Browser
) -> None:
    """A capture requested immediately after ADDING a node at a pose must show
    the node at that pose. This is the narrowest window of the same-frame
    capture path: a fresh mount's pose transitions "waitForMakeObject" ->
    "needsUpdate" via a passive React effect, which -- unlike the store
    commit itself -- is not synchronously flushed with the sync-lane render.
    The capture hook's defensive pose sweep plus the one-frame commit wait
    must cover it; a capture of the box at the default pose (origin) or the
    previous box's position fails the centroid side check."""
    client, page, context = connect_client(own_server, browser)
    try:
        h, w = 96, 128

        def centroid_x(img: np.ndarray) -> float:
            xs = np.nonzero(img[:, :, 3] > 128)[1]
            return float(xs.mean()) if len(xs) else float("nan")

        # Ground truth: let each position fully settle, then capture.
        truth = {}
        for x in (-1.5, 1.5):
            own_server.scene.add_box(
                "/truth", color=(255, 0, 0), dimensions=(1, 1, 1), position=(x, 0, 0)
            )
            time.sleep(1.0)
            truth[x] = centroid_x(
                client.get_render(height=h, width=w, transport_format="png", timeout=30)
            )
        own_server.scene.remove_by_name("/truth")
        time.sleep(0.5)
        mid = (truth[-1.5] + truth[1.5]) / 2
        assert abs(truth[-1.5] - truth[1.5]) > 15, (
            f"positions not distinguishable from the default camera: {truth}"
        )

        # Rapid add-at-pose -> capture cycles, alternating sides, each with a
        # FRESH node name (a true first mount) and the previous node removed.
        for i in range(12):
            x = -1.5 if i % 2 == 0 else 1.5
            if i > 0:
                own_server.scene.remove_by_name(f"/fresh_{i - 1}")
            own_server.scene.add_box(
                f"/fresh_{i}",
                color=(255, 0, 0),
                dimensions=(1, 1, 1),
                position=(x, 0, 0),
            )
            img = client.get_render(
                height=h, width=w, transport_format="png", timeout=30.0
            )
            cx = centroid_x(img)
            assert np.isfinite(cx) and (cx < mid) == (truth[x] < mid), (
                f"iteration {i}: box added at x={x} but captured centroid "
                f"{cx:.1f}px (expected side of {mid:.1f}) -- capture ran "
                "before the fresh node's pose was applied"
            )
    finally:
        page.close()  # type: ignore[attr-defined]
        context.close()  # type: ignore[attr-defined]


def test_get_render_transport_formats_agree(
    own_server: viser.ViserServer, browser: Browser
) -> None:
    """Both transport formats return correctly-shaped arrays of the same
    scene: JPEG (H, W, 3) on white, PNG (H, W, 4) on transparent -- agreeing
    on the center pixels, with corner pixels showing each format's
    background convention, and repeated solo captures (the same-frame fast
    path) staying stable. The default is JPEG."""
    client, page, context = connect_client(own_server, browser)
    try:
        own_server.scene.add_box(
            "/box", color=(0, 120, 255), dimensions=(2.0, 2.0, 2.0)
        )
        h, w = 96, 128
        # The environment lighting loads asynchronously after connect, so
        # captures taken before/after it lands have different shading (that's
        # true for a capture at any speed, and not what this test is about).
        # Stabilize first: capture until two consecutive frames agree.
        prev = None
        for _ in range(40):
            cur = center_mean(
                client.get_render(height=h, width=w, transport_format="png", timeout=30)
            )
            if prev is not None and np.allclose(cur, prev, atol=2.0):
                break
            prev = cur
            time.sleep(0.1)
        jpeg = client.get_render(height=h, width=w, transport_format="jpeg", timeout=30)
        png = client.get_render(height=h, width=w, transport_format="png", timeout=30)
        assert jpeg.shape == (h, w, 3) and jpeg.dtype == np.uint8
        assert png.shape == (h, w, 4) and png.dtype == np.uint8
        # The formats agree where the box is fully opaque (background pixels
        # legitimately differ: white for JPEG, transparent for PNG).
        mask = png[:, :, 3] == 255
        assert mask.mean() > 0.02, "no opaque pixels to compare"
        assert np.allclose(
            jpeg[mask].mean(axis=0), png[mask][:, :3].mean(axis=0), atol=12.0
        ), f"jpeg {jpeg[mask].mean(axis=0)} != png {png[mask][:, :3].mean(axis=0)}"
        # Background conventions at an off-scene corner.
        assert int(png[0, 0, 3]) == 0
        assert np.all(jpeg[0, 0] >= 245)

        # The default is JPEG: same shape and white background.
        default = client.get_render(height=h, width=w, timeout=30)
        assert default.shape == (h, w, 3) and default.dtype == np.uint8
        assert np.all(default[0, 0] >= 245)
        assert np.allclose(
            default[mask].mean(axis=0), jpeg[mask].mean(axis=0), atol=12.0
        )

        # Back-to-back solo captures (no interleaved scene updates) take the
        # same-frame capture path; they must stay correct and identical-ish.
        again = client.get_render(height=h, width=w, transport_format="png", timeout=30)
        assert np.allclose(center_mean(again), center_mean(png), atol=3.0)
    finally:
        page.close()  # type: ignore[attr-defined]
        context.close()  # type: ignore[attr-defined]


@pytest.mark.parametrize("standard_depth", [False, True])
def test_get_render_depth(
    own_server: viser.ViserServer, browser: Browser, standard_depth: bool
) -> None:
    """Depth follows the requested camera, including orientation and occlusion."""
    context = browser.new_context(device_scale_factor=2 if standard_depth else 1)
    if standard_depth:
        # Exercise Three's fallback on browsers without reversed depth.
        context.add_init_script("""
            const gl = WebGL2RenderingContext.prototype;
            const getExtension = gl.getExtension;
            gl.getExtension = function(name) {
                return name === "EXT_clip_control" ? null : getExtension.call(this, name);
            };
        """)
    try:
        page = context.new_page()
        wait_for_connection(page, own_server.get_port())
        client = get_client_handle(own_server)

        def capture(
            h: int, w: int, fmt: Literal["png", "jpeg"] = "png"
        ) -> tuple[np.ndarray, np.ndarray]:
            return client.get_render(
                height=h,
                width=w,
                wxyz=(1.0, 0.0, 0.0, 0.0),
                position=(0.0, 0.0, 0.0),
                fov=np.pi / 2,
                transport_format=fmt,
                include_depth=True,
                timeout=30,
            )

        # An oversized response would close the socket. The next request
        # should still work after the client declines it.
        with pytest.raises(RuntimeError, match="capture"):
            capture(4096, 4096)

        # Keep poses and captures on one connection. Unlit faces avoid a
        # dependency on asynchronous environment map loading.
        client.scene.add_box(
            "/back",
            color=(255, 0, 0),
            dimensions=(4, 3, 0.2),
            position=(0, 0, 3.3),
            material="unlit",
        )
        box = client.scene.add_box(
            "/front", color=(0, 0, 255), dimensions=(0.6, 0.6, 0.2), material="unlit"
        )
        for side, h, w, fmt in [(1, 121, 161, "png"), (-1, 81, 125, "jpeg")]:
            box.position = (side * 0.45, -0.45, 1.6)
            color, depth = capture(h, w, fmt)
            assert color.shape == (h, w, 4 if fmt == "png" else 3)
            assert depth.shape == (h, w) and depth.dtype == np.float32
            assert depth[0, 0] == 0.0
            # Camera +Y points down. Each face has constant Z even off axis.
            dy = round(0.45 / 1.5 * h / 2)
            row, col = h // 2 - dy, w // 2 + side * dy
            assert color[row, col, :3].argmax() == 2
            assert color[-1 - row, col, :3].argmax() == 0
            np.testing.assert_allclose(
                depth[row - 3 : row + 4, col - 3 : col + 4], 1.5, atol=2e-4
            )
            np.testing.assert_allclose(depth[-1 - row, col], 3.2, atol=2e-4)

        # Point sprites should cover the same pixels in the image and depth
        # target, regardless of the interactive viewport's size or pixel ratio.
        point = client.scene.add_point_cloud(
            "/point",
            points=np.array([[0.0, 0.0, 1.0]]),
            colors=(0, 255, 0),
            point_size=0.1,
            point_shading="flat",
        )
        color, depth = capture(100, 150)
        assert np.count_nonzero(color[50, :, 1] > 128) == 10
        assert np.count_nonzero(np.isclose(depth[50], 1.0)) == 10
        point.remove()

        # A depth-composited background must use the render camera's projection,
        # even if the interactive camera has a different pose and near plane.
        client.camera.near = 0.15
        background = np.full((81, 125), 2.5, np.float32)
        background[:4, 1::2] = 0.0
        client.scene.set_background_image(
            np.full((81, 125, 3), (0, 255, 0), np.uint8), depth=background
        )
        page.wait_for_function("""() => {
            const u = window.__viserMutable.backgroundMaterial.uniforms;
            return u.depthMap.value?.isTexture && u.colorMap.value?.isTexture;
        }""")
        color, depth = capture(81, 125)
        # Filtering depth across a hole would invent a near-plane surface.
        np.testing.assert_allclose(depth[:4], background[:4], atol=2e-4)
        # Background in front of the far box and behind the near one.
        assert color[40, 62, :3].argmax() == 1
        np.testing.assert_allclose(depth[40, 62], 2.5, atol=2e-4)
        np.testing.assert_allclose(depth[28, 50], 1.5, atol=2e-4)
    finally:
        context.close()


def test_get_render_does_not_leak_capture_state_into_splat_view(
    own_server: viser.ViserServer, browser: Browser
) -> None:
    """Capturing must not corrupt the INTERACTIVE Gaussian splat view. The
    capture path calls the splat updateCamera with its virtual camera
    (uniforms, group transforms, blocking sort) and only restores the
    sorted-index attribute itself; it relies on running BEFORE the splat
    per-frame hook (priority -100), which re-applies interactive-camera
    state in the same frame. At a later priority, the frame's visible
    render draws the viewport with the capture's splat uniforms -- observed
    here as the capture's viewport size leaking across a frame boundary
    into the splat material (an in-page rAF probe can only ever see it if
    the same-frame repair did not happen)."""
    client, page, context = connect_client(own_server, browser)
    try:
        rng = np.random.default_rng(0)
        n = 2000
        own_server.scene.add_gaussian_splats(
            "/splats",
            centers=rng.normal(size=(n, 3)).astype(np.float32),
            covariances=np.tile(np.eye(3, dtype=np.float32) * 0.005, (n, 1, 1)),
            rgbs=rng.integers(0, 255, (n, 3), dtype=np.uint8),
            opacities=rng.uniform(0.5, 1.0, (n, 1)).astype(np.float32),
        )
        time.sleep(4.0)  # Splat sorter + WASM warmup.
        page.evaluate(  # type: ignore[attr-defined]
            """
            () => {
              window.__viewportSamples = new Set();
              const sample = () => {
                const scene = window.__viserMutable && window.__viserMutable.scene;
                if (scene) {
                  scene.traverse((obj) => {
                    const u = obj.material && obj.material.uniforms;
                    if (u && u.viewport && Array.isArray(u.viewport.value)) {
                      window.__viewportSamples.add(u.viewport.value.join('x'));
                    }
                  });
                }
                requestAnimationFrame(sample);
              };
              requestAnimationFrame(sample);
            }
            """
        )
        for _ in range(10):
            img = client.get_render(
                height=96, width=128, transport_format="jpeg", timeout=60.0
            )
            assert img.shape == (96, 128, 3)
        time.sleep(0.5)
        samples = page.evaluate(  # type: ignore[attr-defined]
            "() => Array.from(window.__viewportSamples)"
        )
        assert "128x96" not in samples, (
            f"capture-sized splat viewport leaked into the interactive view "
            f"(observed uniform values: {sorted(samples)})"
        )
        # Sanity: the probe did observe the interactive viewport (i.e., it
        # actually sampled splat material state).
        assert len(samples) > 0
    finally:
        page.close()  # type: ignore[attr-defined]
        context.close()  # type: ignore[attr-defined]


def test_get_render_survives_hidden_unmounted_node_pose_update(
    own_server: viser.ViserServer, browser: Browser
) -> None:
    """A pose update to a HIDDEN unmountWhenInvisible node (transform
    controls, 3D GUI, ...) must not break capture. When such a node is
    hidden, React unmounts it and its ref callback writes null into
    nodeRefFromName (whose type only admits undefined); a later pose update
    marks the pose "needsUpdate", which SceneTree's own applier skips while
    the ref is null. The capture hook's defensive pose sweep must skip it
    too -- an undefined-only guard let the null through to a TypeError,
    failing the whole capture with a spurious "could not capture a frame"
    RuntimeError on a healthy client."""
    client, page, context = connect_client(own_server, browser)
    try:
        tc = own_server.scene.add_transform_controls("/gizmo")
        time.sleep(1.0)  # Mount.
        tc.visible = False
        time.sleep(0.8)  # Unmount; ref callback nulls the map entry.
        tc.position = (1.0, 0.0, 0.0)  # Pose pending while the ref is null.
        time.sleep(0.3)
        img = client.get_render(height=64, width=64, timeout=30.0)
        assert img.shape == (64, 64, 3)
    finally:
        page.close()  # type: ignore[attr-defined]
        context.close()  # type: ignore[attr-defined]
