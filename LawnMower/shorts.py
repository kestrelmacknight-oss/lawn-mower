"""Captions and vertical versions for kept clips.

  transcribe(video)                    -> list of words with timestamps (local Whisper, GPU if possible)
  write_srt(words, path)               -> subtitle file for the horizontal clip
  make_vertical(src, words, out, cfg)  -> 1080x1920 MP4 with burned-in captions

If `src` is already vertical (from the Vertical Mirror plugin) it is used as-is;
otherwise the centre of the horizontal clip is cropped to 9:16.

  python shorts.py <clip.mp4> [<vertical.mp4>]   process one clip by hand
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

SHORTS_DEFAULTS = {
    "enabled": True,              # make captions + a vertical version when a clip is kept
    "captions_model": "large-v3-turbo",
    "language": "",               # "" = detect; or e.g. "en"
    "burn_captions": True,        # captions drawn onto the vertical video
    "uppercase": True,
    "font": "Arial Black",
    "font_size": 82,
    "highlight_color": "#FFD43B",  # the word being spoken
    "caption_height": 0.70,        # 0 = top, 1 = bottom of the frame
    "max_words": 3,                # per caption line
    "max_chars": 18,
}

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Word:
    start: float
    end: float
    text: str


# --------------------------------------------------------------------------- transcription

_model = None
_model_name = None
_model_lock = threading.Lock()


def _add_cuda_dll_dirs() -> None:
    """faster-whisper's GPU backend needs cuBLAS/cuDNN, installed as pip packages."""
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        try:
            spec = importlib.util.find_spec(pkg)
        except ModuleNotFoundError:
            continue
        for loc in (spec.submodule_search_locations or []) if spec else []:
            b = pathlib.Path(loc, "bin")
            if b.is_dir():
                os.add_dll_directory(str(b))
                os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")


def _load_model(name: str):
    global _model, _model_name
    with _model_lock:
        if _model is None or _model_name != name:  # the model can be changed in Settings
            _model = None
            _add_cuda_dll_dirs()
            from faster_whisper import WhisperModel
            try:
                _model = WhisperModel(name, device="cuda", compute_type="float16")
            except Exception:
                _model = WhisperModel(name, device="cpu", compute_type="int8")
            _model_name = name
        return _model


def read_audio(video: Path):
    import numpy as np
    pcm = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "1",
                          "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True,
                         creationflags=NO_WINDOW).stdout
    return np.frombuffer(pcm, np.float32)


def transcribe(video: Path, cfg: dict) -> list[Word]:
    model = _load_model(cfg["captions_model"])
    audio = read_audio(video)
    if len(audio) == 0:
        return []
    segments, _ = model.transcribe(audio, word_timestamps=True, vad_filter=True,
                                   language=cfg["language"] or None)
    words = []
    for seg in segments:
        for w in seg.words or []:
            t = w.word.strip()
            if t:
                words.append(Word(w.start, w.end, t))
    return words


# --------------------------------------------------------------------------- captions

