import concurrent.futures
import hashlib
import html
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel
import uvicorn
import yt_dlp
from learning_asset_protocol import learning_root, sha256_bytes, stable_content_id, write_manifest

BASE_DIR = Path(__file__).resolve().parent
YT_COOKIE_PATH = BASE_DIR / "yt_cookies.txt"
LEGACY_YT_COOKIE_PATH = BASE_DIR / "uploaded_cookies.txt"
BILI_COOKIE_PATH = BASE_DIR / "bili_cookies.txt"
STATE_FILE_PATH = BASE_DIR / "state.json"
YDL_GUI_COOKIE_PATH = Path(os.path.expandvars(r"%APPDATA%\com.imsyy.yt-dlp-gui\cookies.txt"))
DENO_PATH = Path(os.path.expandvars(r"%APPDATA%\com.imsyy.yt-dlp-gui\deno.exe"))
DEFAULT_OUTPUT_DIR = r"D:\youtube"

# Migrate legacy single uploaded_cookies.txt -> yt_cookies.txt on startup if needed
if not YT_COOKIE_PATH.exists() and LEGACY_YT_COOKIE_PATH.exists():
    try:
        shutil.copyfile(LEGACY_YT_COOKIE_PATH, YT_COOKIE_PATH)
    except OSError:
        pass

app = FastAPI(title="YouTube & B站字幕/音视频严选批量下载台")

STATE_LOCK = threading.RLock()
WORKER_THREAD: threading.Thread | None = None
PAUSE_EVENT = threading.Event()
STOP_EVENT = threading.Event()

STATE: dict[str, Any] = {
    "status": "idle",  # idle | running | paused | finished | stopped
    "pause_reason": "",
    "cookie_needs_update": "",  # "" | "youtube" | "bilibili"
    "output_dir": DEFAULT_OUTPUT_DIR,
    "delay_sec": 6.0,
    "priority_mode": "lang_first",  # lang_first | manual_first
    "skip_existing": True,
    "use_cookies": True,
    "download_subs": True,
    "download_video": False,
    "download_audio": False,
    "max_height": "1080",  # best | 1080 | 720
    "audio_format": "m4a",  # best | m4a | mp3
    "prefer_english_audio": True,
    "clean_srt": True,
    "bili_threads": 12,  # 1 | 8 | 12 | 16
    "bili_cdn_optimize": True,
    "current_index": -1,
    "started_at": None,
    "finished_at": None,
    "urls_text": "",
    "tasks": [],
    "logs": [],
}


class CookieAuthError(RuntimeError):
    def __init__(self, platform: str, message: str):
        super().__init__(message)
        self.platform = platform


class RateLimitError(RuntimeError):
    pass


class MembersOnlyError(RuntimeError):
    pass


class VideoUnavailableError(RuntimeError):
    pass


class TransientNetworkError(RuntimeError):
    pass


class DownloadStopped(RuntimeError):
    pass


def save_state_to_disk() -> None:
    try:
        with STATE_LOCK:
            snapshot = dict(STATE)
        STATE_FILE_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_state_from_disk() -> None:
    if not STATE_FILE_PATH.exists():
        return
    try:
        data = json.loads(STATE_FILE_PATH.read_text(encoding="utf-8"))
        with STATE_LOCK:
            for k in (
                "output_dir",
                "delay_sec",
                "priority_mode",
                "skip_existing",
                "use_cookies",
                "download_subs",
                "download_video",
                "download_audio",
                "max_height",
                "audio_format",
                "prefer_english_audio",
                "clean_srt",
                "bili_threads",
                "bili_cdn_optimize",
                "started_at",
                "finished_at",
                "urls_text",
                "tasks",
                "logs",
            ):
                if k in data:
                    STATE[k] = data[k]
            for t in STATE["tasks"]:
                if t.get("status") == "running":
                    t["status"] = "pending"
            prev_status = data.get("status", "idle")
            if prev_status in ("running", "paused"):
                STATE["status"] = "paused"
                STATE["pause_reason"] = "服务重启后已保留队列进度，点击「继续下载」即可接着运行。"
                PAUSE_EVENT.set()
            else:
                STATE["status"] = prev_status
    except Exception:
        pass


def append_log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with STATE_LOCK:
        STATE["logs"].append(line)
        if len(STATE["logs"]) > 600:
            STATE["logs"] = STATE["logs"][-600:]


def convert_raw_cookie_if_needed(text: str, platform: str) -> str:
    """
    Accept either standard Netscape cookies.txt or raw HTTP Cookie header text (e.g. 'SESSDATA=xxx; buvid3=yyy').
    """
    stripped = text.strip()
    if not stripped:
        return ""
    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    # Check if already Netscape tab-delimited format
    for ln in lines:
        if ln.lstrip().startswith("#"):
            continue
        if "\t" in ln and len(ln.split("\t")) >= 7:
            return text

    # Otherwise parse as semicolon-separated Cookie header string
    domain = ".bilibili.com" if platform == "bilibili" else ".youtube.com"
    header = stripped
    if header.lower().startswith("cookie:"):
        header = header.split(":", 1)[1].strip()
    out_lines = ["# Netscape HTTP Cookie File", f"# Converted from header string for {domain}"]
    count = 0
    for pair in header.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        name, val = pair.split("=", 1)
        name = name.strip()
        val = val.strip()
        if not name:
            continue
        out_lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\t{name}\t{val}")
        count += 1
    return "\n".join(out_lines) + "\n" if count > 0 else text


def get_cookie_path(platform: str) -> Path | None:
    if platform == "bilibili":
        if BILI_COOKIE_PATH.exists() and BILI_COOKIE_PATH.stat().st_size > 0:
            return BILI_COOKIE_PATH
        return None
    if YT_COOKIE_PATH.exists() and YT_COOKIE_PATH.stat().st_size > 0:
        return YT_COOKIE_PATH
    if LEGACY_YT_COOKIE_PATH.exists() and LEGACY_YT_COOKIE_PATH.stat().st_size > 0:
        return LEGACY_YT_COOKIE_PATH
    if YDL_GUI_COOKIE_PATH.exists() and YDL_GUI_COOKIE_PATH.stat().st_size > 0:
        return YDL_GUI_COOKIE_PATH
    return None


