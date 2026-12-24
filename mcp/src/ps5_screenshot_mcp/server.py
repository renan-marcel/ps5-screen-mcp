# SPDX-License-Identifier: GPL-3.0-only
"""Servidor MCP (stdio) do ps5-screen-mcp."""

from __future__ import annotations

import json
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from mcp_types import ToolAnnotations

from .client import PS5Config, PS5Error, PS5ShotClient
from .image_proc import HDRSupportError, ProcessedImage, process_screenshot

try:
    _PKG_VERSION = version("ps5-screenshot-mcp")
except PackageNotFoundError:  # pragma: no cover
    _PKG_VERSION = "0.1.0"

mcp = MCPServer(
    "ps5-screenshot-mcp",
    version=_PKG_VERSION,
    instructions=(
        "Captura screenshots ao vivo de um PS5 desbloqueado via ps5-shotd.elf (libSceAvcap2) "
        "ou busca a última captura salva na galeria do console. "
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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
