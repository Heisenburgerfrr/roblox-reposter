"""Standalone verification script for video_processor and render_queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from render_queue import RenderQueue
from video_processor import get_video_info, process_video


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe_raw(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def _create_sample_video(path: Path, *, with_audio: bool = True) -> None:
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=2:size=640x360:rate=30",
    ]
    if with_audio:
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
            ]
        )
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-metadata",
            "title=Source Platform Tag",
            "-metadata",
            "artist=OriginalCreator",
            "-metadata",
            "comment=Downloaded from TikTok",
            str(path),
        ]
    )
    subprocess.run(cmd, check=True, timeout=60)


async def _verify_render_queue() -> None:
    q = RenderQueue(max_concurrent_renders=1)
    order: list[str] = []
    wait_positions: list[tuple[str, int]] = []
    active_counts: list[int] = []
    current_active = 0

    async def worker(name: str, delay: float) -> None:
        nonlocal current_active
        async with q.slot(name, on_wait=lambda pos: wait_positions.append((name, pos))):
            current_active += 1
            active_counts.append(current_active)
            order.append(name)
            await asyncio.sleep(delay)
            current_active -= 1

    await asyncio.gather(
        worker("job-a", 0.08),
        worker("job-b", 0.05),
        worker("job-c", 0.02),
    )

    assert order == ["job-a", "job-b", "job-c"], f"Expected FIFO order, got {order}"
    assert max(active_counts) == 1, f"Expected max concurrency 1, got {max(active_counts)}"
    assert wait_positions == [("job-b", 1), ("job-c", 2)], (
        f"Unexpected wait positions: {wait_positions}"
    )
    assert q.active_jobs == [] and q.waiting_jobs == [], "Queue did not clean up after completion"
    print("PASS: RenderQueue FIFO ordering, concurrency=1, wait positions, cleanup")


async def _verify_video_processor() -> None:
    with tempfile.TemporaryDirectory(prefix="vp_verify_") as tmp:
        tmp_dir = Path(tmp)
        src_av = tmp_dir / "source_av.mp4"
        src_no_audio = tmp_dir / "source_no_audio.mp4"
        out_1 = tmp_dir / "out_1.mp4"
        out_2 = tmp_dir / "out_2.mp4"
        out_no_audio = tmp_dir / "out_no_audio.mp4"

        _create_sample_video(src_av, with_audio=True)
        _create_sample_video(src_no_audio, with_audio=False)

        # 1. Inspect input
        info = get_video_info(src_av)
        assert info is not None
        for key, typ in [
            ("duration", float),
            ("width", int),
            ("height", int),
            ("vcodec", str),
            ("size", int),
        ]:
            assert key in info and isinstance(info[key], typ), f"Bad info[{key}]: {info}"
        assert info["has_audio"] is True
        print(f"PASS: get_video_info() -> {info}")

        # 2. First render (with progress callback, caller-owned input retained)
        progress_seen: list[int] = []
        res1 = await process_video(
            src_av,
            out_1,
            job_id="verify-1",
            preset="balanced",
            ffmpeg_preset="medium",
            on_progress=progress_seen.append,
            update_db=False,
            delete_input=False,
        )
        assert src_av.exists(), "Caller-owned input should NOT be deleted when delete_input=False"
        assert res1.file_path.exists() and res1.file_size > 0
        assert res1.width % 2 == 0 and res1.height % 2 == 0, f"Odd dims: {res1.width}x{res1.height}"
        assert progress_seen, "Expected progress callback to fire at least once"

        # 3. Verify SAR 1:1 & Adobe Premiere metadata & stripped source tags
        probe1 = _probe_raw(out_1)
        vstream1 = next(s for s in probe1["streams"] if s["codec_type"] == "video")
        astream1 = next(s for s in probe1["streams"] if s["codec_type"] == "audio")
        sar = vstream1.get("sample_aspect_ratio")
        assert sar == "1:1", f"Expected SAR 1:1, got {sar}"

        fmt_tags = {k.lower(): v for k, v in (probe1.get("format", {}).get("tags") or {}).items()}
        assert "creation_time" in fmt_tags, f"Missing creation_time: {fmt_tags}"
        assert fmt_tags.get("comment") == "Rendered in Adobe Premiere Pro CC", fmt_tags
        assert "Source Platform Tag" not in json.dumps(fmt_tags), fmt_tags
        assert "OriginalCreator" not in json.dumps(fmt_tags), fmt_tags
        assert "TikTok" not in json.dumps(fmt_tags), fmt_tags
        assert vstream1.get("tags", {}).get("handler_name") == "VideoHandler"
        assert astream1.get("tags", {}).get("handler_name") == "SoundHandler"
        print(
            f"PASS: Render #1 verified ({res1.width}x{res1.height}, SAR={sar}, "
            f"dur={res1.duration:.3f}s, progress={progress_seen})"
        )

        # 4. Second render on same input -> unique SHA-256 hash
        res2 = await process_video(
            src_av,
            out_2,
            job_id="verify-2",
            preset="balanced",
            ffmpeg_preset="medium",
            update_db=False,
            delete_input=False,
        )
        hash1 = _sha256(out_1)
        hash2 = _sha256(out_2)
        assert hash1 != hash2, f"Expected unique hashes, both were {hash1}"
        print(
            f"PASS: Uniqueness verified (hash1={hash1[:12]}..., hash2={hash2[:12]}..., "
            f"dur1={res1.duration:.3f}s, dur2={res2.duration:.3f}s)"
        )

        # 5. Video without audio stream + exact 1080x1920 9:16 vertical crop
        no_audio_info = get_video_info(src_no_audio)
        assert no_audio_info is not None and no_audio_info["has_audio"] is False
        res_na = await process_video(
            src_no_audio,
            out_no_audio,
            job_id="verify-no-audio",
            preset="subtle",
            ffmpeg_preset="superfast",
            vertical_9_16=True,
            update_db=False,
            delete_input=False,
        )
        assert res_na.file_path.exists() and res_na.file_size > 0
        assert res_na.width == 1080 and res_na.height == 1920, (
            f"Expected exact 1080x1920, got {res_na.width}x{res_na.height}"
        )
        print(
            f"PASS: No-audio + exact 9:16 vertical verified "
            f"({res_na.width}x{res_na.height}, dur={res_na.duration:.3f}s)"
        )

        # 6. Fast stream-copy (-c copy) remux path on already-compatible 1080x1920 H.264 clip
        out_copy = tmp_dir / "out_copy.mp4"
        res_copy = await process_video(
            out_no_audio,
            out_copy,
            job_id="verify-stream-copy",
            stream_copy="auto",
            vertical_9_16=True,
            update_db=False,
            delete_input=True,
        )
        assert not out_no_audio.exists(), "Expected delete_input=True to remove temp input"
        assert res_copy.file_path.exists() and res_copy.width == 1080 and res_copy.height == 1920
        probe_copy = _probe_raw(out_copy)
        copy_tags = {k.lower(): v for k, v in (probe_copy.get("format", {}).get("tags") or {}).items()}
        assert copy_tags.get("comment") == "Rendered in Adobe Premiere Pro CC", copy_tags
        print(
            f"PASS: Stream-copy auto remux + delete_input verified "
            f"({res_copy.width}x{res_copy.height}, size={res_copy.file_size})"
        )


async def main() -> None:
    await _verify_render_queue()
    await _verify_video_processor()
    print("\nALL VERIFICATION CHECKS PASSED.")


if __name__ == "__main__":
    asyncio.run(main())
