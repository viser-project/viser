"""Tests for general operation definitions."""

from typing import Tuple, Type

import numpy as np
import numpy.typing as npt
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import viser.transforms as vtf

from .utils import (
    assert_arrays_close,
    assert_transforms_close,
    general_group_test,
    sample_transform,
)


@general_group_test
def test_sample_uniform_valid(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check that sample_uniform() returns valid group members."""
    T = sample_transform(
        Group, batch_axes, dtype
    )  # Calls sample_uniform under the hood.
    assert_transforms_close(T, T.normalize())


@settings(deadline=None)
@given(_random_module=st.random_module())
def test_so2_from_to_radians_bijective(_random_module):
    """Check that we can convert from and to radians."""
    radians = np.random.uniform(low=-np.pi, high=np.pi)
    assert_arrays_close(vtf.SO2.from_radians(radians).as_radians(), radians)


@settings(deadline=None)
@given(_random_module=st.random_module())
def test_so3_xyzw_bijective(_random_module):
    """Check that we can convert between xyzw and wxyz quaternions."""
    T = sample_transform(vtf.SO3, (), dtype=np.float64)
    assert_transforms_close(T, vtf.SO3.from_quaternion_xyzw(T.as_quaternion_xyzw()))


@settings(deadline=None)
@given(_random_module=st.random_module())
def test_so3_rpy_bijective(_random_module):
    """Check that we can convert between quaternions and Euler angles."""
    T = sample_transform(vtf.SO3, (), dtype=np.float64)
    rpy = T.as_rpy_radians()
    assert_transforms_close(T, vtf.SO3.from_rpy_radians(rpy.roll, rpy.pitch, rpy.yaw))


@pytest.mark.parametrize(
    "dtype,offset",
    [
        # Exactly at gimbal lock, and close to it.
        (np.float32, 0.0),
        (np.float32, 1e-5),
        (np.float64, 0.0),
        (np.float64, 1e-9),
    ],
)
@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_so3_rpy_gimbal_lock(dtype: npt.DTypeLike, offset: float, sign: float):
    """Check the Euler angle round trip at and near pitch = +/-pi/2."""
    rng = np.random.default_rng(0)
    roll, yaw = rng.uniform(-np.pi, np.pi, size=(2, 100)).astype(dtype)
    pitch = np.full_like(roll, sign * (np.pi / 2 - offset))
    T = vtf.SO3.from_rpy_radians(roll, pitch, yaw)

    rpy = T.as_rpy_radians()
    assert_transforms_close(T, vtf.SO3.from_rpy_radians(rpy.roll, rpy.pitch, rpy.yaw))
    if offset == 0.0:
        np.testing.assert_array_equal(rpy.yaw, 0.0)


@pytest.mark.parametrize("sign,expected_roll", [(1.0, -0.2), (-1.0, 0.8)])
def test_so3_rpy_gimbal_lock_values(sign: float, expected_roll: float):
    """At gimbal lock, yaw is zero and roll holds the defined combination."""
    rpy = vtf.SO3.from_rpy_radians(0.3, sign * np.pi / 2, 0.5).as_rpy_radians()
    assert_arrays_close(np.array(rpy), np.array([expected_roll, sign * np.pi / 2, 0.0]))
    # Unbatched rotations give scalars, not 0-d arrays.
    assert all(isinstance(angle, np.float64) for angle in rpy)


@pytest.mark.parametrize("dtype", [np.float32, np.float64])
@pytest.mark.parametrize("scale", [1e-4, 1e3])
def test_so3_rpy_unnormalized(dtype: npt.DTypeLike, scale: float):
    """Angles do not depend on the norm of the quaternion."""
    wxyz = vtf.SO3.sample_uniform(np.random.default_rng(0), (1000,)).wxyz
    T = vtf.SO3((scale * wxyz).astype(dtype))
    rpy = T.as_rpy_radians()
    assert_arrays_close(vtf.SO3.from_rpy_radians(*rpy).as_matrix(), T.as_matrix())


def test_so3_rpy_integer_quaternion():
    """Integer quaternions have no `get_epsilon` entry, but are valid here."""
    rpy = vtf.SO3(np.array([0, 0, 0, 1])).as_rpy_radians()
    assert_arrays_close(np.array(rpy), np.array([0.0, 0.0, np.pi]))


@general_group_test
def test_log_exp_bijective(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check 1-to-1 mapping for log <=> exp operations."""
    transform = sample_transform(Group, batch_axes, dtype)

    assert transform.parameters().dtype == dtype
    tangent = transform.log()
    assert tangent.dtype == dtype
    assert tangent.shape == (*batch_axes, Group.tangent_dim)

    exp_transform = Group.exp(tangent)
    assert_transforms_close(transform, exp_transform)
    assert_arrays_close(tangent, exp_transform.log())


@general_group_test
def test_inverse_bijective(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check inverse of inverse."""
    transform = sample_transform(Group, batch_axes, dtype)
    assert_transforms_close(transform, transform.inverse().inverse())


@general_group_test
def test_matrix_bijective(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check that we can convert to and from matrices."""
    transform = sample_transform(Group, batch_axes, dtype)
    assert_transforms_close(transform, Group.from_matrix(transform.as_matrix()))


@general_group_test
def test_adjoint(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check adjoint definition."""
    transform = sample_transform(Group, batch_axes, dtype)
    omega = np.random.randn(*batch_axes, Group.tangent_dim).astype(dtype)
    assert (transform @ Group.exp(omega)).parameters().dtype == dtype
    assert_transforms_close(
        transform @ Group.exp(omega),
        Group.exp(np.einsum("...ij,...j->...i", transform.adjoint(), omega))
        @ transform,
    )


@general_group_test
def test_repr(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Smoke test for __repr__ implementations."""
    transform = sample_transform(Group, batch_axes, dtype)
    print(transform)


@general_group_test
def test_apply(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check group action interfaces."""
    T_w_b = sample_transform(Group, batch_axes, dtype)
    p_b = np.random.randn(*batch_axes, Group.space_dim).astype(dtype)

    if Group.matrix_dim == Group.space_dim:
        assert_arrays_close(
            T_w_b @ p_b,
            T_w_b.apply(p_b),
            np.einsum("...ij,...j->...i", T_w_b.as_matrix(), p_b),
        )
    else:
        # Homogeneous coordinates.
        assert Group.matrix_dim == Group.space_dim + 1
        assert_arrays_close(
            T_w_b @ p_b,
            T_w_b.apply(p_b),
            np.einsum(
                "...ij,...j->...i",
                T_w_b.as_matrix(),
                np.concatenate([p_b, np.ones_like(p_b[..., :1])], axis=-1),
            )[..., :-1],
        )


@general_group_test
def test_multiply(
    Group: Type[vtf.MatrixLieGroup], batch_axes: Tuple[int, ...], dtype: npt.DTypeLike
):
    """Check multiply interfaces."""
    T_w_b = sample_transform(Group, batch_axes, dtype)
    T_b_a = sample_transform(Group, batch_axes, dtype)
    assert_arrays_close(
        np.einsum("...ij,...jk->...ik", T_w_b.as_matrix(), T_w_b.inverse().as_matrix()),
        np.broadcast_to(
            np.eye(Group.matrix_dim, dtype=dtype),
            (*batch_axes, Group.matrix_dim, Group.matrix_dim),
        ),
    )
    assert_arrays_close(
        np.einsum(
            "...ij,...jk->...ik", T_w_b.as_matrix(), np.linalg.inv(T_w_b.as_matrix())
        ),
        np.broadcast_to(
            np.eye(Group.matrix_dim, dtype=dtype),
            (*batch_axes, Group.matrix_dim, Group.matrix_dim),
        ),
    )
    assert_transforms_close(T_w_b @ T_b_a, Group.multiply(T_w_b, T_b_a))
