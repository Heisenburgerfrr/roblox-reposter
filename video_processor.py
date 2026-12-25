"""Studio-grade async FFmpeg video processor with randomized anti-fingerprint chains."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import random
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from render_queue import QueueWaitCallback, RenderQueue, default_render_queue

logger = logging.getLogger(__name__)

VALID_PRESETS = ("subtle", "balanced", "aggressive")
DEFAULT_FILTER_PRESET = os.getenv("VIDEO_FILTER_PRESET", "balanced").strip().lower() or "balanced"
DEFAULT_FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "slow").strip() or "slow"
DEFAULT_TIMEOUT_SEC = int(os.getenv("FFMPEG_TIMEOUT", "300"))

ProgressCallback = Callable[[int], Any | Awaitable[Any]]


@dataclass(frozen=True)
class RenderParams:
    """Randomized per-render parameters so every output has a unique fingerprint."""

    speed_factor: float
    contrast_shift: float
    brightness_shift: float
    saturation_shift: float
    gamma_shift: float
    crop_factor: float


@dataclass(frozen=True)
class RenderResult:
    """Structured result returned after validating the rendered output."""

    job_id: int | str
    file_path: Path
    file_size: int
    duration: float
    width: int
    height: int

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["file_path"] = str(self.file_path)
        return data


def generate_render_params() -> RenderParams:
    """Generate fresh randomized filter values for a single render."""
    return RenderParams(
        speed_factor=round(random.uniform(1.006, 1.014), 4),
        contrast_shift=round(random.uniform(1.01, 1.02), 3),
        brightness_shift=round(random.uniform(0.003, 0.008), 3),
        saturation_shift=round(random.uniform(1.01, 1.025), 3),
        gamma_shift=round(random.uniform(1.005, 1.015), 3),
        crop_factor=round(random.uniform(1.012, 1.020), 4),
    )


def get_video_info(video_path: str | Path) -> dict[str, Any] | None:
    """
    Inspect a video file with ``ffprobe``.

    Returns a dict with ``duration`` (float), ``width`` (int), ``height`` (int),
    ``vcodec`` (str), ``size`` (int), and ``has_audio`` (bool) — or ``None`` if
    inspection fails.
    """
    path = Path(video_path)
    if not path.exists():
        logger.error("ffprobe target does not exist: %s", path)
        return None

    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        logger.error("ffprobe execution failed for %s: %s", path, exc)
        return None

    if proc.returncode != 0:
        logger.error(
            "ffprobe exited with code %d for %s: %s",
            proc.returncode,
            path,
            (proc.stderr or "").strip()[:300],
        )
        return None

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse ffprobe JSON for %s: %s", path, exc)
        return None

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        logger.error("No video stream found in %s", path)
        return None

    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    raw_duration = fmt.get("duration") or video_stream.get("duration") or 0.0
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError):
        duration = 0.0

    try:
        width = int(video_stream.get("width") or 0)
    except (TypeError, ValueError):
        width = 0

    try:
        height = int(video_stream.get("height") or 0)
    except (TypeError, ValueError):
        height = 0

    vcodec = str(video_stream.get("codec_name") or "")

    raw_size = fmt.get("size")
    try:
        size = int(raw_size) if raw_size is not None else path.stat().st_size
    except (TypeError, ValueError, OSError):
        size = 0

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "vcodec": vcodec,
        "size": size,
        "has_audio": has_audio,
    }


def build_video_filter(
    params: RenderParams,
    preset: str = "balanced",
    *,
    vertical_9_16: bool = False,
) -> str:
    """Build the FFmpeg ``-vf`` filter chain for the chosen preset."""
    preset_key = preset.strip().lower()
    if preset_key not in VALID_PRESETS:
        raise ValueError(f"Unsupported filter preset '{preset}'. Choose from {VALID_PRESETS}.")

    filters: list[str] = []
    if vertical_9_16:
        filters.append(
            "scale=1080:1920:force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black"
        )

    # Micro-zoom + even crop for hardware/H.264 compatibility
    filters.append(
        f"scale=trunc(iw*{params.crop_factor:.4f}/2)*2:"
        f"trunc(ih*{params.crop_factor:.4f}/2)*2,"
        f"crop=trunc(iw/2)*2:trunc(ih/2)*2"
    )

    if preset_key == "subtle":
        filters.append("noise=alls=0.6:allf=t+u")
        filters.append(
            f"eq=contrast={params.contrast_shift:.3f}"
            f":brightness={params.brightness_shift:.3f}"
            f":saturation={params.saturation_shift:.3f}"
        )
        filters.append(f"setpts=PTS/{params.speed_factor:.4f}")
    elif preset_key == "balanced":
        filters.append("noise=alls=0.8:allf=t+u")
        filters.append(
            f"eq=contrast={params.contrast_shift:.3f}"
            f":brightness={params.brightness_shift:.3f}"
            f":saturation={params.saturation_shift:.3f}"
            f":gamma={params.gamma_shift:.3f}"
        )
        filters.append(f"setpts=PTS/{params.speed_factor:.4f}")
    else:  # aggressive
        filters.append("noise=alls=1.2:allf=t+u")
        filters.append(
            f"eq=contrast={params.contrast_shift:.3f}"
            f":brightness={params.brightness_shift:.3f}"
            f":saturation={params.saturation_shift:.3f}"
            f":gamma={params.gamma_shift:.3f}"
        )
        filters.append("unsharp=3:3:0.2:3:3:0.0")
        filters.append(f"setpts=PTS/{params.speed_factor:.4f}")

    # Enforce 1:1 square pixels for Instagram/social platforms
    filters.append("setsar=1")
    return ",".join(filters)


def build_audio_filter(params: RenderParams, preset: str = "balanced") -> str:
    """Build the FFmpeg ``-af`` filter chain for the chosen preset."""
    preset_key = preset.strip().lower()
    if preset_key not in VALID_PRESETS:
        raise ValueError(f"Unsupported filter preset '{preset}'. Choose from {VALID_PRESETS}.")

    if preset_key == "subtle":
        filters = [
            f"atempo={params.speed_factor:.4f}",
            "equalizer=f=1000:t=q:w=1:g=0.3",
        ]
    elif preset_key == "balanced":
        filters = [
            f"atempo={params.speed_factor:.4f}",
            "equalizer=f=100:t=q:w=1:g=0.25",
            "equalizer=f=2000:t=q:w=1:g=0.3",
            "volume=1.008",
        ]
    else:  # aggressive
        filters = [
            f"atempo={params.speed_factor:.4f}",
            "equalizer=f=80:t=q:w=1:g=0.3",
            "equalizer=f=1200:t=q:w=1:g=0.4",
            "equalizer=f=8000:t=q:w=1:g=0.2",
            "volume=1.01",
        ]

    return ",".join(filters)


def build_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    params: RenderParams,
    *,
    has_audio: bool,
    preset: str = DEFAULT_FILTER_PRESET,
    ffmpeg_preset: str = DEFAULT_FFMPEG_PRESET,
    vertical_9_16: bool = False,
) -> list[str]:
    """Assemble the complete studio-grade FFmpeg command line."""
    vf = build_video_filter(params, preset=preset, vertical_9_16=vertical_9_16)
    creation_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    cmd: list[str] = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-threads",
        "0",
        "-i",
        str(input_path),
        "-vf",
        vf,
    ]

    if has_audio:
        af = build_audio_filter(params, preset=preset)
        cmd.extend(["-af", af])

    # Video encoding & color space
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            ffmpeg_preset,
            "-crf",
            "17",
            "-profile:v",
            "high",
            "-level",
            "4.2",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-color_range",
            "tv",
        ]
    )

    # Audio encoding (only when source has an audio stream)
    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "320k", "-ar", "48000"])
    else:
        cmd.append("-an")

    # Strip source metadata & inject fresh Adobe Premiere Pro metadata
    cmd.extend(
        [
            "-map_metadata",
            "-1",
            "-metadata",
            f"creation_time={creation_time}",
            "-metadata",
            "title=",
            "-metadata",
            "artist=",
            "-metadata",
            "album=",
            "-metadata",
            "encoder=Adobe Premiere Pro 2024 (Windows)",
            "-metadata",
            "software=Adobe Premiere Pro CC 24.2.1 (Windows)",
            "-metadata",
            "encoded_by=Adobe Media Encoder CC 2024",
            "-metadata",
            "comment=Rendered in Adobe Premiere Pro CC",
            "-metadata:s:v:0",
            "handler_name=VideoHandler",
        ]
    )
    if has_audio:
        cmd.extend(["-metadata:s:a:0", "handler_name=SoundHandler"])

    cmd.extend(
        [
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            str(output_path),
        ]
    )
    return cmd


async def _invoke_progress_callback(callback: ProgressCallback | None, percent: int) -> None:
    if callback is None:
        return
    try:
        result = callback(percent)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.debug("Progress callback failed (%d%%): %s", percent, exc)


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except Exception as exc:
        logger.warning("Failed to remove file %s: %s", path, exc)


def _update_job_status(job_id: int | str, status: str, error_message: str | None = None) -> None:
    """Best-effort update of the SQLite job store when ``job_id`` is an integer."""
    try:
        numeric_id = int(job_id)
    except (TypeError, ValueError):
        return
    try:
        from db import update_job

        update_job(numeric_id, status=status, error_message=error_message)
    except Exception as exc:
        logger.debug("Skipped DB update for job %s: %s", job_id, exc)


async def process_video(
    input_path: str | Path,
    output_path: str | Path,
    *,
    job_id: int | str = "standalone",
    preset: str = DEFAULT_FILTER_PRESET,
    ffmpeg_preset: str = DEFAULT_FFMPEG_PRESET,
    vertical_9_16: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    on_progress: ProgressCallback | None = None,
    update_db: bool = True,
    delete_input: bool = False,
) -> RenderResult:
    """
    Re-render ``input_path`` into a unique, social-media-ready MP4 at ``output_path``.

    - Inspects source via ``ffprobe`` (handles missing audio streams gracefully).
    - Applies randomized anti-fingerprint video/audio filters matching ``preset``.
    - Strips source metadata and injects clean Adobe Premiere Pro metadata.
    - Streams live progress (0-99%) from ``-progress pipe:1`` without blocking.
    - Reads stdout and stderr concurrently to prevent pipe deadlocks.
    - Kills FFmpeg and cleans partial output on timeout or non-zero exit code.
    - Validates output with ``ffprobe`` before returning ``RenderResult``.
    """
    src = Path(input_path)
    dst = Path(output_path)

    if not src.exists():
        raise FileNotFoundError(f"Input video not found: {src}")

    src_info = await asyncio.to_thread(get_video_info, src)
    if not src_info:
        raise RuntimeError(f"ffprobe failed to inspect input video: {src}")

    src_duration = float(src_info["duration"])
    has_audio = bool(src_info.get("has_audio", False))

    dst.parent.mkdir(parents=True, exist_ok=True)
    params = generate_render_params()
    cmd = build_ffmpeg_command(
        src,
        dst,
        params,
        has_audio=has_audio,
        preset=preset,
        ffmpeg_preset=ffmpeg_preset,
        vertical_9_16=vertical_9_16,
    )

    logger.info(
        "Job %s: rendering %s -> %s (preset=%s, x264=%s, 9:16=%s, audio=%s, speed=%.4f, crop=%.4f)",
        job_id,
        src.name,
        dst.name,
        preset,
        ffmpeg_preset,
        vertical_9_16,
        has_audio,
        params.speed_factor,
        params.crop_factor,
    )

    if update_db:
        _update_job_status(job_id, "processing")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    last_percent = -1
    stderr_chunks: list[bytes] = []

    async def _read_stdout() -> None:
        nonlocal last_percent
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text.startswith("out_time_us=") and src_duration > 0:
                val_str = text.split("=", 1)[1].strip()
                if val_str.isdigit():
                    out_us = int(val_str)
                    expected_us = src_duration * 1_000_000.0 / params.speed_factor
                    pct = int(min(99, max(0, (out_us / max(expected_us, 1.0)) * 100.0)))
                    if pct != last_percent:
                        last_percent = pct
                        await _invoke_progress_callback(on_progress, pct)

    async def _read_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    try:
        await asyncio.wait_for(
            asyncio.gather(_read_stdout(), _read_stderr(), proc.wait()),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.error("Job %s: FFmpeg timed out after %ds; killing process", job_id, timeout)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        _safe_unlink(dst)
        err = f"FFmpeg timed out after {timeout}s"
        if update_db:
            _update_job_status(job_id, "failed", error_message=err)
        raise TimeoutError(err)
    except asyncio.CancelledError:
        logger.warning("Job %s: FFmpeg cancelled; killing process", job_id)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        _safe_unlink(dst)
        raise

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        _safe_unlink(dst)
        snippet = stderr_text[-500:] if stderr_text else "no stderr output"
        err = f"FFmpeg failed (exit {proc.returncode}): {snippet}"
        logger.error("Job %s: %s", job_id, err)
        if update_db:
            _update_job_status(job_id, "failed", error_message=err[:500])
        raise RuntimeError(err)

    if not dst.exists() or dst.stat().st_size == 0:
        _safe_unlink(dst)
        err = f"FFmpeg produced missing or empty output file: {dst}"
        if update_db:
            _update_job_status(job_id, "failed", error_message=err)
        raise RuntimeError(err)

    out_info = await asyncio.to_thread(get_video_info, dst)
    if not out_info:
        _safe_unlink(dst)
        err = f"Output failed ffprobe validation: {dst}"
        if update_db:
            _update_job_status(job_id, "failed", error_message=err)
        raise RuntimeError(err)

    if delete_input:
        _safe_unlink(src)

    result = RenderResult(
        job_id=job_id,
        file_path=dst,
        file_size=int(out_info["size"]),
        duration=float(out_info["duration"]),
        width=int(out_info["width"]),
        height=int(out_info["height"]),
    )
    logger.info(
        "Job %s: render complete (%dx%d, %.2fs, %d bytes)",
        job_id,
        result.width,
        result.height,
        result.duration,
        result.file_size,
    )
    return result


async def process_video_queued(
    input_path: str | Path,
    output_path: str | Path,
    *,
    job_id: int | str = "standalone",
    queue: RenderQueue | None = None,
    on_queue_wait: QueueWaitCallback | None = None,
    **kwargs: Any,
) -> RenderResult:
    """Process a video while respecting the FIFO render concurrency queue."""
    active_queue = queue or default_render_queue
    return await active_queue.run(
        job_id,
        lambda: process_video(input_path, output_path, job_id=job_id, **kwargs),
        on_wait=on_queue_wait,
    )


def process_video_sync(
    input_path: str | Path,
    output_path: str | Path,
    **kwargs: Any,
) -> RenderResult:
    """Synchronous convenience wrapper around ``process_video``."""
    return asyncio.run(process_video(input_path, output_path, **kwargs))
