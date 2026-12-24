# SPDX-License-Identifier: GPL-3.0-only
"""Servidor MCP (stdio) do ps5-screen-mcp."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from mcp_types import ToolAnnotations

from .client import PS5_STREAM_MAX_SEC, PS5Config, PS5Error, PS5ShotClient
from .image_proc import HDRSupportError, ProcessedImage, process_screenshot
from .recorder import RecordingError, RecordingManager
from .video_proc import (
    ExtractedFrame,
    VideoInfo,
    build_contact_sheet,
    extract_frames,
)

try:
    _PKG_VERSION = version("ps5-screenshot-mcp")
except PackageNotFoundError:  # pragma: no cover
    _PKG_VERSION = "0.2.0"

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
        "Captura screenshots ao vivo e grava clipes de vídeo MP4 de um PS5 desbloqueado via "
        "ps5-shotd.elf (libSceAvcap2), além de inspecionar trechos temporais de clipes gravados "
        "localmente ou buscar a última captura da galeria do console. "
        "Consulte ps5_screenshot_status antes de agir se tiver dúvida se o daemon está ativo. "
        "Se o PIN for recusado, não repita: cinco erros seguidos bloqueiam as ações por 30 segundos."
    ),
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
ACTION = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


def _get_client_and_config() -> tuple[PS5ShotClient, PS5Config]:
    try:
        config = PS5Config.from_env()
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
    save_local_path: str | None = None,
) -> list[ImageContent | TextContent]:
    """Captura a tela atual do PS5 ao vivo (Home ou jogo) via libSceAvcap2 e retorna ImageContent + metadados.

    Requer PS5_SHOT_PIN. Não exibe nenhuma janela na TV e não deixa arquivos na galeria do console.
    """
    if recording_manager.has_active_recording():
        raise ToolError(
            f"Há uma gravação ativa em andamento (recording_id={recording_manager.active_recording_id()}). "
            "Pare (ps5_stop_recording) ou cancele (ps5_cancel_recording) antes de tirar um screenshot."
        )

    t0 = time.perf_counter()
    client, _ = _get_client_and_config()
    try:
        shot = await client.capture(cleanup=cleanup, timeout_ms=timeout_ms)
        processed = process_screenshot(
            shot.data,
            source_format=shot.format,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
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
    )


@mcp.tool(annotations=READ)
async def ps5_get_latest_screenshot(
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
) -> list[ImageContent | TextContent]:
    """Busca a captura mais recente já salva em /user/av_contents/photo/ no PS5 sem disparar nova captura.

    Requer PS5_SHOT_PIN.
    """
    t0 = time.perf_counter()
    client, _ = _get_client_and_config()
    try:
        shot = await client.latest()
        processed = process_screenshot(
            shot.data,
            source_format=shot.format,
            max_width=max_width,
            output_format=output_format,
            quality=quality,
        )
    except (PS5Error, HDRSupportError, ValueError) as exc:
        raise ToolError(str(exc)) from None

    total_ms = (time.perf_counter() - t0) * 1000.0
    return _build_shot_content(
        processed,
        filename=shot.filename,
        ps5_latency_ms=shot.latency_ms,
        total_latency_ms=total_ms,
    )


@mcp.tool(annotations=READ)
async def ps5_screenshot_status(run_probe: bool = False) -> str:
    """Consulta a saúde do ps5-shotd via PING (sem PIN) e opcionalmente executa o diagnóstico PROBE."""
    client, config = _get_client_and_config()
    try:
        ping = await client.ping()
        result: dict[str, object] = {
            "status": "online",
            "host": config.host,
            "shot_port": config.shot_port,
            "daemon_version": ping.version,
            "firmware": ping.fw_info,
            "ping_latency_ms": round(ping.latency_ms, 1),
            "recording_state": recording_manager.status()["state"],
        }
        if run_probe:
            probe = await client.probe()
            result["probe"] = probe.details
            result["probe_latency_ms"] = round(probe.latency_ms, 1)
    except PS5Error as exc:
        raise ToolError(str(exc)) from None

    return json.dumps(result, indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_deploy_payload(payload_path: str | None = None) -> str:
    """Envia ps5-shotd.elf para o ELF loader do PS5 (:9021) e confirma o boot com PING."""
    client, config = _get_client_and_config()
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

    return json.dumps(
        {
            "status": "deployed",
            "host": deploy.host,
            "elfldr_port": deploy.elfldr_port,
            "payload_path": deploy.payload_path,
            "bytes_sent": deploy.bytes_sent,
            "daemon_version": deploy.ping.version,
            "firmware": deploy.ping.fw_info,
            "ping_latency_ms": round(deploy.ping.latency_ms, 1),
        },
        indent=2,
    )


@mcp.tool(annotations=ACTION)
async def ps5_start_recording(
    max_duration_sec: int = 30,
    label: str | None = None,
) -> str:
    """Inicia uma gravação assíncrona em background no PS5 (1080p H.264) e retorna imediatamente.

    Requer PS5_SHOT_PIN. O recurso 180 é liberado ao chamar ps5_stop_recording, ps5_cancel_recording
    ou automaticamente ao atingir max_duration_sec (1..120s).
    """
    client, config = _get_client_and_config()
    try:
        info = await recording_manager.start(
            client,
            config.clips_dir,
            max_duration_sec=max_duration_sec,
            label=label,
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
    save_local_path: str | None = None,
) -> list[ImageContent | TextContent]:
    """Para a gravação ativa no PS5, finaliza o MP4 local e retorna grade, frames ou só metadados."""
    if return_mode not in ("grid", "frames", "none"):
        raise ToolError(f"return_mode inválido: {return_mode!r}")

    try:
        rec = await recording_manager.stop(save_local_path=save_local_path)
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
            )
        except (ValueError, OSError) as exc:
            raise ToolError(str(exc)) from None

    extra_meta: dict[str, object] = {
        "recording_id": rec.recording_id,
        "label": rec.label,
        "bytes_received": rec.bytes_received,
        "elapsed_sec": round(rec.elapsed_sec, 2),
        "finished_by_watchdog": rec.finished_by_watchdog,
    }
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
async def ps5_cancel_recording() -> str:
    """Interrompe a gravação ativa, libera o recurso 180 no PS5 e remove arquivos temporários."""
    try:
        res = await recording_manager.cancel()
    except (PS5Error, RecordingError) as exc:
        raise ToolError(str(exc)) from None
    return json.dumps(res, indent=2)


@mcp.tool(annotations=READ)
async def ps5_recording_status() -> str:
    """Consulta o estado da gravação assíncrona (idle, recording, stopping ou finished_by_watchdog)."""
    return json.dumps(recording_manager.status(), indent=2)


@mcp.tool(annotations=ACTION)
async def ps5_record_clip(
    duration_sec: float = 5.0,
    return_mode: Literal["frames", "grid"] = "frames",
    max_frames: int = 8,
    max_width: int = 1280,
    output_format: Literal["jpeg", "png"] = "jpeg",
    quality: int = 85,
    save_local_path: str | None = None,
    ctx: Context | None = None,
) -> list[ImageContent | TextContent]:
    """Atalho atômico: grava um clipe de duration_sec segundos no PS5 e devolve os frames ou grade."""
    if duration_sec <= 0.0:
        raise ToolError(f"duration_sec deve ser > 0, recebido {duration_sec}")
    if return_mode not in ("frames", "grid"):
        raise ToolError(f"return_mode inválido para ps5_record_clip: {return_mode!r}")

    max_duration_sec = min(PS5_STREAM_MAX_SEC, max(1, int(math.ceil(duration_sec)) + 5))
    if duration_sec > PS5_STREAM_MAX_SEC:
        raise ToolError(
            f"duration_sec ({duration_sec}s) excede o máximo permitido ({PS5_STREAM_MAX_SEC}s)."
        )

    client, config = _get_client_and_config()
    try:
        await recording_manager.start(
            client,
            config.clips_dir,
            max_duration_sec=max_duration_sec,
            label="clip",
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
            st = recording_manager.status()["state"]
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
        save_local_path=save_local_path,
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
) -> list[ImageContent | TextContent]:
    """Extrai frames em alta granularidade de [start_sec, end_sec] de um MP4 local sem conectar ao PS5."""
    if return_mode not in ("frames", "grid"):
        raise ToolError(f"return_mode inválido: {return_mode!r}")

    try:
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
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise ToolError(str(exc)) from None

    return _render_clip_response(
        video_info=video_info,
        frames=frames,
        return_mode=return_mode,
        max_width=max_width,
        output_format=output_format,
        quality=quality,
        extra_meta={
            "range_start_sec": round(start_sec, 3),
            "range_end_sec": round(end_sec, 3),
        },
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