def chunk_words(words: list[Word], max_words: int, max_chars: int, max_gap: float = 0.6) -> list[list[Word]]:
    chunks, cur = [], []
    for w in words:
        if cur:
            chars = sum(len(x.text) + 1 for x in cur) + len(w.text)
            ends_sentence = cur[-1].text[-1:] in ".?!"
            if len(cur) >= max_words or chars > max_chars or w.start - cur[-1].end > max_gap or ends_sentence:
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def _srt_time(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write_srt(words: list[Word], path: Path) -> None:
    chunks = chunk_words(words, max_words=12, max_chars=42, max_gap=1.0)
    lines = []
    for i, c in enumerate(chunks, 1):
        end = c[-1].end + 0.2
        if i < len(chunks):
            end = min(end, chunks[i][0].start)  # never overlap the next line
        lines += [str(i), f"{_srt_time(c[0].start)} --> {_srt_time(end)}", " ".join(w.text for w in c), ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def _ass_time(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_color(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}&".upper()  # ASS colours are BGR


def _ass_text(s: str) -> str:
    return s.replace("\\", "/").replace("{", "(").replace("}", ")")


def write_ass(words: list[Word], path: Path, cfg: dict, width: int = 1080, height: int = 1920) -> None:
    """Short-form style captions: a few words at a time, the spoken word highlighted."""
    margin_v = int(height * (1 - cfg["caption_height"]))
    hi = _ass_color(cfg["highlight_color"])
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{cfg["font"]},{cfg["font_size"]},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,7,3,2,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    chunks = chunk_words(words, cfg["max_words"], cfg["max_chars"])
    for ci, chunk in enumerate(chunks):
        next_start = chunks[ci + 1][0].start if ci + 1 < len(chunks) else chunk[-1].end + 0.5
        chunk_end = min(chunk[-1].end + 0.25, next_start)
        texts = [_ass_text(w.text.upper() if cfg["uppercase"] else w.text) for w in chunk]
        for i, w in enumerate(chunk):
            start = chunk[0].start if i == 0 else w.start
            end = chunk[i + 1].start if i + 1 < len(chunk) else chunk_end
            if end <= start:
                continue
            line = " ".join(f"{{\\c{hi}}}{t}{{\\c&H00FFFFFF&}}" if j == i else t for j, t in enumerate(texts))
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Caption,,0,0,0,,{line}")
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- video

def video_size(path: Path) -> tuple[int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "json", str(path)], capture_output=True, check=True, creationflags=NO_WINDOW).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                         capture_output=True, check=True, creationflags=NO_WINDOW).stdout
    return float(json.loads(out)["format"]["duration"])


def cut(src: Path, start: float, end: float, out: Path) -> None:
    """Keep src from start to end (seconds), frame-accurate: re-encoded, on the GPU when it can be."""
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
            "-i", str(src.resolve()), "-map", "0:v:0", "-map", "0:a?"]
    tail = ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out.resolve())]
    nvenc = base + ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "18", "-b:v", "0"] + tail
    x264 = base + ["-c:v", "libx264", "-preset", "medium", "-crf", "17"] + tail
    r = subprocess.run(nvenc, capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode != 0:
        r = subprocess.run(x264, capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg couldn't trim the clip: {r.stderr.strip()[-400:]}")


def make_vertical(src: Path, words: list[Word] | None, out: Path, cfg: dict) -> None:
    w, h = video_size(src)
    filters = []
    if w / h > 9 / 16 + 0.01:  # horizontal: crop the centre to 9:16
        filters.append("crop=trunc(ih*9/16/2)*2:ih")
    filters.append("scale=1080:1920:flags=lanczos,setsar=1")
    with tempfile.TemporaryDirectory() as tmp:
        if words and cfg["burn_captions"]:
            write_ass(words, Path(tmp, "captions.ass"), cfg)
            filters.append("subtitles=captions.ass")  # relative path: avoids Windows path escaping
        vf = ",".join(filters)
        base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src.resolve()), "-vf", vf]
        tail = ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out.resolve())]
        nvenc = base + ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"] + tail
        x264 = base + ["-c:v", "libx264", "-preset", "medium", "-crf", "19"] + tail
        r = subprocess.run(nvenc, cwd=tmp, capture_output=True, text=True, creationflags=NO_WINDOW)
        if r.returncode != 0:
            r = subprocess.run(x264, cwd=tmp, capture_output=True, text=True, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-400:]}")


def settings(cfg: dict) -> dict:
    s = dict(SHORTS_DEFAULTS)
    s.update(cfg.get("shorts", {}))
    return s


if __name__ == "__main__":
    import tomllib
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    here = Path(__file__).resolve().parent
    cfg = settings(tomllib.loads((here / "config.toml").read_text(encoding="utf-8")) if (here / "config.toml").exists() else {})
    clip = Path(sys.argv[1])
    vsrc = Path(sys.argv[2]) if len(sys.argv) > 2 else clip
    words = transcribe(clip, cfg)
    write_srt(words, clip.with_suffix(".srt"))
    vwords = transcribe(vsrc, cfg) if vsrc != clip else words
    out = clip.with_name(f"{clip.stem} - vertical.mp4")
    make_vertical(vsrc, vwords, out, cfg)
    print(f"{len(words)} words. Wrote {clip.with_suffix('.srt').name} and {out.name}")
