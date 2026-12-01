#!/usr/bin/env python3
"""Generate a pre-recorded, high-quality Chinese news bulletin as a real MP3 file.

Run by GitHub Actions; never claims audio exists unless its MP3 passes validation.
"""
import asyncio
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import edge_tts

ROOT = Path(__file__).resolve().parent
EPISODES_PATH = ROOT / "episodes.json"
AUDIO_DIR = ROOT / "audio"
AUDIO_DIR.mkdir(exist_ok=True)
VOICE = os.environ.get("RADIO_VOICE", "zh-CN-YunyangNeural")
RATE = os.environ.get("RADIO_RATE", "-5%")
PITCH = os.environ.get("RADIO_PITCH", "-2Hz")

def spoken_text(raw: str) -> str:
    """Avoid the '2026 sounds like 2226' fault in news scripts."""
    raw = str(raw).replace("〇", "零").replace("○", "零")
    digits = "零一二三四五六七八九"
    def year(y): return "".join(digits[int(n)] for n in y)
    def two(n):
        n = int(n)
        if n < 10: return digits[n]
        if n < 20: return "十" + (digits[n % 10] if n % 10 else "")
        if n < 100: return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")
        return str(n)
    raw = re.sub(r"\b((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})\b",
                 lambda m: f"{year(m[1])}年{two(m[2])}月{two(m[3])}日", raw)
    raw = re.sub(r"\b((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
                 lambda m: f"{year(m[1])}年{two(m[2])}月{two(m[3])}日", raw)
    raw = re.sub(r"\b((?:19|20)\d{2})\s*年", lambda m: year(m[1]) + "年", raw)
    raw = re.sub(r"\b((?:19|20)\d{2})\b", lambda m: year(m[1]), raw)
    return raw

def make_script(ep):
    sections = [spoken_text(ep["intro"].strip())]
    for i, entry in enumerate(ep["articles"], start=1):
        sections.append(f"下面是第{num_chinese(i)}条消息。{spoken_text(entry['title'])}。")
        sections.append(spoken_text(entry["body"].strip()))
    sections.append(spoken_text(ep["outro"].strip()))
    return "\n".join(sections)

def num_chinese(n):
    return "零一二三四五六七八九十"[n] if n <= 10 else str(n)

def probe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nokey=1:noprint_wrappers=1", str(path)], text=True
    )
    return float(out.strip())

async def generate_one(ep):
    ident = ep["id"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ident):
        raise ValueError(f"Invalid episode id {ident}")
    target = AUDIO_DIR / f"{ident}.mp3"
    if target.exists() and target.stat().st_size >= 25000:
        print("Already generated:", target, "bytes", target.stat().st_size)
    else:
        script = make_script(ep)
        print(f"Generating {ident}: {len(script)} characters, voice {VOICE}")
        fd, tempname = tempfile.mkstemp(suffix=".mp3", dir=AUDIO_DIR)
        os.close(fd)
        raw = Path(tempname)
        normalized = target.with_name(f"{ident}.partial.mp3")
        try:
            communicator = edge_tts.Communicate(script, VOICE, rate=RATE, pitch=PITCH)
            await asyncio.wait_for(communicator.save(str(raw)), timeout=360)
            if raw.stat().st_size < 25000:
                raise RuntimeError("Synthesized file is empty or too small")
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", str(raw), "-af", "loudnorm=I=-18:TP=-1.5:LRA=11",
                 "-codec:a", "libmp3lame", "-b:a", "80k", str(normalized)],
                check=True, timeout=240
            )
            duration = probe_duration(normalized)
            if duration < 40 or normalized.stat().st_size < 30000:
                raise RuntimeError(f"Audio validation failed: {duration} seconds")
            normalized.replace(target)
            print("SUCCESS:", target, "duration", round(duration), "bytes", target.stat().st_size)
        finally:
            raw.unlink(missing_ok=True)
            normalized.unlink(missing_ok=True)
    duration = probe_duration(target)
    ep["audioUrl"] = f"./audio/{ident}.mp3"
    ep["audioDurationSeconds"] = round(duration)
    ep["audioVoice"] = VOICE
    ep["audioGeneratedAt"] = datetime.now(timezone.utc).isoformat()
    return True

async def main():
    data = json.loads(EPISODES_PATH.read_text(encoding="utf-8"))
    pending = [ep for ep in data.get("episodes", []) if ep.get("articles")
               and (not ep.get("audioUrl") or not (ROOT / ep["audioUrl"]).exists())]
    if not pending:
        print("No new bulletins to synthesize")
        return
    # Daily new episode first; limit to two per run to avoid resource abuse.
    count = 0
    for ep in pending[:2]:
        await generate_one(ep)
        count += 1
    if count:
        EPISODES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        print("Updated episodes.json for", count, "new MP3(s)")

if __name__ == "__main__":
    asyncio.run(main())
