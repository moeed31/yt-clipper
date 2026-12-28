import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np
import requests
from faster_whisper import WhisperModel
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ==============================================================================
# 0. LOGGING & RUNTIME CONFIGURATION
# ==============================================================================
sys.stdout.reconfigure(line_buffering=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("yt_clipper")


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GEMINI_PREFERRED_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
WHISPER_MODEL_SIZE = os.environ.get("WHISPER_MODEL", "small").strip() or "small"
VIRAL_OVERRIDE_VIEWS = env_int("VIRAL_OVERRIDE_VIEWS", 150000)
USE_POT_PROVIDER = env_bool("USE_POT_PROVIDER", True)
SHORTS_COUNT = max(0, min(4, env_int("SHORTS_COUNT", 1)))
PUBLISH_16X9_RECAP = env_bool("PUBLISH_16X9_RECAP", True)
IG_STAGE_BRANCH = "ig-stage-tmp"

# The Rippers Gaming visual palette (RGB for Pillow; BGR hex strings for ASS)
BRAND_DARK_RGB = (11, 11, 13)
BRAND_ACCENT_RGB = (0, 123, 255)
BRAND_YELLOW_RGB = (255, 224, 0)
BRAND_WHITE_RGB = (255, 255, 255)
BRAND_HANDLE = "@THERIPPERSGAMING"

PROCESSED_FILE = Path("processed_vods.txt")
PLAYLIST_CACHE_FILE = Path("playlists.json")
LOGO_PATH = Path("logo.png").resolve()
CUSTOM_FONTS_DIR = Path("assets/fonts").resolve()
WORK_DIR = Path("work_dir").resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)


# ==============================================================================
# 1. GAME CONFIGURATION (ENGLISH-FIRST DEFAULT ROTATION: VALORANT + CS2)
# ==============================================================================
GAME_CONFIG: dict[str, dict[str, Any]] = {
    "valorant": {
        "name": "VALORANT",
        "type": "tactical",
        "accent_color": (255, 70, 85),
        "ass_accent": "&H005546FF",
        "queries": [
            "VCT Americas Masters Champions full match map English VOD",
            "Valorant Champions Tour Grand Final full map English",
            "VCT EMEA Pacific Playoffs full match highlight English VOD",
            "Valorant pro tournament full match map gameplay",
        ],
        "playlist_title": "VALORANT Pro Highlights & Full Match Recaps",
        "hashtags": ["#Valorant", "#VCT", "#ValorantClips", "#ValorantEsports", "#Gaming"],
    },
    "cs2": {
        "name": "Counter-Strike 2",
        "type": "tactical",
        "accent_color": (245, 158, 11),
        "ass_accent": "&H000B9EF5",
        "queries": [
            "CS2 ESL Pro League BLAST Premier full map match English",
            "CS2 Major Playoffs full match highlight English VOD",
            "IEM Katowice Cologne CS2 full map match English",
            "Counter-Strike 2 tournament grand final full map VOD",
        ],
        "playlist_title": "CS2 Pro Match Recaps & Best Clutches",
        "hashtags": ["#CS2", "#CounterStrike2", "#CS2Clips", "#ESL", "#Esports"],
    },
    "apex": {
        "name": "Apex Legends",
        "type": "battle_royale",
        "accent_color": (220, 38, 38),
        "ass_accent": "&H002626DC",
        "queries": [
            "ALGS Apex Legends Global Series Finals full match English VOD",
            "ALGS Pro League Match Point Finals full game English",
            "Apex Legends ALGS Championship full match gameplay",
        ],
        "playlist_title": "Apex Legends ALGS Final Circles & Best Fights",
        "hashtags": ["#ApexLegends", "#ALGS", "#ApexClips", "#BattleRoyale", "#Esports"],
    },
    "pubg": {
        "name": "PUBG Battlegrounds",
        "type": "battle_royale",
        "accent_color": (234, 179, 8),
        "ass_accent": "&H0008B3EA",
        "queries": [
            "PUBG Global Series PGS PGC Grand Finals full match English VOD",
            "PUBG Nations Cup Global Championship full match English",
        ],
        "playlist_title": "PUBG Tournament Final Circles & Recaps",
        "hashtags": ["#PUBG", "#PUBGEsports", "#BattleRoyale", "#PUBGClips", "#Gaming"],
    },
    "fortnite": {
        "name": "Fortnite",
        "type": "battle_royale",
        "accent_color": (56, 189, 248),
        "ass_accent": "&H00F8BD38",
        "queries": [
            "FNCS Fortnite Championship Series Grand Finals full game English",
            "FNCS Global Championship full game highlights English VOD",
        ],
        "playlist_title": "Fortnite FNCS Endgames & Best Fights",
        "hashtags": ["#Fortnite", "#FNCS", "#FortniteClips", "#FortniteCompetitive", "#Gaming"],
    },
    "r6": {
        "name": "Rainbow Six Siege",
        "type": "tactical",
        "accent_color": (59, 130, 246),
        "ass_accent": "&H00F6823B",
        "queries": [
            "Rainbow Six Siege Six Invitational full match English",
            "BLAST R6 Major Playoffs full map VOD English",
        ],
        "playlist_title": "Rainbow Six Siege Pro Recaps",
        "hashtags": ["#R6Siege", "#RainbowSixSiege", "#R6Esports", "#FPS", "#Gaming"],
    },
    "cod": {
        "name": "Call of Duty",
        "type": "tactical",
        "accent_color": (34, 197, 94),
        "ass_accent": "&H005EC522",
        "queries": [
            "Call of Duty League CDL Major full match English",
            "CDL Championship Weekend full series match",
        ],
        "playlist_title": "Call of Duty League Match Recaps",
        "hashtags": ["#CallOfDuty", "#CDL", "#CODLeague", "#CODClips", "#Esports"],
    },
    "tekken": {
        "name": "Tekken 8",
        "type": "tactical",
        "accent_color": (168, 85, 247),
        "ass_accent": "&H00F755A8",
        "queries": [
            "Tekken 8 World Tour TWT Top 8 Grand Finals full set English",
            "EVO Tekken 8 Finals full match set English",
        ],
        "playlist_title": "Tekken 8 Tournament Sets & Highlights",
        "hashtags": ["#Tekken8", "#TWT", "#FightingGames", "#FGC", "#Esports"],
    },
    "lol": {
        "name": "League of Legends",
        "type": "tactical",
        "accent_color": (14, 165, 233),
        "ass_accent": "&H00E9A50E",
        "queries": [
            "LCK LEC Worlds League of Legends full game match VOD English",
            "LoL Esports MSI Worlds Playoffs full match English",
        ],
        "playlist_title": "League of Legends Pro Match Recaps",
        "hashtags": ["#LeagueOfLegends", "#LoLEsports", "#LCK", "#Worlds", "#Gaming"],
    },
}

BANNED_FALLBACK_PHRASES = [
    "unreal pro clutch",
    "how did he survive this",
    "200 iq tournament play",
    "insane final moments",
    "absolute cinema",
    "wait for the clutch",
]

NON_LATIN_CHAR_REPLACEMENTS = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2026": "...",
    "\u2022": "|",
    "\u00b7": "|",
    "\u00d7": "x",
    "\u00a0": " ",
    "\u200b": "",
    "\u200c": "",
    "\u200d": "",
    "\ufeff": "",
    "\uff1a": ":",
    "\uff5c": "|",
    "\u3010": "[",
    "\u3011": "]",
    "\uff01": "!",
    "\uff1f": "?",
    "\uff06": "&",
    "\uff0d": "-",
    "\u2605": "*",
    "\u25cf": "|",
}

ASS_NEWLINE = r"\N"


# ==============================================================================
# 2. HTTP SESSION, TEXT SANITIZATION & FONT ENGINE (FIXES MISSING-GLYPH BOXES)
# ==============================================================================
def build_http_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD", "POST"),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


HTTP = build_http_session()


def sanitize_for_render(text: str, max_len: int = 0, allow_ass_safe: bool = True) -> str:
    """
    Guarantees zero tofu/missing-glyph boxes in Pillow thumbnails and libass video overlays.
    Converts typographic punctuation to ASCII equivalents, strips emojis and non-ASCII
    glyphs unsupported by Latin TrueType fonts, and removes ASS control characters.
    """
    if not text:
        return ""
    s = str(text)
    for src, dst in NON_LATIN_CHAR_REPLACEMENTS.items():
        s = s.replace(src, dst)
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ascii", "ignore").decode("ascii")
    if allow_ass_safe:
        s = s.replace("{", "").replace("}", "").replace("\\", "")
    # Keep printable ASCII only (0x20 - 0x7E)
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rsplit(" ", 1)[0].strip() or s[:max_len].strip()
    return s


def sanitize_for_platform(text: str, max_len: int = 0) -> str:
    """Cleans control characters and normalizes whitespace while keeping standard emojis for YouTube/FB/IG."""
    if not text:
        return ""
    s = str(text).replace("\u00a0", " ").replace("\ufeff", "").replace("\u200b", "")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def is_mostly_english_text(text: str) -> bool:
    alpha_chars = [c for c in (text or "") if c.isalpha()]
    if not alpha_chars:
        return False
    ascii_alpha = sum(1 for c in alpha_chars if "a" <= c.lower() <= "z")
    return (ascii_alpha / len(alpha_chars)) >= 0.80


