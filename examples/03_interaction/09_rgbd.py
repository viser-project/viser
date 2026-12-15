"""Scan a scene with an RGB-D camera

Choose a view, then check "Show scan" to replace the meshes with the points
visible from that camera. Orbit around the scan to see which surfaces were
hidden. Uncheck it to choose another view.
"""

import time

import numpy as np

import viser

server = viser.ViserServer()
server.initial_camera.fov = np.deg2rad(38)
server.initial_camera.position = (1.6, -2.2, 1.5)
server.initial_camera.look_at = (0.0, 0.0, 0.2)


@server.on_client_connect
def _(client: viser.ClientHandle) -> None:
    scene = client.scene
    objects = scene.add_frame("/objects", show_axes=False)
    scene.add_box(
        "/objects/table",
        dimensions=(1.6, 1.2, 0.08),
        position=(0, 0, -0.04),
        color=(195, 190, 176),
    )
    scene.add_box(
        "/objects/box",
        dimensions=(0.45, 0.4, 0.6),
        position=(-0.3, 0.12, 0.3),
        color=(60, 130, 235),
    )
    scene.add_icosphere(
        "/objects/ball", radius=0.24, position=(0.24, -0.12, 0.24), color=(255, 95, 40)
    )

    scan = scene.add_frame("/scan", show_axes=False, visible=False)
    show = client.gui.add_checkbox("Show scan", initial_value=False)

    @show.on_update
    def _(_) -> None:
        if show.value:
            # Use the same pose for capture and reconstruction even if the
            # user moves the camera while the browser returns the image.
            camera = client.camera
            wxyz, position, fov = camera.wxyz, camera.position, camera.fov
            height = 240
            width = round(height * camera.aspect)
            color, depth = client.get_render(
                height,
                width,
                wxyz=wxyz,
                position=position,
                fov=fov,
                transport_format="png",
                include_depth=True,
            )

            # Backproject valid pixel centers in OpenCV camera coordinates.
            v, u = np.nonzero(depth)
            z = depth[v, u]
            f = height / (2 * np.tan(fov / 2))
            x = (u + 0.5 - width / 2) * z / f
            y = (v + 0.5 - height / 2) * z / f

            scan.wxyz, scan.position = wxyz, position
            scene.add_point_cloud(
                "/scan/points",
                points=np.column_stack((x, y, z)),
                colors=color[v, u, :3],
                point_size=0.0045,
                precision="float32",
                point_shading="flat",
            )
            scene.add_camera_frustum(
                "/scan/camera", fov=fov, aspect=width / height, scale=0.15
            )

        objects.visible = not show.value
        scan.visible = show.value


while True:
    time.sleep(10.0)
