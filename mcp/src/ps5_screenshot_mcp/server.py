# SPDX-License-Identifier: GPL-3.0-only
"""Servidor MCP (stdio) do ps5-screen-mcp."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import secrets
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal, TypedDict

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from mcp_types import ToolAnnotations

from .client import (
    PS5_STREAM_MAX_SEC,
    CodecLiteral,
    PS5Config,
    PS5Error,
    PS5ShotClient,
    ResolutionLiteral,
    ShotFormat,
)
from .image_proc import (
    HDRSupportError,
    ProcessedImage,
    parse_crop,
    process_screenshot,
)
from .recorder import RecordingError, RecordingManager
from .video_proc import (
    ExtractedFrame,
    VideoInfo,
    build_contact_sheet,
    extract_frames,
    remux_video_to_mp4,
)


class CropBox(TypedDict):
    """Região de recorte (x, y, w, h) em pixels no frame original antes do resize."""

    x: int
    y: int
    w: int
    h: int


try:
    _PKG_VERSION = version("ps5-screenshot-mcp")
except PackageNotFoundError:  # pragma: no cover
    _PKG_VERSION = "0.3.0"

recording_manager = RecordingManager()


@asynccontextmanager
async def _server_lifespan(_server: MCPServer) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await recording_manager.shutdown()


mcp = MCPServer(
    "ps5-screenshot-mcp",
    version=_PKG_VERSION,
    lifespan=_server_lifespan,
    instructions=(
        "Captura screenshots ao vivo, rajadas curtas (burst) e gravações MP4 (720p/1080p/1440p/4K, "
        "H.264/HEVC e áudio PCM->AAC opcional) de um PS5 desbloqueado via ps5-shotd.elf (libSceAvcap2), "
        "além de inspecionar trechos temporais de clipes locais ou buscar a última captura da galeria. "
        "Consulte ps5_screenshot_status antes de agir se tiver dúvida se o daemon está ativo. "
        "Se o PIN for recusado, não repita: cinco erros seguidos bloqueiam as ações por 30 segundos."
    ),
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
ACTION = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


def _get_client_and_config(target: str | None = None) -> tuple[PS5ShotClient, PS5Config]:
    try:
        config = PS5Config.resolve(target)
    except PS5Error as exc:
        raise ToolError(str(exc)) from None
    return PS5ShotClient.from_config(config), config


def _build_shot_content(
    processed: ProcessedImage,
    *,
    filename: str,
    ps5_latency_ms: float,
    total_latency_ms: float,
    saved_local_path: str | None = None,
    target_name: str | None = None,
) -> list[ImageContent | TextContent]:
    metadata: dict[str, object] = {
        "filename": filename,
        "original_resolution": f"{processed.original_width}x{processed.original_height}",
        "output_resolution": f"{processed.output_width}x{processed.output_height}",
        "original_format": processed.original_format,
        "output_format": processed.output_format,
        "original_bytes": processed.original_bytes,
        "output_bytes": processed.output_bytes,
        "ps5_latency_ms": round(ps5_latency_ms, 1),
        "total_latency_ms": round(total_latency_ms, 1),
    }
    if target_name is not None:
        metadata["target"] = target_name
    if processed.crop is not None:
        metadata["crop"] = processed.crop.to_dict()
    if saved_local_path is not None:
        metadata["saved_local_path"] = saved_local_path

    return [
        ImageContent(
            type="image",
            data=processed.base64_data,
            mimeType=processed.mime_type,
        ),
        TextContent(
            type="text",
            text=json.dumps(metadata, indent=2),
        ),
    ]


def _render_clip_response(
    *,
    video_info: VideoInfo,
    frames: list[ExtractedFrame] | None,
    return_mode: Literal["grid", "frames", "none"],
    max_width: int,
    output_format: Literal["jpeg", "png"],
    quality: int,
    extra_meta: dict[str, object],
) -> list[ImageContent | TextContent]:
    blocks: list[ImageContent | TextContent] = []
    timestamps: list[float] = []

    if return_mode == "grid" and frames:
        sheet = build_contact_sheet(
            frames,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
            stamp_timestamp=True,
        )
        blocks.append(
            ImageContent(
                type="image",
                data=sheet.base64_data,
                mimeType=sheet.mime_type,
            )
        )
        timestamps = [round(f.timestamp_sec, 3) for f in frames]
    elif return_mode == "frames" and frames:
        for frame in frames:
            blocks.append(
                ImageContent(
                    type="image",
                    data=frame.processed.base64_data,
                    mimeType=frame.processed.mime_type,
                )
            )
        timestamps = [round(f.timestamp_sec, 3) for f in frames]

    metadata: dict[str, object] = {
        "video_path": video_info.video_path,
        "duration_sec": round(video_info.duration_sec, 3),
        "frames_captured": video_info.frame_count,
        "fps": round(video_info.fps, 2),
        "original_resolution": f"{video_info.width}x{video_info.height}",
        "has_audio": video_info.has_audio,
        "return_mode": return_mode,
        "timestamps_sec": timestamps,
        **extra_meta,
    }
    blocks.append(TextContent(type="text", text=json.dumps(metadata, indent=2)))
    return blocks


@mcp.tool(annotations=READ)
async def ps5_take_screenshot(
    cleanup: bool = True,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    timeout_ms: int = 5000,
    resolution: ResolutionLiteral = "1080p",
    codec: CodecLiteral = "h264",
    crop: CropBox | None = None,
    save_local_path: str | None = None,
    target: str | None = None,
) -> list[ImageContent | TextContent]:
    """Captura a tela atual do PS5 ao vivo via libSceAvcap2 e retorna ImageContent + metadados.

    Suporta troca de resolução (720p/1080p no recurso 180; 1440p/4k no recurso 182), codec
    (h264/hevc), recorte opcional crop={x, y, w, h} e target opcional no modo multi-console.
    """
    t0 = time.perf_counter()
    client, config = _get_client_and_config(target)
    if recording_manager.has_active_recording(config.target_name):
        raise ToolError(
            f"Há uma gravação ativa em andamento (recording_id={recording_manager.active_recording_id(config.target_name)}). "
            "Pare (ps5_stop_recording) ou cancele (ps5_cancel_recording) antes de tirar um screenshot."
        )

    try:
        parsed_crop = parse_crop(crop)
        shot = await client.capture(
            cleanup=cleanup,
            timeout_ms=timeout_ms,
            resolution=resolution,
            codec=codec,
        )
        processed = process_screenshot(
            shot.data,
            source_format=shot.format,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
            crop=parsed_crop,
        )
    except (PS5Error, HDRSupportError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    saved_path_str: str | None = None
    if save_local_path:
        dest = Path(save_local_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(processed.data)
        saved_path_str = str(dest.resolve())

    total_ms = (time.perf_counter() - t0) * 1000.0
    return _build_shot_content(
        processed,
        filename=shot.filename,
        ps5_latency_ms=shot.latency_ms,
        total_latency_ms=total_ms,
        saved_local_path=saved_path_str,
        target_name=config.target_name,
    )


@mcp.tool(annotations=READ)
async def ps5_get_latest_screenshot(
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    crop: CropBox | None = None,
    target: str | None = None,
) -> list[ImageContent | TextContent]:
    """Busca a captura mais recente já salva em /user/av_contents/photo/ no PS5 sem disparar nova captura.

    Requer PS5_SHOT_PIN. Suporta recorte opcional crop={x, y, w, h} e target opcional no modo multi-console.
    """
    t0 = time.perf_counter()
    client, config = _get_client_and_config(target)
    try:
        parsed_crop = parse_crop(crop)
        shot = await client.latest()
        processed = process_screenshot(
            shot.data,
            source_format=shot.format,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
            crop=parsed_crop,
        )
    except (PS5Error, HDRSupportError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    total_ms = (time.perf_counter() - t0) * 1000.0
    return _build_shot_content(
        processed,
        filename=shot.filename,
        ps5_latency_ms=shot.latency_ms,
        total_latency_ms=total_ms,
        target_name=config.target_name,
    )


@mcp.tool(annotations=READ)
async def ps5_take_burst(
    duration_ms: int = 1500,
    max_frames: int = 6,
    return_mode: Literal["grid", "frames"] = "grid",
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    resolution: ResolutionLiteral = "1080p",
    codec: CodecLiteral = "h264",
    audio: bool = False,
    crop: CropBox | None = None,
    save_local_path: str | None = None,
    target: str | None = None,
) -> list[ImageContent | TextContent]:
    """Captura em rajada curta (200..5000 ms) via BURST, liberando o recurso 180/182 imediatamente.

    Suporta resolução (720p/1080p/1440p/4k), codec (h264/hevc), áudio opcional (PCM->AAC no MP4),
    crop={x, y, w, h} e target opcional no modo multi-console.
    """
    if return_mode not in ("grid", "frames"):
        raise ToolError(f"return_mode inválido para ps5_take_burst: {return_mode!r}")

    t0 = time.perf_counter()
    client, config = _get_client_and_config(target)
    if recording_manager.has_active_recording(config.target_name):
        raise ToolError(
            f"Há uma gravação ativa em andamento (recording_id={recording_manager.active_recording_id(config.target_name)}). "
            "Pare ou cancele antes de executar ps5_take_burst."
        )

    try:
        parsed_crop = parse_crop(crop)
    except ValueError as exc:
        raise ToolError(str(exc)) from None

    config.clips_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    burst_id = f"burst_{ts_tag}_{secrets.token_hex(3)}"
    raw_ext = "hevc" if codec == "hevc" else "h264"
    raw_video_path = config.clips_dir / f"{burst_id}.{raw_ext}"
    audio_pcm_path = (config.clips_dir / f"{burst_id}.pcm") if audio else None
    mp4_path = config.clips_dir / f"{burst_id}.mp4"

    pts_list: list[int] = []
    audio_packets = 0
    bytes_received = 0
    eff_codec: str = codec
    ps5_t0 = time.perf_counter()
    try:
        async with await client.open_burst(
            duration_ms=duration_ms,
            max_frames=max_frames,
            resolution=resolution,
            codec=codec,
            audio=audio,
            timeout=15.0,
        ) as stream:
            if stream.format == ShotFormat.HEVC:
                eff_codec = "hevc"
            frame_timeout = max(10.0, (duration_ms / 1000.0) + 10.0)
            afh = audio_pcm_path.open("wb") if audio_pcm_path is not None else None
            try:
                with raw_video_path.open("wb") as vfh:
                    while True:
                        frame = await stream.read_frame(timeout=frame_timeout)
                        if frame is None:
                            break
                        bytes_received += len(frame.data)
                        if frame.is_audio:
                            if afh is not None:
                                afh.write(frame.data)
                                audio_packets += 1
                        else:
                            vfh.write(frame.data)
                            pts_list.append(frame.pts_us)
            finally:
                if afh is not None:
                    afh.close()
        ps5_ms = (time.perf_counter() - ps5_t0) * 1000.0

        if not pts_list:
            raise ToolError("Nenhum frame de vídeo foi recebido do PS5 durante o BURST.")

        await asyncio.to_thread(
            remux_video_to_mp4,
            raw_video_path,
            pts_list,
            mp4_path,
            codec=eff_codec,
            audio_pcm_path=(audio_pcm_path if audio_packets > 0 else None),
        )
    except ToolError:
        raw_video_path.unlink(missing_ok=True)
        if audio_pcm_path is not None:
            audio_pcm_path.unlink(missing_ok=True)
        mp4_path.unlink(missing_ok=True)
        raise
    except (PS5Error, ValueError, OSError) as exc:
        raw_video_path.unlink(missing_ok=True)
        if audio_pcm_path is not None:
            audio_pcm_path.unlink(missing_ok=True)
        mp4_path.unlink(missing_ok=True)
        raise ToolError(str(exc)) from None
    finally:
        raw_video_path.unlink(missing_ok=True)
        if audio_pcm_path is not None:
            audio_pcm_path.unlink(missing_ok=True)

    try:
        video_info, frames = await asyncio.to_thread(
            extract_frames,
            mp4_path,
            max_frames=max_frames,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
            stamp_timestamp=(return_mode == "frames"),
            crop=parsed_crop,
        )
    except (ValueError, OSError) as exc:
        raise ToolError(str(exc)) from None

    extra_meta: dict[str, object] = {
        "burst_id": burst_id,
        "requested_duration_ms": duration_ms,
        "resolution": resolution,
        "codec": eff_codec,
        "audio_packets_received": audio_packets,
        "bytes_received": bytes_received,
        "ps5_latency_ms": round(ps5_ms, 1),
    }
    if config.target_name is not None:
        extra_meta["target"] = config.target_name
    if parsed_crop is not None:
        extra_meta["crop"] = parsed_crop.to_dict()

    blocks = _render_clip_response(
        video_info=video_info,
        frames=frames,
        return_mode=return_mode,
        max_width=max_width,
        output_format=output_format,
        quality=quality,
        extra_meta=extra_meta,
    )

    txt_block = blocks[-1]
    assert isinstance(txt_block, TextContent)
    meta_dict = json.loads(txt_block.text)
    if save_local_path:
        dest = Path(save_local_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix.lower() in (".jpg", ".jpeg", ".png") and return_mode == "grid":
            img_block = next(b for b in blocks if isinstance(b, ImageContent))
            dest.write_bytes(base64.b64decode(img_block.data))
        else:
            await asyncio.to_thread(shutil.copy2, mp4_path, dest)
        meta_dict["saved_local_path"] = str(dest.resolve())
    meta_dict["total_latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    blocks[-1] = TextContent(type="text", text=json.dumps(meta_dict, indent=2))
    return blocks


@mcp.tool(annotations=READ)
async def ps5_screenshot_status(
    run_probe: bool = False,
    target: str | None = None,
) -> str:
    """Consulta a saúde do ps5-shotd via PING (sem PIN) e opcionalmente executa o diagnóstico PROBE."""
    client, config = _get_client_and_config(target)
    try:
        ping = await client.ping()
        result: dict[str, object] = {
            "status": "online",
            "host": config.host,
            "shot_port": config.shot_port,
            "daemon_version": ping.version,
            "firmware": ping.fw_info,
            "ping_latency_ms": round(ping.latency_ms, 1),
            "recording_state": recording_manager.status(target=config.target_name)["state"],
        }
        if config.target_name is not None:
            result["target"] = config.target_name
            result["available_targets"] = PS5Config.list_targets()
        if run_probe:
            probe = await client.probe()
            result["probe"] = probe.details
            result["probe_latency_ms"] = round(probe.latency_ms, 1)
    except PS5Error as exc:
        raise ToolError(str(exc)) from None

    return json.dumps(result, indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_deploy_payload(
    payload_path: str | None = None,
    target: str | None = None,
) -> str:
    """Envia ps5-shotd.elf para o ELF loader do PS5 (:9021) e confirma o boot com PING."""
    client, config = _get_client_and_config(target)
    resolved_path: Path | None = None
    if payload_path:
        resolved_path = Path(payload_path)
    elif config.payload_path:
        resolved_path = config.payload_path
    else:
        default_candidate = Path(__file__).resolve().parents[3] / "ps5-shotd.elf"
        if default_candidate.is_file():
            resolved_path = default_candidate

    if resolved_path is None:
        raise ToolError(
            "Informe payload_path ou defina PS5_PAYLOAD_PATH apontando para o ps5-shotd.elf."
        )

    try:
        deploy = await client.deploy_payload(resolved_path)
    except (PS5Error, FileNotFoundError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    out: dict[str, object] = {
        "status": "deployed",
        "host": deploy.host,
        "elfldr_port": deploy.elfldr_port,
        "payload_path": deploy.payload_path,
        "bytes_sent": deploy.bytes_sent,
        "daemon_version": deploy.ping.version,
        "firmware": deploy.ping.fw_info,
        "ping_latency_ms": round(deploy.ping.latency_ms, 1),
    }
    if config.target_name is not None:
        out["target"] = config.target_name
    return json.dumps(out, indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_start_recording(
    max_duration_sec: int = 30,
    label: str | None = None,
    resolution: ResolutionLiteral = "1080p",
    codec: CodecLiteral = "h264",
    audio: bool = False,
    target: str | None = None,
) -> str:
    """Inicia uma gravação assíncrona em background no PS5 e retorna imediatamente.

    Requer PS5_SHOT_PIN. Suporta 720p/1080p/1440p/4k, h264/hevc, áudio opcional (PCM->AAC no MP4)
    e target opcional no modo multi-console. Libera o recurso 180/182 ao parar, cancelar ou no watchdog.
    """
    client, config = _get_client_and_config(target)
    try:
        info = await recording_manager.start(
            client,
            config.clips_dir,
            max_duration_sec=max_duration_sec,
            label=label,
            resolution=resolution,
            codec=codec,
            audio=audio,
            target=config.target_name,
        )
    except (PS5Error, RecordingError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    return json.dumps(info, indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_stop_recording(
    return_mode: Literal["grid", "frames", "none"] = "grid",
    max_frames: int = 8,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    crop: CropBox | None = None,
    save_local_path: str | None = None,
    target: str | None = None,
) -> list[ImageContent | TextContent]:
    """Para a gravação ativa no PS5, finaliza o MP4 local e retorna grade, frames ou só metadados."""
    if return_mode not in ("grid", "frames", "none"):
        raise ToolError(f"return_mode inválido: {return_mode!r}")

    target_key: str | None = None
    if target is not None or PS5Config.is_multi_console_enabled():
        _, config = _get_client_and_config(target)
        target_key = config.target_name

    try:
        parsed_crop = parse_crop(crop)
        rec = await recording_manager.stop(
            save_local_path=save_local_path,
            target=target_key,
        )
    except (PS5Error, RecordingError, OSError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    frames: list[ExtractedFrame] | None = None
    video_info = rec.video_info
    if return_mode != "none":
        try:
            video_info, frames = await asyncio.to_thread(
                extract_frames,
                rec.video_path,
                max_frames=max_frames,
                max_width=max_width,
                output_format=output_format,
                quality=quality,
                stamp_timestamp=(return_mode == "frames"),
                crop=parsed_crop,
            )
        except (ValueError, OSError) as exc:
            raise ToolError(str(exc)) from None

    extra_meta: dict[str, object] = {
        "recording_id": rec.recording_id,
        "label": rec.label,
        "resolution": rec.resolution,
        "codec": rec.codec,
        "audio_packets_received": rec.audio_packets_received,
        "bytes_received": rec.bytes_received,
        "elapsed_sec": round(rec.elapsed_sec, 2),
        "finished_by_watchdog": rec.finished_by_watchdog,
    }
    if rec.target_name is not None:
        extra_meta["target"] = rec.target_name
    if parsed_crop is not None:
        extra_meta["crop"] = parsed_crop.to_dict()
    if rec.saved_local_path is not None:
        extra_meta["saved_local_path"] = rec.saved_local_path

    return _render_clip_response(
        video_info=video_info,
        frames=frames,
        return_mode=return_mode,
        max_width=max_width,
        output_format=output_format,
        quality=quality,
        extra_meta=extra_meta,
    )


@mcp.tool(annotations=ACTION)
async def ps5_cancel_recording(target: str | None = None) -> str:
    """Interrompe a gravação ativa, libera o recurso 180/182 no PS5 e remove arquivos temporários."""
    target_key: str | None = None
    if target is not None or PS5Config.is_multi_console_enabled():
        _, config = _get_client_and_config(target)
        target_key = config.target_name

    try:
        res = await recording_manager.cancel(target=target_key)
    except (PS5Error, RecordingError) as exc:
        raise ToolError(str(exc)) from None
    return json.dumps(res, indent=2)


@mcp.tool(annotations=READ)
async def ps5_recording_status(target: str | None = None) -> str:
    """Consulta o estado da gravação assíncrona (idle, recording, stopping ou finished_by_watchdog)."""
    target_key: str | None = None
    if target is not None or PS5Config.is_multi_console_enabled():
        _, config = _get_client_and_config(target)
        target_key = config.target_name
    return json.dumps(recording_manager.status(target=target_key), indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_record_clip(
    duration_sec: float = 5.0,
    return_mode: Literal["frames", "grid"] = "frames",
    max_frames: int = 8,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    resolution: ResolutionLiteral = "1080p",
    codec: CodecLiteral = "h264",
    audio: bool = False,
    crop: CropBox | None = None,
    save_local_path: str | None = None,
    target: str | None = None,
    ctx: Context | None = None,
) -> list[ImageContent | TextContent]:
    """Atalho atômico: grava um clipe de duration_sec segundos no PS5 e devolve os frames ou grade."""
    if duration_sec <= 0.0:
        raise ToolError(f"duration_sec deve ser > 0, recebido {duration_sec}")
    if return_mode not in ("frames", "grid"):
        raise ToolError(f"return_mode inválido para ps5_record_clip: {return_mode!r}")

    try:
        parse_crop(crop)
    except ValueError as exc:
        raise ToolError(str(exc)) from None

    max_duration_sec = min(PS5_STREAM_MAX_SEC, max(1, int(math.ceil(duration_sec)) + 5))
    if duration_sec > PS5_STREAM_MAX_SEC:
        raise ToolError(
            f"duration_sec ({duration_sec}s) excede o máximo permitido ({PS5_STREAM_MAX_SEC}s)."
        )

    client, config = _get_client_and_config(target)
    try:
        await recording_manager.start(
            client,
            config.clips_dir,
            max_duration_sec=max_duration_sec,
            label="clip",
            resolution=resolution,
            codec=codec,
            audio=audio,
            target=config.target_name,
        )
    except (PS5Error, RecordingError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    try:
        t0 = time.monotonic()
        while True:
            elapsed = time.monotonic() - t0
            remaining = duration_sec - elapsed
            if remaining <= 0:
                break
            if ctx is not None:
                try:
                    await ctx.report_progress(
                        progress=round(elapsed, 2),
                        total=float(duration_sec),
                        message=f"Gravando clipe no PS5 ({elapsed:.1f}s / {duration_sec:.1f}s)",
                    )
                except Exception:
                    pass
            await asyncio.sleep(min(0.5, remaining))
            st = recording_manager.status(target=config.target_name)["state"]
            if st != "recording":
                break
    except asyncio.CancelledError:
        await recording_manager.shutdown()
        raise

    return await ps5_stop_recording(
        return_mode=return_mode,
        max_frames=max_frames,
        max_width=max_width,
        output_format=output_format,
        quality=quality,
        crop=crop,
        save_local_path=save_local_path,
        target=target,
    )


@mcp.tool(annotations=READ)
async def ps5_inspect_clip_range(
    video_path: str,
    start_sec: float,
    end_sec: float,
    max_frames: int = 6,
    return_mode: Literal["frames", "grid"] = "frames",
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    crop: CropBox | None = None,
) -> list[ImageContent | TextContent]:
    """Extrai frames em alta granularidade de [start_sec, end_sec] de um MP4 local sem conectar ao PS5."""
    if return_mode not in ("frames", "grid"):
        raise ToolError(f"return_mode inválido: {return_mode!r}")

    try:
        parsed_crop = parse_crop(crop)
        video_info, frames = await asyncio.to_thread(
            extract_frames,
            video_path,
            start_sec=start_sec,
            end_sec=end_sec,
            max_frames=max_frames,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
            stamp_timestamp=(return_mode == "frames"),
            crop=parsed_crop,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise ToolError(str(exc)) from None

    extra_meta: dict[str, object] = {
        "range_start_sec": round(start_sec, 3),
        "range_end_sec": round(end_sec, 3),
    }
    if parsed_crop is not None:
        extra_meta["crop"] = parsed_crop.to_dict()

    return _render_clip_response(
        video_info=video_info,
        frames=frames,
        return_mode=return_mode,
        max_width=max_width,
        output_format=output_format,
        quality=quality,
        extra_meta=extra_meta,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
