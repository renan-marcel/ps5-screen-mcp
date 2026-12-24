# SPDX-License-Identifier: GPL-3.0-only
"""Decodificação H.264/JXR/PNG/JPG, redimensionamento proporcional e codificação Base64."""

from __future__ import annotations

import base64
import io
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image

from .client import ShotFormat

JXR_MAGIC_PREFIX = b"II\xbc\x01"
H264_START_CODE_4 = b"\x00\x00\x00\x01"
H264_START_CODE_3 = b"\x00\x00\x01"


class HDRSupportError(ValueError):
    """Lançado quando uma captura HDR (.jxr) chega sem imagecodecs instalado."""


@dataclass(frozen=True)
class CropRegion:
    """Região de recorte em pixels no frame original (aplicada antes do resize)."""

    x: int
    y: int
    w: int
    h: int

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


def parse_crop(crop: CropRegion | Mapping[str, Any] | None) -> CropRegion | None:
    """Valida e normaliza um recorte opcional {x, y, w, h}."""
    if crop is None:
        return None
    if isinstance(crop, CropRegion):
        vals = (crop.x, crop.y, crop.w, crop.h)
    elif isinstance(crop, Mapping):
        missing = [k for k in ("x", "y", "w", "h") if k not in crop]
        if missing:
            raise ValueError(f"crop precisa informar as chaves {missing} (esperado: x, y, w, h).")
        vals = (crop["x"], crop["y"], crop["w"], crop["h"])
    else:
        raise ValueError("crop deve ser um dicionário com chaves inteiras x, y, w, h.")

    parsed: list[int] = []
    for name, raw in zip(("x", "y", "w", "h"), vals):
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"crop.{name} deve ser um inteiro, recebido {raw!r}.")
        parsed.append(raw)

    x, y, w, h = parsed
    if x < 0 or y < 0:
        raise ValueError(f"crop x/y não podem ser negativos (recebido x={x}, y={y}).")
    if w <= 0 or h <= 0:
        raise ValueError(f"crop w/h devem ser > 0 (recebido w={w}, h={h}).")
    return CropRegion(x=x, y=y, w=w, h=h)


def apply_crop(img: Image.Image, crop: CropRegion | Mapping[str, Any] | None) -> tuple[Image.Image, CropRegion | None]:
    """Aplica recorte validando os limites contra a resolução real da imagem."""
    region = parse_crop(crop)
    if region is None:
        return img, None
    img_w, img_h = img.size
    if region.x + region.w > img_w or region.y + region.h > img_h:
        raise ValueError(
            f"crop ({region.x}, {region.y}, {region.w}x{region.h}) excede os limites "
            f"da imagem ({img_w}x{img_h})."
        )
    return img.crop((region.x, region.y, region.x + region.w, region.y + region.h)), region


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes
    base64_data: str
    mime_type: str
    original_width: int
    original_height: int
    output_width: int
    output_height: int
    original_format: str
    output_format: str
    original_bytes: int
    output_bytes: int
    crop: CropRegion | None = None


def is_jxr(raw_bytes: bytes, source_format: ShotFormat | str = ShotFormat.UNKNOWN) -> bool:
    if source_format == ShotFormat.JXR:
        return True
    if isinstance(source_format, str) and source_format.lower().lstrip(".") == "jxr":
        return True
    return raw_bytes.startswith(JXR_MAGIC_PREFIX)


def is_hevc(raw_bytes: bytes, source_format: ShotFormat | str = ShotFormat.UNKNOWN) -> bool:
    if source_format == ShotFormat.HEVC:
        return True
    if isinstance(source_format, str) and source_format.lower().lstrip(".") in (
        "hevc",
        "h265",
        "265",
    ):
        return True
    return False


def is_h264(raw_bytes: bytes, source_format: ShotFormat | str = ShotFormat.UNKNOWN) -> bool:
    if is_hevc(raw_bytes, source_format):
        return False
    if source_format == ShotFormat.H264:
        return True
    if isinstance(source_format, str) and source_format.lower().lstrip(".") in ("h264", "264"):
        return True
    return raw_bytes.startswith(H264_START_CODE_4) or raw_bytes.startswith(H264_START_CODE_3)


def _decode_video_keyframe_to_pil(raw_bytes: bytes, codec_name: str) -> Image.Image:
    try:
        import av  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            f"Recebido frame {codec_name.upper()} do libSceAvcap2, mas o pacote 'av' (PyAV) não está instalado."
        ) from exc

    codec = av.CodecContext.create(codec_name, "r")
    frames = list(codec.decode(av.Packet(raw_bytes)))
    if not frames:
        frames = list(codec.decode(None))
    if not frames:
        raise ValueError(f"Decodificador {codec_name.upper()} não produziu nenhum frame válido.")
    return frames[-1].to_image().convert("RGB")


