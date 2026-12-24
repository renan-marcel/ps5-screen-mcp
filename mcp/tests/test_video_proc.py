# SPDX-License-Identifier: GPL-3.0-only
"""Testes de video_proc: remux H.264->MP4, probe_video, extract_frames, contact sheet e inspect_clip_range."""

from __future__ import annotations

import base64
import io
import json
from fractions import Fraction
from pathlib import Path

import av
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from PIL import Image

from ps5_screenshot_mcp.server import ps5_inspect_clip_range
from ps5_screenshot_mcp.video_proc import (
    build_contact_sheet,
    extract_frames,
    format_timestamp,
    probe_video,
    remux_h264_to_mp4,
    remux_video_to_mp4,
)

# Uma cor sólida distinta por segundo (0s=vermelho, 1s=verde, 2s=azul, 3s=amarelo)
SECOND_COLORS = [
    (220, 30, 30),
    (30, 210, 40),
    (30, 60, 230),
    (235, 220, 30),
]


def _make_synthetic_mp4(path: Path, width: int = 640, height: int = 360, fps: int = 10) -> Path:
    with av.open(str(path), mode="w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=fps)
        cctx = getattr(stream, "codec_context", stream)
        cctx.width = width
        cctx.height = height
        cctx.pix_fmt = "yuv420p"
        cctx.options = {"preset": "ultrafast", "tune": "zerolatency", "g": str(fps)}

        for sec_idx, color in enumerate(SECOND_COLORS):
            img = Image.new("RGB", (width, height), color=color)
            for sub in range(fps):
                vf = av.VideoFrame.from_image(img)
                vf.pts = sec_idx * fps + sub
                vf.time_base = Fraction(1, fps)
                for pkt in stream.encode(vf):
                    container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
    return path


def _make_synthetic_annexb_frames(
    count: int = 6, width: int = 320, height: int = 180
) -> list[tuple[int, bool, bytes]]:
    """Gera frames H.264 Annex-B individuais com timestamps sintéticos via PyAV."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width = width
    enc.height = height
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "3"}
    enc.open()

    out: list[tuple[int, bool, bytes]] = []
    for i in range(count):
        color = SECOND_COLORS[i % len(SECOND_COLORS)]
        vf = av.VideoFrame.from_image(Image.new("RGB", (width, height), color=color))
        vf.pts = i
        for pkt in enc.encode(vf):
            out.append((i * 200_000, bool(pkt.is_keyframe), bytes(pkt)))
    for pkt in enc.encode(None):
        idx = len(out)
        out.append((idx * 200_000, bool(pkt.is_keyframe), bytes(pkt)))
    return out


def test_format_timestamp() -> None:
    assert format_timestamp(0.0) == "00:00.00"
    assert format_timestamp(2.35) == "00:02.35"
    assert format_timestamp(65.5) == "01:05.50"
    assert format_timestamp(-1.0) == "00:00.00"


def test_probe_and_extract_frames_colors_and_stamp(tmp_path: Path) -> None:
    mp4 = _make_synthetic_mp4(tmp_path / "colors.mp4", width=640, height=360, fps=10)

    info = probe_video(mp4)
    assert info.width == 640
    assert info.height == 360
    assert info.frame_count == 40
    assert 3.8 <= info.duration_sec <= 4.2
    assert 9.0 <= info.fps <= 11.0

    # Extrair intervalo [1.2, 2.6] -> deve pegar verde (~1.2s) e azul (~2.6s)
    _, frames = extract_frames(
        mp4,
        start_sec=1.2,
        end_sec=2.6,
        max_frames=4,
        max_width=320,
        output_format="jpeg",
        quality=90,
        stamp_timestamp=True,
    )
    assert 2 <= len(frames) <= 4
    assert frames[0].timestamp_sec >= 1.0
    assert frames[-1].timestamp_sec <= 2.8

    # Dimensões reduzidas proporcionalmente
    assert frames[0].processed.output_width == 320
    assert frames[0].processed.output_height == 180

    # Centro do primeiro frame (~1.2s) deve ser predominantemente verde
    r0, g0, b0 = frames[0].pil_image.getpixel((160, 90))
    assert g0 > r0 + 80 and g0 > b0 + 80

    # Centro do último frame (~2.6s) deve ser predominantemente azul
    r1, g1, b1 = frames[-1].pil_image.getpixel((160, 90))
    assert b1 > r1 + 80 and b1 > g1 + 80

    # Compara canto superior esquerdo com versão sem carimbo para garantir desenho do timestamp
    _, unstamped = extract_frames(
        mp4,
        start_sec=1.2,
        end_sec=1.2,
        max_frames=1,
        max_width=320,
        stamp_timestamp=False,
    )
    assert frames[0].pil_image.tobytes() != unstamped[0].pil_image.tobytes()


def test_build_contact_sheet_layouts(tmp_path: Path) -> None:
    mp4 = _make_synthetic_mp4(tmp_path / "grid.mp4", width=640, height=360, fps=10)
    _, frames = extract_frames(
        mp4,
        max_frames=6,
        max_width=640,
        output_format="jpeg",
        stamp_timestamp=False,
    )
    assert len(frames) == 6

    sheet = build_contact_sheet(
        frames,
        max_width=960,
        output_format="png",
        stamp_timestamp=True,
    )
    assert sheet.output_format == "png"
    assert sheet.mime_type == "image/png"
    assert sheet.output_width <= 960
    assert sheet.output_height > 0

    decoded = base64.b64decode(sheet.base64_data)
    with Image.open(io.BytesIO(decoded)) as im:
        assert im.format == "PNG"
        assert im.size == (sheet.output_width, sheet.output_height)


def test_remux_h264_to_mp4_preserves_timestamps(tmp_path: Path) -> None:
    frames = _make_synthetic_annexb_frames(count=6, width=320, height=180)
    h264_path = tmp_path / "raw.h264"
    mp4_path = tmp_path / "remuxed.mp4"

    h264_path.write_bytes(b"".join(data for _, _, data in frames))
    pts_list = [pts for pts, _, _ in frames]

    out = remux_h264_to_mp4(h264_path, pts_list, mp4_path)
    assert out.is_file()

    info = probe_video(out)
    assert info.width == 320
    assert info.height == 180
    assert info.frame_count == len(frames)
    assert info.has_audio is False
    # 6 frames espaçados de 200ms -> duração aproximada de 1.2s
    assert 0.9 <= info.duration_sec <= 1.5


def test_remux_video_to_mp4_with_pcm_audio(tmp_path: Path) -> None:
    import math
    import struct

    frames = _make_synthetic_annexb_frames(count=6, width=320, height=180)
    h264_path = tmp_path / "raw_av.h264"
    pcm_path = tmp_path / "raw_av.pcm"
    mp4_path = tmp_path / "remuxed_av.mp4"

    h264_path.write_bytes(b"".join(data for _, _, data in frames))
    pts_list = [pts for pts, _, _ in frames]

    # 0.25s de senoide 440 Hz em float32 stereo 48 kHz (12000 samples * 2 ch * 4 bytes)
    samples = []
    for i in range(12000):
        v = 0.2 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0)
        samples.append(struct.pack("<ff", v, v))
    pcm_path.write_bytes(b"".join(samples))

    out = remux_video_to_mp4(
        h264_path,
        pts_list,
        mp4_path,
        codec="h264",
        audio_pcm_path=pcm_path,
    )
    assert out.is_file()
    info = probe_video(out)
    assert info.frame_count == len(frames)
    assert info.has_audio is True


async def test_mcp_tool_inspect_clip_range(tmp_path: Path) -> None:
    mp4 = _make_synthetic_mp4(tmp_path / "inspect.mp4", width=640, height=360, fps=10)

    # Modo frames (não exige PS5_HOST nem conexão com PS5)
    blocks_frames = await ps5_inspect_clip_range(
        video_path=str(mp4),
        start_sec=0.5,
        end_sec=2.5,
        max_frames=4,
        return_mode="frames",
        max_width=320,
    )
    img_blocks = [b for b in blocks_frames if isinstance(b, ImageContent)]
    txt_blocks = [b for b in blocks_frames if isinstance(b, TextContent)]
    assert len(img_blocks) == 4
    assert len(txt_blocks) == 1
    meta = json.loads(txt_blocks[0].text)
    assert meta["return_mode"] == "frames"
    assert meta["range_start_sec"] == 0.5
    assert meta["range_end_sec"] == 2.5
    assert len(meta["timestamps_sec"]) == 4

    # Modo grid
    blocks_grid = await ps5_inspect_clip_range(
        video_path=str(mp4),
        start_sec=0.0,
        end_sec=3.0,
        max_frames=4,
        return_mode="grid",
        max_width=640,
    )
    img_grid = [b for b in blocks_grid if isinstance(b, ImageContent)]
    assert len(img_grid) == 1

    # Intervalo inválido -> ToolError
    with pytest.raises(ToolError):
        await ps5_inspect_clip_range(video_path=str(mp4), start_sec=3.0, end_sec=1.0)

    # Crop em ps5_inspect_clip_range
    cropped_blocks = await ps5_inspect_clip_range(
        video_path=str(mp4),
        start_sec=0.5,
        end_sec=1.5,
        max_frames=2,
        return_mode="frames",
        max_width=640,
        crop={"x": 100, "y": 50, "w": 200, "h": 120},
    )
    crop_imgs = [b for b in cropped_blocks if isinstance(b, ImageContent)]
    crop_meta = json.loads([b for b in cropped_blocks if isinstance(b, TextContent)][0].text)
    assert len(crop_imgs) == 2
    assert crop_meta["crop"] == {"x": 100, "y": 50, "w": 200, "h": 120}
    with Image.open(io.BytesIO(base64.b64decode(crop_imgs[0].data))) as im:
        assert im.size == (200, 120)

    # Crop fora dos limites do vídeo -> ToolError
    with pytest.raises(ToolError, match="excede os limites"):
        await ps5_inspect_clip_range(
            video_path=str(mp4),
            start_sec=0.0,
            end_sec=1.0,
            crop={"x": 600, "y": 0, "w": 100, "h": 100},
        )
