# SPDX-License-Identifier: GPL-3.0-only
"""Testes de protocolo TCP (com PIN, bloqueio de 5 erros e ShotHeader) e ferramentas MCP."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import av
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from PIL import Image

from ps5_screenshot_mcp.client import (
    SHOT_HEADER_STRUCT,
    SHOT_MAGIC,
    STREAM_FLAG_AUDIO,
    STREAM_FLAG_IDR,
    STREAM_FRAME_HEADER_STRUCT,
    PS5AuthError,
    PS5CaptureError,
    PS5NotFoundError,
    PS5ProtocolError,
    PS5RateLimitError,
    PS5ShotClient,
    PS5TimeoutError,
    ShotFormat,
    ShotStatus,
)
from ps5_screenshot_mcp.server import (
    mcp,
    ps5_cancel_recording,
    ps5_deploy_payload,
    ps5_get_latest_screenshot,
    ps5_inspect_clip_range,
    ps5_record_clip,
    ps5_recording_status,
    ps5_screenshot_status,
    ps5_start_recording,
    ps5_stop_recording,
    ps5_take_burst,
    ps5_take_screenshot,
    recording_manager,
)
from ps5_screenshot_mcp.video_proc import probe_video


def _sample_image_bytes(width: int, height: int, fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (width, height), color=(15, 160, 240))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


_CACHED_H264_FRAMES: list[tuple[bool, bytes]] | None = None


def _sample_h264_stream_frames() -> list[tuple[bool, bytes]]:
    """Gera (em cache) um pequeno GOP H.264 Annex-B sintético para o mock STREAM."""
    global _CACHED_H264_FRAMES
    if _CACHED_H264_FRAMES is not None:
        return _CACHED_H264_FRAMES

    colors = [(220, 40, 40), (40, 200, 60), (40, 80, 220), (230, 210, 40)]
    enc = av.CodecContext.create("libx264", "w")
    enc.width = 320
    enc.height = 180
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "1"}
    enc.open()

    frames: list[tuple[bool, bytes]] = []
    for idx, color in enumerate(colors):
        vf = av.VideoFrame.from_image(Image.new("RGB", (320, 180), color=color))
        vf.pts = idx
        for pkt in enc.encode(vf):
            frames.append((True, bytes(pkt)))
    for pkt in enc.encode(None):
        frames.append((True, bytes(pkt)))
    _CACHED_H264_FRAMES = frames
    return frames


def _image_mime(block: ImageContent) -> str:
    return str(block.model_dump(by_alias=True)["mimeType"])


@dataclass
class MockPS5State:
    version: str = "0.3.0"
    fw_info: str = "fw=13.60(0x13600007)"
    pin: str = "617333"
    bad_pins: int = 0
    locked: bool = False
    probe_details: str = (
        "fw=13.60(0x13600007) backend=avcap2 fw_profile=fw_1340_plus record_size=0x2e8 "
        "mode_off=0x2a8 quiet=0 photo_ok=1 ready=1 "
        "mod_ipmi=0x21 mod_avcap=0x22 mod_ra=0x23 ra_offs=0xdb0,0xee0,0x10b0,0x11f0"
    )
    capture_status: int = ShotStatus.OK
    latest_status: int = ShotStatus.OK
    capture_format: ShotFormat = ShotFormat.PNG
    capture_filename: str = "avcap2_1080p.png"
    capture_bytes: bytes = field(default_factory=lambda: _sample_image_bytes(1920, 1080, "PNG"))
    latest_format: ShotFormat = ShotFormat.JPG
    latest_filename: str = "PPSA99042_20261223_230437.jpg"
    latest_bytes: bytes = field(default_factory=lambda: _sample_image_bytes(1600, 900, "JPEG"))
    bad_magic: bool = False
    capture_delay_s: float = 0.0
    stream_status: int = ShotStatus.OK
    stream_frame_interval_s: float = 0.04
    stream_watchdog_override_s: float | None = None
    stream_stop_received: bool = False
    stream_eos_sent: bool = False
    stream_frames_sent: int = 0
    commands_received: list[str] = field(default_factory=list)
    elfldr_received: bytes = b""
    shutdown_called: bool = False


class MockPS5Server:
    """Mock assíncrono de ps5-shotd.elf (:9095 com AUTH/PIN) e elfldr (:9021)."""

    def __init__(self, state: MockPS5State | None = None) -> None:
        self.state = state or MockPS5State()
        self._shot_server: asyncio.Server | None = None
        self._elfldr_server: asyncio.Server | None = None
        self.shot_port: int = 0
        self.elfldr_port: int = 0

    async def start(self) -> None:
        self._shot_server = await asyncio.start_server(self._handle_shot, "127.0.0.1", 0)
        self._elfldr_server = await asyncio.start_server(self._handle_elfldr, "127.0.0.1", 0)
        assert self._shot_server.sockets and self._elfldr_server.sockets
        self.shot_port = self._shot_server.sockets[0].getsockname()[1]
        self.elfldr_port = self._elfldr_server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for srv in (self._shot_server, self._elfldr_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()

    async def _handle_elfldr(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.state.elfldr_received = await reader.read()
        writer.close()
        await writer.wait_closed()

    def _pack_shot(self, status: int, fmt: ShotFormat, filename: str, data: bytes) -> bytes:
        magic = 0xDEADBEEF if self.state.bad_magic else SHOT_MAGIC
        if status != ShotStatus.OK:
            return SHOT_HEADER_STRUCT.pack(magic, status, 0, 0, 0)
        fname_bytes = filename.encode("utf-8")
        header = SHOT_HEADER_STRUCT.pack(magic, status, int(fmt), len(fname_bytes), len(data))
        return header + fname_bytes + data

    async def _handle_shot(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        authed = False
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                cmd = raw.decode("utf-8").strip()
                self.state.commands_received.append(cmd)

                if cmd == "PING":
                    writer.write(f"OK {self.state.version} {self.state.fw_info}\n".encode("utf-8"))
                    await writer.drain()
                elif cmd == "PROBE":
                    writer.write(f"OK {self.state.probe_details}\n".encode("utf-8"))
                    await writer.drain()
                elif cmd.startswith("AUTH"):
                    pin_arg = cmd[4:].strip()
                    if self.state.locked:
                        writer.write(b"ERR 429 LOCKED\n")
                        await writer.drain()
                        break
                    if pin_arg == self.state.pin:
                        self.state.bad_pins = 0
                        authed = True
                        writer.write(b"OK AUTH\n")
                        await writer.drain()
                    else:
                        if pin_arg:
                            self.state.bad_pins += 1
                            if self.state.bad_pins >= 5:
                                self.state.locked = True
                                writer.write(b"ERR 429 LOCKED\n")
                                await writer.drain()
                                break
                        writer.write(b"ERR 401 BAD_PIN\n")
                        await writer.drain()
                        break
                elif cmd.startswith("CAPTURE"):
                    if not authed:
                        st = ShotStatus.RATE_LIMIT if self.state.locked else ShotStatus.AUTH
                        writer.write(self._pack_shot(st, ShotFormat.UNKNOWN, "", b""))
                        await writer.drain()
                        break
                    if self.state.capture_delay_s > 0:
                        await asyncio.sleep(self.state.capture_delay_s)
                    writer.write(
                        self._pack_shot(
                            self.state.capture_status,
                            self.state.capture_format,
                            self.state.capture_filename,
                            self.state.capture_bytes,
                        )
                    )
                    await writer.drain()
                    break
                elif cmd.startswith("STREAM"):
                    if not authed:
                        st = ShotStatus.RATE_LIMIT if self.state.locked else ShotStatus.AUTH
                        writer.write(self._pack_shot(st, ShotFormat.UNKNOWN, "", b""))
                        await writer.drain()
                        break
                    parts = cmd[6:].strip().split()
                    max_sec = 30
                    with_audio = False
                    if len(parts) >= 1:
                        if not parts[0].isdigit():
                            writer.write(
                                self._pack_shot(
                                    ShotStatus.INVALID_ARG, ShotFormat.UNKNOWN, "", b""
                                )
                            )
                            await writer.drain()
                            break
                        max_sec = int(parts[0])
                        if not (1 <= max_sec <= 120):
                            writer.write(
                                self._pack_shot(
                                    ShotStatus.INVALID_ARG, ShotFormat.UNKNOWN, "", b""
                                )
                            )
                            await writer.drain()
                            break
                    if len(parts) >= 4:
                        with_audio = parts[3] == "1"
                    if self.state.stream_status != ShotStatus.OK:
                        writer.write(
                            self._pack_shot(
                                self.state.stream_status, ShotFormat.UNKNOWN, "", b""
                            )
                        )
                        await writer.drain()
                        break
                    await self._serve_stream(reader, writer, max_sec, with_audio=with_audio)
                    break
                elif cmd.startswith("BURST"):
                    if not authed:
                        st = ShotStatus.RATE_LIMIT if self.state.locked else ShotStatus.AUTH
                        writer.write(self._pack_shot(st, ShotFormat.UNKNOWN, "", b""))
                        await writer.drain()
                        break
                    parts = cmd[5:].strip().split()
                    dur_ms = 1500
                    with_audio = False
                    if len(parts) > 5:
                        writer.write(
                            self._pack_shot(ShotStatus.INVALID_ARG, ShotFormat.UNKNOWN, "", b"")
                        )
                        await writer.drain()
                        break
                    if len(parts) >= 1:
                        if not parts[0].isdigit() or not (200 <= int(parts[0]) <= 5000):
                            writer.write(
                                self._pack_shot(
                                    ShotStatus.INVALID_ARG, ShotFormat.UNKNOWN, "", b""
                                )
                            )
                            await writer.drain()
                            break
                        dur_ms = int(parts[0])
                    if len(parts) >= 2:
                        if not parts[1].isdigit() or not (1 <= int(parts[1]) <= 30):
                            writer.write(
                                self._pack_shot(
                                    ShotStatus.INVALID_ARG, ShotFormat.UNKNOWN, "", b""
                                )
                            )
                            await writer.drain()
                            break
                    if len(parts) >= 5:
                        with_audio = parts[4] == "1"
                    if self.state.stream_status != ShotStatus.OK:
                        writer.write(
                            self._pack_shot(
                                self.state.stream_status, ShotFormat.UNKNOWN, "", b""
                            )
                        )
                        await writer.drain()
                        break
                    await self._serve_stream(
                        reader,
                        writer,
                        max_sec=max(1, (dur_ms + 999) // 1000),
                        filename="avcap2_burst.h264",
                        duration_s_override=dur_ms / 1000.0,
                        with_audio=with_audio,
                    )
                    break
                elif cmd == "LATEST":
                    if not authed:
                        st = ShotStatus.RATE_LIMIT if self.state.locked else ShotStatus.AUTH
                        writer.write(self._pack_shot(st, ShotFormat.UNKNOWN, "", b""))
                        await writer.drain()
                        break
                    writer.write(
                        self._pack_shot(
                            self.state.latest_status,
                            self.state.latest_format,
                            self.state.latest_filename,
                            self.state.latest_bytes,
                        )
                    )
                    await writer.drain()
                    break
                elif cmd == "SHUTDOWN":
                    if not authed:
                        writer.write(b"ERR 401 AUTH_REQUIRED\n")
                        await writer.drain()
                        break
                    self.state.shutdown_called = True
                    writer.write(b"OK BYE\n")
                    await writer.drain()
                    break
                else:
                    writer.write(b"ERR UNKNOWN_CMD\n")
                    await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _serve_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        max_sec: int,
        *,
        filename: str = "avcap2_stream.h264",
        duration_s_override: float | None = None,
        with_audio: bool = False,
    ) -> None:
        magic = 0xDEADBEEF if self.state.bad_magic else SHOT_MAGIC
        fname = filename.encode("utf-8")
        writer.write(
            SHOT_HEADER_STRUCT.pack(magic, ShotStatus.OK, int(ShotFormat.H264), len(fname), 0)
            + fname
        )
        await writer.drain()

        samples = _sample_h264_stream_frames()
        # 1024 stereo float32 silence frames = 8192 bytes (Avcap2 encoder=0 packet size)
        pcm_packet = b"\x00" * 8192
        watchdog_s = (
            self.state.stream_watchdog_override_s
            if self.state.stream_watchdog_override_s is not None
            else (duration_s_override if duration_s_override is not None else float(max_sec))
        )
        t0 = time.monotonic()
        idx = 0

        stop_event = asyncio.Event()
        eof_event = asyncio.Event()

        async def _watch_stop() -> None:
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        eof_event.set()
                        return
                    if line.decode("utf-8", errors="replace").strip() == "STOP":
                        self.state.stream_stop_received = True
                        stop_event.set()
                        return
            except Exception:
                eof_event.set()

        watcher = asyncio.create_task(_watch_stop())
        try:
            while not stop_event.is_set() and not eof_event.is_set():
                elapsed = time.monotonic() - t0
                if elapsed >= watchdog_s:
                    break

                is_idr, frame_bytes = samples[idx % len(samples)]
                pts_us = int(elapsed * 1_000_000)
                flags = STREAM_FLAG_IDR if (idx == 0 or is_idr) else 0
                writer.write(
                    STREAM_FRAME_HEADER_STRUCT.pack(pts_us, flags, len(frame_bytes))
                    + frame_bytes
                )
                if with_audio:
                    writer.write(
                        STREAM_FRAME_HEADER_STRUCT.pack(pts_us, STREAM_FLAG_AUDIO, len(pcm_packet))
                        + pcm_packet
                    )
                await writer.drain()
                self.state.stream_frames_sent += 1
                idx += 1

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.state.stream_frame_interval_s)
                except asyncio.TimeoutError:
                    pass

            if not eof_event.is_set():
                end_us = int((time.monotonic() - t0) * 1_000_000)
                writer.write(STREAM_FRAME_HEADER_STRUCT.pack(end_us, 0, 0))
                await writer.drain()
                self.state.stream_eos_sent = True
        except (OSError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass


@pytest.fixture
async def mock_ps5():
    server = MockPS5Server()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
async def configured_env(
    mock_ps5: MockPS5Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PS5_HOST", "127.0.0.1")
    monkeypatch.setenv("PS5_SHOT_PIN", mock_ps5.state.pin)
    monkeypatch.setenv("PS5_SHOT_PORT", str(mock_ps5.shot_port))
    monkeypatch.setenv("PS5_ELFLDR_PORT", str(mock_ps5.elfldr_port))
    monkeypatch.setenv("PS5_CLIPS_DIR", str(tmp_path / "clips"))
    try:
        yield mock_ps5
    finally:
        await recording_manager.shutdown()


async def test_client_ping_probe_without_pin_and_shutdown_with_pin(mock_ps5: MockPS5Server) -> None:
    open_client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port)

    ping = await open_client.ping()
    assert ping.version == "0.3.0"
    assert ping.fw_info == "fw=13.60(0x13600007)"

    probe = await open_client.probe()
    assert "backend=avcap2" in probe.details

    with pytest.raises(PS5AuthError):
        await open_client.shutdown()

    authed = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")
    bye = await authed.shutdown()
    assert bye == "OK BYE"
    assert mock_ps5.state.shutdown_called is True


async def test_client_pin_rejection_and_rate_limit(mock_ps5: MockPS5Server) -> None:
    bad_client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="000000")
    for _ in range(4):
        with pytest.raises(PS5AuthError):
            await bad_client.latest()
    # 5th consecutive wrong PIN locks out
    with pytest.raises(PS5RateLimitError):
        await bad_client.latest()
    # Even the right PIN is rejected while locked
    good_client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")
    with pytest.raises(PS5RateLimitError):
        await good_client.latest()


async def test_client_capture_and_latest_binary_framing(mock_ps5: MockPS5Server) -> None:
    client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")

    cap = await client.capture(cleanup=True, timeout_ms=4000)
    assert cap.status == ShotStatus.OK
    assert cap.format == ShotFormat.PNG
    assert cap.filename == mock_ps5.state.capture_filename
    assert cap.data == mock_ps5.state.capture_bytes
    assert "AUTH 617333" in mock_ps5.state.commands_received
    assert "CAPTURE 1 4000" in mock_ps5.state.commands_received

    latest = await client.latest()
    assert latest.status == ShotStatus.OK
    assert latest.format == ShotFormat.JPG
    assert latest.filename == mock_ps5.state.latest_filename
    assert latest.data == mock_ps5.state.latest_bytes


async def test_client_error_statuses_and_bad_magic(mock_ps5: MockPS5Server) -> None:
    client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")

    mock_ps5.state.capture_status = ShotStatus.TIMEOUT
    with pytest.raises(PS5TimeoutError) as exc_to:
        await client.capture(cleanup=False, timeout_ms=500)
    assert exc_to.value.status == ShotStatus.TIMEOUT

    mock_ps5.state.capture_status = 0x81950008
    with pytest.raises(PS5CaptureError, match="0x81950008") as exc_sce:
        await client.capture()
    assert exc_sce.value.status == 0x81950008

    mock_ps5.state.latest_status = ShotStatus.NOT_FOUND
    with pytest.raises(PS5NotFoundError):
        await client.latest()

    mock_ps5.state.capture_status = ShotStatus.OK
    mock_ps5.state.bad_magic = True
    with pytest.raises(PS5ProtocolError, match="Invalid ShotHeader magic"):
        await client.capture()


async def test_client_socket_timeout(mock_ps5: MockPS5Server) -> None:
    mock_ps5.state.capture_delay_s = 0.6
    client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")
    with pytest.raises(PS5TimeoutError):
        await client._send_binary_command("CAPTURE 1 100", timeout=0.15, require_auth=True)


async def test_mcp_tool_take_screenshot_and_save_local(
    configured_env: MockPS5Server, tmp_path: Path
) -> None:
    save_file = tmp_path / "shots" / "out.jpg"
    blocks = await ps5_take_screenshot(
        cleanup=False,
        max_width=960,
        output_format="jpeg",
        quality=85,
        timeout_ms=3000,
        save_local_path=str(save_file),
    )

    assert len(blocks) == 2
    img_block, text_block = blocks
    assert isinstance(img_block, ImageContent)
    assert isinstance(text_block, TextContent)
    assert _image_mime(img_block) == "image/jpeg"

    raw_out = base64.b64decode(img_block.data)
    with Image.open(io.BytesIO(raw_out)) as im:
        assert im.format == "JPEG"
        assert im.size == (960, 540)

    assert save_file.is_file()
    assert save_file.read_bytes() == raw_out
    meta = json.loads(text_block.text)
    assert meta["output_resolution"] == "960x540"
    assert meta["saved_local_path"] == str(save_file.resolve())


async def test_mcp_tool_get_latest_screenshot(configured_env: MockPS5Server) -> None:
    blocks = await ps5_get_latest_screenshot(max_width=800, output_format="png")
    img_block, text_block = blocks
    assert isinstance(img_block, ImageContent)
    assert isinstance(text_block, TextContent)
    assert _image_mime(img_block) == "image/png"
    meta = json.loads(text_block.text)
    assert meta["output_resolution"] == "800x450"


async def test_mcp_tool_status_with_and_without_probe(configured_env: MockPS5Server) -> None:
    res_no_probe = json.loads(await ps5_screenshot_status(run_probe=False))
    assert res_no_probe["status"] == "online"
    assert "probe" not in res_no_probe

    res_with_probe = json.loads(await ps5_screenshot_status(run_probe=True))
    assert "backend=avcap2" in res_with_probe["probe"]


async def test_mcp_tool_deploy_payload(
    configured_env: MockPS5Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_elf = tmp_path / "ps5-shotd.elf"
    elf_content = b"\x7fELF" + b"\x02\x01\x01\x09" + b"\x90" * 128
    fake_elf.write_bytes(elf_content)

    monkeypatch.setenv("PS5_PAYLOAD_PATH", str(fake_elf))
    result = json.loads(await ps5_deploy_payload())
    assert result["status"] == "deployed"
    assert result["bytes_sent"] == len(elf_content)
    assert configured_env.state.elfldr_received == elf_content


async def test_fastmcp_registered_tools_dispatch(configured_env: MockPS5Server) -> None:
    tools = await mcp.list_tools()
    tool_by_name = {t.name: t for t in tools}
    assert {
        "ps5_take_screenshot",
        "ps5_get_latest_screenshot",
        "ps5_take_burst",
        "ps5_screenshot_status",
        "ps5_deploy_payload",
        "ps5_start_recording",
        "ps5_stop_recording",
        "ps5_cancel_recording",
        "ps5_recording_status",
        "ps5_record_clip",
        "ps5_inspect_clip_range",
    }.issubset(tool_by_name.keys())

    # Context injection não deve aparecer como parâmetro público do schema JSON
    record_clip_schema = tool_by_name["ps5_record_clip"].model_dump(by_alias=True)["inputSchema"]
    record_clip_props = record_clip_schema.get("properties", {})
    assert "ctx" not in record_clip_props

    result = await mcp.call_tool("ps5_take_screenshot", {"max_width": 640})
    blocks = result.content if hasattr(result, "content") else result
    assert any(isinstance(b, ImageContent) and _image_mime(b) == "image/jpeg" for b in blocks)
    assert any(isinstance(b, TextContent) and "640x360" in b.text for b in blocks)


async def test_client_open_stream_and_request_stop(mock_ps5: MockPS5Server) -> None:
    client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port, pin="617333")
    async with await client.open_stream(max_duration_sec=10) as stream:
        assert stream.filename == "avcap2_stream.h264"
        assert stream.format == ShotFormat.H264
        f0 = await stream.read_frame(timeout=5.0)
        f1 = await stream.read_frame(timeout=5.0)
        assert f0 is not None and f0.is_idr and len(f0.data) > 0
        assert f1 is not None and f1.pts_us >= f0.pts_us
        await stream.request_stop(drain=True, timeout=5.0)

    assert "STREAM 10" in mock_ps5.state.commands_received
    assert mock_ps5.state.stream_stop_received is True
    assert mock_ps5.state.stream_eos_sent is True


async def test_recording_start_status_stop_grid_and_frames(
    configured_env: MockPS5Server, tmp_path: Path
) -> None:
    # 1. Start -> Status -> Stop (grid + save_local_path)
    started = json.loads(await ps5_start_recording(max_duration_sec=15, label="boss_fight"))
    assert started["status"] == "recording"
    assert started["max_duration_sec"] == 15
    rec_id = started["recording_id"]

    await asyncio.sleep(0.25)

    st = json.loads(await ps5_recording_status())
    assert st["state"] == "recording"
    assert st["recording_id"] == rec_id
    assert st["frames_received"] >= 2

    # Screenshot e segundo start devem falhar enquanto gravação está ativa
    with pytest.raises(ToolError, match="gravação ativa"):
        await ps5_take_screenshot()
    with pytest.raises(ToolError, match="gravação em andamento"):
        await ps5_start_recording()

    saved_mp4 = tmp_path / "exported" / "clip.mp4"
    blocks = await ps5_stop_recording(
        return_mode="grid",
        max_frames=4,
        max_width=640,
        save_local_path=str(saved_mp4),
    )
    img_blocks = [b for b in blocks if isinstance(b, ImageContent)]
    txt_blocks = [b for b in blocks if isinstance(b, TextContent)]
    assert len(img_blocks) == 1
    assert len(txt_blocks) == 1
    meta = json.loads(txt_blocks[0].text)
    assert meta["return_mode"] == "grid"
    assert meta["finished_by_watchdog"] is False
    assert meta["saved_local_path"] == str(saved_mp4.resolve())
    assert Path(meta["video_path"]).is_file()
    assert saved_mp4.is_file()
    assert probe_video(saved_mp4).frame_count >= 2
    assert configured_env.state.stream_stop_received is True

    # Status volta para idle
    assert json.loads(await ps5_recording_status())["state"] == "idle"

    # 2. Start -> Stop (frames)
    await ps5_start_recording(max_duration_sec=10)
    await asyncio.sleep(0.25)
    blocks_frames = await ps5_stop_recording(
        return_mode="frames", max_frames=3, max_width=320
    )
    img_frames = [b for b in blocks_frames if isinstance(b, ImageContent)]
    assert 1 <= len(img_frames) <= 3

    # 3. Start -> Stop (none)
    await ps5_start_recording(max_duration_sec=10)
    await asyncio.sleep(0.2)
    blocks_none = await ps5_stop_recording(return_mode="none")
    assert all(isinstance(b, TextContent) for b in blocks_none)
    meta_none = json.loads(blocks_none[0].text)
    assert Path(meta_none["video_path"]).is_file()


async def test_recording_cancel_cleans_up_temp_files(
    configured_env: MockPS5Server, tmp_path: Path
) -> None:
    await ps5_start_recording(max_duration_sec=20, label="cancel_me")
    await asyncio.sleep(0.18)

    cancelled = json.loads(await ps5_cancel_recording())
    assert cancelled["status"] == "cancelled"
    assert configured_env.state.stream_stop_received is True
    assert json.loads(await ps5_recording_status())["state"] == "idle"

    clips_dir = tmp_path / "clips"
    assert list(clips_dir.glob("*")) == []


async def test_record_clip_atomic_and_inspect(configured_env: MockPS5Server) -> None:
    blocks = await ps5_record_clip(
        duration_sec=0.35,
        return_mode="frames",
        max_frames=4,
        max_width=320,
    )
    img_blocks = [b for b in blocks if isinstance(b, ImageContent)]
    txt_blocks = [b for b in blocks if isinstance(b, TextContent)]
    assert len(img_blocks) >= 1
    meta = json.loads(txt_blocks[0].text)
    assert Path(meta["video_path"]).is_file()
    assert json.loads(await ps5_recording_status())["state"] == "idle"

    # Inspecionar o clipe recém-gravado localmente via ps5_inspect_clip_range
    inspected = await ps5_inspect_clip_range(
        video_path=meta["video_path"],
        start_sec=0.0,
        end_sec=max(0.1, meta["duration_sec"]),
        max_frames=2,
        return_mode="grid",
    )
    assert any(isinstance(b, ImageContent) for b in inspected)


async def test_recording_finished_by_watchdog(configured_env: MockPS5Server) -> None:
    configured_env.state.stream_watchdog_override_s = 0.22

    await ps5_start_recording(max_duration_sec=10, label="watchdog")
    # Aguarda o watchdog do mock enviar EOS e o recorder finalizar o MP4
    for _ in range(40):
        st = json.loads(await ps5_recording_status())
        if st["state"] == "finished_by_watchdog":
            break
        await asyncio.sleep(0.05)

    st = json.loads(await ps5_recording_status())
    assert st["state"] == "finished_by_watchdog"
    assert "video_path" in st
    assert Path(st["video_path"]).is_file()
    assert configured_env.state.stream_eos_sent is True

    # ps5_stop_recording coleta o clipe finalizado pelo watchdog e libera para idle
    blocks = await ps5_stop_recording(return_mode="grid", max_frames=3)
    meta = json.loads([b for b in blocks if isinstance(b, TextContent)][0].text)
    assert meta["finished_by_watchdog"] is True
    assert json.loads(await ps5_recording_status())["state"] == "idle"


async def test_screenshot_and_latest_with_crop(configured_env: MockPS5Server) -> None:
    blocks = await ps5_take_screenshot(
        max_width=1280,
        output_format="png",
        crop={"x": 100, "y": 50, "w": 320, "h": 180},
    )
    img_block, txt_block = blocks
    assert isinstance(img_block, ImageContent)
    assert isinstance(txt_block, TextContent)
    meta = json.loads(txt_block.text)
    assert meta["original_resolution"] == "1920x1080"
    assert meta["output_resolution"] == "320x180"
    assert meta["crop"] == {"x": 100, "y": 50, "w": 320, "h": 180}

    latest_blocks = await ps5_get_latest_screenshot(
        max_width=1280,
        output_format="png",
        crop={"x": 0, "y": 0, "w": 400, "h": 200},
    )
    latest_meta = json.loads(latest_blocks[1].text)
    assert latest_meta["output_resolution"] == "400x200"
    assert latest_meta["crop"] == {"x": 0, "y": 0, "w": 400, "h": 200}

    with pytest.raises(ToolError, match="excede os limites"):
        await ps5_take_screenshot(crop={"x": 1800, "y": 0, "w": 300, "h": 100})


async def test_take_burst_grid_frames_crop_and_recording_guard(
    configured_env: MockPS5Server, tmp_path: Path
) -> None:
    # 1. Burst em modo grid salvando a imagem JPEG localmente + crop
    grid_file = tmp_path / "burst_grid.jpg"
    blocks = await ps5_take_burst(
        duration_ms=250,
        max_frames=4,
        return_mode="grid",
        max_width=640,
        crop={"x": 10, "y": 10, "w": 200, "h": 120},
        save_local_path=str(grid_file),
    )
    img_blocks = [b for b in blocks if isinstance(b, ImageContent)]
    txt_blocks = [b for b in blocks if isinstance(b, TextContent)]
    assert len(img_blocks) == 1
    assert len(txt_blocks) == 1
    meta = json.loads(txt_blocks[0].text)
    assert meta["return_mode"] == "grid"
    assert meta["requested_duration_ms"] == 250
    assert meta["crop"] == {"x": 10, "y": 10, "w": 200, "h": 120}
    assert meta["saved_local_path"] == str(grid_file.resolve())
    assert grid_file.is_file()
    assert Path(meta["video_path"]).is_file()
    assert "BURST 250 4" in configured_env.state.commands_received
    assert configured_env.state.stream_eos_sent is True

    # 2. Burst em modo frames salvando o MP4
    mp4_file = tmp_path / "burst.mp4"
    blocks_f = await ps5_take_burst(
        duration_ms=250,
        max_frames=3,
        return_mode="frames",
        max_width=320,
        save_local_path=str(mp4_file),
    )
    assert any(isinstance(b, ImageContent) for b in blocks_f)
    assert mp4_file.is_file()
    assert probe_video(mp4_file).frame_count >= 1

    # 3. Bloqueado enquanto há gravação assíncrona ativa
    await ps5_start_recording(max_duration_sec=10)
    try:
        with pytest.raises(ToolError, match="gravação ativa"):
            await ps5_take_burst(duration_ms=250)
    finally:
        await ps5_cancel_recording()


async def test_resolution_switching_and_audio_muxing(configured_env: MockPS5Server) -> None:
    # 1. Screenshot com resolução explícita envia CAPTURE estendido
    await ps5_take_screenshot(resolution="4k", codec="h264")
    assert "CAPTURE 1 5000 4k h264" in configured_env.state.commands_received

    # 2. Gravação com resolução 720p + áudio gera MP4 com trilha de áudio AAC
    started = json.loads(
        await ps5_start_recording(
            max_duration_sec=10,
            resolution="720p",
            codec="h264",
            audio=True,
        )
    )
    assert started["resolution"] == "720p"
    assert started["audio"] is True
    await asyncio.sleep(0.25)

    blocks = await ps5_stop_recording(return_mode="grid", max_frames=2)
    meta = json.loads([b for b in blocks if isinstance(b, TextContent)][0].text)
    assert meta["has_audio"] is True
    assert meta["audio_packets_received"] >= 1
    assert "STREAM 10 720p h264 1" in configured_env.state.commands_received
    assert probe_video(meta["video_path"]).has_audio is True

    # 3. Burst com áudio gera MP4 com trilha de áudio
    burst_blocks = await ps5_take_burst(
        duration_ms=250,
        max_frames=2,
        resolution="1440p",
        codec="h264",
        audio=True,
    )
    burst_meta = json.loads([b for b in burst_blocks if isinstance(b, TextContent)][0].text)
    assert burst_meta["has_audio"] is True
    assert "BURST 250 2 1440p h264 1" in configured_env.state.commands_received


async def test_multi_console_optional_and_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv_a = MockPS5Server(MockPS5State(fw_info="fw=4.03(0x04030000)", pin="111111"))
    srv_b = MockPS5Server(MockPS5State(fw_info="fw=13.60(0x13600007)", pin="222222"))
    await srv_a.start()
    await srv_b.start()
    try:
        # 1. Modo clássico (multi-console DESATIVADO): target explícito deve falhar
        monkeypatch.delenv("PS5_TARGETS", raising=False)
        monkeypatch.delenv("PS5_TARGETS_FILE", raising=False)
        monkeypatch.delenv("PS5_DEFAULT_TARGET", raising=False)
        monkeypatch.setenv("PS5_HOST", "127.0.0.1")
        monkeypatch.setenv("PS5_SHOT_PIN", "111111")
        monkeypatch.setenv("PS5_SHOT_PORT", str(srv_a.shot_port))
        monkeypatch.setenv("PS5_CLIPS_DIR", str(tmp_path / "clips_classic"))

        classic_status = json.loads(await ps5_screenshot_status())
        assert classic_status["firmware"] == "fw=4.03(0x04030000)"
        assert "target" not in classic_status
        assert "available_targets" not in classic_status

        with pytest.raises(ToolError, match="Modo multi-console não está ativado"):
            await ps5_screenshot_status(target="ps5-403")

        # 2. Modo multi-console ATIVADO via PS5_TARGETS_FILE
        targets_file = tmp_path / "targets.json"
        targets_file.write_text(
            json.dumps(
                {
                    "default": "ps5-1360",
                    "targets": {
                        "ps5-403": {
                            "host": "127.0.0.1",
                            "pin": "111111",
                            "shot_port": srv_a.shot_port,
                            "elfldr_port": srv_a.elfldr_port,
                        },
                        "ps5-1360": {
                            "host": "127.0.0.1",
                            "pin": "222222",
                            "shot_port": srv_b.shot_port,
                            "elfldr_port": srv_b.elfldr_port,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.delenv("PS5_HOST", raising=False)
        monkeypatch.delenv("PS5_SHOT_PIN", raising=False)
        monkeypatch.setenv("PS5_TARGETS_FILE", str(targets_file))
        monkeypatch.setenv("PS5_CLIPS_DIR", str(tmp_path / "clips_multi"))

        # Sem target usa o padrão configurado ("ps5-1360")
        st_default = json.loads(await ps5_screenshot_status())
        assert st_default["target"] == "ps5-1360"
        assert st_default["firmware"] == "fw=13.60(0x13600007)"
        assert st_default["available_targets"] == ["ps5-1360", "ps5-403"]

        # Com target explícito consulta o outro console
        st_403 = json.loads(await ps5_screenshot_status(target="ps5-403"))
        assert st_403["target"] == "ps5-403"
        assert st_403["firmware"] == "fw=4.03(0x04030000)"

        # Gravar no ps5-403 NÃO bloqueia screenshot no ps5-1360
        await ps5_start_recording(max_duration_sec=10, target="ps5-403")
        try:
            blocks = await ps5_take_screenshot(target="ps5-1360")
            meta = json.loads(blocks[1].text)
            assert meta["target"] == "ps5-1360"

            with pytest.raises(ToolError, match="gravação ativa"):
                await ps5_take_screenshot(target="ps5-403")
        finally:
            await ps5_cancel_recording(target="ps5-403")
    finally:
        await recording_manager.shutdown()
        await srv_a.stop()
        await srv_b.stop()