def find_bold_font() -> tuple[Optional[Path], str]:
    """
    Selects the sharpest available bold display font for both Pillow and libass.
    Returns (Path_to_ttf_or_None, libass_family_name).
    """
    candidates: list[tuple[Path, str]] = []
    if CUSTOM_FONTS_DIR.exists():
        for name, fam in [
            ("Anton-Regular.ttf", "Anton"),
            ("Montserrat-ExtraBold.ttf", "Montserrat ExtraBold"),
            ("Montserrat-Bold.ttf", "Montserrat"),
            ("BebasNeue-Regular.ttf", "Bebas Neue"),
            ("Oswald-Bold.ttf", "Oswald"),
        ]:
            candidates.append((CUSTOM_FONTS_DIR / name, fam))

    candidates.extend([
        (Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"), "Liberation Sans"),
        (Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"), "Liberation Sans"),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), "DejaVu Sans"),
        (Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"), "FreeSans"),
    ])

    for path, family in candidates:
        if path.exists():
            return path, family
    return None, "DejaVu Sans"


FONT_PATH, ASS_FONT_NAME = find_bold_font()


def load_pil_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if FONT_PATH and FONT_PATH.exists():
        try:
            return ImageFont.truetype(str(FONT_PATH), size=size)
        except Exception:
            pass
    return ImageFont.load_default()


def fit_wrapped_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int,
    max_lines: int = 2,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, list[str], int]:
    """Dynamically shrinks font size and wraps text so it strictly fits inside max_width and max_lines."""
    clean = sanitize_for_render(text)
    if not clean:
        clean = "PRO HIGHLIGHT"

    for sz in range(start_size, min_size - 1, -2):
        font = load_pil_font(sz)
        avg_char_w = max(6.0, sz * 0.56)
        wrap_chars = max(8, int(max_width / avg_char_w))
        lines = textwrap.wrap(clean, width=wrap_chars)
        if not lines:
            lines = [clean]
        if len(lines) <= max_lines:
            fits_all = True
            for ln in lines:
                bbox = draw.textbbox((0, 0), ln, font=font)
                if (bbox[2] - bbox[0]) > max_width:
                    fits_all = False
                    break
            if fits_all:
                return font, lines, int(sz * 1.18)

    font = load_pil_font(min_size)
    wrap_chars = max(10, int(max_width / max(6.0, min_size * 0.56)))
    lines = textwrap.wrap(clean, width=wrap_chars)[:max_lines]
    if lines and len(textwrap.wrap(clean, width=wrap_chars)) > max_lines:
        lines[-1] = lines[-1][: max(3, len(lines[-1]) - 3)].rstrip() + "..."
    return font, lines or [clean[:24]], int(min_size * 1.18)


def wrap_ass_text(text: str, max_chars_per_line: int = 24, max_lines: int = 2) -> str:
    clean = sanitize_for_render(text)
    if not clean:
        return ""
    lines = textwrap.wrap(clean, width=max_chars_per_line)[:max_lines]
    return ASS_NEWLINE.join(lines)


def prepare_ass_fonts_dir() -> Optional[Path]:
    """Copies custom font into WORK_DIR/fonts so FFmpeg libass resolves fontsdir cleanly without path escaping."""
    if FONT_PATH and CUSTOM_FONTS_DIR.exists() and str(FONT_PATH).startswith(str(CUSTOM_FONTS_DIR)):
        local_fonts = WORK_DIR / "fonts"
        local_fonts.mkdir(parents=True, exist_ok=True)
        dst = local_fonts / FONT_PATH.name
        if not dst.exists():
            shutil.copy2(FONT_PATH, dst)
        return local_fonts
    return None


def get_video_duration(video_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(video_path.resolve()),
        ],
        timeout=30,
    ).decode().strip()
    return float(out)


def has_audio_stream(video_path: Path) -> bool:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(video_path.resolve()),
            ],
            timeout=20,
        ).decode().strip()
        return bool(out)
    except Exception:
        return False


# ==============================================================================
# 3. STATE TRACKING & GEMINI 3.5 FLASH-LITE CLIENT
# ==============================================================================
def load_processed_vods() -> set[str]:
    if not PROCESSED_FILE.exists():
        PROCESSED_FILE.write_text("", encoding="utf-8")
        return set()
    return {line.strip() for line in PROCESSED_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}


def mark_vod_processed(vod_id: str) -> None:
    if not vod_id or vod_id == "custom_vod":
        return
    processed = load_processed_vods()
    if vod_id not in processed:
        with open(PROCESSED_FILE, "a", encoding="utf-8") as f:
            f.write(f"{vod_id}\n")
        log.info("Marked VOD %s as processed immediately.", vod_id)


def get_enabled_game_keys() -> list[str]:
    raw = os.environ.get("ENABLED_GAMES", "valorant,cs2").strip().lower()
    keys = [k.strip() for k in raw.split(",") if k.strip() in GAME_CONFIG]
    return keys if keys else ["valorant", "cs2"]


def select_target_game() -> str:
    target = os.environ.get("TARGET_GAME", "auto").strip().lower()
    if target in GAME_CONFIG:
        return target
    enabled = get_enabled_game_keys()
    selected = enabled[len(load_processed_vods()) % len(enabled)]
    log.info("Auto-selected English-first game: %s (%s) from %s", GAME_CONFIG[selected]["name"], selected, enabled)
    return selected


def init_gemini() -> tuple[Optional[genai.Client], str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.warning("GEMINI_API_KEY is missing. AI highlight & SEO features will be disabled.")
        return None, GEMINI_PREFERRED_MODEL

    client = genai.Client(api_key=api_key)
    candidates = [
        GEMINI_PREFERRED_MODEL,
        "gemini-3.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
    ]
    seen_candidates: list[str] = []
    for c in candidates:
        if c and c not in seen_candidates:
            seen_candidates.append(c)

    try:
        available = {m.name.replace("models/", "") for m in client.models.list()}
        for c in seen_candidates:
            if c in available:
                log.info("Using active Gemini model: %s", c)
                return client, c
        for name in sorted(available):
            low = name.lower()
            if "flash" in low and all(x not in low for x in ("tts", "image", "embedding", "audio", "live")):
                log.info("Using discovered Gemini Flash model: %s", name)
                return client, name
    except Exception as exc:
        log.warning("Model list lookup failed (%s); trying %s directly.", exc, GEMINI_PREFERRED_MODEL)

    return client, GEMINI_PREFERRED_MODEL


def call_gemini_structured(
    client: genai.Client,
    model_name: str,
    contents: Any,
    schema: types.Schema,
    retries: int = 2,
) -> dict[str, Any]:
    """Calls Gemini with enforced JSON schema (no deprecated temperature/top_p/top_k params)."""
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 2):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                ),
            )
            raw_text = (resp.text or "").strip()
            if not raw_text:
                raise ValueError("Gemini returned empty text response.")
            raw_text = re.sub(r"^```(?:json)?|```$", "", raw_text, flags=re.MULTILINE).strip()
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
            return parsed
        except Exception as exc:
            last_err = exc
            log.warning("Gemini call failed (attempt %d/%d, model=%s): %s: %s", attempt, retries + 1, model_name, type(exc).__name__, exc)
            if attempt <= retries:
                time.sleep(5 * attempt)
    raise RuntimeError(f"Gemini structured call failed after {retries + 1} attempts: {last_err}")


# ==============================================================================
# 4. ENGLISH-FIRST / VIRAL-SCORED YOUTUBE VOD DISCOVERY & DOWNLOADER
# ==============================================================================
def get_ytdlp_base_args() -> list[str]:
    args = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        "--socket-timeout", "30",
        "--retries", "3",
        "--fragment-retries", "3",
    ]
    if USE_POT_PROVIDER:
        args.extend(["--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"])
    cookie_file = Path("cookies.txt").resolve()
    if cookie_file.exists() and cookie_file.stat().st_size > 40:
        args.extend(["--cookies", str(cookie_file)])
    return args


def compute_viral_score(title: str, duration: int, views: int, upload_date: str) -> float:
    score = 0.0
    # Log-like view score
    if views > 0:
        score += float(np.log10(max(10, views))) * 25.0
    # Single-map sweet spot (15-55 mins)
    if 900 <= duration <= 3300:
        score += 20.0
    elif 3300 < duration <= 5400:
        score += 8.0
    # Recency bonus
    if upload_date and len(upload_date) == 8 and upload_date.isdigit():
        try:
            dt = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
            age_days = max(0, (datetime.now(timezone.utc) - dt).days)
            if age_days <= 30:
                score += 25.0
            elif age_days <= 120:
                score += 15.0
            elif age_days <= 365:
                score += 5.0
        except ValueError:
            pass
    # English broadcast / major event signal
    t_low = title.lower()
    if any(k in t_low for k in ("grand final", "finals", "playoffs", "champions", "masters", "major", "english", "iem", "blast", "vct")):
        score += 12.0
    return score


def search_candidates_for_game(game_key: str, processed_ids: set[str]) -> list[dict[str, Any]]:
    game_info = GAME_CONFIG[game_key]
    queries = list(game_info["queries"])
    random.shuffle(queries)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for query in queries:
        log.info("Searching YouTube for %s: '%s'", game_info["name"], query)
        search_cmd = get_ytdlp_base_args() + ["--dump-json", "--flat-playlist", f"ytsearch25:{query}"]
        try:
            res = subprocess.run(search_cmd, capture_output=True, text=True, timeout=90)
        except Exception as exc:
            log.warning("Search query failed for '%s': %s", query, exc)
            continue

        for line in res.stdout.splitlines():
            try:
                data = json.loads(line)
                vid_id = data.get("id")
                if not vid_id or vid_id in processed_ids or vid_id in seen:
                    continue
                if (data.get("live_status") or "") in ("is_live", "is_upcoming"):
                    continue
                duration = int(data.get("duration") or 0)
                if not (720 <= duration <= 10800):
                    continue
                title = (data.get("title") or "").strip()
                views = int(data.get("view_count") or 0)
                upload_date = str(data.get("upload_date") or "")

                # Reject non-English title script unless it meets the viral override threshold
                if not is_mostly_english_text(title) and views < VIRAL_OVERRIDE_VIEWS:
                    continue

                seen.add(vid_id)
                candidates.append({
                    "id": vid_id,
                    "url": f"https://www.youtube.com/watch?v={vid_id}",
                    "title": title,
                    "duration": duration,
                    "views": views,
                    "score": compute_viral_score(title, duration, views, upload_date),
                })
            except Exception:
                continue

        if len(candidates) >= 10:
            break

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates


def verify_english_or_viral_metadata(url: str) -> Optional[dict[str, Any]]:
    """Checks lightweight metadata before downloading GBs of video."""
    cmd = get_ytdlp_base_args() + ["--dump-json", "--skip-download", url]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        info = json.loads(res.stdout.splitlines()[0])
    except Exception as exc:
        log.warning("Metadata pre-check failed for %s: %s", url, exc)
        return None

    lang = str(info.get("language") or "").strip().lower()
    views = int(info.get("view_count") or 0)
    title = str(info.get("title") or "").strip()

    if lang and not lang.startswith("en") and views < VIRAL_OVERRIDE_VIEWS:
        log.info("Skipping non-English VOD (%s, %d views < %d): %s", lang, views, VIRAL_OVERRIDE_VIEWS, title[:60])
        return None
    if not is_mostly_english_text(title) and views < VIRAL_OVERRIDE_VIEWS:
        log.info("Skipping non-Latin title VOD (%d views < %d): %s", views, VIRAL_OVERRIDE_VIEWS, title[:60])
        return None
    return info


