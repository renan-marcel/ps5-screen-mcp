# SPDX-License-Identifier: GPL-3.0-only
"""Gerenciador de gravação assíncrona de tela do PS5 (sessão por target + remux MP4 via PyAV)."""

from __future__ import annotations

import asyncio
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from .client import (
    CodecLiteral,
    PS5Error,
    PS5ShotClient,
    PS5StreamReader,
    PS5TimeoutError,
    ResolutionLiteral,
    ShotFormat,
    ShotStatus,
)
from .video_proc import VideoInfo, probe_video, remux_video_to_mp4

DEFAULT_TARGET_KEY = "__default__"


class RecordingError(RuntimeError):
    """Erro base de gerenciamento de gravação."""


class RecordingActiveError(RecordingError):
    """Lançado quando uma operação conflita com uma gravação já em andamento."""


class RecordingNotActiveError(RecordingError):
    """Lançado quando não há gravação ativa ou aguardando coleta."""


class RecordingState(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    STOPPING = "stopping"
    FINISHED_BY_WATCHDOG = "finished_by_watchdog"


@dataclass
class RecordingSession:
    recording_id: str
    target_key: str
    target_name: str | None
    label: str | None
    started_at: str
    started_mono: float
    max_duration_sec: int
    resolution: ResolutionLiteral
    codec: CodecLiteral
    with_audio: bool
    raw_video_path: Path
    audio_pcm_path: Path | None
    mp4_path: Path
    stream: PS5StreamReader
    state: RecordingState = RecordingState.RECORDING
    frames_received: int = 0
    audio_packets_received: int = 0
    bytes_received: int = 0
    last_pts_us: int = 0
    frame_timestamps_us: list[int] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    error: Exception | None = None
    finished_mono: float | None = None
    discard_on_finish: bool = False
    stop_requested_by_client: bool = False


@dataclass(frozen=True)
class RecordingResult:
    recording_id: str
    target_name: str | None
    label: str | None
    resolution: ResolutionLiteral
    codec: CodecLiteral
    with_audio: bool
    video_path: str
    saved_local_path: str | None
    frames_received: int
    audio_packets_received: int
    bytes_received: int
    elapsed_sec: float
    finished_by_watchdog: bool
    video_info: VideoInfo


def _sanitize_label(label: str | None) -> str:
    if not label:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", label.strip()).strip("_")
    return cleaned[:32]


def _safe_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _norm_target_key(target: str | None) -> str:
    if target and target.strip():
        return target.strip()
    return DEFAULT_TARGET_KEY


class RecordingManager:
    """Mantém no máximo 1 sessão de gravação ativa por console (padrão único quando sem target)."""

    def __init__(self) -> None:
        self._sessions: dict[str, RecordingSession] = {}
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _get_session(self, target: str | None = None) -> RecordingSession | None:
        return self._sessions.get(_norm_target_key(target))

    def has_active_recording(self, target: str | None = None) -> bool:
        sess = self._get_session(target)
        return (
            sess is not None
            and sess.state in (RecordingState.RECORDING, RecordingState.STOPPING)
        )

    def active_recording_id(self, target: str | None = None) -> str | None:
        sess = self._get_session(target)
        return sess.recording_id if sess is not None else None

    async def start(
        self,
        client: PS5ShotClient,
        clips_dir: Path,
        *,
        max_duration_sec: int = 30,
        label: str | None = None,
        resolution: ResolutionLiteral = "1080p",
        codec: CodecLiteral = "h264",
        audio: bool = False,
        target: str | None = None,
    ) -> dict[str, object]:
        """Abre STREAM no PS5 e inicia captura contínua em background."""
        target_key = _norm_target_key(target)
        async with self._get_lock():
            if self.has_active_recording(target):
                existing = self._get_session(target)
                assert existing is not None
                raise RecordingActiveError(
                    f"Já existe uma gravação em andamento (recording_id={existing.recording_id}). "
                    "Use ps5_stop_recording ou ps5_cancel_recording antes de iniciar outra."
                )

            clips_dir.mkdir(parents=True, exist_ok=True)
            now_utc = datetime.now(timezone.utc)
            ts_tag = now_utc.strftime("%Y%m%d_%H%M%S")
            rand_tag = secrets.token_hex(3)
            label_slug = _sanitize_label(label)
            rec_id = f"rec_{ts_tag}_{rand_tag}"
            stem = f"{rec_id}_{label_slug}" if label_slug else rec_id

            stream = await client.open_stream(
                max_duration_sec=max_duration_sec,
                resolution=resolution,
                codec=codec,
                audio=audio,
            )
            eff_codec: CodecLiteral = (
                "hevc" if stream.format == ShotFormat.HEVC or codec == "hevc" else "h264"
            )
            raw_ext = "hevc" if eff_codec == "hevc" else "h264"
            raw_video_path = clips_dir / f"{stem}.{raw_ext}"
            audio_pcm_path = (clips_dir / f"{stem}.pcm") if audio else None
            mp4_path = clips_dir / f"{stem}.mp4"

            sess = RecordingSession(
                recording_id=rec_id,
                target_key=target_key,
                target_name=target,
                label=label,
                started_at=now_utc.isoformat(),
                started_mono=time.monotonic(),
                max_duration_sec=max_duration_sec,
                resolution=resolution,
                codec=eff_codec,
                with_audio=audio,
                raw_video_path=raw_video_path,
                audio_pcm_path=audio_pcm_path,
                mp4_path=mp4_path,
                stream=stream,
                state=RecordingState.RECORDING,
            )
            sess.task = asyncio.create_task(
                self._reader_loop(sess), name=f"ps5-recording-{rec_id}"
            )
            self._sessions[target_key] = sess

            out: dict[str, object] = {
                "recording_id": sess.recording_id,
                "label": sess.label,
                "started_at": sess.started_at,
                "max_duration_sec": sess.max_duration_sec,
                "resolution": sess.resolution,
                "codec": sess.codec,
                "audio": sess.with_audio,
                "status": "recording",
            }
            if target is not None:
                out["target"] = target
            return out

    async def _reader_loop(self, sess: RecordingSession) -> None:
        frame_timeout = max(10.0, float(sess.max_duration_sec) + 10.0)
        afh = None
        try:
            if sess.audio_pcm_path is not None:
                afh = sess.audio_pcm_path.open("wb")
            with sess.raw_video_path.open("wb") as vfh:
                while True:
                    frame = await sess.stream.read_frame(timeout=frame_timeout)
                    if frame is None:
                        break
                    sess.bytes_received += len(frame.data)
                    if frame.is_audio:
                        if afh is not None:
                            afh.write(frame.data)
                            sess.audio_packets_received += 1
                    else:
                        vfh.write(frame.data)
                        sess.frames_received += 1
                        sess.last_pts_us = frame.pts_us
                        sess.frame_timestamps_us.append(frame.pts_us)
        except asyncio.CancelledError:
            sess.discard_on_finish = True
            raise
        except Exception as exc:
            sess.error = exc
        finally:
            if afh is not None:
                try:
                    afh.close()
                except OSError:
                    pass
            await sess.stream.close()
            sess.finished_mono = time.monotonic()

            if sess.discard_on_finish:
                _safe_unlink(sess.raw_video_path)
                _safe_unlink(sess.audio_pcm_path)
                _safe_unlink(sess.mp4_path)
            elif sess.frames_received > 0:
                try:
                    await asyncio.to_thread(
                        remux_video_to_mp4,
                        sess.raw_video_path,
                        list(sess.frame_timestamps_us),
                        sess.mp4_path,
                        codec=sess.codec,
                        audio_pcm_path=(
                            sess.audio_pcm_path if sess.audio_packets_received > 0 else None
                        ),
                    )
                except Exception as remux_exc:
                    if sess.error is None:
                        sess.error = remux_exc
                finally:
                    _safe_unlink(sess.raw_video_path)
                    _safe_unlink(sess.audio_pcm_path)
            else:
                _safe_unlink(sess.raw_video_path)
                _safe_unlink(sess.audio_pcm_path)
                if sess.error is None:
                    sess.error = RuntimeError(
                        "Nenhum frame de vídeo foi recebido do PS5 durante a gravação."
                    )

            if not sess.discard_on_finish and not sess.stop_requested_by_client:
                sess.state = RecordingState.FINISHED_BY_WATCHDOG

    async def stop(
        self,
        *,
        save_local_path: str | None = None,
        timeout: float = 15.0,
        target: str | None = None,
    ) -> RecordingResult:
        """Envia STOP ao PS5 (se ainda gravando), finaliza o MP4 e libera a sessão."""
        target_key = _norm_target_key(target)
        async with self._get_lock():
            sess = self._sessions.get(target_key)
            if sess is None or sess.state == RecordingState.IDLE:
                raise RecordingNotActiveError(
                    "Nenhuma gravação ativa ou aguardando coleta."
                )

            finished_by_watchdog = sess.state == RecordingState.FINISHED_BY_WATCHDOG
            if sess.state == RecordingState.RECORDING:
                sess.stop_requested_by_client = True
                sess.state = RecordingState.STOPPING
                await sess.stream.send_stop(timeout=5.0)

            task = sess.task
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=timeout)
                except asyncio.TimeoutError as exc:
                    task.cancel()
                    await sess.stream.close()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    self._sessions.pop(target_key, None)
                    raise PS5TimeoutError(
                        ShotStatus.TIMEOUT,
                        f"Tempo esgotado finalizando gravação {sess.recording_id} ({timeout:.1f}s)",
                    ) from exc

            self._sessions.pop(target_key, None)

            if not sess.mp4_path.is_file():
                if sess.error is not None:
                    if isinstance(sess.error, PS5Error):
                        raise sess.error
                    raise RecordingError(
                        f"Falha durante a gravação: {sess.error}"
                    ) from sess.error
                raise RecordingError("A gravação encerrou sem produzir arquivo MP4.")

            video_info = await asyncio.to_thread(probe_video, sess.mp4_path)

            saved_path_str: str | None = None
            if save_local_path:
                dest = Path(save_local_path).expanduser()
                dest.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.copy2, sess.mp4_path, dest)
                saved_path_str = str(dest.resolve())

            end_mono = sess.finished_mono if sess.finished_mono is not None else time.monotonic()
            elapsed_sec = max(0.0, end_mono - sess.started_mono)

            return RecordingResult(
                recording_id=sess.recording_id,
                target_name=sess.target_name,
                label=sess.label,
                resolution=sess.resolution,
                codec=sess.codec,
                with_audio=sess.with_audio,
                video_path=str(sess.mp4_path.resolve()),
                saved_local_path=saved_path_str,
                frames_received=sess.frames_received,
                audio_packets_received=sess.audio_packets_received,
                bytes_received=sess.bytes_received,
                elapsed_sec=elapsed_sec,
                finished_by_watchdog=finished_by_watchdog,
                video_info=video_info,
            )

    async def cancel(self, *, target: str | None = None) -> dict[str, object]:
        """Cancela a gravação ativa/pendente, envia STOP ao PS5 e apaga arquivos temporários."""
        target_key = _norm_target_key(target)
        async with self._get_lock():
            sess = self._sessions.get(target_key)
            if sess is None or sess.state == RecordingState.IDLE:
                raise RecordingNotActiveError("Nenhuma gravação ativa para cancelar.")

            sess.discard_on_finish = True
            sess.stop_requested_by_client = True
            sess.state = RecordingState.STOPPING

            await sess.stream.send_stop(timeout=3.0)
            task = sess.task
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except asyncio.TimeoutError:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

            await sess.stream.close()
            _safe_unlink(sess.raw_video_path)
            _safe_unlink(sess.audio_pcm_path)
            _safe_unlink(sess.mp4_path)
            self._sessions.pop(target_key, None)

            res: dict[str, object] = {
                "status": "cancelled",
                "recording_id": sess.recording_id,
                "frames_discarded": sess.frames_received,
            }
            if sess.target_name is not None:
                res["target"] = sess.target_name
            return res

    def status(self, *, target: str | None = None) -> dict[str, object]:
        """Retorna estado atual da gravação em tempo real."""
        sess = self._get_session(target)
        if sess is None or sess.state == RecordingState.IDLE:
            out: dict[str, object] = {"state": RecordingState.IDLE.value}
            if target is not None:
                out["target"] = target
            return out

        now = time.monotonic()
        end_ref = (
            sess.finished_mono
            if sess.state == RecordingState.FINISHED_BY_WATCHDOG and sess.finished_mono is not None
            else now
        )
        elapsed_sec = max(0.0, end_ref - sess.started_mono)
        remaining_sec = (
            0.0
            if sess.state == RecordingState.FINISHED_BY_WATCHDOG
            else max(0.0, float(sess.max_duration_sec) - elapsed_sec)
        )

        info: dict[str, object] = {
            "state": sess.state.value,
            "recording_id": sess.recording_id,
            "label": sess.label,
            "started_at": sess.started_at,
            "max_duration_sec": sess.max_duration_sec,
            "resolution": sess.resolution,
            "codec": sess.codec,
            "audio": sess.with_audio,
            "elapsed_sec": round(elapsed_sec, 2),
            "remaining_sec": round(remaining_sec, 2),
            "frames_received": sess.frames_received,
            "audio_packets_received": sess.audio_packets_received,
            "bytes_received": sess.bytes_received,
        }
        if sess.target_name is not None:
            info["target"] = sess.target_name
        if sess.state == RecordingState.FINISHED_BY_WATCHDOG and sess.mp4_path.is_file():
            info["video_path"] = str(sess.mp4_path.resolve())
        if sess.error is not None:
            info["error"] = str(sess.error)
        return info

    async def shutdown(self) -> None:
        """Encerra todas as sessões ativas no shutdown do servidor MCP para liberar os recursos."""
        for key in list(self._sessions.keys()):
            sess = self._sessions.get(key)
            if sess is None:
                continue
            try:
                await self.cancel(target=None if key == DEFAULT_TARGET_KEY else key)
            except Exception:
                self._sessions.pop(key, None)