def describe_cookie(path: Path | None, platform: str) -> dict[str, Any]:
    if not path or not path.exists() or path.stat().st_size == 0:
        return {
            "exists": False,
            "source": "none",
            "path": "",
            "size": 0,
            "lines": 0,
            "updated_at": "",
        }
    st = path.stat()
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = sum(1 for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#"))
    except Exception:
        lines = 0
    if platform == "bilibili":
        source = "uploaded"
    else:
        source = "uploaded" if path in (YT_COOKIE_PATH, LEGACY_YT_COOKIE_PATH) else "ydl_gui_default"
    return {
        "exists": True,
        "source": source,
        "path": str(path),
        "size": st.st_size,
        "lines": lines,
        "updated_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_all_cookie_info() -> dict[str, Any]:
    return {
        "youtube": describe_cookie(get_cookie_path("youtube"), "youtube"),
        "bilibili": describe_cookie(get_cookie_path("bilibili"), "bilibili"),
    }


YT_ID_PATTERNS = [
    re.compile(r"[?&]v=([A-Za-z0-9_-]{11})"),
    re.compile(r"youtu\.be/([A-Za-z0-9_-]{11})"),
    re.compile(r"youtube\.com/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})"),
]
BILI_BV_PATTERN = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
BILI_AV_PATTERN = re.compile(r"\b(av\d+)\b", re.IGNORECASE)
BILI_P_PATTERN = re.compile(r"[?&]p=(\d+)")


def parse_input_item(raw_token: str) -> dict[str, str]:
    u = raw_token.strip()
    # Check YouTube
    for pat in YT_ID_PATTERNS:
        m = pat.search(u)
        if m:
            vid = m.group(1)
            return {
                "platform": "youtube",
                "url": f"https://www.youtube.com/watch?v={vid}",
                "video_id": vid,
                "dedup_key": f"yt:{vid}",
            }

    # Check Bilibili
    low = u.lower()
    if "bilibili.com" in low or "b23.tv" in low or BILI_BV_PATTERN.fullmatch(u) or BILI_AV_PATTERN.fullmatch(u):
        bv = BILI_BV_PATTERN.search(u)
        p_m = BILI_P_PATTERN.search(u)
        p_suffix = f"?p={p_m.group(1)}" if p_m and int(p_m.group(1)) > 1 else ""
        if bv:
            bvid = bv.group(1)
            canonical = f"https://www.bilibili.com/video/{bvid}{p_suffix}"
            dedup = f"bili:{bvid}" + (f":p{p_m.group(1)}" if p_suffix else "")
            return {"platform": "bilibili", "url": canonical, "video_id": bvid, "dedup_key": dedup}
        av = BILI_AV_PATTERN.search(u)
        if av:
            avid = av.group(1).lower()
            canonical = f"https://www.bilibili.com/video/{avid}{p_suffix}"
            dedup = f"bili:{avid}" + (f":p{p_m.group(1)}" if p_suffix else "")
            return {"platform": "bilibili", "url": canonical, "video_id": avid, "dedup_key": dedup}
        return {"platform": "bilibili", "url": u, "video_id": "", "dedup_key": f"url:{u}"}

    return {"platform": "other", "url": u, "video_id": "", "dedup_key": f"url:{u}"}


def normalize_urls(raw_text: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        tokens = re.findall(r"https?://[^\s<>\"']+", line)
        if not tokens:
            tokens = [line]
        for tok in tokens:
            parsed = parse_input_item(tok)
            if parsed["dedup_key"] in seen:
                continue
            seen.add(parsed["dedup_key"])
            items.append(parsed)
    return items


VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".flv")
AUDIO_EXTS = (".m4a", ".mp3", ".opus", ".aac", ".ogg", ".wav", ".flac")


def find_existing_outputs(output_dir: str, video_id: str) -> dict[str, list[str]]:
    res: dict[str, list[str]] = {"srt": [], "video": [], "audio": []}
    if not video_id or not os.path.isdir(output_dir):
        return res
    marker = f"[{video_id}]"
    for name in os.listdir(output_dir):
        if marker not in name:
            continue
        full = os.path.join(output_dir, name)
        if not os.path.isfile(full) or os.path.getsize(full) <= 0:
            continue
        low = name.lower()
        if low.endswith(".srt"):
            res["srt"].append(full)
        elif low.endswith(VIDEO_EXTS):
            res["video"].append(full)
        elif low.endswith(AUDIO_EXTS):
            res["audio"].append(full)
    return res


ENGLISH_NATIVE_EXACT = {
    "en",
    "en-orig",
    "en-us",
    "en-gb",
    "en-au",
    "en-ca",
    "en-ie",
    "en-nz",
    "en-in",
}
SIMPLIFIED_ZH_EXACT = {"zh-hans", "zh-cn", "zh-sg", "zh", "ai-zh"}
TRADITIONAL_ZH_EXACT = {"zh-hant", "zh-tw", "zh-hk", "zh-mo"}


def classify_lang(lang: str) -> tuple[int, int, str]:
    low = lang.lower().strip()
    if low in ENGLISH_NATIVE_EXACT or low == "ai-en":
        if low == "en":
            subrank = 0
        elif low == "en-orig":
            subrank = 1
        elif low == "ai-en":
            subrank = 6
        else:
            subrank = 2
        return (1, subrank, "英文" if low != "ai-en" else "英文(AI)")
    if low.startswith("en-") or low.startswith("en_"):
        return (1, 10, "英文(衍生/翻译)")

    if low in SIMPLIFIED_ZH_EXACT or low.startswith("zh-hans") or low.startswith("zh-cn") or low.startswith("zh-sg"):
        if low in ("zh-hans", "zh-cn"):
            subrank = 0
        elif low == "zh":
            subrank = 1
        elif low == "ai-zh":
            subrank = 6
        elif low.startswith("zh-hans-") or low.startswith("zh-cn-"):
            subrank = 5
        else:
            subrank = 3
        return (2, subrank, "简体中文" if low != "ai-zh" else "简体中文(AI)")

    if (
        low in TRADITIONAL_ZH_EXACT
        or low.startswith("zh-hant")
        or low.startswith("zh-tw")
        or low.startswith("zh-hk")
        or low.startswith("zh-mo")
    ):
        if low in ("zh-hant", "zh-tw"):
            subrank = 0
        elif low.startswith("zh-hant-") or low.startswith("zh-tw-"):
            subrank = 5
        else:
            subrank = 3
        return (3, subrank, "繁体中文")

    if low.startswith("zh"):
        return (2, 8, "中文")

    subrank = 1 if ("-" not in low and "_" not in low) else 5
    return (4, subrank, "其他语言")


EXCLUDED_SUB_LANGS = {"live_chat", "danmaku"}


def select_best_subtitle(
    normal_subtitles: dict | None,
    automatic_captions: dict | None,
    mode: str = "lang_first",
) -> tuple[str, bool, str] | None:
    candidates: list[tuple[tuple[int, ...], str, bool, str]] = []

    for orig_is_auto, source in ((False, normal_subtitles or {}), (True, automatic_captions or {})):
        for idx, lang in enumerate(source.keys()):
            low = lang.lower().strip()
            if low in EXCLUDED_SUB_LANGS:
                continue
            # Bilibili puts ai-zh / ai-en inside subtitles dict; treat ai-* as auto-generated
            is_auto = orig_is_auto or low.startswith("ai-")
            tier, subrank, label = classify_lang(lang)
            auto_rank = 1 if is_auto else 0
            if mode == "manual_first":
                sort_key = (auto_rank, tier, subrank, idx)
            else:
                sort_key = (tier, auto_rank, subrank, idx)
            candidates.append((sort_key, lang, is_auto, label))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, best_lang, best_is_auto, label = candidates[0]
    return best_lang, best_is_auto, label


# -------------------- Pure SRT Cleaning Engine --------------------

_TS_RE = re.compile(
    r"^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\ufeff]")


def _tc_to_ms(h: str | None, m: str, s: str, ms: str) -> int:
    hh = int(h) if h else 0
    mm = int(m)
    ss = int(s)
    mss = int(ms.ljust(3, "0")[:3])
    return ((hh * 3600) + (mm * 60) + ss) * 1000 + mss


def _ms_to_tc(total_ms: int) -> str:
    if total_ms < 0:
        total_ms = 0
    hh = total_ms // 3_600_000
    rem = total_ms % 3_600_000
    mm = rem // 60_000
    rem %= 60_000
    ss = rem // 1000
    mss = rem % 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{mss:03d}"


def _clean_cue_line(line: str) -> str:
    txt = _CTRL_RE.sub("", line)
    txt = html.unescape(txt)
    txt = _TAG_RE.sub("", txt)
    txt = _ASS_TAG_RE.sub("", txt)
    txt = html.unescape(txt).replace("\xa0", " ")
    txt = re.sub(r"[ \t]+", " ", txt).strip()
    return txt


def clean_srt_text(raw_text: str) -> str:
    """
    Normalize SRT / VTT text into pure, clean UTF-8 SRT:
    - Removes WEBVTT headers, NOTE/STYLE blocks, HTML/VTT/ASS tags, BOM, zero-width chars
    - Normalizes timecodes to HH:MM:SS,mmm
    - Deduplicates YouTube rolling caption overlap lines & adjacent duplicate cues
    - Re-indexes 1..N sequentially
    """
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n+", text.strip())
    parsed_cues: list[dict[str, Any]] = []

    for blk in blocks:
        lines = [ln for ln in blk.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        first = lines[0].strip()
        if first.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE", "REGION")):
            continue

        ts_idx = -1
        ts_match = None
        for idx, ln in enumerate(lines[:3]):
            m = _TS_RE.match(ln)
            if m:
                ts_idx = idx
                ts_match = m
                break
        if ts_idx == -1 or ts_match is None:
            continue

        start_ms = _tc_to_ms(ts_match.group(1), ts_match.group(2), ts_match.group(3), ts_match.group(4))
        end_ms = _tc_to_ms(ts_match.group(5), ts_match.group(6), ts_match.group(7), ts_match.group(8))
        if end_ms < start_ms:
            end_ms = start_ms

        cleaned_lines: list[str] = []
        for raw_ln in lines[ts_idx + 1 :]:
            c = _clean_cue_line(raw_ln)
            if c and (not cleaned_lines or cleaned_lines[-1] != c):
                cleaned_lines.append(c)

        if not cleaned_lines:
            continue

        # Handle YouTube auto-caption rolling overlaps when cues are adjacent/overlapping
        if parsed_cues:
            prev = parsed_cues[-1]
            if start_ms <= prev["end"] + 200:
                if cleaned_lines == prev["lines"]:
                    prev["end"] = max(prev["end"], end_ms)
                    continue
                if len(cleaned_lines) > 1 and prev["lines"] and cleaned_lines[0] == prev["lines"][-1]:
                    cleaned_lines = cleaned_lines[1:]
                    if not cleaned_lines:
                        prev["end"] = max(prev["end"], end_ms)
                        continue
                # Drop ultra-short 10ms flash transition cue if next cue starts with same content
                if prev["end"] - prev["start"] <= 60 and len(prev["lines"]) == 1 and prev["lines"][0] == cleaned_lines[0]:
                    parsed_cues.pop()

        parsed_cues.append({"start": start_ms, "end": end_ms, "lines": cleaned_lines})

    out_blocks: list[str] = []
    for i, cue in enumerate(parsed_cues, 1):
        tc = f"{_ms_to_tc(cue['start'])} --> {_ms_to_tc(cue['end'])}"
        body = "\n".join(cue["lines"])
        out_blocks.append(f"{i}\n{tc}\n{body}")
    return ("\n\n".join(out_blocks) + "\n") if out_blocks else ""


def clean_subtitle_file_to_pure_srt(path: Path) -> Path:
    """Clean a downloaded subtitle file in-place into pure UTF-8 .srt."""
    raw = path.read_text(encoding="utf-8", errors="ignore")
    if path.suffix.lower() == ".json":
        try:
            obj = json.loads(raw)
            body = obj.get("body") or []
            lines = []
            for idx, item in enumerate(body, 1):
                content = _clean_cue_line(str(item.get("content", "")))
                if not content:
                    continue
                st = _ms_to_tc(int(float(item.get("from", 0)) * 1000))
                ed = _ms_to_tc(int(float(item.get("to", 0)) * 1000))
                lines.append(f"{idx}\n{st} --> {ed}\n{content}")
            cleaned = ("\n\n".join(lines) + "\n") if lines else ""
        except Exception:
            cleaned = clean_srt_text(raw)
    else:
        cleaned = clean_srt_text(raw)

    target = path.with_suffix(".srt")
    if cleaned:
        target.write_text(cleaned, encoding="utf-8", newline="\n")
        if path != target and path.exists():
            try:
                path.unlink()
            except OSError:
                pass
    return target


class _CaptureLogger:
    def __init__(self, vid: str):
        self.vid = vid
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def error(self, msg: str) -> None:
        self.errors.append(msg)
        append_log(f"[{self.vid}] {msg}")

    def combined_text(self) -> str:
        return "\n".join(self.warnings + self.errors)


def classify_ytdlp_failure(text: str, platform: str) -> Exception | None:
    low = text.lower()
    if "members on level" in low or "members-only" in low or "join this channel" in low:
        return MembersOnlyError("频道会员专享内容，当前账号无权限")
    if (
        "sign in to confirm" in low
        or "cookies are no longer valid" in low
        or "not a bot" in low
        or "login_required" in low
    ):
        return CookieAuthError("youtube", "YouTube Cookie 已失效或触发人机验证，请上传最新 YouTube cookies.txt 后继续")
    if "subtitles are only available when logged in" in low or "http error 412" in low or "precondition failed" in low:
        return CookieAuthError(
            "bilibili",
            "B站返回 412 拦截或提示需要登录才能读取字幕，请在前端上传最新 B站 cookies.txt 后继续",
        )
    if "429" in low or "too many requests" in low:
        return RateLimitError("触发平台 HTTP 429 请求限流")
    if "private video" in low or "video unavailable" in low or "this video has been removed" in low or "404" in low:
        return VideoUnavailableError("视频不可用、已设私密或已删除")
    if any(
        kw in low
        for kw in (
            "more expected",
            "bytes read",
            "incompleteread",
            "connectionreset",
            "remotedisconnected",
            "chunkedencodingerror",
            "timed out",
            "read timeout",
            "ssl",
            "eof occurred",
            "http error 403",
        )
    ):
        return TransientNetworkError("CDN 分片传输中断或超时，支持断点续传重试")
    return None


def make_readonly_cookie_copy(cookie_path: Path | None) -> Path | None:
    if not cookie_path or not cookie_path.exists():
        return None
    fd, tmp_name = tempfile.mkstemp(prefix="yt_cookie_ro_", suffix=".txt")
    os.close(fd)
    tmp_path = Path(tmp_name)
    shutil.copyfile(cookie_path, tmp_path)
    return tmp_path


def build_format_selector(download_video: bool, download_audio: bool, max_height: str, prefer_english_audio: bool = False) -> str | None:
    if not download_video and not download_audio:
        return None
    h_filter = ""
    if max_height in ("1080", "720", "480"):
        h_filter = f"[height<={max_height}]"

    audio = "bestaudio[language^=en]/bestaudio" if prefer_english_audio else "bestaudio"
    if download_video and download_audio:
        return f"bestvideo{h_filter}+{audio}/best{h_filter}/best"
    if download_video:
        return f"bestvideo{h_filter}/bestvideo/best"
    return f"{audio}/best"


def classify_audio_kind(track: dict | None) -> tuple[str, str]:
    """Language metadata alone cannot establish whether a track is original or dubbed."""
    if not isinstance(track, dict):
        return "unknown", "unknown"
    explicit = " ".join(str(track.get(key) or "") for key in ("audio_kind", "track_type", "format_note", "format", "name", "description")).casefold()
    if any(token in explicit for token in ("auto dub", "auto-dub", "dubbed", "dubbing", "配音", "译制")):
        return "dub", "metadata_label"
    if any(token in explicit for token in ("original audio", "original language", "原声", "原始音轨")):
        return "original", "metadata_label"
    return "unknown", "unknown"


def format_bytes(num: float | int | None) -> str:
    if not num or num <= 0:
        return "0 B"
    val = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} GB"


def format_eta(sec: float | int | None) -> str:
    if sec is None or sec < 0:
        return ""
    s = int(sec)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def extract_standalone_audio_from_video(video_path: Path, audio_format: str) -> Path | None:
    """Extract a standalone audio file alongside the merged video using ffmpeg."""
    if not video_path.exists():
        return None
    ext = "mp3" if audio_format == "mp3" else "m4a"
    target = video_path.with_suffix(f".{ext}")
    if target.exists() and target.stat().st_size > 0:
        return target

    if ext == "mp3":
        cmd = ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(target)]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        if res.returncode == 0 and target.exists() and target.stat().st_size > 0:
            return target
        return None

    # Try fast stream copy first for m4a (works when source audio is AAC)
    cmd_copy = ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-c:a", "copy", str(target)]
    res = subprocess.run(cmd_copy, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    if res.returncode == 0 and target.exists() and target.stat().st_size > 0:
        return target

    # Fallback transcode to AAC m4a (e.g. if source was opus/vorbis)
    cmd_aac = ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-c:a", "aac", "-b:a", "192k", str(target)]
    res2 = subprocess.run(cmd_aac, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
    if res2.returncode == 0 and target.exists() and target.stat().st_size > 0:
        return target
    return None


BILI_CANDIDATE_MIRRORS = (
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirrorcosov.bilivideo.com",
)


def probe_fastest_bili_cdn(url: str, headers: dict[str, str]) -> tuple[str, str]:
    """Probe original Bilibili CDN URL + fast domestic mirrors in parallel, return fastest URL & host."""
    parsed = urlparse(url)
    orig_host = parsed.netloc
    if "/upgcxcode/" not in parsed.path:
        return url, orig_host

    candidates = [url]
    for host in BILI_CANDIDATE_MIRRORS:
        if host != orig_host:
            candidates.append(urlunparse(parsed._replace(netloc=host)))

    def _probe(u: str) -> tuple[float, str, str]:
        host = urlparse(u).netloc
        t0 = time.monotonic()
        req = urllib.request.Request(u, headers={**headers, "Range": "bytes=0-262143"})
        with urllib.request.urlopen(req, timeout=4.5) as r:
            if r.status not in (200, 206):
                raise RuntimeError(f"HTTP {r.status}")
            data = r.read()
            if len(data) < 65536:
                raise RuntimeError("short probe")
        return time.monotonic() - t0, u, host

    best: tuple[float, str, str] | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(candidates)) as ex:
        futs = [ex.submit(_probe, u) for u in candidates]
        for fut in concurrent.futures.as_completed(futs, timeout=5.5):
            try:
                res = fut.result()
                if best is None or res[0] < best[0]:
                    best = res
            except Exception:
                pass
    if best:
        return best[1], best[2]
    return url, orig_host


def fast_multithread_range_download(
    url: str,
    dest_path: Path,
    headers: dict[str, str],
    threads: int,
    stage_label: str,
    progress_cb: Any = None,
) -> bool:
    """
    Download a single media stream using concurrent HTTP Range requests (1MB chunks)
    writing directly to byte offsets, with per-chunk retry and live speed reporting.
    Returns False if the server does not support Range/Content-Range so caller can fall back.
    """
    try:
        probe_req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-0"})
        with urllib.request.urlopen(probe_req, timeout=10) as r:
            if r.status != 206:
                return False
            cr = r.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)\s*$", cr)
            if not m:
                return False
            total_size = int(m.group(1))
    except Exception:
        return False

    if total_size <= 0:
        return False

    chunk_size = 1024 * 1024  # 1MB per chunk for fast parallel saturation & resilience
    num_chunks = (total_size + chunk_size - 1) // chunk_size
    part_path = dest_path.with_name(dest_path.name + ".part")
    manifest_path = part_path.with_name(part_path.name + ".json")
    part_path.parent.mkdir(parents=True, exist_ok=True)

    # Signed query strings and CDN hosts may change; the path identifies the media stream.
    source_key = hashlib.sha256(urlparse(url).path.encode("utf-8")).hexdigest()
    manifest = {"source": source_key, "size": total_size, "chunk_size": chunk_size}

    def _save_manifest(done: set[int]) -> None:
        temp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
        temp_manifest.write_text(json.dumps({**manifest, "completed": sorted(done)}), encoding="utf-8")
        temp_manifest.replace(manifest_path)

    completed: set[int] = set()
    try:
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            part_path.stat().st_size == total_size
            and saved.get("source") == source_key
            and saved.get("size") == total_size
            and saved.get("chunk_size") == chunk_size
        ):
            completed = {
                int(i) for i in saved.get("completed", [])
                if str(i).isdigit() and 0 <= int(i) < num_chunks
            }
    except (OSError, ValueError, TypeError):
        pass

    if not (part_path.exists() and part_path.stat().st_size == total_size and manifest_path.exists()):
        completed.clear()
        with open(part_path, "wb") as f:
            f.truncate(total_size)
        _save_manifest(completed)

    file_lock = threading.Lock()
    state_lock = threading.Lock()
    manifest_lock = threading.Lock()
    downloaded_total = sum(min(chunk_size, total_size - idx * chunk_size) for idx in completed)
    t_start = time.monotonic()
    last_emit = 0.0
    abort_err: list[str] = []

    def _emit_now(force: bool = False) -> None:
        nonlocal last_emit
        if not progress_cb:
            return
        now = time.monotonic()
        if not force and now - last_emit < 0.25:
            return
        last_emit = now
        elapsed = max(0.05, now - t_start)
        speed = downloaded_total / elapsed
        pct = round(min(99.5, (downloaded_total / total_size) * 100.0), 1)
        eta = (total_size - downloaded_total) / speed if speed > 1024 else None
        progress_cb(
            {
                "progress": pct,
                "stage": stage_label,
                "speed_str": f"{format_bytes(speed)}/s",
                "size_str": f"{format_bytes(downloaded_total)} / {format_bytes(total_size)}",
                "eta_str": format_eta(eta),
            }
        )

    def _download_chunk(idx: int) -> None:
        nonlocal downloaded_total
        if idx in completed:
            return
        if STOP_EVENT.is_set() or abort_err:
            return
        while PAUSE_EVENT.is_set() and not STOP_EVENT.is_set():
            time.sleep(0.25)
        if STOP_EVENT.is_set() or abort_err:
            return

        start = idx * chunk_size
        end = min(total_size - 1, start + chunk_size - 1)
        expected_len = end - start + 1

        last_exc: Exception | None = None
        for attempt in range(1, 6):
            if STOP_EVENT.is_set() or abort_err:
                return
            while PAUSE_EVENT.is_set() and not STOP_EVENT.is_set():
                time.sleep(0.25)
            if STOP_EVENT.is_set() or abort_err:
                return
            try:
                req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(req, timeout=18) as r:
                    if r.status != 206:
                        raise RuntimeError(f"HTTP {r.status}")
                    content_range = r.headers.get("Content-Range", "")
                    if content_range != f"bytes {start}-{end}/{total_size}":
                        raise RuntimeError(f"invalid Content-Range: {content_range}")
                    buf = r.read()
                if len(buf) != expected_len:
                    raise RuntimeError(f"chunk {idx} short read {len(buf)}/{expected_len}")
                with file_lock:
                    with open(part_path, "r+b") as wf:
                        wf.seek(start)
                        wf.write(buf)
                with manifest_lock:
                    completed.add(idx)
                    _save_manifest(completed)
                with state_lock:
                    downloaded_total += expected_len
                    _emit_now()
                return
            except Exception as exc:
                last_exc = exc
                if STOP_EVENT.wait(0.35 * attempt):
                    return

        with state_lock:
            if not abort_err:
                abort_err.append(str(last_exc or "chunk failed"))

    _emit_now(force=True)
    workers = max(2, min(16, int(threads), num_chunks))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(_download_chunk, range(num_chunks)))

    if STOP_EVENT.is_set():
        return False
    if abort_err:
        raise TransientNetworkError(f"多线程分片传输中断（已保留 {len(completed)} 个分片）: {abort_err[0]}")

    _emit_now(force=True)
    if dest_path.exists():
        dest_path.unlink()
    part_path.rename(dest_path)
    manifest_path.unlink(missing_ok=True)
    return True


