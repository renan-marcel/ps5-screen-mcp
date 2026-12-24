# SPDX-License-Identifier: GPL-3.0-only
"""Cliente TCP assíncrono do ps5-shotd (:9095) com autenticação por PIN e deploy (:9021)."""

from __future__ import annotations

import asyncio
import json
import os
import struct
import tempfile
import time
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Literal

SHOT_MAGIC = 0x50533553  # Little-endian "PS5S"
SHOT_HEADER_STRUCT = struct.Struct("<IIIIQ")
SHOT_HEADER_SIZE = SHOT_HEADER_STRUCT.size  # 24 bytes

STREAM_FRAME_HEADER_STRUCT = struct.Struct("<QII")
STREAM_FRAME_HEADER_SIZE = STREAM_FRAME_HEADER_STRUCT.size  # 16 bytes
STREAM_FLAG_IDR = 0x00000001
STREAM_FLAG_AUDIO = 0x00000002
PS5_STREAM_DEFAULT_SEC = 30
PS5_STREAM_MAX_SEC = 120
PS5_BURST_DEFAULT_MS = 1500
PS5_BURST_MIN_MS = 200
PS5_BURST_MAX_MS = 5000
PS5_BURST_DEFAULT_FRAMES = 6
PS5_BURST_MAX_FRAMES = 30

VALID_RESOLUTIONS = ("720p", "1080p", "1440p", "4k")
VALID_CODECS = ("h264", "hevc")
ResolutionLiteral = Literal["720p", "1080p", "1440p", "4k"]
CodecLiteral = Literal["h264", "hevc"]

MAX_FILENAME_LEN = 4096
MAX_IMAGE_BYTES = 128 * 1024 * 1024  # 128 MiB safety ceiling
MAX_STREAM_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB per H.264 access unit

DEFAULT_SHOT_PORT = 9095
DEFAULT_ELFLDR_PORT = 9021


class ShotFormat(IntEnum):
    """Formato de mídia devolvido em ShotHeader.format (matching src/protocol.h)."""

    UNKNOWN = 0
    PNG = 1
    JPG = 2
    JXR = 3
    H264 = 4
    HEVC = 5

    @property
    def label(self) -> str:
        return {
            ShotFormat.UNKNOWN: "unknown",
            ShotFormat.PNG: "png",
            ShotFormat.JPG: "jpeg",
            ShotFormat.JXR: "jxr",
            ShotFormat.H264: "h264",
            ShotFormat.HEVC: "hevc",
        }.get(self, "unknown")


class ShotStatus(IntEnum):
    """Códigos de status do daemon (matching src/protocol.h)."""

    OK = 0
    INVALID_ARG = 1
    TIMEOUT = 2
    NOT_FOUND = 3
    IO = 4
    CAPTURE_UNAVAILABLE = 5
    PRIVILEGE = 6
    INTERNAL = 7
    AUTH = 8
    RATE_LIMIT = 9


def describe_status(status: int) -> str:
    """Retorna descrição legível para um código ShotHeader.status."""
    if status == ShotStatus.OK:
        return "OK"
    if status >= 0x80000000:
        return f"SCE error 0x{status:08X}"
    labels = {
        ShotStatus.INVALID_ARG: "INVALID_ARG (1)",
        ShotStatus.TIMEOUT: "TIMEOUT (2) - tempo esgotado aguardando captura no PS5",
        ShotStatus.NOT_FOUND: "NOT_FOUND (3) - nenhuma captura encontrada no console",
        ShotStatus.IO: "IO (4) - falha ao ler captura no console",
        ShotStatus.CAPTURE_UNAVAILABLE: (
            "CAPTURE_UNAVAILABLE (5) - backend libSceAvcap2 indisponível (rode PROBE)"
        ),
        ShotStatus.PRIVILEGE: "PRIVILEGE (6) - recurso de captura recusado ou revogado",
        ShotStatus.INTERNAL: "INTERNAL (7) - erro interno do daemon",
        ShotStatus.AUTH: (
            "AUTH (8) - PIN incorreto ou ausente. Confira o PIN na notificação do PS5 "
            "ou em /data/ps5-screen-mcp/pin.txt"
        ),
        ShotStatus.RATE_LIMIT: (
            "RATE_LIMIT (9) - muitas tentativas com PIN errado. Aguarde 30 segundos."
        ),
    }
    return labels.get(status, f"UNKNOWN_STATUS ({status} / 0x{status:08X})")