def find_and_download_vod(initial_game_key: str) -> tuple[Path, dict[str, Any], str]:
    custom_url = os.environ.get("CUSTOM_VOD_URL", "").strip()
    processed_ids = load_processed_vods()
    output_template = str((WORK_DIR / "source_vod.%(ext)s").resolve())

    enabled_keys = get_enabled_game_keys()
    if initial_game_key in enabled_keys:
        start_idx = enabled_keys.index(initial_game_key)
        ordered_games = enabled_keys[start_idx:] + enabled_keys[:start_idx]
    else:
        ordered_games = [initial_game_key] + [k for k in enabled_keys if k != initial_game_key]

    for game_key in ordered_games:
        if custom_url:
            candidates = [{"id": "custom", "url": custom_url, "duration": 2400, "views": VIRAL_OVERRIDE_VIEWS, "title": "Custom VOD"}]
        else:
            candidates = search_candidates_for_game(game_key, processed_ids)

        if not candidates:
            log.warning("No English/viral VOD candidates found for %s; trying next enabled game.", GAME_CONFIG[game_key]["name"])
            continue

        log.info("Found %d ranked candidates for %s.", len(candidates), GAME_CONFIG[game_key]["name"])

        for cand in candidates[:6]:
            url = cand["url"]
            if not custom_url:
                pre_info = verify_english_or_viral_metadata(url)
                if not pre_info:
                    continue
                views = int(pre_info.get("view_count") or cand["views"])
                dur = int(pre_info.get("duration") or cand["duration"])
            else:
                views, dur = cand["views"], cand["duration"]

            # Clean stale source files before each attempt
            for old in WORK_DIR.glob("source_vod.*"):
                old.unlink(missing_ok=True)

            log.info("Downloading VOD (%d mins | %s views): %s", dur // 60, f"{views:,}", url)
            dl_cmd = get_ytdlp_base_args() + [
                "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
                "--merge-output-format", "mp4",
                "--concurrent-fragments", "8",
                "--write-info-json",
                "-o", output_template,
                url,
            ]
            try:
                proc = subprocess.run(dl_cmd, timeout=480)
            except subprocess.TimeoutExpired:
                log.warning("Download timed out for %s; trying next.", url)
                continue

            mp4_path = WORK_DIR / "source_vod.mp4"
            if not mp4_path.exists():
                alt = [p for p in WORK_DIR.glob("source_vod.*") if p.suffix in (".mkv", ".webm", ".mov")]
                if alt:
                    mp4_path = alt[0]

            info_path = WORK_DIR / "source_vod.info.json"
            if proc.returncode == 0 and mp4_path.exists() and mp4_path.stat().st_size > 100_000:
                info_data: dict[str, Any] = {}
                if info_path.exists():
                    info_data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))

                actual_dur = int(info_data.get("duration") or dur or get_video_duration(mp4_path))
                if actual_dur > 3000:
                    trimmed_mp4 = WORK_DIR / "source_vod_trimmed.mp4"
                    offset_s = min(240, int(actual_dur * 0.05))
                    log.info("VOD is %dm long; fast-slicing 45-min prime window locally...", actual_dur // 60)
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-ss", str(offset_s), "-t", "2700",
                            "-i", str(mp4_path), "-c", "copy", "-avoid_negative_ts", "make_zero",
                            str(trimmed_mp4),
                        ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True,
                    )
                    mp4_path.unlink(missing_ok=True)
                    mp4_path = WORK_DIR / "source_vod.mp4"
                    trimmed_mp4.rename(mp4_path)

                log.info("Prepared source VOD: %s (%.1f MB)", mp4_path.name, mp4_path.stat().st_size / (1024 * 1024))
                return mp4_path, info_data, game_key

    raise RuntimeError("All English/viral VOD download attempts failed.")


# ==============================================================================
# 5. HIGHLIGHT ENGINE (GEMINI 3.5 VISION + AUDIO ENERGY FALLBACK)
# ==============================================================================
def get_audio_fallback_segments(
    video_path: Path, game_key: str, total_duration: float
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]]:
    log.warning("Executing audio-energy fallback highlight detector (Gemini Vision unavailable).")
    game_type = GAME_CONFIG[game_key]["type"]
    pcm_file = WORK_DIR / "audio_energy.pcm"

    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path), "-vn",
            "-ac", "1", "-ar", "4000", "-f", "s16le", str(pcm_file),
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True,
    )
    raw_bytes = pcm_file.read_bytes()
    pcm_file.unlink(missing_ok=True)

    audio_samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32)
    sps = 4000
    num_seconds = len(audio_samples) // sps
    if num_seconds < 120:
        return [(0.0, total_duration)], [{"start": 5.0, "end": min(36.0, total_duration), "hook": "KEY MATCH ROUND", "context": "Big moment from the match."}]

    trimmed = audio_samples[: num_seconds * sps].reshape((num_seconds, sps))
    rms = np.sqrt(np.mean(trimmed ** 2, axis=1))
    smoothed = np.convolve(rms, np.ones(4) / 4.0, mode="same")
    median_e = float(np.median(smoothed))

    start_bound = min(60, int(num_seconds * 0.05))
    end_bound = max(num_seconds - 20, int(num_seconds * 0.95))

    def natural_end(peak_s: int, min_tail: int, max_tail: int) -> float:
        lo = min(num_seconds - 3, peak_s + min_tail)
        hi = min(num_seconds - 2, peak_s + max_tail)
        for t in range(lo, hi):
            if smoothed[t] < median_e * 0.95:
                return float(min(total_duration, t + 4.0))
        return float(min(total_duration, hi))

    # Tight viral Shorts: 22-36s ending shortly after peak energy
    shorts_e = smoothed.copy()
    shorts_e[:start_bound] = 0
    shorts_e[end_bound:] = 0
    short_windows: list[dict[str, Any]] = []
    for idx in range(4):
        p = int(np.argmax(shorts_e))
        if shorts_e[p] <= 0:
            break
        s_end = natural_end(p, min_tail=6, max_tail=14)
        s_start = max(float(start_bound), s_end - 32.0)
        short_windows.append({
            "start": round(s_start, 2),
            "end": round(s_end, 2),
            "hook": f"{GAME_CONFIG[game_key]['name']} CLUTCH MOMENT",
            "context": f"High-intensity sequence from the {GAME_CONFIG[game_key]['name']} broadcast.",
        })
        shorts_e[max(0, p - 70): min(num_seconds, p + 70)] = 0

    segments: list[tuple[float, float]] = []
    if game_type == "battle_royale":
        mid_cut = int(start_bound + (end_bound - start_bound) * 0.72)
        end_slice = smoothed[mid_cut:end_bound]
        climax = (mid_cut + int(np.argmax(end_slice))) if len(end_slice) > 0 else (end_bound - 40)
        fc_start = max(float(start_bound), float(climax - 240))
        fc_end = min(total_duration, float(climax + 50))
        ec = smoothed.copy()
        ec[:start_bound] = 0
        ec[max(0, int(fc_start) - 15):] = 0
        for _ in range(6):
            p = int(np.argmax(ec))
            if ec[p] <= 0:
                break
            f_start = max(float(start_bound), float(p - 20))
            f_end = min(fc_start - 5.0, natural_end(p, 35, 65))
            if f_end - f_start >= 30:
                segments.append((f_start, f_end))
            ec[max(0, p - 70): min(num_seconds, p + 70)] = 0
        segments.append((fc_start, fc_end))
    else:
        ec = smoothed.copy()
        ec[:start_bound] = 0
        ec[end_bound:] = 0
        for _ in range(14):
            p = int(np.argmax(ec))
            if ec[p] <= 0:
                break
            r_start = max(float(start_bound), float(p - 18))
            r_end = natural_end(p, 25, 50)
            segments.append((r_start, r_end))
            ec[max(0, p - 50): min(num_seconds, p + 55)] = 0

    segments.sort(key=lambda x: x[0])
    merged: list[list[float]] = []
    for seg in segments:
        if not merged or seg[0] > merged[-1][1] + 6.0:
            merged.append([seg[0], seg[1]])
        else:
            merged[-1][1] = max(merged[-1][1], seg[1])

    final_segs = [(round(s[0], 2), round(s[1], 2)) for s in merged]
    return final_segs, short_windows


def get_ai_highlight_segments(
    client: Optional[genai.Client],
    model_name: str,
    video_path: Path,
    game_key: str,
    vod_title: str,
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]]:
    total_duration = get_video_duration(video_path)
    game_info = GAME_CONFIG[game_key]

    if not client:
        return get_audio_fallback_segments(video_path, game_key, total_duration)

    highlight_schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "recap_segments": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "start": types.Schema(type=types.Type.NUMBER),
                        "end": types.Schema(type=types.Type.NUMBER),
                    },
                    required=["start", "end"],
                ),
            ),
            "short_segments": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "start": types.Schema(type=types.Type.NUMBER),
                        "end": types.Schema(type=types.Type.NUMBER),
                        "hook": types.Schema(type=types.Type.STRING),
                        "context": types.Schema(type=types.Type.STRING),
                    },
                    required=["start", "end", "hook", "context"],
                ),
            ),
        },
        required=["recap_segments", "short_segments"],
    )

    try:
        is_br = game_info["type"] == "battle_royale"
        # Single chunk for VODs <= 30 min (faster, fewer API calls); 2 chunks for longer VODs
        if total_duration <= 1800:
            chunks = [(0.0, total_duration, "Full Match")]
        else:
            mid = round(total_duration / 2.0, 2)
            chunks = [(0.0, mid, "First Half"), (mid, total_duration, "Second Half & Climax")]

        all_recap: list[dict[str, float]] = []
        all_shorts: list[dict[str, Any]] = []

        for idx, (c_start, c_end, label) in enumerate(chunks):
            c_dur = round(c_end - c_start, 2)
            if c_dur < 60:
                continue
            if idx > 0:
                log.info("Pausing 35s between chunks to respect rate limits...")
                time.sleep(35)

            proxy_chunk = WORK_DIR / f"ai_proxy_{idx + 1}.mp4"
            log.info("Creating AI proxy for %s (%.0fs - %.0fs)...", label, c_start, c_end)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(c_start), "-t", str(c_dur),
                    "-i", str(video_path),
                    "-vf", "scale=480:270", "-r", "1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
                    "-c:a", "aac", "-b:a", "24k", "-ac", "1", "-ar", "16000",
                    str(proxy_chunk),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True,
            )

            uploaded_file = None
            try:
                log.info("Uploading %s (%.1f MB) to Gemini Files API...", label, proxy_chunk.stat().st_size / (1024 * 1024))
                uploaded_file = client.files.upload(file=str(proxy_chunk))

                for _ in range(36):
                    if uploaded_file.state.name != "PROCESSING":
                        break
                    time.sleep(4)
                    uploaded_file = client.files.get(name=uploaded_file.name)

                if uploaded_file.state.name != "ACTIVE":
                    raise RuntimeError(f"Gemini file state={uploaded_file.state.name}")

                if is_br and idx == len(chunks) - 1:
                    recap_goal = "Pick 3-4 best complete squad fights AND the unbroken Final Circle showdown through the Winner screen."
                elif is_br:
                    recap_goal = "Pick 4 best complete squad fights from opening shots until wipe + 3s."
                else:
                    recap_goal = (
                        "Pick 7-9 best complete rounds. Watch HUD score, killfeed, and Round-Won banner. "
                        "Start during the execute/engagement and end 3 seconds AFTER the round-win banner."
                    )

                prompt = (
                    f"You are an elite esports editor analyzing {label} ({c_dur:.0f}s) of '{vod_title}' ({game_info['name']}). "
                    f"Timestamps MUST be relative to THIS file (0.0 to {c_dur:.0f}).\n"
                    f"Recap goal: {recap_goal}\n"
                    "Shorts goal: Pick the 2 most explosive individual plays/clutches. Each Short MUST be tight and viral: "
                    "18 to 38 seconds long (max 52s), starting 1-2 seconds before the first kill or key play (NO dead buy-phase or lobby walking!), "
                    "and ending 2-3 seconds after the final kill or reaction.\n"
                    "For each Short:\n"
                    "- 'hook': 3-5 word SPECIFIC English hook in ALL CAPS describing what visibly happens (player/team/HP/weapon/score, e.g. '1V4 MATCH POINT ACE', 'NO-SCOPE THROUGH SMOKE'). "
                    f"NEVER use emojis and NEVER use generic banned phrases like {', '.join(BANNED_FALLBACK_PHRASES)}.\n"
                    "- 'context': 1 short factual English sentence summarizing the exact play visible in HUD/commentary."
                )

                data = call_gemini_structured(client, model_name, [uploaded_file, prompt], highlight_schema)
            finally:
                if uploaded_file is not None:
                    try:
                        client.files.delete(name=uploaded_file.name)
                    except Exception:
                        pass
                proxy_chunk.unlink(missing_ok=True)

            for seg in data.get("recap_segments", []):
                all_recap.append({"start": float(seg["start"]) + c_start, "end": float(seg["end"]) + c_start})
            for sh in data.get("short_segments", []):
                hook_clean = sanitize_for_render(str(sh.get("hook") or ""), max_len=32).upper()
                if not hook_clean or hook_clean.lower() in BANNED_FALLBACK_PHRASES:
                    hook_clean = f"{game_info['name']} PRO PLAY"
                all_shorts.append({
                    "start": float(sh["start"]) + c_start,
                    "end": float(sh["end"]) + c_start,
                    "hook": hook_clean,
                    "context": sanitize_for_platform(str(sh.get("context") or ""), max_len=160),
                })

        segments: list[tuple[float, float]] = []
        for item in all_recap:
            s = max(0.0, item["start"] - 1.5)
            e = min(total_duration, item["end"] + 3.0)
            if e - s >= 12.0:
                segments.append((s, e))

        short_windows: list[dict[str, Any]] = []
        for item in all_shorts:
            s = max(0.0, item["start"])
            e = min(total_duration, item["end"])
            dur = e - s
            if dur > 52.0:
                s = e - 38.0
            elif dur < 16.0:
                s = max(0.0, e - 24.0)
            if e - s >= 12.0:
                short_windows.append({
                    "start": round(s, 2),
                    "end": round(e, 2),
                    "hook": item["hook"],
                    "context": item["context"],
                })

        if len(segments) >= 2 and len(short_windows) >= 1:
            segments.sort(key=lambda x: x[0])
            merged: list[list[float]] = []
            for seg in segments:
                if not merged or seg[0] > merged[-1][1] + 5.0:
                    merged.append([seg[0], seg[1]])
                else:
                    merged[-1][1] = max(merged[-1][1], seg[1])
            final_segs = [(round(x[0], 2), round(x[1], 2)) for x in merged]
            log.info("Gemini Vision extracted %d recap segments and %d tight Shorts.", len(final_segs), len(short_windows))
            return final_segs, short_windows

        raise RuntimeError(f"Insufficient segments returned (recap={len(segments)}, shorts={len(short_windows)}).")
    except Exception as exc:
        log.error("Gemini Vision highlight extraction failed: %s: %s", type(exc).__name__, exc)
        return get_audio_fallback_segments(video_path, game_key, total_duration)