def download_one_task(
    url: str,
    platform: str,
    video_id: str,
    output_dir: str,
    cookie_path: Path | None,
    priority_mode: str,
    download_subs: bool,
    download_video: bool,
    download_audio: bool,
    max_height: str,
    audio_format: str,
    clean_srt: bool,
    bili_threads: int = 12,
    bili_cdn_optimize: bool = True,
    prefer_english_audio: bool = False,
    progress_cb: Any = None,
) -> dict[str, Any]:
    os.makedirs(output_dir, exist_ok=True)
    logger = _CaptureLogger(video_id or url)
    tmp_cookie = make_readonly_cookie_copy(cookie_path)

    need_media = download_video or download_audio
    fmt_selector = build_format_selector(download_video, download_audio, max_height, prefer_english_audio)

    def _emit(payload: dict[str, Any]) -> None:
        if progress_cb:
            try:
                progress_cb(payload)
            except Exception:
                pass

    def _on_progress(d: dict[str, Any]) -> None:
        while PAUSE_EVENT.is_set() and not STOP_EVENT.is_set():
            time.sleep(0.25)
        if STOP_EVENT.is_set():
            raise DownloadStopped("用户已停止当前下载")

        st = d.get("status")
        info_d = d.get("info_dict") or {}
        vcodec = info_d.get("vcodec")
        acodec = info_d.get("acodec")
        if vcodec and vcodec != "none" and (not acodec or acodec == "none"):
            stage = "下载视频流"
        elif acodec and acodec != "none" and (not vcodec or vcodec == "none"):
            stage = "下载音频流"
        else:
            stage = "下载音视频"

        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = round(min(99.9, (downloaded / total) * 100.0), 1) if total > 0 else 0.0
            speed = d.get("speed")
            size_str = f"{format_bytes(downloaded)} / {format_bytes(total)}" if total > 0 else format_bytes(downloaded)
            _emit(
                {
                    "progress": pct,
                    "stage": stage,
                    "speed_str": f"{format_bytes(speed)}/s" if speed else "",
                    "size_str": size_str,
                    "eta_str": format_eta(d.get("eta")),
                }
            )
        elif st == "finished":
            _emit(
                {
                    "progress": 99.0,
                    "stage": "音视频合并/处理中...",
                    "speed_str": "",
                    "size_str": format_bytes(d.get("total_bytes") or d.get("downloaded_bytes")),
                    "eta_str": "",
                }
            )

    def _on_postprocess(d: dict[str, Any]) -> None:
        if d.get("status") == "started":
            pp = d.get("postprocessor") or "后处理"
            _emit({"progress": 99.0, "stage": f"处理中 ({pp})", "speed_str": "", "eta_str": ""})

    try:
        postprocessors: list[dict[str, Any]] = []
        if download_subs:
            postprocessors.append(
                {
                    "key": "FFmpegSubtitlesConvertor",
                    "format": "srt",
                    "when": "before_dl",
                }
            )
        if download_audio and not download_video and audio_format in ("mp3", "m4a"):
            postprocessors.append(
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": audio_format,
                    "preferredquality": "0",
                }
            )

        base_opts: dict[str, Any] = {
            "skip_download": not need_media,
            "ignore_no_formats_error": not need_media,
            "writesubtitles": download_subs,
            "writeautomaticsub": download_subs,
            "no_warnings": False,
            "quiet": True,
            "noplaylist": True,
            "socket_timeout": 30,
            "retries": 20,
            "fragment_retries": 20,
            "file_access_retries": 5,
            "continuedl": True,
            "subtitlesformat": "srt/best",
            "outtmpl": os.path.join(output_dir, "%(title).200s [%(id)s].%(ext)s"),
            "postprocessors": postprocessors,
            "progress_hooks": [_on_progress],
            "postprocessor_hooks": [_on_postprocess],
            "logger": logger,
            "sleep_interval_requests": 1.0,
            "sleep_interval_subtitles": 1.5,
        }
        if fmt_selector:
            base_opts["format"] = fmt_selector
        if download_video and download_audio:
            base_opts["merge_output_format"] = "mp4"
        if tmp_cookie and tmp_cookie.exists():
            base_opts["cookiefile"] = str(tmp_cookie)
        if platform == "youtube" and DENO_PATH.exists():
            base_opts["js_runtimes"] = {"deno": {"path": str(DENO_PATH)}}
        if platform == "bilibili":
            # 2MB chunks drastically reduce mid-stream CDN drops on overseas connections
            base_opts["http_chunk_size"] = 2097152
            base_opts["http_headers"] = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Referer": "https://www.bilibili.com/",
            }

        before_files = set(os.listdir(output_dir))

        with yt_dlp.YoutubeDL(base_opts) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except Exception as exc:
                classified = classify_ytdlp_failure(f"{logger.combined_text()}\n{exc}", platform)
                if classified:
                    raise classified from exc
                raise

            if not info:
                classified = classify_ytdlp_failure(logger.combined_text(), platform)
                if classified:
                    raise classified
                raise RuntimeError("未能解析到视频信息")

            title = info.get("title") or video_id or url
            vid = info.get("id") or video_id
            _emit({"title": title})

            chosen_lang = ""
            is_auto = False
            tier_label = ""
            sub_note = ""

            if download_subs:
                normal_subs = info.get("subtitles") or {}
                auto_subs = info.get("automatic_captions") or {}
                chosen = select_best_subtitle(normal_subs, auto_subs, mode=priority_mode)
                if not chosen:
                    classified = classify_ytdlp_failure(logger.combined_text(), platform)
                    if classified:
                        raise classified
                    ydl.params["writesubtitles"] = False
                    ydl.params["writeautomaticsub"] = False
                    info["requested_subtitles"] = None
                    if not need_media:
                        return {
                            "title": title,
                            "video_id": vid,
                            "status": "no_subs",
                            "lang": "",
                            "source_type": "",
                            "output_file": "",
                            "error": "页面已解析，但无可用字幕（已自动过滤弹幕 danmaku）",
                        }
                    sub_note = "无可用字幕(仅下载音视频)"
                else:
                    chosen_lang, is_auto, tier_label = chosen
                    use_auto_bucket = is_auto and (chosen_lang not in normal_subs) and (chosen_lang in auto_subs)
                    ydl.params["writesubtitles"] = not use_auto_bucket
                    ydl.params["writeautomaticsub"] = use_auto_bucket
                    ydl.params["subtitleslangs"] = [f"^{re.escape(chosen_lang)}$"]
                    info["requested_subtitles"] = ydl.process_subtitles(vid, normal_subs, auto_subs)
                    _emit({
                        "lang": f"{chosen_lang} ({tier_label})",
                        "source_type": ("自动字幕" if is_auto else "人工字幕"),
                    })

            # Fast Bilibili path: CDN mirror racing + multi-thread HTTP Range download
            used_bili_fast = False
            req_fmts = info.get("requested_formats") or ([info] if info.get("url") else [])
            selected_audio = next((fmt for fmt in req_fmts if fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") in (None, "none")), None)
            if selected_audio is None and info.get("acodec") not in (None, "none"):
                selected_audio = info
            audio_kind, kind_evidence = classify_audio_kind(selected_audio)
            audio_track = {
                "track_id": str((selected_audio or {}).get("format_id") or "") or None,
                "language": str((selected_audio or {}).get("language") or "unknown"),
                "kind": audio_kind,
                "kind_evidence": kind_evidence,
                "language_confidence": "metadata" if selected_audio and (selected_audio or {}).get("language") else "unknown",
                "is_auto_dub": True if audio_kind == "dub" else None,
                "audio_verified": bool(selected_audio and str(selected_audio.get("language") or "").lower().startswith("en")),
            }
            if (
                platform == "bilibili"
                and need_media
                and int(bili_threads) > 1
                and req_fmts
                and all(f.get("url") and not f.get("fragments") for f in req_fmts)
            ):
                tmp_streams: list[Path] = []
                preserve_partials = False
                try:
                    # 1. Download matched subtitle first via yt-dlp without media
                    if download_subs and info.get("requested_subtitles"):
                        _emit({"progress": 3.0, "stage": "正在下载 B站 字幕...", "speed_str": "", "size_str": "", "eta_str": ""})
                        prev_skip = ydl.params.get("skip_download", False)
                        prev_ignore = ydl.params.get("ignore_no_formats_error", False)
                        ydl.params["skip_download"] = True
                        ydl.params["ignore_no_formats_error"] = True
                        try:
                            ydl.process_info(info)
                        finally:
                            ydl.params["skip_download"] = prev_skip
                            ydl.params["ignore_no_formats_error"] = prev_ignore

                    prepared = Path(ydl.prepare_filename(info))
                    base_headers = dict(base_opts.get("http_headers") or {})
                    total_streams = len(req_fmts)
                    all_ok = True

                    for idx_fmt, fmt in enumerate(req_fmts):
                        if STOP_EVENT.is_set():
                            all_ok = False
                            break
                        stream_url = str(fmt["url"])
                        dl_headers = dict(base_headers)
                        for hk, hv in (fmt.get("http_headers") or {}).items():
                            if isinstance(hk, str) and isinstance(hv, str):
                                dl_headers[hk] = hv

                        is_audio_stream = (fmt.get("vcodec") in (None, "none")) and (fmt.get("acodec") not in (None, "none"))
                        kind_label = "音频流" if is_audio_stream else ("音视频流" if fmt.get("acodec") not in (None, "none") else "视频流")
                        orig_host = urlparse(stream_url).netloc

                        if bili_cdn_optimize:
                            _emit({"progress": 5.0, "stage": f"B站 CDN 节点测速中 ({kind_label})...", "speed_str": "", "size_str": "", "eta_str": ""})
                            best_url, best_host = probe_fastest_bili_cdn(stream_url, dl_headers)
                            if best_url != stream_url:
                                append_log(f"[{vid}] CDN 优选 ({kind_label}): {orig_host} -> {best_host}")
                            else:
                                append_log(f"[{vid}] CDN 测速命中原节点 ({kind_label}): {best_host}")
                            stream_url = best_url
                        else:
                            best_host = orig_host

                        ext_part = fmt.get("ext") or ("m4a" if is_audio_stream else "m4s")
                        tmp_path = prepared.parent / f".bili_tmp_{vid}_{idx_fmt}.{ext_part}"
                        tmp_streams.append(tmp_path)

                        stage_msg = f"多线程极速下载{kind_label} ({idx_fmt + 1}/{total_streams} · {bili_threads}线程 · {best_host})"
                        ok = fast_multithread_range_download(
                            url=stream_url,
                            dest_path=tmp_path,
                            headers=dl_headers,
                            threads=int(bili_threads),
                            stage_label=stage_msg,
                            progress_cb=progress_cb,
                        )
                        if not ok:
                            all_ok = False
                            break

                    if all_ok and not STOP_EVENT.is_set() and tmp_streams:
                        _emit({"progress": 96.0, "stage": "正在使用 FFmpeg 封装输出文件...", "speed_str": "", "size_str": "", "eta_str": ""})
                        if download_video:
                            final_video = prepared.with_suffix(".mp4")
                            if len(tmp_streams) >= 2:
                                cmd = [
                                    "ffmpeg", "-y",
                                    "-i", str(tmp_streams[0]),
                                    "-i", str(tmp_streams[1]),
                                    "-c", "copy", "-movflags", "+faststart",
                                    str(final_video),
                                ]
                            else:
                                cmd = [
                                    "ffmpeg", "-y",
                                    "-i", str(tmp_streams[0]),
                                    "-c", "copy", "-movflags", "+faststart",
                                    str(final_video),
                                ]
                            ff_res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
                            if ff_res.returncode != 0 or not final_video.exists() or final_video.stat().st_size == 0:
                                err_tail = ff_res.stderr.decode("utf-8", errors="ignore")[-300:]
                                raise RuntimeError(f"FFmpeg 封装失败: {err_tail}")
                            used_bili_fast = True
                        elif download_audio:
                            src_audio = tmp_streams[0]
                            target_ext = "mp3" if audio_format == "mp3" else ("m4a" if audio_format == "m4a" else (req_fmts[0].get("ext") or "m4a"))
                            final_audio = prepared.with_suffix(f".{target_ext}")
                            if target_ext == "mp3":
                                cmd = ["ffmpeg", "-y", "-i", str(src_audio), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(final_audio)]
                                ff_res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                                if ff_res.returncode != 0:
                                    raise RuntimeError("FFmpeg MP3 转码失败")
                            elif target_ext == "m4a":
                                cmd = ["ffmpeg", "-y", "-i", str(src_audio), "-vn", "-c:a", "copy", str(final_audio)]
                                ff_res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
                                if ff_res.returncode != 0 or not final_audio.exists() or final_audio.stat().st_size == 0:
                                    cmd2 = ["ffmpeg", "-y", "-i", str(src_audio), "-vn", "-c:a", "aac", "-b:a", "192k", str(final_audio)]
                                    ff_res2 = subprocess.run(cmd2, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                                    if ff_res2.returncode != 0:
                                        raise RuntimeError("FFmpeg M4A 封装失败")
                            else:
                                if final_audio.exists():
                                    final_audio.unlink()
                                src_audio.rename(final_audio)
                            used_bili_fast = True
                except TransientNetworkError:
                    preserve_partials = True
                    if download_subs and clean_srt:
                        for sc in Path(output_dir).glob(f"*[{vid}]*"):
                            if sc.suffix.lower() in (".srt", ".vtt", ".ass", ".ssa", ".json"):
                                try:
                                    clean_subtitle_file_to_pure_srt(sc)
                                except Exception:
                                    pass
                    raise
                except Exception as exc:
                    append_log(f"[{vid}] 极速引擎回退原生下载: {exc}")
                    used_bili_fast = False
                finally:
                    for tf in tmp_streams:
                        paths = [tf]
                        if not preserve_partials and not STOP_EVENT.is_set():
                            paths.extend((
                                tf.with_name(tf.name + ".part"),
                                tf.with_name(tf.name + ".part.json"),
                                tf.with_name(tf.name + ".part.json.tmp"),
                            ))
                        for p_rm in paths:
                            if p_rm.exists():
                                try:
                                    p_rm.unlink()
                                except OSError:
                                    pass

            if STOP_EVENT.is_set():
                return {
                    "title": title,
                    "video_id": vid,
                    "status": "pending",
                    "lang": f"{chosen_lang} ({tier_label})" if chosen_lang else "",
                    "source_type": "已停止",
                    "output_file": "",
                    "error": "用户已停止；已完成的 B 站分片会在重试时接续",
                }

            # Fallback / standard yt-dlp path (YouTube, 1-thread mode, HLS fragments, or Range unsupported)
            if not used_bili_fast and (need_media or info.get("requested_subtitles")):
                if platform == "bilibili" and bili_cdn_optimize and req_fmts:
                    base_hdrs = dict(base_opts.get("http_headers") or {})
                    for fmt in req_fmts:
                        if fmt.get("url") and not fmt.get("fragments"):
                            best_u, best_h = probe_fastest_bili_cdn(str(fmt["url"]), base_hdrs)
                            if best_u != fmt["url"]:
                                append_log(f"[{vid}] CDN 节点切换: {best_h}")
                                fmt["url"] = best_u
                try:
                    ydl.process_info(info)
                except Exception as exc:
                    if isinstance(exc, DownloadStopped):
                        raise
                    # Clean any already-written subtitle files even if media download failed
                    if download_subs and clean_srt:
                        for sc in Path(output_dir).glob(f"*[{vid}]*"):
                            if sc.suffix.lower() in (".srt", ".vtt", ".ass", ".ssa", ".json"):
                                try:
                                    clean_subtitle_file_to_pure_srt(sc)
                                except Exception:
                                    pass
                    classified = classify_ytdlp_failure(f"{logger.combined_text()}\n{exc}", platform)
                    if classified:
                        raise classified from exc
                    raise

        after_files = set(os.listdir(output_dir))
        new_files = sorted(after_files - before_files)

        # Clean downloaded subtitle files into pure .srt
        cleaned_srt_path: Path | None = None
        if download_subs:
            sub_candidates = [
                Path(output_dir) / name
                for name in new_files
                if f"[{vid}]" in name and Path(name).suffix.lower() in (".srt", ".vtt", ".ass", ".ssa", ".json")
            ]
            if not sub_candidates:
                # Fallback scan by video_id
                existing_now = find_existing_outputs(output_dir, vid)
                if existing_now["srt"]:
                    sub_candidates = [Path(existing_now["srt"][0])]

            for sc in sub_candidates:
                if clean_srt:
                    cleaned_srt_path = clean_subtitle_file_to_pure_srt(sc)
                elif sc.suffix.lower() == ".srt":
                    cleaned_srt_path = sc

        # Check outputs on disk
        outputs = find_existing_outputs(output_dir, vid)

        # If BOTH video and audio are selected, ensure a standalone audio file (.m4a/.mp3) is also saved
        if download_video and download_audio and outputs["video"] and not outputs["audio"]:
            _emit({"progress": 99.0, "stage": "正在分离并保存独立音频...", "speed_str": "", "eta_str": ""})
            extracted = extract_standalone_audio_from_video(Path(outputs["video"][0]), audio_format)
            if extracted:
                outputs = find_existing_outputs(output_dir, vid)

        produced_names: list[str] = []
        if cleaned_srt_path and cleaned_srt_path.exists() and cleaned_srt_path.stat().st_size > 0:
            produced_names.append(cleaned_srt_path.name)
        elif download_subs and outputs["srt"]:
            produced_names.append(os.path.basename(outputs["srt"][0]))

        if download_video and outputs["video"]:
            produced_names.append(os.path.basename(outputs["video"][0]))
        if download_audio and outputs["audio"]:
            produced_names.append(os.path.basename(outputs["audio"][0]))

        if not produced_names:
            classified = classify_ytdlp_failure(logger.combined_text(), platform)
            if classified:
                raise classified
            if download_subs and not need_media and sub_note:
                return {
                    "title": title,
                    "video_id": vid,
                    "status": "no_subs",
                    "lang": "",
                    "source_type": "",
                    "output_file": "",
                    "error": sub_note,
                    "progress": 100.0,
                    "stage": "无字幕",
                    "speed_str": "",
                    "size_str": "",
                    "eta_str": "",
                }
            raise RuntimeError("任务运行结束，但未在目录检测到输出文件")

        lang_display = f"{chosen_lang} ({tier_label})" if chosen_lang else (sub_note or "仅音视频")
        source_type = ("自动字幕" if is_auto else "人工字幕") if chosen_lang else "媒体"
        if clean_srt and cleaned_srt_path:
            source_type += "·纯SRT"

        return {
            "title": title,
            "video_id": vid,
            "status": "completed",
            "lang": lang_display,
            "source_type": source_type,
            "output_file": " + ".join(produced_names),
            "error": "",
            "progress": 100.0,
            "stage": "已完成",
            "speed_str": "",
            "size_str": "",
            "eta_str": "",
            "audio_track": audio_track,
        }
    finally:
        if tmp_cookie and tmp_cookie.exists():
            try:
                tmp_cookie.unlink()
            except OSError:
                pass


def wait_if_paused_or_stopped() -> bool:
    while PAUSE_EVENT.is_set() and not STOP_EVENT.is_set():
        time.sleep(0.25)
    return not STOP_EVENT.is_set()


def ensure_worker_running() -> None:
    global WORKER_THREAD
    if WORKER_THREAD is None or not WORKER_THREAD.is_alive():
        WORKER_THREAD = threading.Thread(target=worker_loop, daemon=True)
        WORKER_THREAD.start()


def check_skip_existing(output_dir: str, vid: str, download_subs: bool, download_video: bool, download_audio: bool, prefer_english_audio: bool = False, prior_audio_track: dict | None = None) -> list[str] | None:
    if not vid:
        return None
    existing = find_existing_outputs(output_dir, vid)
    matched: list[str] = []
    if download_subs:
        if not existing["srt"]:
            return None
        matched.append(os.path.basename(existing["srt"][0]))
    if download_video:
        if not existing["video"]:
            return None
        matched.append(os.path.basename(existing["video"][0]))
    if download_audio:
        if not existing["audio"]:
            return None
        if prefer_english_audio:
            language = str((prior_audio_track or {}).get("language") or "unknown").casefold()
            if not language.startswith("en"):
                return None
        matched.append(os.path.basename(existing["audio"][0]))
    return matched if matched else None


def worker_loop() -> None:
    append_log("批量任务启动（单队列模式，支持 YouTube + B站 与纯 SRT 清洗）")
    try:
        while not STOP_EVENT.is_set():
            if not wait_if_paused_or_stopped():
                break

            with STATE_LOCK:
                next_idx = None
                for i, t in enumerate(STATE["tasks"]):
                    if t["status"] == "pending":
                        next_idx = i
                        break
                if next_idx is None:
                    STATE["status"] = "finished"
                    STATE["current_index"] = -1
                    STATE["pause_reason"] = ""
                    STATE["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    save_state_to_disk()
                    break
                STATE["current_index"] = next_idx
                STATE["tasks"][next_idx]["status"] = "running"
                STATE["tasks"][next_idx]["error"] = ""
                task = dict(STATE["tasks"][next_idx])
                output_dir = STATE["output_dir"]
                delay_sec = float(STATE["delay_sec"])
                priority_mode = STATE["priority_mode"]
                skip_existing = bool(STATE["skip_existing"])
                download_subs = bool(STATE["download_subs"])
                download_video = bool(STATE["download_video"])
                download_audio = bool(STATE["download_audio"])
                max_height = str(STATE["max_height"])
                audio_format = str(STATE["audio_format"])
                clean_srt = bool(STATE["clean_srt"])
                bili_threads = int(STATE.get("bili_threads", 12))
                bili_cdn_optimize = bool(STATE.get("bili_cdn_optimize", True))
                prefer_english_audio = bool(STATE.get("prefer_english_audio", True))

            vid = task["video_id"]
            url = task["url"]
            platform = task.get("platform", "youtube")

            if skip_existing and vid:
                skipped_files = check_skip_existing(output_dir, vid, download_subs, download_video, download_audio, prefer_english_audio, task.get("audio_track"))
                if skipped_files:
                    with STATE_LOCK:
                        STATE["tasks"][next_idx].update(
                            {
                                "status": "skipped",
                                "title": skipped_files[0],
                                "output_file": " + ".join(skipped_files),
                                "lang": "本地已有",
                                "source_type": "跳过",
                                "error": "",
                            }
                        )
                    append_log(f"[{next_idx + 1}] 已跳过（本地已有）: {' + '.join(skipped_files)}")
                    save_state_to_disk()
                    continue

            append_log(f"[{next_idx + 1}] [{platform.upper()}] 开始处理: {url}")

            def _update_task_progress(p: dict[str, Any], idx: int = next_idx) -> None:
                with STATE_LOCK:
                    if 0 <= idx < len(STATE["tasks"]):
                        STATE["tasks"][idx].update(p)

            _update_task_progress({"progress": 2.0, "stage": "正在解析视频与字幕信息...", "speed_str": "", "size_str": "", "eta_str": ""})

            max_attempts = 4
            backoff = [15, 35, 70]
            outcome_done = False

            for attempt in range(1, max_attempts + 1):
                if not wait_if_paused_or_stopped():
                    break

                with STATE_LOCK:
                    use_cookies_now = bool(STATE["use_cookies"])
                cookie_path = get_cookie_path(platform) if use_cookies_now else None

                try:
                    res = download_one_task(
                        url=url,
                        platform=platform,
                        video_id=vid,
                        output_dir=output_dir,
                        cookie_path=cookie_path,
                        priority_mode=priority_mode,
                        download_subs=download_subs,
                        download_video=download_video,
                        download_audio=download_audio,
                        max_height=max_height,
                        audio_format=audio_format,
                        clean_srt=clean_srt,
                        bili_threads=bili_threads,
                        bili_cdn_optimize=bili_cdn_optimize,
                        prefer_english_audio=prefer_english_audio,
                        progress_cb=_update_task_progress,
                    )
                    with STATE_LOCK:
                        STATE["tasks"][next_idx].update(res)
                    if res["status"] == "completed":
                        append_log(f"[{next_idx + 1}] 成功 [{res['source_type']} {res['lang']}]: {res['output_file']}")
                    elif res["status"] == "pending" and STOP_EVENT.is_set():
                        append_log(f"[{next_idx + 1}] 已停止并保留待续任务: {url}")
                    else:
                        append_log(f"[{next_idx + 1}] 无字幕: {res['title']} ({res['error']})")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except CookieAuthError as exc:
                    msg = str(exc)
                    append_log(f"[{next_idx + 1}] {msg} -> 已自动暂停，等待更新 {exc.platform} Cookie")
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "pending"
                        STATE["tasks"][next_idx]["error"] = f"等待上传新 {exc.platform} Cookie"
                        STATE["status"] = "paused"
                        STATE["cookie_needs_update"] = exc.platform
                        STATE["pause_reason"] = f"第 {next_idx + 1} 条 ({vid or url}) {msg}"
                        PAUSE_EVENT.set()
                    save_state_to_disk()
                    if not wait_if_paused_or_stopped():
                        break
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "running"
                        STATE["tasks"][next_idx]["error"] = ""
                    continue

                except DownloadStopped as exc:
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "pending"
                        STATE["tasks"][next_idx]["error"] = str(exc)
                    append_log(f"[{next_idx + 1}] 已停止并保留待续任务: {url}")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except RateLimitError:
                    if attempt < max_attempts and not STOP_EVENT.is_set():
                        wait_s = backoff[attempt - 1]
                        append_log(f"[{next_idx + 1}] 触发 429 限流，等待 {wait_s}s 后第 {attempt + 1}/{max_attempts} 次重试...")
                        with STATE_LOCK:
                            STATE["tasks"][next_idx]["error"] = f"触发429限流，{wait_s}s后重试({attempt}/{max_attempts})"
                        for _ in range(wait_s * 2):
                            if STOP_EVENT.is_set():
                                break
                            if PAUSE_EVENT.is_set():
                                if not wait_if_paused_or_stopped():
                                    break
                            time.sleep(0.5)
                        continue
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "failed"
                        STATE["tasks"][next_idx]["error"] = "多次触发 429 限流，请暂停等待或换 Cookie 后重试"
                    append_log(f"[{next_idx + 1}] 失败(429): {url}")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except MembersOnlyError as exc:
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "members_only"
                        STATE["tasks"][next_idx]["error"] = str(exc)
                    append_log(f"[{next_idx + 1}] 会员专享跳过: {url} -> {exc}")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except TransientNetworkError as exc:
                    net_wait = [5, 12, 25]
                    if attempt < max_attempts and not STOP_EVENT.is_set():
                        wait_s = net_wait[min(attempt - 1, len(net_wait) - 1)]
                        append_log(f"[{next_idx + 1}] {exc}，{wait_s}s 后第 {attempt + 1}/{max_attempts} 次断点续传...")
                        with STATE_LOCK:
                            STATE["tasks"][next_idx]["stage"] = f"网络中断，{wait_s}s后断点续传({attempt}/{max_attempts})"
                            STATE["tasks"][next_idx]["error"] = f"{exc}，{wait_s}s后自动续传"
                        for _ in range(wait_s * 2):
                            if STOP_EVENT.is_set():
                                break
                            if PAUSE_EVENT.is_set():
                                if not wait_if_paused_or_stopped():
                                    break
                            time.sleep(0.5)
                        continue
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "failed"
                        STATE["tasks"][next_idx]["error"] = f"{exc}（已保留 .part 断点，可点重试继续）"
                    append_log(f"[{next_idx + 1}] 失败(传输多次中断): {url}")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except VideoUnavailableError as exc:
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "failed"
                        STATE["tasks"][next_idx]["error"] = str(exc)
                    append_log(f"[{next_idx + 1}] 视频不可用: {url} -> {exc}")
                    save_state_to_disk()
                    outcome_done = True
                    break

                except Exception as exc:
                    last_err = str(exc)
                    with STATE_LOCK:
                        STATE["tasks"][next_idx]["status"] = "failed"
                        STATE["tasks"][next_idx]["error"] = last_err
                    append_log(f"[{next_idx + 1}] 失败: {url} -> {last_err}")
                    save_state_to_disk()
                    outcome_done = True
                    break

            if not outcome_done and STOP_EVENT.is_set():
                break

            if delay_sec > 0 and not STOP_EVENT.is_set():
                actual_sleep = max(0.5, delay_sec + random.uniform(-1.0, 1.5))
                steps = int(actual_sleep * 2)
                for _ in range(steps):
                    if STOP_EVENT.is_set():
                        break
                    if PAUSE_EVENT.is_set():
                        if not wait_if_paused_or_stopped():
                            break
                    time.sleep(0.5)

        if STOP_EVENT.is_set():
            with STATE_LOCK:
                for t in STATE["tasks"]:
                    if t["status"] == "running":
                        t["status"] = "pending"
                STATE["status"] = "stopped"
                STATE["pause_reason"] = ""
                STATE["current_index"] = -1
            save_state_to_disk()
            append_log("任务已被用户停止")
        else:
            append_log("全部队列任务处理完成！")
    except Exception as outer_exc:
        with STATE_LOCK:
            STATE["status"] = "stopped"
            STATE["current_index"] = -1
        save_state_to_disk()
        append_log(f"工作线程异常退出: {outer_exc}")


class StartRequest(BaseModel):
    urls_text: str
    output_dir: str = DEFAULT_OUTPUT_DIR
    delay_sec: float = 6.0
    priority_mode: str = "lang_first"
    skip_existing: bool = True
    use_cookies: bool = True
    download_subs: bool = True
    download_video: bool = False
    download_audio: bool = False
    max_height: str = "1080"
    audio_format: str = "m4a"
    prefer_english_audio: bool = True
    clean_srt: bool = True
    bili_threads: int = 12
    bili_cdn_optimize: bool = True


class TestCookieRequest(BaseModel):
    platform: str = "youtube"
    url: str = ""


class LearningExportRequest(BaseModel):
    video_id: str
    title: str = ""
    platform: str = ""


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(
        BASE_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


@app.get("/api/learning-assets/inbox")
def learning_assets_inbox() -> JSONResponse:
    root = learning_root()
    items = []
    inbox = root / "inbox"
    if inbox.is_dir():
        for directory in sorted(inbox.iterdir(), key=lambda item: item.name.casefold()):
            try:
                manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
                if manifest.get("schema_version") == 1:
                    items.append({"content_id": manifest.get("content_id"), "title": manifest.get("title"), "status": manifest.get("status")})
            except (OSError, ValueError, TypeError):
                continue
    return JSONResponse({"root": str(root), "items": items})


@app.post("/api/learning-assets/export-subtitles")
def export_subtitles_to_learning_inbox(req: LearningExportRequest) -> JSONResponse:
    """Copy completed subtitle files into the shared inbox; never copies media or credentials."""
    video_id = req.video_id.strip()
    if not video_id or any(char in video_id for char in "\\/:\x00"):
        raise HTTPException(status_code=400, detail="视频 ID 不正确")
    with STATE_LOCK:
        output_dir = str(STATE.get("output_dir") or DEFAULT_OUTPUT_DIR)
        task = next((dict(item) for item in STATE.get("tasks", []) if item.get("video_id") == video_id), {})
    outputs = find_existing_outputs(output_dir, video_id)
    subtitles = [Path(item) for item in outputs.get("srt", [])]
    if not subtitles:
        raise HTTPException(status_code=404, detail="没有找到该视频已下载的 SRT 字幕")
    raw_by_name = [(path.name, path.read_bytes()) for path in subtitles]
    combined_hash = sha256_bytes(b"\\n".join(name.encode("utf-8") + b"\\0" + raw for name, raw in raw_by_name))
    content_id = stable_content_id(req.platform or task.get("platform") or "unknown", video_id, combined_hash)
    root = learning_root()
    package = root / "inbox" / content_id
    source_dir = package / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    assets = []
    for index, (name, raw) in enumerate(raw_by_name, 1):
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name)[:140] or f"subtitle-{index}.srt"
        relative = f"source/{index:02d}-{safe_name}"
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name("." + target.name + ".tmp")
        temp.write_bytes(raw)
        os.replace(temp, target)
        assets.append({"role": "subtitle_original", "relative_path": relative})
    manifest = {
        "content_id": content_id, "content_revision": "1", "source_hash": combined_hash,
        "unitization_version": "v51-cue-unit-v1", "translation_revision": 0,
        "content_type": "subtitle", "title": req.title.strip() or task.get("title") or video_id,
        "category": str(req.platform or task.get("platform") or "unknown"),
        "original_language": "unknown", "source_platform": req.platform or task.get("platform") or "unknown",
        "source_id": video_id, "source_url": "", "assets": assets,
        "audio_track": task.get("audio_track") or {"track_id": None, "language": "unknown", "kind": "unknown", "audio_verified": False},
        "subtitle_origin": "unknown", "en_origin": "unknown", "zh_origin": "unknown",
        "alignment_status": "needs_review", "status": "needs_translation",
        "ready_for_reading": False, "ready_for_original_listening": False,
    }
    write_manifest(package, manifest)
    return JSONResponse({"ok": True, "content_id": content_id, "status": manifest["status"], "files": len(assets), "learning_root": str(root)})


@app.post("/api/upload-cookies")
async def upload_cookies(
    platform: str = Query("youtube"),
    file: UploadFile = File(...),
) -> JSONResponse:
    plat = "bilibili" if platform == "bilibili" else "youtube"
    raw = await file.read()
    text = raw.decode("utf-8", errors="ignore")
    if not text.strip():
        raise HTTPException(status_code=400, detail="上传的 Cookie 文件为空")

    converted = convert_raw_cookie_if_needed(text, plat)
    target = BILI_COOKIE_PATH if plat == "bilibili" else YT_COOKIE_PATH
    target.write_text(converted, encoding="utf-8")

    all_info = get_all_cookie_info()
    plat_info = all_info[plat]
    with STATE_LOCK:
        if STATE["cookie_needs_update"] == plat:
            STATE["cookie_needs_update"] = ""
        if STATE["status"] == "paused":
            label = "B站" if plat == "bilibili" else "YouTube"
            STATE["pause_reason"] = f"新 {label} Cookie 已上传就绪！请点击「继续下载」恢复队列。"
    append_log(f"已热更新 {'B站' if plat == 'bilibili' else 'YouTube'} Cookie: {file.filename}（有效条目 {plat_info['lines']} 条）")
    save_state_to_disk()
    return JSONResponse({"ok": True, "platform": plat, "cookies": all_info})


@app.post("/api/test-cookie")
def test_cookie(req: TestCookieRequest) -> JSONResponse:
    plat = "bilibili" if req.platform == "bilibili" else "youtube"
    cookie_path = get_cookie_path(plat)
    if not cookie_path:
        label = "B站" if plat == "bilibili" else "YouTube"
        return JSONResponse({"ok": False, "status": "missing", "message": f"未找到 {label} Cookie 文件，请先上传"})

    test_url = req.url.strip() or (
        "https://www.bilibili.com/video/BV1YGRbBuEBo"
        if plat == "bilibili"
        else "https://www.youtube.com/watch?v=B_sTYqFvHPI"
    )
    tmp_cookie = make_readonly_cookie_copy(cookie_path)
    logger = _CaptureLogger(f"{plat}_test")
    try:
        opts: dict[str, Any] = {
            "skip_download": True,
            "ignore_no_formats_error": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "quiet": True,
            "no_warnings": False,
            "noplaylist": True,
            "socket_timeout": 15,
            "logger": logger,
        }
        if tmp_cookie:
            opts["cookiefile"] = str(tmp_cookie)
        if plat == "youtube" and DENO_PATH.exists():
            opts["js_runtimes"] = {"deno": {"path": str(DENO_PATH)}}
        if plat == "bilibili":
            opts["http_headers"] = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Referer": "https://www.bilibili.com/",
            }

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(test_url, download=False)
        classified = classify_ytdlp_failure(logger.combined_text(), plat)
        if classified:
            return JSONResponse({"ok": False, "status": "invalid", "message": str(classified)})

        subs = {k: v for k, v in ((info or {}).get("subtitles") or {}).items() if k.lower() not in EXCLUDED_SUB_LANGS}
        auto = {k: v for k, v in ((info or {}).get("automatic_captions") or {}).items() if k.lower() not in EXCLUDED_SUB_LANGS}
        if plat == "youtube" and len(subs) + len(auto) == 0:
            return JSONResponse({"ok": False, "status": "empty", "message": "未读取到字幕轨道，可能触发人机验证或限流"})
        return JSONResponse(
            {
                "ok": True,
                "status": "valid",
                "message": f"{'B站' if plat == 'bilibili' else 'YouTube'} Cookie 有效！成功解析《{(info or {}).get('title', '')[:30]}》（字幕语种 {len(subs) + len(auto)} 个）",
            }
        )
    except Exception as exc:
        classified = classify_ytdlp_failure(f"{logger.combined_text()}\n{exc}", plat)
        return JSONResponse({"ok": False, "status": "error", "message": str(classified or exc)})
    finally:
        if tmp_cookie and tmp_cookie.exists():
            try:
                tmp_cookie.unlink()
            except OSError:
                pass


@app.post("/api/start")
def start_batch(req: StartRequest) -> JSONResponse:
    global WORKER_THREAD
    if not (req.download_subs or req.download_video or req.download_audio):
        raise HTTPException(status_code=400, detail="请至少勾选「下载字幕」「下载视频」「下载音频」中的一项")

    with STATE_LOCK:
        if STATE["status"] in ("running", "paused"):
            raise HTTPException(status_code=409, detail="已有任务正在运行或暂停中，请先停止或点击继续")
        items = normalize_urls(req.urls_text)
        if not items:
            raise HTTPException(status_code=400, detail="未检测到有效的 YouTube 或 B站 视频链接")

        STATE["urls_text"] = req.urls_text
        STATE["output_dir"] = req.output_dir.strip() or DEFAULT_OUTPUT_DIR
        STATE["delay_sec"] = max(0.0, min(60.0, float(req.delay_sec)))
        STATE["priority_mode"] = req.priority_mode if req.priority_mode in ("lang_first", "manual_first") else "lang_first"
        STATE["skip_existing"] = bool(req.skip_existing)
        STATE["use_cookies"] = bool(req.use_cookies)
        STATE["download_subs"] = bool(req.download_subs)
        STATE["download_video"] = bool(req.download_video)
        STATE["download_audio"] = bool(req.download_audio)
        STATE["max_height"] = req.max_height if req.max_height in ("best", "1080", "720", "480") else "1080"
        STATE["audio_format"] = req.audio_format if req.audio_format in ("best", "m4a", "mp3") else "m4a"
        STATE["prefer_english_audio"] = bool(req.prefer_english_audio)
        STATE["clean_srt"] = bool(req.clean_srt)
        STATE["bili_threads"] = max(1, min(16, int(req.bili_threads)))
        STATE["bili_cdn_optimize"] = bool(req.bili_cdn_optimize)

        STATE["status"] = "running"
        STATE["pause_reason"] = ""
        STATE["cookie_needs_update"] = ""
        STATE["started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        STATE["finished_at"] = None
        STATE["current_index"] = -1
        STATE["logs"] = []
        STATE["tasks"] = [
            {
                "index": i + 1,
                "platform": item["platform"],
                "url": item["url"],
                "video_id": item["video_id"],
                "title": "",
                "status": "pending",
                "lang": "",
                "source_type": "",
                "output_file": "",
                "error": "",
                "progress": 0.0,
                "stage": "",
                "speed_str": "",
                "size_str": "",
                "eta_str": "",
            }
            for i, item in enumerate(items)
        ]

    PAUSE_EVENT.clear()
    STOP_EVENT.clear()
    save_state_to_disk()
    WORKER_THREAD = threading.Thread(target=worker_loop, daemon=True)
    WORKER_THREAD.start()
    return JSONResponse({"ok": True, "total": len(items)})


@app.post("/api/pause")
def pause_or_resume() -> JSONResponse:
    with STATE_LOCK:
        if STATE["status"] == "running":
            PAUSE_EVENT.set()
            STATE["status"] = "paused"
            STATE["pause_reason"] = "用户手动暂停中，可直接上传新 Cookie 后点击「继续下载」。"
            append_log("已暂停队列（可热更新 YouTube / B站 Cookie 后继续）")
        elif STATE["status"] == "paused":
            PAUSE_EVENT.clear()
            STOP_EVENT.clear()
            STATE["status"] = "running"
            STATE["pause_reason"] = ""
            STATE["cookie_needs_update"] = ""
            ensure_worker_running()
            append_log("已恢复队列继续下载")
        status_now = STATE["status"]
    save_state_to_disk()
    return JSONResponse({"ok": True, "status": status_now})


@app.post("/api/stop")
def stop_batch() -> JSONResponse:
    STOP_EVENT.set()
    PAUSE_EVENT.clear()
    return JSONResponse({"ok": True})


@app.post("/api/clear")
def clear_board() -> JSONResponse:
    with STATE_LOCK:
        if STATE["status"] in ("running", "paused"):
            raise HTTPException(status_code=409, detail="任务运行或暂停中，请先停止后再清空记录")
        STATE["status"] = "idle"
        STATE["pause_reason"] = ""
        STATE["cookie_needs_update"] = ""
        STATE["current_index"] = -1
        STATE["started_at"] = None
        STATE["finished_at"] = None
        STATE["urls_text"] = ""
        STATE["tasks"] = []
        STATE["logs"] = []
    save_state_to_disk()
    return JSONResponse({"ok": True})


@app.post("/api/retry-failed")
def retry_failed() -> JSONResponse:
    global WORKER_THREAD
    with STATE_LOCK:
        if STATE["status"] in ("running", "paused"):
            raise HTTPException(status_code=409, detail="任务运行或暂停中，请先停止或直接继续")
        count = 0
        for t in STATE["tasks"]:
            if t["status"] in ("failed", "no_subs", "members_only", "pending"):
                t["status"] = "pending"
                t["error"] = ""
                count += 1
        if count == 0:
            return JSONResponse({"ok": True, "retried": 0})
        STATE["status"] = "running"
        STATE["pause_reason"] = ""
        STATE["cookie_needs_update"] = ""
        STATE["finished_at"] = None

    PAUSE_EVENT.clear()
    STOP_EVENT.clear()
    save_state_to_disk()
    WORKER_THREAD = threading.Thread(target=worker_loop, daemon=True)
    WORKER_THREAD.start()
    return JSONResponse({"ok": True, "retried": count})


@app.get("/api/status")
def get_status() -> JSONResponse:
    with STATE_LOCK:
        tasks = list(STATE["tasks"])
        counts = {
            "total": len(tasks),
            "pending": sum(1 for t in tasks if t["status"] == "pending"),
            "running": sum(1 for t in tasks if t["status"] == "running"),
            "completed": sum(1 for t in tasks if t["status"] == "completed"),
            "skipped": sum(1 for t in tasks if t["status"] == "skipped"),
            "no_subs": sum(1 for t in tasks if t["status"] == "no_subs"),
            "members_only": sum(1 for t in tasks if t["status"] == "members_only"),
            "failed": sum(1 for t in tasks if t["status"] == "failed"),
        }
        payload = {
            "status": STATE["status"],
            "pause_reason": STATE["pause_reason"],
            "cookie_needs_update": STATE["cookie_needs_update"],
            "output_dir": STATE["output_dir"],
            "delay_sec": STATE["delay_sec"],
            "priority_mode": STATE["priority_mode"],
            "skip_existing": STATE["skip_existing"],
            "use_cookies": STATE["use_cookies"],
            "download_subs": STATE["download_subs"],
            "download_video": STATE["download_video"],
            "download_audio": STATE["download_audio"],
            "max_height": STATE["max_height"],
            "audio_format": STATE["audio_format"],
            "prefer_english_audio": STATE.get("prefer_english_audio", True),
            "clean_srt": STATE["clean_srt"],
            "bili_threads": STATE.get("bili_threads", 12),
            "bili_cdn_optimize": STATE.get("bili_cdn_optimize", True),
            "current_index": STATE["current_index"],
            "started_at": STATE["started_at"],
            "finished_at": STATE["finished_at"],
            "urls_text": STATE["urls_text"],
            "counts": counts,
            "tasks": tasks,
            "logs": list(STATE["logs"]),
            "cookies": get_all_cookie_info(),
            "yt_dlp_version": yt_dlp.version.__version__,
        }
    return JSONResponse(payload)


@app.get("/api/export-missing", response_class=PlainTextResponse)
def export_missing() -> str:
    with STATE_LOCK:
        urls = [
            t["url"]
            for t in STATE["tasks"]
            if t["status"] in ("failed", "pending", "no_subs", "members_only")
        ]
    return "\n".join(urls)


load_state_from_disk()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
