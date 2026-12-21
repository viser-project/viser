import sys

import imageio.v3 as iio
import numpy as np
import pytest

from viser._image_encoding import cv2_imencode_with_fallback


@pytest.mark.parametrize("channels", [3, 4])
@pytest.mark.parametrize("channel_ordering", ["rgb", "bgr"])
def test_image_encode_png(monkeypatch, channels, channel_ordering) -> None:
    image = np.random.randint(0, 256, (100, 100, channels), dtype=np.uint8)
    bytes_cv2 = cv2_imencode_with_fallback(
        "png", image, jpeg_quality=None, channel_ordering=channel_ordering
    )
    monkeypatch.setitem(sys.modules, "cv2", None)
    bytes_no_cv2 = cv2_imencode_with_fallback(
        "png", image, jpeg_quality=None, channel_ordering=channel_ordering
    )
    assert bytes_cv2 != bytes_no_cv2, (
        "Expected different byte outputs for PNG encoding with and without cv2."
    )
    np.testing.assert_array_equal(
        iio.imread(bytes_cv2, extension=".png"),
        iio.imread(bytes_no_cv2, extension=".png"),
    )


@pytest.mark.parametrize("jpeg_quality", [None, 75, 95])
@pytest.mark.parametrize("channel_ordering", ["rgb", "bgr"])
def test_image_encode_jpeg_rgba(monkeypatch, jpeg_quality, channel_ordering) -> None:
    image = np.random.default_rng(0).integers(0, 256, (24, 32, 4), dtype=np.uint8)
    original = image.copy()
    bytes_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=jpeg_quality, channel_ordering=channel_ordering
    )
    monkeypatch.setitem(sys.modules, "cv2", None)
    bytes_no_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=jpeg_quality, channel_ordering=channel_ordering
    )
    bytes_rgb = cv2_imencode_with_fallback(
        "jpeg",
        image[..., :3],
        jpeg_quality=jpeg_quality,
        channel_ordering=channel_ordering,
    )
    assert bytes_no_cv2 == bytes_rgb
    np.testing.assert_array_equal(image, original)
    np.testing.assert_array_equal(
        iio.imread(bytes_cv2, extension=".jpeg"),
        iio.imread(bytes_no_cv2, extension=".jpeg"),
    )


def test_image_encode_jpeg_quality_75(monkeypatch) -> None:
    image = np.random.randint(0, 256, (100, 100, 3), dtype=np.uint8)
    bytes_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=75, channel_ordering="rgb"
    )
    monkeypatch.setitem(sys.modules, "cv2", None)
    bytes_no_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=75, channel_ordering="rgb"
    )
    np.testing.assert_array_equal(
        iio.imread(bytes_cv2, extension=".jpeg"),
        iio.imread(bytes_no_cv2, extension=".jpeg"),
    )


def test_image_encode_jpeg_no_quality(monkeypatch) -> None:
    image = np.random.randint(0, 256, (100, 100, 3), dtype=np.uint8)
    bytes_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=None, channel_ordering="rgb"
    )
    monkeypatch.setitem(sys.modules, "cv2", None)
    bytes_no_cv2 = cv2_imencode_with_fallback(
        "jpeg", image, jpeg_quality=None, channel_ordering="rgb"
    )
    np.testing.assert_array_equal(
        iio.imread(bytes_cv2, extension=".jpeg"),
        iio.imread(bytes_no_cv2, extension=".jpeg"),
    )
