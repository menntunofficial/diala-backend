"""Audio preparation for Diala AI with ffmpeg (in the image).

16 kHz, leading/trailing silence trimmed, FLAC (lossless, about half the
size of WAV so ~20 min of audio stays inline under 18 MB). Mono recordings
stay mono; dialers that record two channels (telecaller / customer) keep
both channels so speakers can be labelled by channel. The original file in
S3 is never modified.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import dataclass

TRIM = ("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.3,areverse,"
        "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.3,areverse")


@dataclass
class PreparedAudio:
    path: str
    mime: str
    channels: int
    seconds: float
    workdir: str

    def cleanup(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)


async def _run(*args: str) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    return proc.returncode or 0, out, err


async def probe(path: str) -> tuple[int, float]:
    code, out, _ = await _run("ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                              "stream=channels:format=duration", "-of", "json", path)
    if code != 0:
        return 1, 0.0
    data = json.loads(out or b"{}")
    ch = int((data.get("streams") or [{}])[0].get("channels") or 1)
    dur = float((data.get("format") or {}).get("duration") or 0)
    return ch, dur


async def prepare(source_path: str) -> PreparedAudio:
    workdir = tempfile.mkdtemp(prefix="diala-ai-")
    channels, _ = await probe(source_path)
    out_ch = 2 if channels >= 2 else 1
    dst = os.path.join(workdir, "call.flac")
    code, _, err = await _run("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", source_path,
                              "-af", TRIM, "-ac", str(out_ch), "-ar", "16000", "-c:a", "flac", dst)
    if code != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 100:
        # trimming can fail on near-silent files: convert without it
        code, _, err = await _run("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i",
                                  source_path, "-ac", str(out_ch), "-ar", "16000", "-c:a", "flac", dst)
        if code != 0:
            shutil.rmtree(workdir, ignore_errors=True)
            raise RuntimeError("ffmpeg could not decode the recording: " + err.decode(errors="replace")[:200])
    _, secs = await probe(dst)
    return PreparedAudio(path=dst, mime="audio/flac", channels=out_ch, seconds=secs, workdir=workdir)
