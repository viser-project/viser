import numpy as np

from viser.extras import Record3dFrame


def test_downsampled_points_stay_aligned_with_rgb_pixels() -> None:
    mask = np.ones((3, 3), dtype=bool)
    mask[-1, -1] = False
    frame = Record3dFrame(
        K=np.eye(3, dtype=np.float32),
        rgb=np.arange(75, dtype=np.uint8).reshape(5, 5, 3),
        depth=np.arange(1, 10, dtype=np.float32).reshape(3, 3),
        mask=mask,
        T_world_camera=np.eye(3, 4, dtype=np.float32),
    )

    # A stride of four selects the four corners. The last one is masked out.
    points, colors = frame.get_point_cloud(downsample_factor=4)
    np.testing.assert_array_equal(colors, frame.rgb[[0, 0, 4], [0, 4, 0]])
    np.testing.assert_allclose(
        points, [[0.5, 0.5, 1.0], [13.5, 1.5, 3.0], [3.5, 31.5, 7.0]]
    )
