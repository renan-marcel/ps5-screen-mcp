# SPDX-License-Identifier: GPL-3.0-only
"""Processamento de vídeo 100% em Python via PyAV + Pillow (remux, probe, frames, grade)."""

from __future__ import annotations

import base64
import io
import math
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, Sequence

import av
from PIL import Image, ImageDraw, ImageFont

from .image_proc import CropRegion, ProcessedImage, apply_crop, parse_crop


@dataclass(frozen=True)
class VideoInfo:
    """Metadados de um arquivo de vídeo local."""

    video_path: str
    duration_sec: float
    width: int
    height: int
    frame_count: int
    fps: float
    has_audio: bool = False


@dataclass(frozen=True)
class ExtractedFrame:
    """Frame extraído de um vídeo com timestamp, PIL e versão codificada."""

    timestamp_sec: float
    processed: ProcessedImage
    pil_image: Image.Image
    stamped: bool = False


def format_timestamp(seconds: float) -> str:
    """Formata segundos como MM:SS.ss."""
    clamped = max(0.0, float(seconds))
    mins = int(clamped // 60)
    rem = clamped - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def _load_stamp_font(img_height: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    font_size = max(12, min(28, int(round(img_height * 0.04))))
    try:
        return ImageFont.load_default(size=font_size)
    except TypeError:  # Pillow < 10.1 fallback
        return ImageFont.load_default()


def stamp_timestamp_on_image(img: Image.Image, timestamp_sec: float) -> Image.Image:
    """Desenha carimbo MM:SS.ss legível no canto superior esquerdo sem depender de TTF do SO."""
    label = format_timestamp(timestamp_sec)
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_stamp_font(base.height)

    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = max(1, bbox[2] - bbox[0])
    text_h = max(1, bbox[3] - bbox[1])
    pad_x = max(6, int(round(text_h * 0.35)))
    pad_y = max(4, int(round(text_h * 0.25)))
    margin = max(6, int(round(min(base.width, base.height) * 0.015)))

    rect = (
        margin,
        margin,
        min(base.width - 1, margin + text_w + pad_x * 2),
        min(base.height - 1, margin + text_h + pad_y * 2),
    )
    draw.rectangle(rect, fill=(0, 0, 0, 175))
    draw.text(
        (margin + pad_x - bbox[0], margin + pad_y - bbox[1]),
        label,
        fill=(255, 255, 255, 255),
        font=font,
    )
    return Image.alpha_composite(base, overlay).convert("RGB")


def _encode_pil(
    img: Image.Image,
    *,
    original_width: int,
    original_height: int,
    original_format: str,
    output_format: Literal["jpeg", "png"],
    quality: int,
) -> ProcessedImage:
    norm_output = output_format.lower()
    if norm_output not in ("jpeg", "png"):
        raise ValueError(
            f"Unsupported output_format {output_format!r}; expected 'jpeg' or 'png'"
        )
    if not (1 <= quality <= 100):
        raise ValueError(f"quality must be between 1 and 100, got {quality}")

    buf = io.BytesIO()
    if norm_output == "jpeg":
        out_img = img.convert("RGB") if img.mode != "RGB" else img
        out_img.save(buf, format="JPEG", quality=quality, optimize=True)
        mime_type = "image/jpeg"
    else:
        out_img = img if img.mode in ("RGB", "RGBA", "L") else img.convert("RGB")
        out_img.save(buf, format="PNG", optimize=True)
        mime_type = "image/png"

    out_bytes = buf.getvalue()
    return ProcessedImage(
        data=out_bytes,
        base64_data=base64.b64encode(out_bytes).decode("ascii"),
        mime_type=mime_type,
        original_width=original_width,
        original_height=original_height,
        output_width=out_img.width,
        output_height=out_img.height,
        original_format=original_format,
        output_format=norm_output,
        original_bytes=len(out_bytes),
        output_bytes=len(out_bytes),
    )


def _mux_pcm_audio_track(
    out_container: av.container.OutputContainer,
    audio_stream: av.stream.Stream,
    audio_pcm_path: Path,
) -> None:
    """Codifica PCM float32 stereo 48 kHz (Avcap2 encoder=0) para AAC dentro do MP4."""
    pcm_bytes = audio_pcm_path.read_bytes()
    bytes_per_sample_frame = 8  # 2 channels * float32 (4 bytes)
    usable = (len(pcm_bytes) // bytes_per_sample_frame) * bytes_per_sample_frame
    if usable == 0:
        return

    resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)

    chunk_samples = 1024
    chunk_bytes = chunk_samples * bytes_per_sample_frame
    sample_pts = 0

    for offset in range(0, usable, chunk_bytes):
        raw_chunk = pcm_bytes[offset : min(usable, offset + chunk_bytes)]
        samples_in_chunk = len(raw_chunk) // bytes_per_sample_frame
        if samples_in_chunk <= 0:
            break
        af = av.AudioFrame(format="flt", layout="stereo", samples=samples_in_chunk)
        af.sample_rate = 48000
        af.pts = sample_pts
        af.time_base = Fraction(1, 48000)
        af.planes[0].update(raw_chunk)
        sample_pts += samples_in_chunk
        for resampled in resampler.resample(af):
            for pkt in audio_stream.encode(resampled):
                out_container.mux(pkt)

    for resampled in resampler.resample(None):
        for pkt in audio_stream.encode(resampled):
            out_container.mux(pkt)
    for pkt in audio_stream.encode(None):
        out_container.mux(pkt)


def remux_video_to_mp4(
    raw_video_path: str | Path,
    frame_timestamps_us: Sequence[int],
    output_mp4_path: str | Path,
    *,
    codec: str = "h264",
    audio_pcm_path: str | Path | None = None,
) -> Path:
    """Remuxa Annex-B (H.264 ou HEVC) + timestamps reais + áudio PCM opcional para MP4."""
    src = Path(raw_video_path)
    dst = Path(output_mp4_path)
    if not src.is_file() or src.stat().st_size == 0:
        raise ValueError(f"Arquivo de vídeo bruto vazio ou inexistente: {src}")

    in_fmt = "hevc" if codec.lower() in ("hevc", "h265") else "h264"
    dst.parent.mkdir(parents=True, exist_ok=True)
    us_tb = Fraction(1, 1_000_000)

    # Normaliza lista de timestamps para garantir monotonicidade crescente em microssegundos
    norm_pts: list[int] = []
    if frame_timestamps_us:
        base = int(frame_timestamps_us[0])
        prev = -1
        for raw_ts in frame_timestamps_us:
            rel = max(0, int(raw_ts) - base)
            if rel <= prev:
                rel = prev + 16667
            norm_pts.append(rel)
            prev = rel

    audio_src: Path | None = None
    if audio_pcm_path is not None:
        cand = Path(audio_pcm_path)
        if cand.is_file() and cand.stat().st_size >= 8:
            audio_src = cand

    with av.open(str(src), mode="r", format=in_fmt) as in_container:
        if not in_container.streams.video:
            raise ValueError(f"Nenhuma trilha de vídeo encontrada no bitstream {in_fmt.upper()}.")
        in_stream = in_container.streams.video[0]

        with av.open(str(dst), mode="w", format="mp4") as out_container:
            if hasattr(out_container, "add_stream_from_template"):
                out_stream = out_container.add_stream_from_template(in_stream)
            else:
                out_stream = out_container.add_stream(template=in_stream)  # type: ignore[call-arg]
            out_stream.time_base = us_tb

            # Todas as trilhas devem ser adicionadas antes do primeiro out_container.mux()
            audio_stream: av.stream.Stream | None = None
            if audio_src is not None:
                audio_stream = out_container.add_stream("aac", rate=48000)
                acctx = getattr(audio_stream, "codec_context", audio_stream)
                acctx.layout = "stereo"
                acctx.bit_rate = 192000

            default_step_us = 16667
            if len(norm_pts) >= 2:
                avg_step = (norm_pts[-1] - norm_pts[0]) // (len(norm_pts) - 1)
                if avg_step > 0:
                    default_step_us = avg_step

            idx = 0
            last_pts = -1
            muxed = 0
            for packet in in_container.demux(in_stream):
                if packet.size <= 0:
                    continue
                if idx < len(norm_pts):
                    pts = norm_pts[idx]
                    dur = (
                        norm_pts[idx + 1] - pts
                        if idx + 1 < len(norm_pts)
                        else default_step_us
                    )
                else:
                    pts = (last_pts + default_step_us) if last_pts >= 0 else 0
                    dur = default_step_us

                if pts <= last_pts:
                    pts = last_pts + 1
                dur = max(1, int(dur))

                packet.stream = out_stream
                packet.time_base = us_tb
                packet.pts = pts
                packet.dts = pts
                packet.duration = dur
                out_container.mux(packet)

                last_pts = pts
                idx += 1
                muxed += 1

            if audio_stream is not None and audio_src is not None and muxed > 0:
                _mux_pcm_audio_track(out_container, audio_stream, audio_src)

    if muxed == 0:
        raise ValueError(f"Nenhum pacote {in_fmt.upper()} válido pôde ser muxado para MP4.")
    return dst


def remux_h264_to_mp4(
    h264_path: str | Path,
    frame_timestamps_us: Sequence[int],
    output_mp4_path: str | Path,
) -> Path:
    """Wrapper retrocompatível para remux H.264 -> MP4."""
    return remux_video_to_mp4(h264_path, frame_timestamps_us, output_mp4_path, codec="h264")


def probe_video(video_path: str | Path) -> VideoInfo:
    """Inspeciona duração real, resolução, contagem de frames e FPS médio de um vídeo local."""
    path = Path(video_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Vídeo não encontrado: {path}")

    with av.open(str(path), mode="r") as container:
        if not container.streams.video:
            raise ValueError(f"Arquivo sem trilha de vídeo: {path}")
        stream = container.streams.video[0]
        has_audio = bool(container.streams.audio)
        cctx = getattr(stream, "codec_context", stream)
        width = int(cctx.width or 0)
        height = int(cctx.height or 0)
        tb = stream.time_base

        frame_count = 0
        min_pts: float | None = None
        max_pts: float | None = None
        last_dur: float = 0.0

        for pkt in container.demux(stream):
            if pkt.dts is None and pkt.pts is None:
                continue
            frame_count += 1
            raw_ts = pkt.pts if pkt.pts is not None else pkt.dts
            if raw_ts is not None and tb is not None:
                ts_sec = float(raw_ts * tb)
                if min_pts is None or ts_sec < min_pts:
                    min_pts = ts_sec
                if max_pts is None or ts_sec >= max_pts:
                    max_pts = ts_sec
                    if pkt.duration is not None and pkt.duration > 0:
                        last_dur = float(pkt.duration * tb)

        duration_sec = 0.0
        if min_pts is not None and max_pts is not None:
            duration_sec = max(0.0, (max_pts - min_pts) + last_dur)
        if duration_sec <= 0.0:
            if stream.duration is not None and tb is not None and stream.duration > 0:
                duration_sec = float(stream.duration * tb)
            elif container.duration is not None and container.duration > 0:
                duration_sec = float(container.duration) / float(av.time_base)

        if duration_sec > 0.0 and frame_count > 0:
            fps = frame_count / duration_sec
        elif stream.average_rate is not None:
            fps = float(stream.average_rate)
        else:
            fps = 0.0

    return VideoInfo(
        video_path=str(path.resolve()),
        duration_sec=duration_sec,
        width=width,
        height=height,
        frame_count=frame_count,
        fps=fps,
        has_audio=has_audio,
    )


def _resize_proportional(img: Image.Image, max_width: int) -> Image.Image:
    if max_width > 0 and img.width > max_width:
        scale = max_width / float(img.width)
        new_h = max(1, int(round(img.height * scale)))
        return img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    return img


def extract_frames(
    video_path: str | Path,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    max_frames: int = 8,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    stamp_timestamp: bool = True,
    crop: CropRegion | Mapping[str, Any] | None = None,
) -> tuple[VideoInfo, list[ExtractedFrame]]:
    """Extrai até max_frames uniformemente espaçados no intervalo [start_sec, end_sec]."""
    if max_frames < 1:
        raise ValueError(f"max_frames deve ser >= 1, recebido {max_frames}")
    if max_width < 0:
        raise ValueError(f"max_width deve ser >= 0, recebido {max_width}")
    if not (1 <= quality <= 100):
        raise ValueError(f"quality deve estar entre 1 e 100, recebido {quality}")
    if output_format.lower() not in ("jpeg", "png"):
        raise ValueError(f"output_format inválido: {output_format!r}")

    crop_region = parse_crop(crop)
    info = probe_video(video_path)
    if info.frame_count <= 0:
        raise ValueError(f"Vídeo sem frames decodificáveis: {video_path}")
    if crop_region is not None and (
        crop_region.x + crop_region.w > info.width
        or crop_region.y + crop_region.h > info.height
    ):
        raise ValueError(
            f"crop ({crop_region.x}, {crop_region.y}, {crop_region.w}x{crop_region.h}) "
            f"excede os limites do vídeo ({info.width}x{info.height})."
        )

    eff_start = 0.0 if start_sec is None else float(start_sec)
    eff_end = info.duration_sec if end_sec is None else float(end_sec)

    if eff_start < 0.0:
        raise ValueError(f"start_sec não pode ser negativo: {eff_start}")
    if eff_end < eff_start:
        raise ValueError(
            f"end_sec ({eff_end}) deve ser maior ou igual a start_sec ({eff_start})"
        )
    if start_sec is not None and eff_start > info.duration_sec + 0.05:
        raise ValueError(
            f"start_sec ({eff_start:.2f}s) excede a duração do vídeo ({info.duration_sec:.2f}s)"
        )

    eff_start = min(eff_start, info.duration_sec)
    eff_end = min(eff_end, info.duration_sec)

    target_count = min(max_frames, info.frame_count)
    if target_count == 1 or eff_end <= eff_start + 1e-6:
        targets = [eff_start]
    else:
        span = eff_end - eff_start
        targets = [
            eff_start + (span * i) / float(target_count - 1)
            for i in range(target_count)
        ]

    # Para cada slot alvo, guarda apenas a referência do VideoFrame mais próximo
    # (evita conversão YUV->RGB nos frames intermediários de clipes longos em 60fps).
    best: list[tuple[float, int, float, av.VideoFrame] | None] = [None] * len(targets)
    selected_pils: list[tuple[float, Image.Image]] = []

    with av.open(info.video_path, mode="r") as container:
        stream = container.streams.video[0]
        stream_start = (
            float(stream.start_time * stream.time_base)
            if stream.start_time is not None and stream.time_base is not None
            else 0.0
        )

        if eff_start > 1.0:
            seek_sec = max(0.0, eff_start - 0.5)
            try:
                container.seek(
                    int(seek_sec * av.time_base),
                    backward=True,
                    any_frame=False,
                )
            except av.AVError:
                pass

        frame_idx = 0
        fallback_dt = (1.0 / info.fps) if info.fps > 0 else (1.0 / 60.0)
        for frame in container.decode(stream):
            if frame.time is not None:
                ts_sec = max(0.0, float(frame.time) - stream_start)
            elif frame.pts is not None and stream.time_base is not None:
                ts_sec = max(0.0, float(frame.pts * stream.time_base) - stream_start)
            else:
                ts_sec = frame_idx * fallback_dt

            for slot_idx, target_ts in enumerate(targets):
                err = abs(ts_sec - target_ts)
                cur = best[slot_idx]
                if cur is None or err < cur[0]:
                    best[slot_idx] = (err, frame_idx, ts_sec, frame)

            frame_idx += 1
            if ts_sec > eff_end + 0.5 and all(slot is not None for slot in best):
                break

        # Converte para PIL apenas os <= max_frames vencedores (deduplicados)
        seen_indices: set[int] = set()
        for slot in best:
            if slot is None:
                continue
            _, f_idx, ts_sec, win_frame = slot
            if f_idx in seen_indices:
                continue
            seen_indices.add(f_idx)
            selected_pils.append((ts_sec, win_frame.to_image().convert("RGB")))

    extracted: list[ExtractedFrame] = []
    for ts_sec, raw_pil in selected_pils:
        orig_w, orig_h = raw_pil.size
        cropped, _ = apply_crop(raw_pil, crop_region)
        resized = _resize_proportional(cropped, max_width)
        final_pil = (
            stamp_timestamp_on_image(resized, ts_sec) if stamp_timestamp else resized
        )
        processed = _encode_pil(
            final_pil,
            original_width=orig_w,
            original_height=orig_h,
            original_format="mp4",
            output_format=output_format,
            quality=quality,
        )
        extracted.append(
            ExtractedFrame(
                timestamp_sec=ts_sec,
                processed=processed,
                pil_image=final_pil,
                stamped=stamp_timestamp,
            )
        )

    if not extracted:
        raise ValueError(
            f"Nenhum frame encontrado no intervalo [{eff_start:.2f}s, {eff_end:.2f}s]."
        )

    return info, extracted


def _grid_dimensions(count: int) -> tuple[int, int]:
    if count <= 1:
        return (1, 1)
    if count == 2:
        return (2, 1)
    if count == 3:
        return (3, 1)
    if count == 4:
        return (2, 2)
    if count <= 6:
        return (3, 2)
    if count <= 8:
        return (4, 2)
    if count == 9:
        return (3, 3)
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)
    return (cols, rows)


def build_contact_sheet(
    frames: Sequence[ExtractedFrame],
    *,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    stamp_timestamp: bool = True,
) -> ProcessedImage:
    """Monta uma única imagem em grade proporcional com timestamps carimbados em cada quadro."""
    if not frames:
        raise ValueError("build_contact_sheet requer ao menos 1 frame.")
    if max_width < 0:
        raise ValueError(f"max_width deve ser >= 0, recebido {max_width}")

    cols, rows = _grid_dimensions(len(frames))
    pad = 4

    sample = frames[0].pil_image
    src_w, src_h = sample.size
    aspect = (src_h / float(src_w)) if src_w > 0 else (9.0 / 16.0)

    if max_width > 0:
        avail_w = max(cols * 32, max_width - pad * (cols + 1))
        tile_w = max(32, avail_w // cols)
    else:
        tile_w = max(32, src_w)
    tile_h = max(18, int(round(tile_w * aspect)))

    canvas_w = cols * tile_w + (cols + 1) * pad
    canvas_h = rows * tile_h + (rows + 1) * pad
    canvas = Image.new("RGB", (canvas_w, canvas_h), color=(17, 17, 17))

    for idx, frame in enumerate(frames):
        row = idx // cols
        col = idx % cols
        tile = frame.pil_image
        if tile.size != (tile_w, tile_h):
            tile = tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        if stamp_timestamp and not frame.stamped:
            tile = stamp_timestamp_on_image(tile, frame.timestamp_sec)
        x = pad + col * (tile_w + pad)
        y = pad + row * (tile_h + pad)
        canvas.paste(tile, (x, y))

    return _encode_pil(
        canvas,
        original_width=src_w,
        original_height=src_h,
        original_format="mp4",
        output_format=output_format,
        quality=quality,
    )