# ==============================================================================
# 6. SMART FRAME SCORING, THUMBNAILS (16:9 & 9:16 REEL COVERS) & VIDEO RENDER
# ==============================================================================
def extract_best_frame(source_vod: Path, start_sec: float, end_sec: float, out_jpg: Path) -> Image.Image:
    """Samples 5 frames inside the highlight window and picks the sharpest, most vibrant non-black frame."""
    dur = max(2.0, end_sec - start_sec)
    sample_times = [round(start_sec + dur * f, 2) for f in (0.2, 0.38, 0.55, 0.72, 0.85)]
    best_score = -1.0
    best_img: Optional[Image.Image] = None

    for idx, t in enumerate(sample_times):
        tmp = WORK_DIR / f"cand_frame_{idx}.jpg"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(max(0.0, t)), "-i", str(source_vod),
                    "-frames:v", "1", "-q:v", "2", str(tmp),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
            if not tmp.exists():
                continue
            im = Image.open(tmp).convert("RGB")
            arr = np.asarray(im.resize((320, 180)), dtype=np.float32)
            luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            mean_luma = float(np.mean(luma))
            if mean_luma < 24.0:  # skip black fades / smoke wipes
                continue
            gx = np.abs(np.diff(luma, axis=1)).mean()
            gy = np.abs(np.diff(luma, axis=0)).mean()
            sat_spread = float(np.std(arr[:, :, 0] - arr[:, :, 1]) + np.std(arr[:, :, 1] - arr[:, :, 2]))
            luma_penalty = 1.0 - min(0.6, abs(mean_luma - 125.0) / 180.0)
            score = (gx + gy) * 1.4 + sat_spread * 0.6 + mean_luma * 0.08 * luma_penalty
            if score > best_score:
                best_score = score
                best_img = im.copy()
        except Exception:
            continue
        finally:
            tmp.unlink(missing_ok=True)

    if best_img is None:
        best_img = Image.new("RGB", (1280, 720), BRAND_DARK_RGB)
    best_img.save(out_jpg, "JPEG", quality=92)
    return best_img


def paste_logo_top_right(canvas: Image.Image, max_box: int = 150, margin_right: int = 34, margin_top: int = 30) -> None:
    if not LOGO_PATH.exists():
        return
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
        logo.thumbnail((max_box, max_box), Image.Resampling.LANCZOS)
        # Apply 90% opacity for crisp thumbnail branding
        r, g, b, a = logo.split()
        a = a.point(lambda p: int(p * 0.90))
        logo = Image.merge("RGBA", (r, g, b, a))
        x = canvas.width - logo.width - margin_right
        y = margin_top
        canvas.paste(logo, (x, y), logo)
    except Exception as exc:
        log.warning("Thumbnail logo overlay skipped: %s", exc)


def generate_custom_thumbnail_16x9(
    source_vod: Path,
    window_start: float,
    window_end: float,
    game_key: str,
    headline: str,
    shock_tag: str,
    out_jpg: Path,
) -> Path:
    raw_tmp = WORK_DIR / "thumb16_raw.jpg"
    base = extract_best_frame(source_vod, window_start, window_end, raw_tmp)
    img = base.convert("RGBA").resize((1280, 720), Image.Resampling.LANCZOS)
    img = ImageEnhance.Color(img).enhance(1.38)
    img = ImageEnhance.Contrast(img).enhance(1.22)

    overlay = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    accent = GAME_CONFIG[game_key]["accent_color"]

    # Smooth bottom gradient scrim for readable text
    for y in range(380, 720):
        alpha = int(((y - 380) / 340.0) ** 1.35 * 240)
        draw.line([(0, y), (1280, y)], fill=BRAND_DARK_RGB + (alpha,))

    # Outer accent border
    draw.rectangle([0, 0, 1280, 720], outline=accent + (255,), width=12)

    # Top-Left Viral Shock Badge (top-right stays open for logo.png)
    clean_shock = sanitize_for_render(shock_tag, max_len=20).upper() or "KEY MATCH"
    f_shock, shock_lines, _ = fit_wrapped_text(draw, clean_shock, max_width=460, start_size=38, min_size=26, max_lines=1)
    sb = draw.textbbox((0, 0), shock_lines[0], font=f_shock)
    badge_w = (sb[2] - sb[0]) + 44
    draw.rounded_rectangle([32, 32, 32 + badge_w, 98], radius=12, fill=BRAND_YELLOW_RGB + (255,), outline=(0, 0, 0, 255), width=4)
    draw.text((54, 46), shock_lines[0], font=f_shock, fill=BRAND_DARK_RGB + (255,))

    # Game tag pill above main headline
    tag_label = "FINAL CIRCLE & RECAP" if GAME_CONFIG[game_key]["type"] == "battle_royale" else "FULL MATCH HIGHLIGHTS"
    f_tag = load_pil_font(26)
    tb = draw.textbbox((0, 0), tag_label, font=f_tag)
    pill_w = (tb[2] - tb[0]) + 34
    draw.rounded_rectangle([42, 462, 42 + pill_w, 506], radius=8, fill=accent + (255,))
    draw.text((59, 470), tag_label, font=f_tag, fill=BRAND_WHITE_RGB + (255,))

    # Main Headline (auto-wrapped, guaranteed zero overflow & zero boxes)
    f_main, main_lines, main_step = fit_wrapped_text(draw, headline.upper(), max_width=1180, start_size=68, min_size=40, max_lines=2)
    cur_y = 524
    for ln in main_lines:
        draw.text((46, cur_y + 4), ln, font=f_main, fill=(0, 0, 0, 220))
        draw.text((42, cur_y), ln, font=f_main, fill=BRAND_WHITE_RGB + (255,))
        cur_y += main_step

    # Subtle bottom-right game label
    f_game = load_pil_font(28)
    g_label = sanitize_for_render(GAME_CONFIG[game_key]["name"].upper())
    gb = draw.textbbox((0, 0), g_label, font=f_game)
    draw.text((1236 - (gb[2] - gb[0]), 668), g_label, font=f_game, fill=BRAND_YELLOW_RGB + (255,))

    combined = Image.alpha_composite(img, overlay)
    paste_logo_top_right(combined, max_box=145, margin_right=36, margin_top=30)
    combined.convert("RGB").save(out_jpg, "JPEG", quality=92, optimize=True)
    raw_tmp.unlink(missing_ok=True)
    log.info("Generated 16:9 thumbnail: %s", out_jpg.name)
    return out_jpg


