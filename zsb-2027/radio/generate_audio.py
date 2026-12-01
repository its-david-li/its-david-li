#!/usr/bin/env python3
"""Produce a paced Mandarin podcast from the episode's edited broadcast text.

The public webpage plays a real, verified audio asset. No browser TTS is used.
"""
import asyncio
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import edge_tts
import imageio_ffmpeg
from mutagen.mp3 import MP3

ROOT = Path(__file__).resolve().parent
EPISODES_PATH = ROOT / "episodes.json"
AUDIO_DIR = ROOT / "audio"
AUDIO_DIR.mkdir(exist_ok=True)

# A warmer, conversational broadcaster voice instead of the original flat
# zh-CN-YunyangNeural delivery. Do not use pitch distortion.
VOICE = os.environ.get("RADIO_VOICE", "zh-CN-XiaoxiaoNeural")
RATE = os.environ.get("RADIO_RATE", "+0%")
PITCH = os.environ.get("RADIO_PITCH", "+0Hz")
ENGINE_VERSION = "spoken-news-v2-segmented-480ms"

def spoken_text(raw: str) -> str:
    raw = str(raw).replace("〇", "零").replace("○", "零")
    digits = "零一二三四五六七八九"
    def year(y):
        return "".join(digits[int(n)] for n in y)
    def number(n):
        n = int(n)
        if n < 10:
            return digits[n]
        if n < 20:
            return "十" + (digits[n % 10] if n % 10 else "")
        if n < 100:
            return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")
        return str(n)
    raw = re.sub(
        r"\b((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})\b",
        lambda m: f"{year(m[1])}年{number(m[2])}月{number(m[3])}日",
        raw,
    )
    raw = re.sub(
        r"\b((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
        lambda m: f"{year(m[1])}年{number(m[2])}月{number(m[3])}日",
        raw,
    )
    raw = re.sub(r"\b((?:19|20)\d{2})\s*年", lambda m: year(m[1]) + "年", raw)
    raw = re.sub(r"\b((?:19|20)\d{2})\b", lambda m: year(m[1]), raw)
    return raw

def voice_blocks(ep: dict) -> list[str]:
    """Real broadcast phrases, not robotic 'item 1, item 2' announcements."""
    blocks = [spoken_text(ep["intro"].strip())]
    for i, item in enumerate(ep["articles"]):
        lead = item.get("audioLead")
        if lead is None:
            lead = "下面关注另一条消息。" if i else "首先来看今天的消息。"
        body = item.get("narration") or item["body"]
        blocks.append(spoken_text(lead.strip() + " " + body.strip()))
    blocks.append(spoken_text(ep["outro"].strip()))
    return blocks

def build_hash(blocks: list[str]) -> str:
    obj = {"engine": ENGINE_VERSION, "voice": VOICE, "rate": RATE,
           "pitch": PITCH, "blocks": blocks}
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

def audio_duration(path: Path) -> float:
    return float(MP3(str(path)).info.length)

def run_ffmpeg(args: list[str]) -> None:
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel",
           "error", "-nostdin", "-y"] + args
    subprocess.run(cmd, check=True, timeout=180)

async def generate_one(ep: dict, blocks: list[str], fingerprint: str) -> None:
    ident = ep["id"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ident):
        raise ValueError(f"Bad episode ID: {ident}")
    target = AUDIO_DIR / f"{ident}.mp3"
    print(f"Generate natural news {ident}: {len(blocks)} segments, {VOICE}, {RATE}")
    with tempfile.TemporaryDirectory(prefix="radio-", dir=AUDIO_DIR) as dirname:
        folder = Path(dirname)
        pieces = []
        for i, part in enumerate(blocks):
            raw = folder / f"speech-{i:02d}.mp3"
            tts = edge_tts.Communicate(part, VOICE, rate=RATE, pitch=PITCH)
            await asyncio.wait_for(tts.save(str(raw)), timeout=180)
            if not raw.exists() or raw.stat().st_size < 2000:
                raise RuntimeError(f"Voice synthesis failed on segment {i+1}")
            if audio_duration(raw) < 1:
                raise RuntimeError(f"Unexpectedly short segment {i+1}")
            pieces.append(raw)

        # Natural paragraph pauses without SSML hacks, synthesized separately
        # so each news item begins with a fresh prosodic contour.
        pauses = {}
        for name, delay in (("short", 0.42), ("long", 0.60)):
            pause = folder / f"pause-{name}.mp3"
            run_ffmpeg(["-f", "lavfi", "-i",
                        "anullsrc=r=24000:cl=mono", "-t", str(delay),
                        "-c:a", "libmp3lame", "-b:a", "80k", str(pause)])
            pauses[name] = pause

        tracks = []
        for i, part in enumerate(pieces):
            tracks.append(part)
            if i != len(pieces)-1:
                tracks.append(pauses["short" if i == 0 else "long"])
        concat_file = folder / "tracks.txt"
        concat_file.write_text(
            "".join(f"file '{piece.resolve()}'\n" for piece in tracks),
            encoding="utf-8",
        )
        output = folder / "finished.mp3"
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat_file),
                    "-af", "loudnorm=I=-18:TP=-1.8:LRA=10",
                    "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame",
                    "-b:a", "96k", str(output)])
        seconds = audio_duration(output)
        if seconds < 50 or output.stat().st_size < 50000:
            raise RuntimeError("Final MP3 did not pass validation")
        output.replace(target)
    ep["audioUrl"] = f"./audio/{ident}.mp3"
    ep["audioDurationSeconds"] = round(seconds)
    ep["audioVoice"] = VOICE
    ep["audioScriptHash"] = fingerprint
    ep["audioProductionVersion"] = ENGINE_VERSION
    ep["audioGeneratedAt"] = datetime.now(timezone.utc).isoformat()
    print(f"PUBLISHED_READY {ident}: {seconds:.1f} seconds, {target.stat().st_size} bytes")

async def main():
    data = json.loads(EPISODES_PATH.read_text(encoding="utf-8"))
    needed = []
    for ep in data.get("episodes", []):
        if not ep.get("articles"):
            continue
        blocks = voice_blocks(ep)
        fingerprint = build_hash(blocks)
        file_path = AUDIO_DIR / f"{ep['id']}.mp3"
        if (not file_path.exists() or ep.get("audioScriptHash") != fingerprint
                or not ep.get("audioUrl")):
            needed.append((ep, blocks, fingerprint))
    if not needed:
        print("All episodes have verified, current voice output.")
        return
    for ep, blocks, fingerprint in needed[:2]:
        await generate_one(ep, blocks, fingerprint)
    EPISODES_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Updated audio metadata for", min(2, len(needed)), "episode(s)")

if __name__ == "__main__":
    asyncio.run(main())
