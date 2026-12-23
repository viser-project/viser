"""Tests for the ViserUrdf helper."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np
import numpy.typing as npt
import pytest
import trimesh
import yourdfpy

import viser
import viser._client_autobuild
import viser.transforms as tf
from viser.extras import ViserUrdf

from .utils import viser_server

# The visual geometry is offset from the frame of its link.
_URDF = """
<robot name="test">
  <link name="base">
    <visual>
      <origin xyz="0 0 0.5"/>
      <geometry><box size="0.2 0.2 1.0"/></geometry>
    </visual>
  </link>
  <link name="arm">
    <visual>
      <origin xyz="0.5 0 0.1" rpy="0 0.2 0.3"/>
      <geometry><box size="1.0 0.1 0.1"/></geometry>
    </visual>
  </link>
  <joint name="shoulder" type="revolute">
    <parent link="base"/>
    <child link="arm"/>
    <origin xyz="0 0 1.0" rpy="0.1 0 0"/>
    <axis xyz="0 0 1"/>
    <limit lower="-1" upper="1" effort="1" velocity="1"/>
  </joint>
</robot>
"""


def _world_vertices(
    server: viser.ViserServer, mesh: viser.MeshHandle
) -> npt.NDArray[np.floating]:
    """Vertices of a mesh in the world frame, composed from the scene tree."""
    T_world_mesh = tf.SE3.identity()
    parts = mesh.name.split("/")
    for i in range(2, len(parts) + 1):
        node = server.scene.get_handle_by_name("/".join(parts[:i]))
        assert node is not None
        T_world_mesh = T_world_mesh @ tf.SE3.from_rotation_and_translation(
            tf.SO3(node.wxyz), node.position
        )
    return T_world_mesh @ np.asarray(mesh.vertices, dtype=np.float64)


@pytest.mark.parametrize("scale", [0.5, 1.0, 2.0])
@patch.object(viser._client_autobuild, "ensure_client_is_built", lambda: None)
def test_scale_applies_to_visual_origins(tmp_path: Path, scale: float) -> None:
    """Scaling a URDF should scale the whole robot around its root, including
    the offsets between links and their visual geometry."""
    urdf_path = tmp_path / "robot.urdf"
    urdf_path.write_text(_URDF)
    cfg = np.array([0.4])

    # Reference: the unscaled geometry, posed by yourdfpy.
    reference = yourdfpy.URDF.load(str(urdf_path))
    reference.update_cfg(cfg)
    assert reference.scene is not None

    with viser_server() as server:
        viser_urdf = ViserUrdf(
            server, urdf_path, scale=scale, mesh_color_override=(1.0, 0.0, 0.0)
        )
        viser_urdf.update_cfg(cfg)

        geometries = reference.scene.geometry
        assert len(viser_urdf._meshes) == len(geometries) == 2
        for mesh, (name, geometry) in zip(viser_urdf._meshes, geometries.items()):
            assert isinstance(mesh, viser.MeshHandle)
            assert isinstance(geometry, trimesh.Trimesh)
            T_world_geometry = reference.scene.graph.get(name)[0]
            np.testing.assert_allclose(
                _world_vertices(server, mesh),
                scale * trimesh.transform_points(geometry.vertices, T_world_geometry),
                atol=1e-6,
            )