class PS5Error(RuntimeError):
    """Erro base de comunicação com o ps5-shotd."""


class PS5ConnectionError(PS5Error):
    """Falha de rede ao conectar ou comunicar com o PS5."""


class PS5ProtocolError(PS5Error):
    """Resposta malformada ou framing inesperado."""


class PS5CaptureError(PS5Error):
    """Daemon reportou status != 0."""

    def __init__(self, status: int, message: str | None = None) -> None:
        self.status = status
        detail = message or describe_status(status)
        super().__init__(f"PS5 screenshot failed: {detail}")


class PS5AuthError(PS5CaptureError):
    """PIN ausente ou recusado (401)."""


class PS5RateLimitError(PS5CaptureError):
    """Bloqueio de 30 segundos após 5 tentativas de PIN incorreto (429)."""


class PS5TimeoutError(PS5CaptureError):
    """Timeout na captura ou no socket TCP."""


class PS5NotFoundError(PS5CaptureError):
    """Nenhuma captura existente encontrada em LATEST."""


@dataclass(frozen=True)
class PS5Config:
    """Configuração de um console PS5 (modo padrão via env ou modo multi-console opcional)."""

    host: str
    pin: str = ""
    shot_port: int = DEFAULT_SHOT_PORT
    elfldr_port: int = DEFAULT_ELFLDR_PORT
    payload_path: Path | None = None
    clips_dir: Path = Path(tempfile.gettempdir()) / "ps5-screen-mcp-clips"
    target_name: str | None = None

    @staticmethod
    def _default_clips_dir() -> Path:
        raw_clips = os.environ.get("PS5_CLIPS_DIR", "").strip()
        return (
            Path(raw_clips).expanduser()
            if raw_clips
            else Path(tempfile.gettempdir()) / "ps5-screen-mcp-clips"
        )

    @classmethod
    def from_env(cls) -> "PS5Config":
        host = os.environ.get("PS5_HOST", "").strip()
        if not host:
            raise PS5Error(
                "Defina PS5_HOST com o IP do PS5 na configuração do servidor MCP."
            )
        pin = os.environ.get("PS5_SHOT_PIN", "").strip()
        shot_port = int(os.environ.get("PS5_SHOT_PORT", str(DEFAULT_SHOT_PORT)))
        elfldr_port = int(os.environ.get("PS5_ELFLDR_PORT", str(DEFAULT_ELFLDR_PORT)))
        raw_payload = os.environ.get("PS5_PAYLOAD_PATH", "").strip()
        payload_path = Path(raw_payload) if raw_payload else None
        return cls(
            host=host,
            pin=pin,
            shot_port=shot_port,
            elfldr_port=elfldr_port,
            payload_path=payload_path,
            clips_dir=cls._default_clips_dir(),
            target_name=None,
        )

    @classmethod
    def is_multi_console_enabled(cls) -> bool:
        return bool(
            os.environ.get("PS5_TARGETS", "").strip()
            or os.environ.get("PS5_TARGETS_FILE", "").strip()
        )

    @classmethod
    def _load_targets_raw(cls) -> tuple[dict[str, dict[str, object]], str | None]:
        raw_json = os.environ.get("PS5_TARGETS", "").strip()
        raw_file = os.environ.get("PS5_TARGETS_FILE", "").strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise PS5Error(f"PS5_TARGETS contém JSON inválido: {exc}") from exc
        elif raw_file:
            p = Path(raw_file).expanduser()
            if not p.is_file():
                raise PS5Error(f"PS5_TARGETS_FILE não encontrado: {p}")
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise PS5Error(f"Falha ao ler PS5_TARGETS_FILE ({p}): {exc}") from exc
        else:
            return {}, None

        if not isinstance(parsed, dict):
            raise PS5Error("Configuração de múltiplos consoles deve ser um objeto JSON.")

        default_target = os.environ.get("PS5_DEFAULT_TARGET", "").strip() or None
        if "targets" in parsed and isinstance(parsed["targets"], dict):
            if default_target is None and isinstance(parsed.get("default"), str):
                default_target = parsed["default"].strip() or None
            entries = parsed["targets"]
        else:
            entries = parsed

        targets: dict[str, dict[str, object]] = {}
        for name, cfg in entries.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(cfg, dict):
                raise PS5Error(f"Entrada inválida em PS5_TARGETS para {name!r}.")
            targets[name.strip()] = cfg
        if not targets:
            raise PS5Error("PS5_TARGETS / PS5_TARGETS_FILE não define nenhum console.")
        return targets, default_target

    @classmethod
    def list_targets(cls) -> list[str]:
        """Lista os nomes dos consoles configurados quando multi-console está ativo; [] caso contrário."""
        if not cls.is_multi_console_enabled():
            return []
        targets, _ = cls._load_targets_raw()
        return sorted(targets.keys())

    @classmethod
    def resolve(cls, target: str | None = None) -> "PS5Config":
        """Resolve configuração do console.

        Quando PS5_TARGETS / PS5_TARGETS_FILE não está definido, mantém 100% do comportamento
        clássico via PS5_HOST + PS5_SHOT_PIN (e recusa 'target' explícito com erro claro).
        """
        norm_target = target.strip() if isinstance(target, str) and target.strip() else None

        if not cls.is_multi_console_enabled():
            if norm_target is not None:
                raise PS5Error(
                    f"Modo multi-console não está ativado (recebido target={norm_target!r}). "
                    "Defina PS5_TARGETS ou PS5_TARGETS_FILE para habilitar múltiplos consoles, "
                    "ou omita 'target' para usar PS5_HOST."
                )
            return cls.from_env()

        targets, default_target = cls._load_targets_raw()
        selected = norm_target or default_target
        if selected is None:
            if len(targets) == 1:
                selected = next(iter(targets.keys()))
            else:
                avail = ", ".join(sorted(targets.keys()))
                raise PS5Error(
                    f"Vários consoles configurados ({avail}) e nenhum padrão definido. "
                    "Informe o parâmetro 'target' ou defina PS5_DEFAULT_TARGET."
                )

        if selected not in targets:
            avail = ", ".join(sorted(targets.keys()))
            raise PS5Error(
                f"Console target {selected!r} não encontrado. Disponíveis: {avail}."
            )

        entry = targets[selected]
        host = str(entry.get("host", "")).strip()
        if not host:
            raise PS5Error(f"Console target {selected!r} não possui campo 'host'.")

        pin = str(entry.get("pin", "")).strip()
        base_shot_port = int(os.environ.get("PS5_SHOT_PORT", str(DEFAULT_SHOT_PORT)))
        base_elfldr_port = int(os.environ.get("PS5_ELFLDR_PORT", str(DEFAULT_ELFLDR_PORT)))
        shot_port = int(entry.get("shot_port", base_shot_port))
        elfldr_port = int(entry.get("elfldr_port", base_elfldr_port))

        raw_payload = str(
            entry.get("payload_path", os.environ.get("PS5_PAYLOAD_PATH", ""))
        ).strip()
        payload_path = Path(raw_payload).expanduser() if raw_payload else None

        raw_clips = str(entry.get("clips_dir", "")).strip()
        clips_dir = (
            Path(raw_clips).expanduser() if raw_clips else cls._default_clips_dir()
        )
        return cls(
            host=host,
            pin=pin,
            shot_port=shot_port,
            elfldr_port=elfldr_port,
            payload_path=payload_path,
            clips_dir=clips_dir,
            target_name=selected,
        )