def _decode_h264_to_pil(raw_bytes: bytes) -> Image.Image:
    return _decode_video_keyframe_to_pil(raw_bytes, "h264")


def _decode_jxr_to_pil(raw_bytes: bytes) -> Image.Image:
    try:
        import imagecodecs  # type: ignore[import-not-found]
    except ImportError as exc:
        raise HDRSupportError(
            "Recebida captura HDR JPEG XR (.jxr) do PS5, mas a dependência opcional "
            "'imagecodecs' não está instalada. Desative o HDR no PS5 ou instale o extra [hdr] "
            "(ex.: `pip install 'ps5-screenshot-mcp[hdr]'`)."
        ) from exc

    decode_fn = getattr(imagecodecs, "jpegxr_decode", None) or getattr(
        imagecodecs, "jxr_decode", None
    )
    if decode_fn is None:
        raise HDRSupportError(
            "A versão instalada do 'imagecodecs' não expõe jpegxr_decode; "
            "reinstale o extra [hdr] ou desative o HDR no PS5."
        )
    arr: Any = decode_fn(raw_bytes)
    try:
        import numpy as np
    except ImportError as exc:
        raise HDRSupportError(
            "Decodificar .jxr exige numpy junto com imagecodecs. Instale o extra [hdr]."
        ) from exc

    data = np.asarray(arr)
    if data.ndim == 2:
        data = np.stack([data, data, data], axis=-1)
    elif data.ndim == 3 and data.shape[2] >= 4:
        data = data[:, :, :3]

    if np.issubdtype(data.dtype, np.floating):
        hdr = np.clip(data.astype(np.float32), 0.0, None)
        mapped = hdr / (1.0 + hdr)
        srgb = np.power(np.clip(mapped, 0.0, 1.0), 1.0 / 2.2)
        rgb8 = np.clip(np.round(srgb * 255.0), 0, 255).astype(np.uint8)
    elif data.dtype == np.uint16:
        rgb8 = (data >> 8).astype(np.uint8)
    elif data.dtype == np.uint8:
        rgb8 = data
    else:
        rgb8 = np.clip(data, 0, 255).astype(np.uint8)

    return Image.fromarray(rgb8, mode="RGB")


def process_screenshot(
    raw_bytes: bytes,
    source_format: ShotFormat | str = ShotFormat.UNKNOWN,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    crop: CropRegion | Mapping[str, Any] | None = None,
) -> ProcessedImage:
    """Decodifica, recorta (opcional), redimensiona se width > max_width, converte e codifica em Base64."""
    if not raw_bytes:
        raise ValueError("Empty image buffer")

    norm_output = output_format.lower()
    if norm_output not in ("jpeg", "png"):
        raise ValueError(f"Unsupported output_format {output_format!r}; expected 'jpeg' or 'png'")

    if not (1 <= quality <= 100):
        raise ValueError(f"quality must be between 1 and 100, got {quality}")

    if max_width < 0:
        raise ValueError(f"max_width must be >= 0, got {max_width}")

    crop_region = parse_crop(crop)

    if is_hevc(raw_bytes, source_format):
        img = _decode_video_keyframe_to_pil(raw_bytes, "hevc")
        original_format = "hevc"
    elif is_h264(raw_bytes, source_format):
        img = _decode_video_keyframe_to_pil(raw_bytes, "h264")
        original_format = "h264"
    elif is_jxr(raw_bytes, source_format):
        img = _decode_jxr_to_pil(raw_bytes)
        original_format = "jxr"
    else:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            opened.load()
            original_format = (
                opened.format.lower()
                if opened.format
                else (
                    source_format.label
                    if isinstance(source_format, ShotFormat)
                    else str(source_format).lower()
                )
            )
            img = opened.copy()

    orig_w, orig_h = img.size

    if crop_region is not None:
        img, crop_region = apply_crop(img, crop_region)

    cur_w, cur_h = img.size
    if max_width > 0 and cur_w > max_width:
        scale = max_width / float(cur_w)
        new_h = max(1, int(round(cur_h * scale)))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

    out_w, out_h = img.size
    buf = io.BytesIO()

    if norm_output == "jpeg":
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (0, 0, 0))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        mime_type = "image/jpeg"
    else:
        if img.mode not in ("RGB", "RGBA", "L"):
            img = img.convert("RGB")
        img.save(buf, format="PNG", optimize=True)
        mime_type = "image/png"

    out_bytes = buf.getvalue()
    b64 = base64.b64encode(out_bytes).decode("ascii")

    return ProcessedImage(
        data=out_bytes,
        base64_data=b64,
        mime_type=mime_type,
        original_width=orig_w,
        original_height=orig_h,
        output_width=out_w,
        output_height=out_h,
        original_format=original_format,
        output_format=norm_output,
        original_bytes=len(raw_bytes),
        output_bytes=len(out_bytes),
        crop=crop_region,
    )