def generate_vertical_reel_thumbnail(
    source_vod: Path,
    window_start: float,
    window_end: float,
    game_key: str,
    headline: str,
    shock_tag: str,
    out_jpg: Path,
) -> Path:
    """
    Creates a 1080x1920 vertical cover thumbnail for YouTube Shorts, Instagram Reels,
    and Facebook Reels. Key text and logo stay inside the IG 3:4/1:1 grid safe area.
    """
    raw_tmp = WORK_DIR / "thumb916_raw.jpg"
    base = extract_best_frame(source_vod, window_start, window_end, raw_tmp)
    base_enhanced = ImageEnhance.Contrast(ImageEnhance.Color(base).enhance(1.38)).enhance(1.22)

    # Blurred dark 1080x1920 background
    bg_ratio = max(1080 / base_enhanced.width, 1920 / base_enhanced.height)
    bg_w, bg_h = int(base_enhanced.width * bg_ratio), int(base_enhanced.height * bg_ratio)
    bg = base_enhanced.resize((bg_w, bg_h), Image.Resampling.LANCZOS)
    left = (bg_w - 1080) // 2
    top = (bg_h - 1920) // 2
    bg = bg.crop((left, top, left + 1080, top + 1920)).filter(ImageFilter.GaussianBlur(radius=28))
    bg = ImageEnhance.Brightness(bg).enhance(0.55).convert("RGBA")

    # Crisp centered 16:9 gameplay slice (1080x608)
    fg = base_enhanced.resize((1080, 608), Image.Resampling.LANCZOS).convert("RGBA")
    fg_y = (1920 - 608) // 2  # 656..1264
    bg.paste(fg, (0, fg_y))

    overlay = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    accent = GAME_CONFIG[game_key]["accent_color"]

    # Crisp accent bars top & bottom of foreground frame
    draw.rectangle([0, fg_y - 6, 1080, fg_y], fill=accent + (255,))
    draw.rectangle([0, fg_y + 608, 1080, fg_y + 614], fill=accent + (255,))

    # Top-Left Viral Shock Badge inside vertical safe zone (y = 330 keeps it crisp on 3:4 grid too)
    clean_shock = sanitize_for_render(shock_tag, max_len=18).upper() or "MUST WATCH"
    f_shock, shock_lines, _ = fit_wrapped_text(draw, clean_shock, max_width=640, start_size=46, min_size=30, max_lines=1)
    sb = draw.textbbox((0, 0), shock_lines[0], font=f_shock)
    badge_w = (sb[2] - sb[0]) + 56
    bx = (1080 - badge_w) // 2
    draw.rounded_rectangle([bx, 470, bx + badge_w, 558], radius=16, fill=BRAND_YELLOW_RGB + (255,), outline=(0, 0, 0, 255), width=5)
    draw.text((bx + 28, 490), shock_lines[0], font=f_shock, fill=BRAND_DARK_RGB + (255,))

    # Game pill above shock badge
    g_text = sanitize_for_render(GAME_CONFIG[game_key]["name"].upper())
    f_g = load_pil_font(34)
    gb = draw.textbbox((0, 0), g_text, font=f_g)
    gw = (gb[2] - gb[0]) + 48
    gx = (1080 - gw) // 2
    draw.rounded_rectangle([gx, 390, gx + gw, 448], radius=10, fill=BRAND_ACCENT_RGB + (255,))
    draw.text((gx + 24, 400), g_text, font=f_g, fill=BRAND_WHITE_RGB + (255,))

    # Bold 2-line hook headline directly beneath gameplay (inside IG grid crop y=1300..1540)
    f_hook, hook_lines, hook_step = fit_wrapped_text(draw, headline.upper(), max_width=940, start_size=76, min_size=44, max_lines=2)
    cur_y = 1315
    for ln in hook_lines:
        lb = draw.textbbox((0, 0), ln, font=f_hook)
        lx = (1080 - (lb[2] - lb[0])) // 2
        draw.text((lx + 4, cur_y + 5), ln, font=f_hook, fill=(0, 0, 0, 235))
        draw.text((lx, cur_y), ln, font=f_hook, fill=BRAND_WHITE_RGB + (255,))
        cur_y += hook_step

    # Subtle bottom brand handle inside safe zone
    f_handle = load_pil_font(30)
    hb = draw.textbbox((0, 0), BRAND_HANDLE, font=f_handle)
    hx = (1080 - (hb[2] - hb[0])) // 2
    draw.text((hx, cur_y + 18), BRAND_HANDLE, font=f_handle, fill=BRAND_YELLOW_RGB + (230,))

    combined = Image.alpha_composite(bg, overlay)
    paste_logo_top_right(combined, max_box=145, margin_right=38, margin_top=48)
    combined.convert("RGB").save(out_jpg, "JPEG", quality=92, optimize=True)
    raw_tmp.unlink(missing_ok=True)
    log.info("Generated 9:16 Reel/Short cover thumbnail: %s", out_jpg.name)
    return out_jpg


def format_yt_timestamp(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"


def format_ass_time(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = max(0.0, seconds % 60)
    return f"{hrs}:{mins:02d}:{secs:05.2f}"


def render_16x9_recap(
    source_vod: Path, segments: list[tuple[float, float]], output_path: Path, game_key: str
) -> str:
    """
    Single-pass segment encoding with Top-Right logo overlay and loudnorm audio normalization,
    followed by lossless concat (-c copy) to cut total encoding time in half.
    """
    log.info("Rendering 16:9 Recap across %d segments (logo=%s)...", len(segments), LOGO_PATH.exists())
    src_has_audio = has_audio_stream(source_vod)
    concat_file = WORK_DIR / "concat_list.txt"
    part_files: list[Path] = []
    chapters = ["00:00 Intro & Opening Action"]
    running = 0.0
    is_br = GAME_CONFIG[game_key]["type"] == "battle_royale"

    for idx, (start_t, end_t) in enumerate(segments):
        dur = round(end_t - start_t, 2)
        if dur < 5.0:
            continue
        part_path = WORK_DIR / f"seg_{idx:03d}.mp4"
        cmd = ["ffmpeg", "-y", "-ss", str(start_t), "-t", str(dur), "-i", str(source_vod)]

        if LOGO_PATH.exists():
            cmd.extend(["-i", str(LOGO_PATH)])
            vf = (
                "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
                "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[base];"
                "[1:v]scale=150:150:force_original_aspect_ratio=decrease,format=rgba,colorchannelmixer=aa=0.85[logo];"
                "[base][logo]overlay=W-w-40:35,format=yuv420p[vout]"
            )
            cmd.extend(["-filter_complex", vf, "-map", "[vout]"])
        else:
            cmd.extend([
                "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
                "-map", "0:v:0",
            ])

        if src_has_audio:
            cmd.extend(["-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"])
        else:
            cmd.extend(["-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=48000:cl=stereo"])

        cmd.extend([
            "-r", "30", "-video_track_timescale", "30000",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-threads", "0",
            str(part_path),
        ])
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True)
            part_files.append(part_path)
            if idx > 0:
                if is_br and idx == len(segments) - 1:
                    chapters.append(f"{format_yt_timestamp(running)} Final Circle & Winner")
                elif is_br:
                    chapters.append(f"{format_yt_timestamp(running)} Squad Fight #{idx + 1}")
                else:
                    chapters.append(f"{format_yt_timestamp(running)} Key Round #{idx + 1}")
            running += dur
        except Exception as exc:
            log.warning("Segment %d skipped: %s", idx, exc)

    if not part_files:
        raise RuntimeError("No valid 16:9 recap segments were rendered.")

    concat_file.write_text("\n".join(f"file '{p.resolve()}'" for p in part_files) + "\n", encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_file), "-c", "copy", "-movflags", "+faststart", str(output_path),
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True,
    )
    for p in part_files:
        p.unlink(missing_ok=True)
    concat_file.unlink(missing_ok=True)

    log.info("Rendered 16:9 recap: %s (%.1f MB)", output_path.name, output_path.stat().st_size / (1024 * 1024))
    return "\n".join(chapters)


def polish_subtitles_preserving_timestamps(
    client: Optional[genai.Client],
    model_name: str,
    word_chunks: list[dict[str, Any]],
    game_name: str,
    detected_lang: str,
) -> list[dict[str, Any]]:
    """
    Polishes/translates Whisper chunks into clean English ASCII esports phrasing while
    preserving exact Whisper word-level timestamps whenever word count matches.
    """
    if not word_chunks or not client:
        return word_chunks

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "subs": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "i": types.Schema(type=types.Type.INTEGER),
                        "t": types.Schema(type=types.Type.STRING),
                    },
                    required=["i", "t"],
                ),
            )
        },
        required=["subs"],
    )
    payload = [{"i": idx, "t": c["text"]} for idx, c in enumerate(word_chunks)]
    prompt = (
        f"You are a {game_name} esports subtitle editor (detected audio lang: {detected_lang}). "
        "Fix speech-recognition errors or translate non-English phrases into crisp, hype ENGLISH esports text "
        "(ALL CAPS, 2-4 words per entry, ZERO emojis, pure ASCII letters/numbers/punctuation). "
        "Keep word count identical when already accurate English so timestamps stay exact.\n"
        f"Input: {json.dumps(payload, ensure_ascii=False)}"
    )
    try:
        parsed = call_gemini_structured(client, model_name, prompt, schema, retries=1)
        mapping = {
            int(item["i"]): sanitize_for_render(str(item["t"])).upper()
            for item in parsed.get("subs", [])
            if "i" in item and "t" in item
        }
        for idx, chunk in enumerate(word_chunks):
            new_txt = mapping.get(idx, "")
            if not new_txt:
                continue
            new_words = [w for w in new_txt.split() if w]
            if not new_words:
                continue
            old_words = chunk["words"]
            if len(new_words) == len(old_words):
                # Keep exact original Whisper word timestamps!
                chunk["words"] = [
                    {"w": nw, "s": ow["s"], "e": ow["e"]}
                    for nw, ow in zip(new_words, old_words)
                ]
            else:
                # Re-map across strictly this tight 3-word phrase window
                c_s, c_e = chunk["start"], max(chunk["start"] + 0.15, chunk["end"])
                step = (c_e - c_s) / len(new_words)
                chunk["words"] = [
                    {"w": nw, "s": c_s + j * step, "e": (c_s + (j + 1) * step if j < len(new_words) - 1 else c_e)}
                    for j, nw in enumerate(new_words)
                ]
            chunk["text"] = " ".join(new_words)
    except Exception as exc:
        log.warning("Subtitle polish skipped (keeping Whisper output): %s", exc)
    return word_chunks


