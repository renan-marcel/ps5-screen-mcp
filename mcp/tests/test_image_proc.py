# SPDX-License-Identifier: GPL-3.0-only
"""Testes de image_proc: resize, conversão, H.264 (Avcap2) e HDR (.jxr)."""

from __future__ import annotations

import base64
import io
import sys
import types

import pytest
from PIL import Image

from ps5_screenshot_mcp.client import ShotFormat
from ps5_screenshot_mcp.image_proc import (
    HDRSupportError,
    JXR_MAGIC_PREFIX,
    is_h264,
    is_jxr,
    process_screenshot,
)


def _make_png_bytes(width: int, height: int, mode: str = "RGB") -> bytes:
    color = (40, 120, 220, 180) if mode == "RGBA" else (40, 120, 220)
    img = Image.new(mode, (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(width: int, height: int) -> bytes:
    img = Image.new("RGB", (width, height), color=(200, 80, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_downscale_4k_png_to_jpeg() -> None:
    raw = _make_png_bytes(3840, 2160)
    processed = process_screenshot(
        raw,
        source_format=ShotFormat.PNG,
        max_width=1280,
        output_format="jpeg",
        quality=85,
    )

    assert processed.original_width == 3840
    assert processed.original_height == 2160
    assert processed.output_width == 1280
    assert processed.output_height == 720
    assert processed.original_format == "png"
    assert processed.output_format == "jpeg"
    assert processed.mime_type == "image/jpeg"

    decoded = base64.b64decode(processed.base64_data)
    assert decoded == processed.data
    with Image.open(io.BytesIO(decoded)) as out_img:
        assert out_img.format == "JPEG"
        assert out_img.size == (1280, 720)


def test_no_upscale_when_smaller_than_max_width() -> None:
    raw = _make_jpeg_bytes(800, 450)
    processed = process_screenshot(
        raw,
        source_format=ShotFormat.JPG,
        max_width=1280,
        output_format="png",
    )

    assert processed.original_width == 800
    assert processed.original_height == 450
    assert processed.output_width == 800
    assert processed.output_height == 450
    assert processed.output_format == "png"
    assert processed.mime_type == "image/png"


def test_rgba_png_to_jpeg_conversion() -> None:
    raw = _make_png_bytes(640, 360, mode="RGBA")
    processed = process_screenshot(
        raw,
        source_format=ShotFormat.PNG,
        max_width=320,
        output_format="jpeg",
        quality=80,
    )

    assert processed.output_width == 320
    assert processed.output_height == 180
    assert processed.mime_type == "image/jpeg"
    with Image.open(io.BytesIO(processed.data)) as out_img:
        assert out_img.mode == "RGB"
        assert out_img.size == (320, 180)


def test_jxr_detection_and_missing_imagecodecs_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_jxr = JXR_MAGIC_PREFIX + b"\x00" * 64
    assert is_jxr(fake_jxr) is True
    assert is_jxr(b"not-jxr", ShotFormat.JXR) is True
    assert is_jxr(_make_png_bytes(16, 16), ShotFormat.PNG) is False

    monkeypatch.setitem(sys.modules, "imagecodecs", None)
    with pytest.raises(HDRSupportError, match=r"\[hdr\]"):
        process_screenshot(fake_jxr, source_format=ShotFormat.JXR)


def test_jxr_decode_with_mocked_imagecodecs(monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy", reason="numpy required for mocked JXR array test")
    fake_jxr = JXR_MAGIC_PREFIX + b"\x01\x02\x03\x04"

    fake_mod = types.ModuleType("imagecodecs")
    hdr_pixels = np.full((1440, 2560, 3), 1.5, dtype=np.float32)
    fake_mod.jpegxr_decode = lambda data: hdr_pixels  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "imagecodecs", fake_mod)

    processed = process_screenshot(
        fake_jxr,
        source_format=ShotFormat.JXR,
        max_width=1280,
        output_format="jpeg",
        quality=85,
    )
    assert processed.original_format == "jxr"
    assert processed.original_width == 2560
    assert processed.original_height == 1440
    assert processed.output_width == 1280
    assert processed.output_height == 720


def test_h264_keyframe_decode_and_downscale() -> None:
    import av

    src = Image.new("RGB", (1920, 1080), color=(240, 100, 30))
    enc = av.CodecContext.create("libx264", "w")
    enc.width = 1920
    enc.height = 1080
    enc.pix_fmt = "yuv420p"
    enc.options = {"preset": "ultrafast", "tune": "zerolatency"}
    enc.open()
    frame = av.VideoFrame.from_image(src)
    packets = list(enc.encode(frame)) + list(enc.encode(None))
    annexb = b"".join(bytes(p) for p in packets)

    assert is_h264(annexb) is True
    processed = process_screenshot(
        annexb,
        source_format=ShotFormat.H264,
        max_width=1280,
        output_format="jpeg",
        quality=85,
    )
    assert processed.original_format == "h264"
    assert processed.original_width == 1920
    assert processed.original_height == 1080
    assert processed.output_width == 1280
    assert processed.output_height == 720
    assert processed.mime_type == "image/jpeg"
    with Image.open(io.BytesIO(processed.data)) as out_img:
        assert out_img.format == "JPEG"
        assert out_img.size == (1280, 720)


def test_invalid_arguments() -> None:
    raw = _make_png_bytes(32, 32)
    with pytest.raises(ValueError, match="Empty image"):
        process_screenshot(b"")
    with pytest.raises(ValueError, match="Unsupported output_format"):
        process_screenshot(raw, output_format="bmp")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="quality"):
        process_screenshot(raw, quality=0)
    with pytest.raises(ValueError, match="max_width"):
        process_screenshot(raw, max_width=-10)


def test_crop_applied_before_resize_and_bounds_validation() -> None:
    # Imagem 1920x1080 azul com um quadrado vermelho no canto superior direito (FPS counter)
    img = Image.new("RGB", (1920, 1080), color=(20, 40, 200))
    for y in range(20, 120):
        for x in range(1600, 1800):
            img.putpixel((x, y), (240, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()

    # 1. Crop pequeno (200x100) com max_width=1280 -> mantém 200x100 sem downscale
    cropped = process_screenshot(
        raw,
        source_format=ShotFormat.PNG,
        max_width=1280,
        output_format="png",
        crop={"x": 1600, "y": 20, "w": 200, "h": 100},
    )
    assert cropped.original_width == 1920
    assert cropped.original_height == 1080
    assert cropped.output_width == 200
    assert cropped.output_height == 100
    assert cropped.crop is not None
    assert cropped.crop.to_dict() == {"x": 1600, "y": 20, "w": 200, "h": 100}
    with Image.open(io.BytesIO(cropped.data)) as out_im:
        assert out_im.size == (200, 100)
        r, g, b = out_im.getpixel((100, 50))
        assert r > 220 and g < 40 and b < 40

    # 2. Crop maior que max_width -> recorta primeiro e depois redimensiona proporcionalmente
    cropped_scaled = process_screenshot(
        raw,
        source_format=ShotFormat.PNG,
        max_width=800,
        output_format="png",
        crop={"x": 0, "y": 0, "w": 1600, "h": 800},
    )
    assert cropped_scaled.output_width == 800
    assert cropped_scaled.output_height == 400

    # 3. Erros de validação de crop
    with pytest.raises(ValueError, match="excede os limites"):
        process_screenshot(raw, crop={"x": 1800, "y": 0, "w": 200, "h": 100})
    with pytest.raises(ValueError, match="negativos"):
        process_screenshot(raw, crop={"x": -1, "y": 0, "w": 100, "h": 100})
    with pytest.raises(ValueError, match="> 0"):
        process_screenshot(raw, crop={"x": 0, "y": 0, "w": 0, "h": 100})
    with pytest.raises(ValueError, match="chaves"):
        process_screenshot(raw, crop={"x": 0, "y": 0, "w": 100})
    with pytest.raises(ValueError, match="inteiro"):
        process_screenshot(raw, crop={"x": True, "y": 0, "w": 100, "h": 100})
