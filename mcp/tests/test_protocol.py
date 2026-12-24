# SPDX-License-Identifier: GPL-3.0-only
"""Testes de protocolo TCP (com PIN, bloqueio de 5 erros e ShotHeader) e ferramentas MCP."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from mcp.types import ImageContent, TextContent
from PIL import Image

from ps5_screenshot_mcp.client import (
    SHOT_HEADER_STRUCT,
    SHOT_MAGIC,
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
    ps5_deploy_payload,
    ps5_get_latest_screenshot,
    ps5_screenshot_status,
    ps5_take_screenshot,
)


def _sample_image_bytes(width: int, height: int, fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (width, height), color=(15, 160, 240))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _image_mime(block: ImageContent) -> str:
    return str(block.model_dump(by_alias=True)["mimeType"])


@dataclass
class MockPS5State:
    version: str = "0.1.0"
    fw_info: str = "fw=13.60(0x13600007)"
    pin: str = "617333"
    bad_pins: int = 0
    locked: bool = False
    probe_details: str = (
        "fw=13.60(0x13600007) backend=avcap2 photo_ok=1 ready=1 "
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


@pytest.fixture
async def mock_ps5():
    server = MockPS5Server()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def configured_env(mock_ps5: MockPS5Server, monkeypatch: pytest.MonkeyPatch) -> MockPS5Server:
    monkeypatch.setenv("PS5_HOST", "127.0.0.1")
    monkeypatch.setenv("PS5_SHOT_PIN", mock_ps5.state.pin)
    monkeypatch.setenv("PS5_SHOT_PORT", str(mock_ps5.shot_port))
    monkeypatch.setenv("PS5_ELFLDR_PORT", str(mock_ps5.elfldr_port))
    return mock_ps5


async def test_client_ping_probe_without_pin_and_shutdown_with_pin(mock_ps5: MockPS5Server) -> None:
    open_client = PS5ShotClient("127.0.0.1", mock_ps5.shot_port, mock_ps5.elfldr_port)

    ping = await open_client.ping()
    assert ping.version == "0.1.0"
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
    tool_names = {t.name for t in tools}
    assert {
        "ps5_take_screenshot",
        "ps5_get_latest_screenshot",
        "ps5_screenshot_status",
        "ps5_deploy_payload",
    }.issubset(tool_names)

    result = await mcp.call_tool("ps5_take_screenshot", {"max_width": 640})
    blocks = result.content if hasattr(result, "content") else result
    assert any(isinstance(b, ImageContent) and _image_mime(b) == "image/jpeg" for b in blocks)
    assert any(isinstance(b, TextContent) and "640x360" in b.text for b in blocks)