def build_hormozi_ass_events(word_chunks: list[dict[str, Any]], clip_dur: float) -> list[str]:
    events: list[str] = []
    for chunk in word_chunks:
        words = chunk.get("words") or []
        if not words:
            continue
        clean_words = [sanitize_for_render(w["w"]).upper() for w in words]
        if not any(clean_words):
            continue

        for active_idx, w_obj in enumerate(words):
            w_start = max(0.0, float(w_obj["s"]))
            w_end = min(clip_dur, float(w_obj["e"]))
            if active_idx < len(words) - 1:
                next_s = float(words[active_idx + 1]["s"])
                if next_s > w_start:
                    w_end = min(clip_dur, max(w_end, next_s))
            if w_end <= w_start + 0.02:
                w_end = min(clip_dur, w_start + 0.12)

            parts: list[str] = []
            for j, cw in enumerate(clean_words):
                if not cw:
                    continue
                if j == active_idx:
                    parts.append(r"{\c&H0000E6FF&\fscx116\fscy116}" + cw + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(cw)
            if parts:
                line_text = " ".join(parts)
                events.append(
                    f"Dialogue: 2,{format_ass_time(w_start)},{format_ass_time(w_end)},WordSub,,0,0,0,,{line_text}"
                )
    return events


def render_9x16_short(
    source_vod: Path,
    short_item: dict[str, Any],
    game_key: str,
    banner_title: str,
    whisper_model: WhisperModel,
    gemini_client: Optional[genai.Client],
    model_name: str,
    out_mp4: Path,
) -> Path:
    start_sec, end_sec = float(short_item["start"]), float(short_item["end"])
    clip_dur = round(min(58.0, max(12.0, end_sec - start_sec)), 2)
    hook_text = sanitize_for_render(short_item.get("hook") or f"{GAME_CONFIG[game_key]['name']} PLAY", max_len=34).upper()

    raw_clip = WORK_DIR / "short_raw.mp4"
    wav_clip = WORK_DIR / "short_audio.wav"
    ass_file = WORK_DIR / "subtitles.ass"

    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", str(start_sec), "-t", str(clip_dur),
                "-i", str(source_vod), "-r", "30",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(raw_clip),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True,
        )

        word_chunks: list[dict[str, Any]] = []
        if has_audio_stream(raw_clip):
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(raw_clip), "-vn",
                    "-ac", "1", "-ar", "16000", str(wav_clip),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True,
            )
            segments_gen, info = whisper_model.transcribe(
                str(wav_clip),
                task="translate",
                word_timestamps=True,
                beam_size=5,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 300},
            )
            detected_lang = str(getattr(info, "language", "en") or "en")
            log.info("Short audio lang='%s' -> English subtitles generated.", detected_lang)

            for seg in segments_gen:
                if seg.words:
                    buf: list[dict[str, Any]] = []
                    for w in seg.words:
                        clean_w = sanitize_for_render(w.word).upper()
                        if not clean_w:
                            continue
                        buf.append({"w": clean_w, "s": max(0.0, float(w.start)), "e": min(clip_dur, float(w.end))})
                        if len(buf) == 3:
                            word_chunks.append({
                                "start": buf[0]["s"],
                                "end": buf[-1]["e"],
                                "text": " ".join(x["w"] for x in buf),
                                "words": buf,
                            })
                            buf = []
                    if buf:
                        word_chunks.append({
                            "start": buf[0]["s"],
                            "end": buf[-1]["e"],
                            "text": " ".join(x["w"] for x in buf),
                            "words": buf,
                        })
                elif seg.text.strip():
                    clean_seg = sanitize_for_render(seg.text).upper().split()
                    if clean_seg:
                        s_s, s_e = max(0.0, float(seg.start)), min(clip_dur, float(seg.end))
                        step = max(0.15, s_e - s_s) / len(clean_seg)
                        for idx in range(0, len(clean_seg), 3):
                            grp = clean_seg[idx: idx + 3]
                            grp_objs = [
                                {"w": gw, "s": s_s + (idx + j) * step, "e": s_s + (idx + j + 1) * step}
                                for j, gw in enumerate(grp)
                            ]
                            word_chunks.append({
                                "start": grp_objs[0]["s"],
                                "end": grp_objs[-1]["e"],
                                "text": " ".join(grp),
                                "words": grp_objs,
                            })

            word_chunks = polish_subtitles_preserving_timestamps(
                gemini_client, model_name, word_chunks, GAME_CONFIG[game_key]["name"], detected_lang
            )

        game_label = sanitize_for_render(GAME_CONFIG[game_key]["name"].upper())
        clean_banner = wrap_ass_text(banner_title.upper(), max_chars_per_line=24, max_lines=2)
        clean_hook = wrap_ass_text(hook_text, max_chars_per_line=22, max_lines=2)
        accent_ass = GAME_CONFIG[game_key]["ass_accent"]
        cta_start = max(3.0, clip_dur - 2.8)

        # Strictly ASCII text (0 emojis!) -> zero missing-glyph boxes in libass
        ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopBanner,{ASS_FONT_NAME},46,&H00FFFFFF,&H000000FF,&H00000000,&H99120D0D,-1,0,0,0,100,100,0,0,3,14,0,8,50,50,205,1
Style: HookBanner,{ASS_FONT_NAME},52,&H0000E6FF,&H000000FF,&H00000000,&HCC120D0D,-1,0,0,0,100,100,0,0,3,14,0,8,50,50,425,1
Style: WordSub,{ASS_FONT_NAME},68,&H00FFFFFF,&H0000E6FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,4,2,65,65,495,1
Style: Watermark,{ASS_FONT_NAME},28,&HA0FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,2,0,1,3,1,7,38,40,86,1
Style: EndCTA,{ASS_FONT_NAME},40,&H00FFFFFF,&H0000E6FF,&H00000000,{accent_ass},-1,0,0,0,100,100,0,0,3,14,0,8,45,45,435,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        events = [
            f"Dialogue: 0,0:00:00.00,{format_ass_time(clip_dur)},TopBanner,,0,0,0,,{game_label}{ASS_NEWLINE}{clean_banner}",
            f"Dialogue: 1,0:00:00.00,{format_ass_time(min(2.8, clip_dur))},HookBanner,,0,0,0,,{clean_hook}",
            f"Dialogue: 0,0:00:00.00,{format_ass_time(clip_dur)},Watermark,,0,0,0,,{BRAND_HANDLE}",
            f"Dialogue: 3,{format_ass_time(cta_start)},{format_ass_time(clip_dur)},EndCTA,,0,0,0,,FOLLOW & SUBSCRIBE{ASS_NEWLINE}{BRAND_HANDLE}",
        ]
        events.extend(build_hormozi_ass_events(word_chunks, clip_dur))
        ass_file.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")

        local_fonts = prepare_ass_fonts_dir()
        ass_filter = "ass=subtitles.ass:fontsdir=fonts" if local_fonts else "ass=subtitles.ass"

        cmd = ["ffmpeg", "-y", "-i", str(raw_clip)]
        if LOGO_PATH.exists():
            cmd.extend(["-i", str(LOGO_PATH)])
            vf_complex = (
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                "boxblur=30:6,eq=brightness=-0.18:saturation=1.22[bg];"
                "[0:v]scale=1080:-2:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{ass_filter}[subbed];"
                "[1:v]scale=140:140:force_original_aspect_ratio=decrease,format=rgba,colorchannelmixer=aa=0.85[logo];"
                "[subbed][logo]overlay=W-w-35:45,format=yuv420p[vout]"
            )
        else:
            vf_complex = (
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                "boxblur=30:6,eq=brightness=-0.18:saturation=1.22[bg];"
                "[0:v]scale=1080:-2:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{ass_filter},format=yuv420p[vout]"
            )

        cmd.extend(["-filter_complex", vf_complex, "-map", "[vout]"])
        if has_audio_stream(raw_clip):
            cmd.extend(["-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"])

        # Capped bitrate keeps file size well under ~18 MB for reliable IG/FB processing
        cmd.extend([
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
            "-maxrate", "3500k", "-bufsize", "7000k",
            "-r", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "0",
            str(out_mp4),
        ])
        subprocess.run(cmd, cwd=str(WORK_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240, check=True)
        log.info("Rendered 9:16 Short: %s (%.1f MB | %.1fs)", out_mp4.name, out_mp4.stat().st_size / (1024 * 1024), clip_dur)
        return out_mp4
    finally:
        raw_clip.unlink(missing_ok=True)
        wav_clip.unlink(missing_ok=True)


# ==============================================================================
# 7. AI & SEO METADATA GENERATOR (ENGLISH-FIRST, NO EMOJIS IN RENDER TEXT)
# ==============================================================================
def trim_yt_tags(tags: list[str], max_count: int = 15, max_total_chars: int = 460) -> list[str]:
    clean_tags: list[str] = []
    total = 0
    seen: set[str] = set()
    for t in tags:
        ct = sanitize_for_render(t, max_len=30)
        if not ct:
            continue
        low = ct.lower()
        if low in seen:
            continue
        cost = len(ct) + (1 if clean_tags else 0)
        if total + cost > max_total_chars or len(clean_tags) >= max_count:
            break
        seen.add(low)
        clean_tags.append(ct)
        total += cost
    return clean_tags


def generate_seo_metadata(
    client: Optional[genai.Client],
    model_name: str,
    vod_title: str,
    game_key: str,
    short_windows: list[dict[str, Any]],
) -> dict[str, Any]:
    game_info = GAME_CONFIG[game_key]
    hashtags_str = " ".join(game_info["hashtags"][:5])
    is_br = game_info["type"] == "battle_royale"

    fallback_headline = sanitize_for_render(vod_title, max_len=28).upper() or f"{game_info['name'].upper()} MATCH"
    fallback_shorts = [
        {
            "yt_title": sanitize_for_platform(f"{sw['hook']} | {game_info['name']} #Shorts", 95),
            "thumb_headline": sanitize_for_render(sw["hook"], max_len=26).upper(),
            "thumb_shock_tag": f"{game_info['name'].upper()} PLAY",
            "caption": sanitize_for_platform(
                f"{sw['context']}\n\nDo you pull off this play or choke it? Let us know below! 👇\n"
                f"Follow {BRAND_HANDLE} for daily {game_info['name']} highlights.\n\n"
                f"{hashtags_str} #Shorts"
            ),
            "tags": [game_info["name"], f"{game_info['name']} clips", "esports highlights", "pro gaming", "clutch"],
        }
        for sw in short_windows
    ]

    fallback: dict[str, Any] = {
        "match_headline": fallback_headline,
        "thumb_shock_tag": "FINAL CIRCLE" if is_br else "BIG UPSET",
        "yt_title": sanitize_for_platform(
            f"{sanitize_for_render(vod_title, 54)} | {'Final Circle & Highlights' if is_br else 'Full Match Recap'}", 95
        ),
        "yt_description": sanitize_for_platform(
            f"Full {game_info['name']} match recap featuring key rounds, tactical plays, and decisive clutches from {vod_title}.\n\n"
            f"Which round shifted the momentum? Share your take in the comments and subscribe to {BRAND_HANDLE} for daily {game_info['name']} coverage.\n\n"
            f"{hashtags_str}"
        ),
        "yt_tags": trim_yt_tags([game_info["name"], f"{game_info['name']} highlights", f"{game_info['name']} tournament", "esports recap", "pro match"]),
        "shorts_meta": fallback_shorts,
    }

    if not client:
        return fallback

    seo_schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "match_headline": types.Schema(type=types.Type.STRING),
            "thumb_shock_tag": types.Schema(type=types.Type.STRING),
            "yt_title": types.Schema(type=types.Type.STRING),
            "yt_description": types.Schema(type=types.Type.STRING),
            "yt_tags": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
            "shorts_meta": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "yt_title": types.Schema(type=types.Type.STRING),
                        "thumb_headline": types.Schema(type=types.Type.STRING),
                        "thumb_shock_tag": types.Schema(type=types.Type.STRING),
                        "caption": types.Schema(type=types.Type.STRING),
                        "tags": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
                    },
                    required=["yt_title", "thumb_headline", "thumb_shock_tag", "caption", "tags"],
                ),
            ),
        },
        required=["match_headline", "thumb_shock_tag", "yt_title", "yt_description", "yt_tags", "shorts_meta"],
    )

    shorts_brief = [{"hook": s["hook"], "context": s["context"]} for s in short_windows]
    prompt = (
        f"Source VOD: '{vod_title}' | Game: {game_info['name']} ({game_info['type']}).\n"
        f"Extracted Shorts ({len(shorts_brief)}): {json.dumps(shorts_brief, ensure_ascii=False)}\n\n"
        "You are a YouTube & Reels SEO strategist. Write EVERYTHING in crisp, natural ENGLISH (translate if source title has foreign words).\n"
        "Rules:\n"
        "- 'match_headline': Clean matchup/event (e.g., 'SENTINELS VS FNATIC', max 26 chars, NO emojis, pure ASCII).\n"
        "- 'thumb_shock_tag': 2-3 word high-CTR badge (max 18 chars, NO emojis, pure ASCII; avoid cliches).\n"
        "- 'yt_title': High-CTR SEO YouTube title (55-90 chars, front-load teams/event + game name, NO clickbait spam, 0 emojis).\n"
        "- 'yt_description': 2 unique, natural SEO paragraphs referencing the specific matchup/event + 1 engagement question + 4-5 hashtags.\n"
        "- 'yt_tags': 12-15 high-intent English search keywords (teams, players, tournament, map/event, game).\n"
        f"- 'shorts_meta': Exactly {len(shorts_brief)} unique items matching the order above. Each has:\n"
        "   * 'yt_title': Distinct curiosity-gap English title under 85 chars ending with #Shorts (NO '#1' numbering, NO emojis).\n"
        "   * 'thumb_headline': 3-4 word vertical cover headline (max 24 chars, NO emojis, pure ASCII).\n"
        "   * 'thumb_shock_tag': 2-word badge (max 16 chars, NO emojis, pure ASCII).\n"
        "   * 'caption': 1-line specific play hook + 1 debate question (no generic 'rate 1-10' boilerplate!) + credit note + 4-5 relevant hashtags (standard emojis allowed here only).\n"
        "   * 'tags': 8-10 specific Short search tags."
    )
    try:
        parsed = call_gemini_structured(client, model_name, prompt, seo_schema, retries=1)
        merged = {**fallback, **parsed}
        merged["match_headline"] = sanitize_for_render(merged["match_headline"], max_len=28).upper() or fallback["match_headline"]
        merged["thumb_shock_tag"] = sanitize_for_render(merged["thumb_shock_tag"], max_len=18).upper() or fallback["thumb_shock_tag"]
        merged["yt_title"] = sanitize_for_platform(merged["yt_title"], max_len=95)
        merged["yt_description"] = sanitize_for_platform(merged["yt_description"], max_len=4200)
        merged["yt_tags"] = trim_yt_tags(merged.get("yt_tags") or fallback["yt_tags"])

        sm = merged.get("shorts_meta") or []
        while len(sm) < len(fallback_shorts):
            sm.append(fallback_shorts[len(sm)])
        cleaned_sm: list[dict[str, Any]] = []
        for idx in range(len(short_windows)):
            item = sm[idx]
            yt_t = sanitize_for_platform(item.get("yt_title") or fallback_shorts[idx]["yt_title"], 95)
            if "#shorts" not in yt_t.lower() and len(yt_t) <= 87:
                yt_t = f"{yt_t} #Shorts"
            cleaned_sm.append({
                "yt_title": yt_t,
                "thumb_headline": sanitize_for_render(item.get("thumb_headline") or short_windows[idx]["hook"], max_len=24).upper(),
                "thumb_shock_tag": sanitize_for_render(item.get("thumb_shock_tag") or "PRO CLUTCH", max_len=16).upper(),
                "caption": sanitize_for_platform(item.get("caption") or fallback_shorts[idx]["caption"], max_len=2100),
                "tags": trim_yt_tags(item.get("tags") or fallback_shorts[idx]["tags"]),
            })
        merged["shorts_meta"] = cleaned_sm
        return merged
    except Exception as exc:
        log.error("Gemini SEO generation failed (%s); using clean fallback.", exc)
        return fallback


