# SPDX-License-Identifier: GPL-3.0-only
"""Cliente TCP assíncrono do ps5-shotd (:9095) com autenticação por PIN e deploy (:9021)."""

from __future__ import annotations

import asyncio
import os
import struct
import tempfile
import time
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

SHOT_MAGIC = 0x50533553  # Little-endian "PS5S"
SHOT_HEADER_STRUCT = struct.Struct("<IIIIQ")
SHOT_HEADER_SIZE = SHOT_HEADER_STRUCT.size  # 24 bytes

STREAM_FRAME_HEADER_STRUCT = struct.Struct("<QII")
STREAM_FRAME_HEADER_SIZE = STREAM_FRAME_HEADER_STRUCT.size  # 16 bytes
STREAM_FLAG_IDR = 0x00000001
PS5_STREAM_DEFAULT_SEC = 30
PS5_STREAM_MAX_SEC = 120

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

    @property
    def label(self) -> str:
        return {
            ShotFormat.UNKNOWN: "unknown",
            ShotFormat.PNG: "png",
            ShotFormat.JPG: "jpeg",
            ShotFormat.JXR: "jxr",
            ShotFormat.H264: "h264",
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
    """Configuração carregada das variáveis de ambiente."""

    host: str
    pin: str = ""
    shot_port: int = DEFAULT_SHOT_PORT
    elfldr_port: int = DEFAULT_ELFLDR_PORT
    payload_path: Path | None = None
    clips_dir: Path = Path(tempfile.gettempdir()) / "ps5-screen-mcp-clips"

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
        raw_clips = os.environ.get("PS5_CLIPS_DIR", "").strip()
        clips_dir = (
            Path(raw_clips).expanduser()
            if raw_clips
            else Path(tempfile.gettempdir()) / "ps5-screen-mcp-clips"
        )
        return cls(
            host=host,
            pin=pin,
            shot_port=shot_port,
            elfldr_port=elfldr_port,
            payload_path=payload_path,
            clips_dir=clips_dir,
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
    """Frame H.264 Annex-B recebido em modo STREAM."""

    pts_us: int
    flags: int
    data: bytes

    @property
    def is_idr(self) -> bool:
        return bool(self.flags & STREAM_FLAG_IDR)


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

    async def capture(self, cleanup: bool = True, timeout_ms: int = 5000) -> ShotResponse:
        """Autentica com PIN e captura 1 keyframe H.264 1080p da tela do PS5."""
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be > 0")
        cleanup_flag = 1 if cleanup else 0
        socket_timeout = (timeout_ms / 1000.0) + 10.0
        return await self._send_binary_command(
            f"CAPTURE {cleanup_flag} {int(timeout_ms)}",
            timeout=socket_timeout,
            require_auth=True,
        )

    async def open_stream(
        self,
        max_duration_sec: int = PS5_STREAM_DEFAULT_SEC,
        timeout: float = 15.0,
    ) -> PS5StreamReader:
        """Autentica com PIN, inicia STREAM <max_sec> e devolve o leitor de frames H.264."""
        if not isinstance(max_duration_sec, int) or isinstance(max_duration_sec, bool):
            raise ValueError("max_duration_sec deve ser um inteiro")
        if not (1 <= max_duration_sec <= PS5_STREAM_MAX_SEC):
            raise ValueError(
                f"max_duration_sec deve estar entre 1 e {PS5_STREAM_MAX_SEC}, "
                f"recebido {max_duration_sec}"
            )

        reader, writer = await self._connect(
            self.shot_port, timeout=min(self.connect_timeout, timeout)
        )
        try:
            await self._authenticate(reader, writer, timeout=min(5.0, timeout))
            writer.write(f"STREAM {max_duration_sec}\n".encode("ascii"))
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
                    f"Esperado data_len=0 no cabeçalho STREAM, recebido {data_len}"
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
                    f"Cabeçalho STREAM truncado: {len(exc.partial)} de {exc.expected} bytes"
                ) from exc
            if isinstance(exc, asyncio.TimeoutError):
                raise PS5TimeoutError(
                    ShotStatus.TIMEOUT,
                    f"Tempo esgotado iniciando STREAM ({timeout:.1f}s)",
                ) from exc
            if isinstance(exc, OSError):
                raise PS5ConnectionError(f"Erro de I/O iniciando STREAM: {exc}") from exc
            raise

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