@dataclass(frozen=True)
class PingResult:
    version: str
    fw_info: str
    raw: str
    latency_ms: float


@dataclass(frozen=True)
class ProbeResult:
    details: str
    raw: str
    latency_ms: float


@dataclass(frozen=True)
class ShotResponse:
    status: int
    format: ShotFormat
    filename: str
    data: bytes
    latency_ms: float


@dataclass(frozen=True)
class DeployResult:
    payload_path: str
    bytes_sent: int
    host: str
    elfldr_port: int
    ping: PingResult


@dataclass(frozen=True)
class StreamFrame:
    """Frame de vídeo (H.264/HEVC) ou pacote de áudio PCM recebido em STREAM/BURST."""

    pts_us: int
    flags: int
    data: bytes

    @property
    def is_idr(self) -> bool:
        return bool(self.flags & STREAM_FLAG_IDR)

    @property
    def is_audio(self) -> bool:
        return bool(self.flags & STREAM_FLAG_AUDIO)


class PS5StreamReader:
    """Leitor assíncrono de frames H.264 de uma conexão TCP STREAM ativa."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        filename: str,
        fmt: ShotFormat,
        max_duration_sec: int,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self.filename = filename
        self.format = fmt
        self.max_duration_sec = max_duration_sec
        self._stop_sent = False
        self._closed = False
        self.eos_received = False

    async def read_frame(self, timeout: float = 10.0) -> StreamFrame | None:
        """Lê o próximo (StreamFrameHeader, bytes); retorna None ao receber EOS (data_len==0)."""
        if self._closed or self.eos_received:
            return None
        try:
            hdr_bytes = await asyncio.wait_for(
                self._reader.readexactly(STREAM_FRAME_HEADER_SIZE),
                timeout=timeout,
            )
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                self.eos_received = True
                return None
            raise PS5ProtocolError(
                f"Cabeçalho de frame STREAM truncado: {len(exc.partial)} de "
                f"{STREAM_FRAME_HEADER_SIZE} bytes"
            ) from exc
        except asyncio.TimeoutError as exc:
            raise PS5TimeoutError(
                ShotStatus.TIMEOUT,
                f"Tempo esgotado aguardando frame do STREAM ({timeout:.1f}s)",
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(f"Erro de I/O lendo cabeçalho STREAM: {exc}") from exc

        pts_us, flags, data_len = STREAM_FRAME_HEADER_STRUCT.unpack(hdr_bytes)
        if data_len == 0:
            self.eos_received = True
            return None
        if data_len > MAX_STREAM_FRAME_BYTES:
            raise PS5ProtocolError(
                f"Frame STREAM excede limite de segurança: {data_len} bytes"
            )

        try:
            payload = await asyncio.wait_for(
                self._reader.readexactly(data_len),
                timeout=timeout,
            )
        except asyncio.IncompleteReadError as exc:
            raise PS5ProtocolError(
                f"Payload de frame STREAM truncado: {len(exc.partial)} de {data_len} bytes"
            ) from exc
        except asyncio.TimeoutError as exc:
            raise PS5TimeoutError(
                ShotStatus.TIMEOUT,
                f"Tempo esgotado lendo payload de frame STREAM ({timeout:.1f}s)",
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(f"Erro de I/O lendo payload STREAM: {exc}") from exc

        return StreamFrame(pts_us=pts_us, flags=flags, data=payload)

    async def send_stop(self, timeout: float = 5.0) -> None:
        """Envia STOP\\n no socket sem ler (seguro enquanto um reader task lê o stream)."""
        if self._closed or self._stop_sent:
            return
        self._stop_sent = True
        try:
            self._writer.write(b"STOP\n")
            await asyncio.wait_for(self._writer.drain(), timeout=timeout)
        except (OSError, asyncio.TimeoutError):
            pass

    async def request_stop(self, drain: bool = True, timeout: float = 5.0) -> None:
        """Envia STOP\\n ao PS5 e opcionalmente drena frames até o sentinela EOS (data_len==0)."""
        await self.send_stop(timeout=timeout)
        if drain and not self._closed:
            deadline = time.monotonic() + timeout
            try:
                while not self.eos_received:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    frame = await self.read_frame(timeout=remaining)
                    if frame is None:
                        break
            except PS5Error:
                pass
            finally:
                await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except OSError:
            pass

    async def __aenter__(self) -> "PS5StreamReader":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class PS5ShotClient:
    """Cliente TCP assíncrono para ps5-shotd.elf (:9095) e elfldr (:9021)."""

    def __init__(
        self,
        host: str,
        shot_port: int = DEFAULT_SHOT_PORT,
        elfldr_port: int = DEFAULT_ELFLDR_PORT,
        pin: str = "",
        connect_timeout: float = 5.0,
    ) -> None:
        self.host = host
        self.shot_port = shot_port
        self.elfldr_port = elfldr_port
        self.pin = pin.strip()
        self.connect_timeout = connect_timeout

    @classmethod
    def from_config(cls, config: PS5Config, connect_timeout: float = 5.0) -> "PS5ShotClient":
        return cls(
            host=config.host,
            shot_port=config.shot_port,
            elfldr_port=config.elfldr_port,
            pin=config.pin,
            connect_timeout=connect_timeout,
        )

    async def _connect(
        self, port: int, timeout: float | None = None
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        eff_timeout = self.connect_timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(self.host, port),
                timeout=eff_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise PS5ConnectionError(
                f"Sem resposta do ps5-shotd em {self.host}:{port} após {eff_timeout:.1f}s"
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(
                f"Falha ao conectar em {self.host}:{port}: {exc}"
            ) from exc

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass

    async def _authenticate(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        timeout: float,
    ) -> None:
        if not self.pin:
            raise PS5AuthError(
                ShotStatus.AUTH,
                "Defina PS5_SHOT_PIN com o PIN de 6 dígitos mostrado na notificação do PS5 "
                "(ou em /data/ps5-screen-mcp/pin.txt).",
            )
        writer.write(f"AUTH {self.pin}\n".encode("ascii"))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not raw_line:
            raise PS5ProtocolError("Conexão encerrada durante AUTH")
        line = raw_line.decode("utf-8", errors="replace").strip()
        if line == "OK AUTH":
            return
        if "429" in line or "LOCKED" in line:
            raise PS5RateLimitError(
                ShotStatus.RATE_LIMIT,
                "Muitas tentativas com PIN errado. Aguarde 30 segundos.",
            )
        if "401" in line or "BAD_PIN" in line:
            raise PS5AuthError(
                ShotStatus.AUTH,
                "PIN incorreto. Confira na notificação do PS5 ao abrir o ps5-shotd "
                "ou em /data/ps5-screen-mcp/pin.txt.",
            )
        raise PS5ProtocolError(f"Resposta inesperada ao AUTH: {line!r}")

    async def _send_text_command(
        self, command: str, timeout: float = 5.0, require_auth: bool = False
    ) -> tuple[str, float]:
        t0 = time.perf_counter()
        reader, writer = await self._connect(
            self.shot_port, timeout=min(self.connect_timeout, timeout)
        )
        try:
            if require_auth:
                await self._authenticate(reader, writer, timeout=timeout)
            writer.write(f"{command}\n".encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        except PS5Error:
            raise
        except asyncio.TimeoutError as exc:
            raise PS5TimeoutError(
                ShotStatus.TIMEOUT,
                f"Tempo esgotado aguardando resposta de '{command}' ({timeout:.1f}s)",
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(f"Erro de I/O em '{command}': {exc}") from exc
        finally:
            await self._close_writer(writer)

        if not raw_line:
            raise PS5ProtocolError(f"Conexão fechada antes da resposta de '{command}'")

        latency_ms = (time.perf_counter() - t0) * 1000.0
        line = raw_line.decode("utf-8", errors="replace").strip()
        return line, latency_ms

    async def _send_binary_command(
        self, command: str, timeout: float = 15.0, require_auth: bool = True
    ) -> ShotResponse:
        t0 = time.perf_counter()
        reader, writer = await self._connect(
            self.shot_port, timeout=min(self.connect_timeout, timeout)
        )
        try:
            if require_auth:
                await self._authenticate(reader, writer, timeout=min(5.0, timeout))
            writer.write(f"{command}\n".encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            header_bytes = await asyncio.wait_for(
                reader.readexactly(SHOT_HEADER_SIZE),
                timeout=timeout,
            )
            magic, status, fmt_raw, filename_len, data_len = SHOT_HEADER_STRUCT.unpack(
                header_bytes
            )

            if magic != SHOT_MAGIC:
                raise PS5ProtocolError(
                    f"Invalid ShotHeader magic: expected 0x{SHOT_MAGIC:08X}, got 0x{magic:08X}"
                )

            if status != ShotStatus.OK:
                if status == ShotStatus.TIMEOUT:
                    raise PS5TimeoutError(status)
                if status == ShotStatus.NOT_FOUND:
                    raise PS5NotFoundError(status)
                if status == ShotStatus.AUTH:
                    raise PS5AuthError(status)
                if status == ShotStatus.RATE_LIMIT:
                    raise PS5RateLimitError(status)
                raise PS5CaptureError(status)

            if filename_len > MAX_FILENAME_LEN:
                raise PS5ProtocolError(f"Filename length exceeds limit: {filename_len}")
            if data_len > MAX_IMAGE_BYTES:
                raise PS5ProtocolError(f"Image payload exceeds limit: {data_len} bytes")

            filename_bytes = (
                await asyncio.wait_for(reader.readexactly(filename_len), timeout=timeout)
                if filename_len > 0
                else b""
            )
            data_bytes = (
                await asyncio.wait_for(reader.readexactly(data_len), timeout=timeout)
                if data_len > 0
                else b""
            )
        except PS5Error:
            raise
        except asyncio.IncompleteReadError as exc:
            raise PS5ProtocolError(
                f"Resposta binária truncada em '{command}': "
                f"{len(exc.partial)} de {exc.expected} bytes"
            ) from exc
        except asyncio.TimeoutError as exc:
            raise PS5TimeoutError(
                ShotStatus.TIMEOUT,
                f"Tempo esgotado aguardando resposta binária de '{command}' ({timeout:.1f}s)",
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(f"Erro de I/O em '{command}': {exc}") from exc
        finally:
            await self._close_writer(writer)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        try:
            fmt = ShotFormat(fmt_raw)
        except ValueError:
            fmt = ShotFormat.UNKNOWN

        return ShotResponse(
            status=status,
            format=fmt,
            filename=filename_bytes.decode("utf-8", errors="replace"),
            data=data_bytes,
            latency_ms=latency_ms,
        )

    async def ping(self, timeout: float = 5.0) -> PingResult:
        """Envia PING (aberto, sem PIN) e retorna versão e firmware do daemon."""
        line, latency_ms = await self._send_text_command("PING", timeout=timeout)
        if not line.startswith("OK"):
            raise PS5ProtocolError(f"Unexpected PING response: {line!r}")

        parts = line.split(maxsplit=2)
        version = parts[1] if len(parts) >= 2 else "unknown"
        fw_info = parts[2] if len(parts) >= 3 else "unknown"
        return PingResult(version=version, fw_info=fw_info, raw=line, latency_ms=latency_ms)

    async def probe(self, timeout: float = 10.0) -> ProbeResult:
        """Envia PROBE (somente leitura, sem PIN) para diagnóstico do backend Avcap2."""
        line, latency_ms = await self._send_text_command("PROBE", timeout=timeout)
        if not line.startswith("OK"):
            raise PS5ProtocolError(f"Unexpected PROBE response: {line!r}")

        details = line[2:].strip()
        return ProbeResult(details=details, raw=line, latency_ms=latency_ms)

    @staticmethod
    def _validate_res_codec(resolution: str, codec: str) -> tuple[str, str]:
        norm_res = resolution.strip().lower()
        norm_codec = codec.strip().lower()
        if norm_res not in VALID_RESOLUTIONS:
            raise ValueError(
                f"resolution inválida {resolution!r}; esperado um de {VALID_RESOLUTIONS}"
            )
        if norm_codec not in VALID_CODECS:
            raise ValueError(
                f"codec inválido {codec!r}; esperado um de {VALID_CODECS}"
            )
        return norm_res, norm_codec

    async def capture(
        self,
        cleanup: bool = True,
        timeout_ms: int = 5000,
        *,
        resolution: ResolutionLiteral = "1080p",
        codec: CodecLiteral = "h264",
    ) -> ShotResponse:
        """Autentica com PIN e captura 1 keyframe (720p/1080p/1440p/4K, H.264 ou HEVC)."""
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be > 0")
        norm_res, norm_codec = self._validate_res_codec(resolution, codec)
        cleanup_flag = 1 if cleanup else 0
        socket_timeout = (timeout_ms / 1000.0) + 10.0
        cmd = f"CAPTURE {cleanup_flag} {int(timeout_ms)}"
        if norm_res != "1080p" or norm_codec != "h264":
            cmd = f"{cmd} {norm_res} {norm_codec}"
        return await self._send_binary_command(
            cmd,
            timeout=socket_timeout,
            require_auth=True,
        )

    async def _open_framed_stream(
        self,
        command: str,
        *,
        max_duration_sec: int,
        timeout: float = 15.0,
    ) -> PS5StreamReader:
        reader, writer = await self._connect(
            self.shot_port, timeout=min(self.connect_timeout, timeout)
        )
        try:
            await self._authenticate(reader, writer, timeout=min(5.0, timeout))
            writer.write(f"{command}\n".encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            header_bytes = await asyncio.wait_for(
                reader.readexactly(SHOT_HEADER_SIZE),
                timeout=timeout,
            )
            magic, status, fmt_raw, filename_len, data_len = SHOT_HEADER_STRUCT.unpack(
                header_bytes
            )

            if magic != SHOT_MAGIC:
                raise PS5ProtocolError(
                    f"Invalid ShotHeader magic: expected 0x{SHOT_MAGIC:08X}, got 0x{magic:08X}"
                )

            if status != ShotStatus.OK:
                if status == ShotStatus.TIMEOUT:
                    raise PS5TimeoutError(status)
                if status == ShotStatus.NOT_FOUND:
                    raise PS5NotFoundError(status)
                if status == ShotStatus.AUTH:
                    raise PS5AuthError(status)
                if status == ShotStatus.RATE_LIMIT:
                    raise PS5RateLimitError(status)
                raise PS5CaptureError(status)

            if data_len != 0:
                raise PS5ProtocolError(
                    f"Esperado data_len=0 no cabeçalho '{command}', recebido {data_len}"
                )
            if filename_len > MAX_FILENAME_LEN:
                raise PS5ProtocolError(f"Filename length exceeds limit: {filename_len}")

            filename_bytes = (
                await asyncio.wait_for(reader.readexactly(filename_len), timeout=timeout)
                if filename_len > 0
                else b""
            )
            try:
                fmt = ShotFormat(fmt_raw)
            except ValueError:
                fmt = ShotFormat.UNKNOWN

            return PS5StreamReader(
                reader,
                writer,
                filename=filename_bytes.decode("utf-8", errors="replace"),
                fmt=fmt,
                max_duration_sec=max_duration_sec,
            )
        except Exception as exc:
            await self._close_writer(writer)
            if isinstance(exc, PS5Error):
                raise
            if isinstance(exc, asyncio.IncompleteReadError):
                raise PS5ProtocolError(
                    f"Cabeçalho truncado em '{command}': {len(exc.partial)} de {exc.expected} bytes"
                ) from exc
            if isinstance(exc, asyncio.TimeoutError):
                raise PS5TimeoutError(
                    ShotStatus.TIMEOUT,
                    f"Tempo esgotado iniciando '{command}' ({timeout:.1f}s)",
                ) from exc
            if isinstance(exc, OSError):
                raise PS5ConnectionError(f"Erro de I/O iniciando '{command}': {exc}") from exc
            raise

    async def open_stream(
        self,
        max_duration_sec: int = PS5_STREAM_DEFAULT_SEC,
        *,
        resolution: ResolutionLiteral = "1080p",
        codec: CodecLiteral = "h264",
        audio: bool = False,
        timeout: float = 15.0,
    ) -> PS5StreamReader:
        """Autentica com PIN, inicia STREAM e devolve o leitor de frames (vídeo + áudio opcional)."""
        if not isinstance(max_duration_sec, int) or isinstance(max_duration_sec, bool):
            raise ValueError("max_duration_sec deve ser um inteiro")
        if not (1 <= max_duration_sec <= PS5_STREAM_MAX_SEC):
            raise ValueError(
                f"max_duration_sec deve estar entre 1 e {PS5_STREAM_MAX_SEC}, "
                f"recebido {max_duration_sec}"
            )
        norm_res, norm_codec = self._validate_res_codec(resolution, codec)
        cmd = f"STREAM {max_duration_sec}"
        if norm_res != "1080p" or norm_codec != "h264" or audio:
            cmd = f"{cmd} {norm_res} {norm_codec} {1 if audio else 0}"
        return await self._open_framed_stream(
            cmd,
            max_duration_sec=max_duration_sec,
            timeout=timeout,
        )

    async def open_burst(
        self,
        duration_ms: int = PS5_BURST_DEFAULT_MS,
        max_frames: int = PS5_BURST_DEFAULT_FRAMES,
        *,
        resolution: ResolutionLiteral = "1080p",
        codec: CodecLiteral = "h264",
        audio: bool = False,
        timeout: float = 15.0,
    ) -> PS5StreamReader:
        """Autentica com PIN, inicia BURST e devolve o leitor de frames (vídeo + áudio opcional)."""
        if not isinstance(duration_ms, int) or isinstance(duration_ms, bool):
            raise ValueError("duration_ms deve ser um inteiro")
        if not (PS5_BURST_MIN_MS <= duration_ms <= PS5_BURST_MAX_MS):
            raise ValueError(
                f"duration_ms deve estar entre {PS5_BURST_MIN_MS} e {PS5_BURST_MAX_MS}, "
                f"recebido {duration_ms}"
            )
        if not isinstance(max_frames, int) or isinstance(max_frames, bool):
            raise ValueError("max_frames deve ser um inteiro")
        if not (1 <= max_frames <= PS5_BURST_MAX_FRAMES):
            raise ValueError(
                f"max_frames deve estar entre 1 e {PS5_BURST_MAX_FRAMES}, "
                f"recebido {max_frames}"
            )
        norm_res, norm_codec = self._validate_res_codec(resolution, codec)
        cmd = f"BURST {duration_ms} {max_frames}"
        if norm_res != "1080p" or norm_codec != "h264" or audio:
            cmd = f"{cmd} {norm_res} {norm_codec} {1 if audio else 0}"
        return await self._open_framed_stream(
            cmd,
            max_duration_sec=max(1, (duration_ms + 999) // 1000),
            timeout=timeout,
        )

    async def latest(self, timeout: float = 15.0) -> ShotResponse:
        """Autentica com PIN e busca a captura mais recente em /user/av_contents/photo/."""
        return await self._send_binary_command("LATEST", timeout=timeout, require_auth=True)

    async def shutdown(self, timeout: float = 5.0) -> str:
        """Autentica com PIN e encerra o ps5-shotd.elf de forma limpa."""
        line, _ = await self._send_text_command("SHUTDOWN", timeout=timeout, require_auth=True)
        if not line.startswith("OK"):
            raise PS5ProtocolError(f"Unexpected SHUTDOWN response: {line!r}")
        return line

    async def deploy_payload(
        self,
        payload_path: str | Path,
        wait_ready_timeout: float = 10.0,
        poll_interval: float = 0.5,
    ) -> DeployResult:
        """Envia ps5-shotd.elf para o elfldr (:9021) e confirma o boot via PING."""
        path = Path(payload_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Payload não encontrado: {path}")

        elf_bytes = path.read_bytes()
        if not elf_bytes:
            raise ValueError(f"Payload vazio: {path}")
        if elf_bytes[:4] != b"\x7fELF":
            raise ValueError(f"{path} não é um arquivo ELF válido.")

        _, writer = await self._connect(self.elfldr_port, timeout=self.connect_timeout)
        try:
            writer.write(elf_bytes)
            await asyncio.wait_for(writer.drain(), timeout=30.0)
            if writer.can_write_eof():
                writer.write_eof()
        except asyncio.TimeoutError as exc:
            raise PS5ConnectionError(
                f"Tempo esgotado enviando payload para {self.host}:{self.elfldr_port}"
            ) from exc
        except OSError as exc:
            raise PS5ConnectionError(
                f"Falha ao enviar payload para {self.host}:{self.elfldr_port}: {exc}"
            ) from exc
        finally:
            await self._close_writer(writer)

        deadline = time.monotonic() + wait_ready_timeout
        last_err: Exception | None = None
        while True:
            try:
                ping_res = await self.ping(
                    timeout=min(2.0, max(0.5, deadline - time.monotonic()))
                )
                return DeployResult(
                    payload_path=str(path),
                    bytes_sent=len(elf_bytes),
                    host=self.host,
                    elfldr_port=self.elfldr_port,
                    ping=ping_res,
                )
            except PS5Error as exc:
                last_err = exc
                if time.monotonic() >= deadline:
                    raise PS5ConnectionError(
                        f"Payload enviado ({len(elf_bytes)} bytes) para "
                        f"{self.host}:{self.elfldr_port}, mas o ps5-shotd não respondeu "
                        f"ao PING na porta {self.shot_port} em {wait_ready_timeout:.1f}s "
                        f"(último erro: {last_err})"
                    ) from exc
                await asyncio.sleep(poll_interval)