# ==============================================================================
# 8. ZERO-BLOAT HTTPS STAGING (OPTIONAL VPS/CDN OR ORPHAN GIT PLUMBING BRANCH)
# ==============================================================================
def stage_files_via_orphan_branch(files: list[Path], branch: str = IG_STAGE_BRANCH) -> dict[str, str]:
    """
    Uploads temporary media files to an isolated single-commit orphan branch using git plumbing.
    NEVER touches `main`, NEVER triggers push conflicts, and leaves zero binary bloat in main history.
    Note: Requires public repository visibility so raw.githubusercontent.com is reachable by Meta.
    """
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        return {}

    tree_lines: list[str] = []
    filenames: list[str] = []
    for fpath in files:
        if not fpath or not fpath.exists():
            continue
        blob_sha = subprocess.check_output(["git", "hash-object", "-w", str(fpath.resolve())], timeout=60).decode().strip()
        tree_lines.append(f"100644 blob {blob_sha}\t{fpath.name}")
        filenames.append(fpath.name)

    if not tree_lines:
        return {}

    tree_input = "\n".join(sorted(tree_lines)) + "\n"
    tree_sha = subprocess.check_output(["git", "mktree"], input=tree_input, text=True, timeout=30).strip()
    commit_sha = subprocess.check_output(
        ["git", "commit-tree", tree_sha, "-m", "temp: ephemeral ig media stage [skip ci]"],
        text=True, timeout=30,
    ).strip()
    subprocess.run(["git", "push", "--force", "origin", f"{commit_sha}:refs/heads/{branch}"], timeout=90, check=True)

    urls: dict[str, str] = {}
    for fname in filenames:
        raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{fname}"
        # Verify public CDN availability before handing URL to Meta
        ready = False
        for attempt in range(5):
            time.sleep(2 + attempt)
            try:
                head = HTTP.head(raw_url, timeout=15, allow_redirects=True)
                if head.status_code == 200:
                    ready = True
                    break
                if head.status_code == 404:
                    log.warning("Staging URL probe %d returned 404 (%s). If repo is private, configure STAGING_UPLOAD_CMD.", attempt + 1, raw_url)
            except Exception as exc:
                log.warning("Staging probe error: %s", exc)
        if not ready:
            raise RuntimeError(f"Public staging URL unreachable (HTTP != 200): {raw_url}")
        urls[fname] = raw_url
    return urls


def stage_media_for_instagram(video_path: Path, thumb_path: Optional[Path]) -> tuple[Optional[str], Optional[str]]:
    """
    Supports custom external staging (e.g., Oracle Cloud VPS Nginx HTTPS) if STAGING_BASE_URL
    + STAGING_UPLOAD_CMD are provided, otherwise uses atomic orphan git branch staging.
    """
    base_url = os.environ.get("STAGING_BASE_URL", "").strip().rstrip("/")
    upload_cmd_tpl = os.environ.get("STAGING_UPLOAD_CMD", "").strip()

    if base_url and upload_cmd_tpl:
        try:
            vid_url = None
            cov_url = None
            for label, fp in [("video", video_path), ("thumb", thumb_path)]:
                if not fp or not fp.exists():
                    continue
                cmd = upload_cmd_tpl.format(file=str(fp.resolve()), name=fp.name)
                subprocess.run(cmd, shell=True, timeout=120, check=True)
                url = f"{base_url}/{fp.name}"
                if label == "video":
                    vid_url = url
                else:
                    cov_url = url
            return vid_url, cov_url
        except Exception as exc:
            log.error("External staging command failed (%s); falling back to orphan branch.", exc)

    try:
        to_stage = [video_path] + ([thumb_path] if thumb_path and thumb_path.exists() else [])
        urls = stage_files_via_orphan_branch(to_stage)
        return urls.get(video_path.name), (urls.get(thumb_path.name) if thumb_path else None)
    except Exception as exc:
        log.error("Orphan branch IG staging failed: %s", exc)
        return None, None


def cleanup_orphan_stage_branch() -> None:
    if not os.environ.get("GITHUB_REPOSITORY", "").strip():
        return
    try:
        subprocess.run(
            ["git", "push", "origin", "--delete", IG_STAGE_BRANCH],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
    except Exception:
        pass


# ==============================================================================
# 9. MULTI-PLATFORM PUBLISHERS (YOUTUBE, FB PAGE/REELS, IG REELS + COVERS)
# ==============================================================================
def get_youtube_client():
    cid = os.environ.get("YT_CLIENT_ID", "").strip()
    csec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        log.warning("YouTube credentials incomplete; skipping YouTube publishing.")
        return None
    creds = Credentials(
        token=None,
        refresh_token=rtok,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cid,
        client_secret=csec,
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def ensure_game_playlist(youtube, game_key: str) -> Optional[str]:
    if not youtube:
        return None
    cache: dict[str, str] = {}
    if PLAYLIST_CACHE_FILE.exists():
        try:
            cache = json.loads(PLAYLIST_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    if cache.get(game_key):
        return cache[game_key]

    title = GAME_CONFIG[game_key]["playlist_title"]
    try:
        res = youtube.playlists().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": title,
                    "description": f"Curated {GAME_CONFIG[game_key]['name']} pro match recaps, clutches, and highlights by The Rippers Gaming.",
                    "defaultLanguage": "en",
                },
                "status": {"privacyStatus": "public"},
            },
        ).execute()
        pl_id = res["id"]
        cache[game_key] = pl_id
        PLAYLIST_CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        log.info("Created & cached playlist: %s (%s)", title, pl_id)
        return pl_id
    except Exception as exc:
        log.warning("Playlist creation skipped: %s", exc)
        return None


def upload_youtube_video(
    youtube,
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    thumb_path: Optional[Path],
    playlist_id: Optional[str],
) -> tuple[Optional[str], bool]:
    """Returns (video_id_or_None, quota_exhausted_flag)."""
    if not youtube:
        return None, False
    try:
        body = {
            "snippet": {
                "title": sanitize_for_platform(title, 99),
                "description": sanitize_for_platform(description, 4900),
                "tags": trim_yt_tags(tags),
                "categoryId": "20",
                "defaultLanguage": "en",
                "defaultAudioLanguage": "en",
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
            },
        }
        media = MediaFileUpload(str(video_path), chunksize=10 * 1024 * 1024, resumable=True)
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            _, response = req.next_chunk()
        vid_id = response["id"]
        log.info("Uploaded to YouTube: https://youtu.be/%s", vid_id)

        if thumb_path and thumb_path.exists():
            try:
                youtube.thumbnails().set(
                    videoId=vid_id,
                    media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
                ).execute()
                log.info("Applied custom YouTube thumbnail (%s).", thumb_path.name)
            except Exception as te:
                log.warning("Thumbnail upload warning on %s: %s", vid_id, te)

        if playlist_id:
            try:
                youtube.playlistItems().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {"kind": "youtube#video", "videoId": vid_id},
                        }
                    },
                ).execute()
            except Exception as pe:
                log.warning("Playlist insert warning: %s", pe)

        return vid_id, False
    except HttpError as exc:
        err_text = str(exc)
        if "uploadLimitExceeded" in err_text or "quotaExceeded" in err_text:
            log.warning("YouTube daily limit hit (%s). Halting further YT uploads for this run.", "uploadLimitExceeded" if "uploadLimitExceeded" in err_text else "quotaExceeded")
            return None, True
        log.error("YouTube HttpError: %s", exc)
        return None, False
    except Exception as exc:
        log.error("YouTube upload error: %s", exc)
        return None, False


def post_youtube_link_to_facebook_page(yt_vid_id: str, caption: str) -> bool:
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (page_id and token and yt_vid_id):
        return False
    try:
        url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{page_id}/feed"
        resp = HTTP.post(
            url,
            data={
                "message": f"{caption}\n\nWatch Full Match Recap on YouTube: https://www.youtube.com/watch?v={yt_vid_id}",
                "link": f"https://www.youtube.com/watch?v={yt_vid_id}",
                "access_token": token,
            },
            timeout=30,
        )
        data = resp.json()
        if "error" in data or not resp.ok:
            log.error("FB Page link post error: %s", data)
            return False
        log.info("Facebook Page link posted: %s", data.get("id"))
        return True
    except Exception as exc:
        log.error("FB Page link post exception: %s", exc)
        return False


def upload_to_facebook_reels(video_path: Path, caption: str, thumb_path: Optional[Path]) -> bool:
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (page_id and token):
        return False
    try:
        init_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{page_id}/video_reels"
        init_resp = HTTP.post(init_url, data={"upload_phase": "start", "access_token": token}, timeout=30)
        init_res = init_resp.json()
        if "video_id" not in init_res or "upload_url" not in init_res:
            log.error("FB Reel init failed: %s", init_res)
            return False

        video_id = init_res["video_id"]
        upload_url = init_res["upload_url"]
        file_size = video_path.stat().st_size

        with open(video_path, "rb") as vf:
            up_resp = HTTP.post(
                upload_url,
                headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(file_size)},
                data=vf,
                timeout=180,
            )
        if not up_resp.ok:
            log.error("FB Reel binary upload failed (%d): %s", up_resp.status_code, up_resp.text[:300])
            return False

        pub_resp = HTTP.post(
            init_url,
            data={
                "access_token": token,
                "video_id": video_id,
                "upload_phase": "finish",
                "video_state": "PUBLISHED",
                "description": sanitize_for_platform(caption, 2100),
            },
            timeout=60,
        )
        pub_res = pub_resp.json()
        if not pub_resp.ok or "error" in pub_res:
            log.error("FB Reel finish failed: %s", pub_res)
            return False
        log.info("Facebook Reel published (video_id=%s).", video_id)

        # Attach custom vertical thumbnail to Facebook Reel (best-effort per Page token capability)
        if thumb_path and thumb_path.exists():
            try:
                thumb_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{video_id}/thumbnails"
                with open(thumb_path, "rb") as tf:
                    t_resp = HTTP.post(
                        thumb_url,
                        data={"access_token": token, "is_preferred": "true"},
                        files={"source": (thumb_path.name, tf, "image/jpeg")},
                        timeout=45,
                    )
                t_res = t_resp.json()
                if t_resp.ok and "error" not in t_res:
                    log.info("Facebook Reel custom thumbnail applied!")
                else:
                    log.warning("FB Reel thumbnail note: %s", t_res)
            except Exception as te:
                log.warning("FB Reel thumbnail upload skipped: %s", te)
        return True
    except Exception as exc:
        log.error("FB Reel exception: %s", exc)
        return False


def upload_to_instagram_reels(video_path: Path, caption: str, thumb_path: Optional[Path]) -> bool:
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (ig_user_id and token):
        log.warning("Skipping Instagram Reel: Missing IG_USER_ID or FB_PAGE_ACCESS_TOKEN.")
        return False

    try:
        video_url, cover_url = stage_media_for_instagram(video_path, thumb_path)
        if not video_url:
            log.error("IG staging failed; skipping Reel.")
            return False

        payload: dict[str, str] = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": sanitize_for_platform(caption, 2100),
            "share_to_feed": "true",
            "access_token": token,
        }
        if cover_url:
            payload["cover_url"] = cover_url
            log.info("Attached custom vertical Reel cover_url.")

        container_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{ig_user_id}/media"
        c_resp = HTTP.post(container_url, data=payload, timeout=30)
        c_res = c_resp.json()
        if "id" not in c_res:
            log.error("IG container creation error: %s", c_res)
            return False

        creation_id = c_res["id"]
        status_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{creation_id}"
        for attempt in range(1, 21):
            time.sleep(10)
            s_res = HTTP.get(status_url, params={"fields": "status_code,status", "access_token": token}, timeout=30).json()
            code = s_res.get("status_code", "")
            log.info("  [IG Poll %d/20] status=%s | %s", attempt, code, s_res.get("status", ""))
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                log.error("IG transcode failed: %s", s_res)
                return False
        else:
            log.error("IG container timed out after 200s.")
            return False

        pub_resp = HTTP.post(
            f"https://graph.facebook.com/{META_GRAPH_VERSION}/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": token},
            timeout=30,
        )
        pub_res = pub_resp.json()
        if not pub_resp.ok or "error" in pub_res:
            log.error("IG media_publish failed: %s", pub_res)
            return False
        log.info("Instagram Reel published! id=%s", pub_res.get("id"))
        return True
    except Exception as exc:
        log.error("Instagram Reel exception: %s", exc)
        return False


# ==============================================================================
# 10. MAIN EXECUTION PIPELINE
# ==============================================================================
def main() -> None:
    log.info("=== Multi-Game Esports Automator (Meta=%s | Gemini=%s | Logo=%s | Font=%s) ===",
             META_GRAPH_VERSION, GEMINI_PREFERRED_MODEL, LOGO_PATH.exists(), ASS_FONT_NAME)

    try:
        initial_game_key = select_target_game()
        vod_path, info, game_key = find_and_download_vod(initial_game_key)
        vod_id = str(info.get("id") or "custom_vod")
        vod_title = str(info.get("title") or f"{GAME_CONFIG[game_key]['name']} Pro Match")
        log.info("Source Match: %s (%s)", vod_title, vod_id)

        gemini_client, active_model = init_gemini()
        segments, short_windows = get_ai_highlight_segments(gemini_client, active_model, vod_path, game_key, vod_title)
        selected_shorts = short_windows[:SHORTS_COUNT]

        seo = generate_seo_metadata(gemini_client, active_model, vod_title, game_key, selected_shorts)
        youtube = get_youtube_client()
        playlist_id = ensure_game_playlist(youtube, game_key)
        yt_quota_hit = False
        vod_marked = False

        # 1. Optional 16:9 Full Match Recap
        if PUBLISH_16X9_RECAP and segments:
            recap_mp4 = WORK_DIR / "final_recap_16x9.mp4"
            recap_thumb = WORK_DIR / "thumb_16x9.jpg"
            chapters_str = render_16x9_recap(vod_path, segments, recap_mp4, game_key)

            tw_s, tw_e = (selected_shorts[0]["start"], selected_shorts[0]["end"]) if selected_shorts else (segments[0][0], segments[0][1])
            generate_custom_thumbnail_16x9(
                source_vod=vod_path,
                window_start=tw_s,
                window_end=tw_e,
                game_key=game_key,
                headline=seo["match_headline"],
                shock_tag=seo["thumb_shock_tag"],
                out_jpg=recap_thumb,
            )

            full_desc = f"{seo['yt_description']}\n\nMATCH CHAPTERS:\n{chapters_str}\n"
            yt_recap_id, yt_quota_hit = upload_youtube_video(
                youtube=youtube,
                video_path=recap_mp4,
                title=seo["yt_title"],
                description=full_desc,
                tags=seo["yt_tags"],
                thumb_path=recap_thumb,
                playlist_id=playlist_id,
            )
            if yt_recap_id:
                mark_vod_processed(vod_id)
                vod_marked = True
                post_youtube_link_to_facebook_page(yt_recap_id, seo["yt_title"])
            recap_mp4.unlink(missing_ok=True)
            recap_thumb.unlink(missing_ok=True)

        # 2. Vertical 9:16 Shorts/Reels (YouTube Shorts + FB Reels + IG Reels + Custom Cover Thumbnails)
        if selected_shorts:
            log.info("Loading faster-whisper '%s' (cpu/int8)...", WHISPER_MODEL_SIZE)
            whisper_model = WhisperModel(
                WHISPER_MODEL_SIZE,
                device="cpu",
                compute_type="int8",
                cpu_threads=os.cpu_count() or 2,
            )

            shorts_meta = seo["shorts_meta"]
            for idx, s_item in enumerate(selected_shorts):
                meta = shorts_meta[idx]
                short_mp4 = WORK_DIR / f"short_{idx + 1}.mp4"
                short_thumb = WORK_DIR / f"short_thumb_{idx + 1}.jpg"

                # Unique filename per run prevents CDN caching conflicts on IG/FB
                unique_stamp = int(time.time())
                short_mp4_staged = WORK_DIR / f"esports_short_{unique_stamp}_{idx + 1}.mp4"
                short_thumb_staged = WORK_DIR / f"esports_cover_{unique_stamp}_{idx + 1}.jpg"

                render_9x16_short(
                    source_vod=vod_path,
                    short_item=s_item,
                    game_key=game_key,
                    banner_title=seo["match_headline"],
                    whisper_model=whisper_model,
                    gemini_client=gemini_client,
                    model_name=active_model,
                    out_mp4=short_mp4,
                )
                generate_vertical_reel_thumbnail(
                    source_vod=vod_path,
                    window_start=s_item["start"],
                    window_end=s_item["end"],
                    game_key=game_key,
                    headline=meta["thumb_headline"],
                    shock_tag=meta["thumb_shock_tag"],
                    out_jpg=short_thumb,
                )
                shutil.move(str(short_mp4), str(short_mp4_staged))
                shutil.move(str(short_thumb), str(short_thumb_staged))

                published_any = False
                if not yt_quota_hit:
                    yt_sid, yt_quota_hit = upload_youtube_video(
                        youtube=youtube,
                        video_path=short_mp4_staged,
                        title=meta["yt_title"],
                        description=f"{meta['caption']}\n\nFull match recap available on our channel.",
                        tags=meta["tags"],
                        thumb_path=short_thumb_staged,
                        playlist_id=playlist_id,
                    )
                    if yt_sid:
                        published_any = True

                if upload_to_facebook_reels(short_mp4_staged, meta["caption"], short_thumb_staged):
                    published_any = True
                if upload_to_instagram_reels(short_mp4_staged, meta["caption"], short_thumb_staged):
                    published_any = True

                if published_any and not vod_marked:
                    mark_vod_processed(vod_id)
                    vod_marked = True

                short_mp4_staged.unlink(missing_ok=True)
                short_thumb_staged.unlink(missing_ok=True)

        log.info("=== PIPELINE COMPLETED CLEANLY (vod_marked=%s) ===", vod_marked)
    finally:
        cleanup_orphan_stage_branch()
        shutil.rmtree(WORK_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
