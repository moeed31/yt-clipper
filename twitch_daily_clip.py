import json
import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import unicodedata
from datetime import datetime, timedelta, timezone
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
log = logging.getLogger("twitch_daily")


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GEMINI_PREFERRED_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
WHISPER_MODEL_SIZE = os.environ.get("WHISPER_MODEL", "small").strip() or "small"
CLIPS_COUNT = max(1, min(3, env_int("CLIPS_COUNT", 1)))
MIN_CLIP_VIEWS = env_int("MIN_CLIP_VIEWS", 300)
VIRAL_OVERRIDE_VIEWS = env_int("VIRAL_OVERRIDE_VIEWS", 100000)
IG_STAGE_BRANCH = "ig-stage-tmp"

DEFAULT_TWITCH_GAMES = [
    "VALORANT",
    "Counter-Strike",
    "Apex Legends",
    "Call of Duty: Warzone",
]

# Brand Palette (The Rippers Gaming)
BRAND_DARK_RGB = (11, 11, 13)
BRAND_ACCENT_RGB = (0, 123, 255)
BRAND_TWITCH_RGB = (145, 70, 255)
BRAND_YELLOW_RGB = (255, 224, 0)
BRAND_WHITE_RGB = (255, 255, 255)
BRAND_HANDLE = "@THERIPPERSGAMING"

PROCESSED_TWITCH_FILE = Path("processed_twitch_clips.txt")
PLAYLIST_CACHE_FILE = Path("playlists.json")
LOGO_PATH = Path("logo.png").resolve()
CUSTOM_FONTS_DIR = Path("assets/fonts").resolve()
WORK_DIR = Path("work_twitch").resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)

UNSAFE_TITLE_RE = re.compile(
    r"\b(nsfw|nudity|nude|naked|boobs|tits|porn|hentai|onlyfans|strip\s*club|topless|18\+|erotic|sex\s*scene)\b",
    re.IGNORECASE,
)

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
# 1. HTTP SESSION, TEXT SANITIZATION & FONT ENGINE (ZERO MISSING-GLYPH BOXES)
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
    """Strictly converts text to printable ASCII so Pillow & libass never draw missing-glyph boxes."""
    if not text:
        return ""
    s = str(text)
    for src, dst in NON_LATIN_CHAR_REPLACEMENTS.items():
        s = s.replace(src, dst)
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ascii", "ignore").decode("ascii")
    if allow_ass_safe:
        s = s.replace("{", "").replace("}", "").replace("\\", "")
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rsplit(" ", 1)[0].strip() or s[:max_len].strip()
    return s


def sanitize_for_platform(text: str, max_len: int = 0) -> str:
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
        return True
    ascii_alpha = sum(1 for c in alpha_chars if "a" <= c.lower() <= "z")
    return (ascii_alpha / len(alpha_chars)) >= 0.80


def find_bold_font() -> tuple[Optional[Path], str]:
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
    clean = sanitize_for_render(text) or "PRO CLIP"
    for sz in range(start_size, min_size - 1, -2):
        font = load_pil_font(sz)
        wrap_chars = max(8, int(max_width / max(6.0, sz * 0.56)))
        lines = textwrap.wrap(clean, width=wrap_chars) or [clean]
        if len(lines) <= max_lines:
            if all((draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0]) <= max_width for ln in lines):
                return font, lines, int(sz * 1.18)

    font = load_pil_font(min_size)
    wrap_chars = max(10, int(max_width / max(6.0, min_size * 0.56)))
    all_lines = textwrap.wrap(clean, width=wrap_chars) or [clean[:24]]
    lines = all_lines[:max_lines]
    if len(all_lines) > max_lines:
        lines[-1] = lines[-1][: max(3, len(lines[-1]) - 3)].rstrip() + "..."
    return font, lines, int(min_size * 1.18)


def wrap_ass_text(text: str, max_chars_per_line: int = 24, max_lines: int = 2) -> str:
    clean = sanitize_for_render(text)
    if not clean:
        return ""
    return ASS_NEWLINE.join(textwrap.wrap(clean, width=max_chars_per_line)[:max_lines])


def prepare_ass_fonts_dir() -> Optional[Path]:
    if FONT_PATH and CUSTOM_FONTS_DIR.exists() and str(FONT_PATH).startswith(str(CUSTOM_FONTS_DIR)):
        local_fonts = WORK_DIR / "fonts"
        local_fonts.mkdir(parents=True, exist_ok=True)
        dst = local_fonts / FONT_PATH.name
        if not dst.exists():
            shutil.copy2(FONT_PATH, dst)
        return local_fonts
    return None


def prepare_video_logo(max_box: int = 140, opacity: float = 0.85) -> Optional[Path]:
    """Pre-scales and applies alpha opacity to logo.png ONCE so FFmpeg never re-processes it per frame."""
    if not LOGO_PATH.exists():
        return None
    out_png = WORK_DIR / "logo_9x16_prepped.png"
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
        logo.thumbnail((max_box, max_box), Image.Resampling.LANCZOS)
        r, g, b, a = logo.split()
        a = a.point(lambda p: int(p * opacity))
        Image.merge("RGBA", (r, g, b, a)).save(out_png, "PNG")
        return out_png
    except Exception as exc:
        log.warning("Logo pre-scaling skipped: %s", exc)
        return None


def get_video_duration(video_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(video_path.resolve()),
        ],
        timeout=20,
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


def format_ass_time(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = max(0.0, seconds % 60)
    return f"{hrs}:{mins:02d}:{secs:05.2f}"


# ==============================================================================
# 2. STATE TRACKING & GEMINI 3.5 FLASH-LITE CLIENT
# ==============================================================================
def load_processed_clips() -> set[str]:
    if not PROCESSED_TWITCH_FILE.exists():
        PROCESSED_TWITCH_FILE.write_text("", encoding="utf-8")
        return set()
    return {line.strip() for line in PROCESSED_TWITCH_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}


def mark_clip_processed(clip_id: str) -> None:
    if not clip_id:
        return
    processed = load_processed_clips()
    if clip_id not in processed:
        with open(PROCESSED_TWITCH_FILE, "a", encoding="utf-8") as f:
            f.write(f"{clip_id}\n")
        log.info("Marked Twitch clip %s as processed immediately.", clip_id)


def get_target_games() -> list[str]:
    raw = os.environ.get("TWITCH_GAMES", "").strip()
    if raw:
        games = [g.strip() for g in raw.split(",") if g.strip()]
        if games:
            return games
    return list(DEFAULT_TWITCH_GAMES)


def init_gemini() -> tuple[Optional[genai.Client], str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.warning("GEMINI_API_KEY is missing; SEO & subtitle refinement will use local fallbacks.")
        return None, GEMINI_PREFERRED_MODEL

    client = genai.Client(api_key=api_key)
    candidates = [
        GEMINI_PREFERRED_MODEL,
        "gemini-3.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
    ]
    seen: list[str] = []
    for c in candidates:
        if c and c not in seen:
            seen.append(c)

    try:
        available = {m.name.replace("models/", "") for m in client.models.list()}
        for c in seen:
            if c in available:
                log.info("Using active Gemini model: %s", c)
                return client, c
        for name in sorted(available):
            low = name.lower()
            if "flash" in low and all(x not in low for x in ("tts", "image", "embedding", "audio", "live")):
                log.info("Using discovered Gemini Flash model: %s", name)
                return client, name
    except Exception as exc:
        log.warning("Model list check failed (%s); falling back to %s.", exc, GEMINI_PREFERRED_MODEL)
    return client, GEMINI_PREFERRED_MODEL


def call_gemini_structured(
    client: genai.Client,
    model_name: str,
    contents: Any,
    schema: types.Schema,
    retries: int = 2,
) -> dict[str, Any]:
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
                raise ValueError("Gemini returned empty response.")
            raw_text = re.sub(r"^```(?:json)?|```$", "", raw_text, flags=re.MULTILINE).strip()
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
            return parsed
        except Exception as exc:
            last_err = exc
            log.warning("Gemini call failed (attempt %d/%d): %s: %s", attempt, retries + 1, type(exc).__name__, exc)
            if attempt <= retries:
                time.sleep(4 * attempt)
    raise RuntimeError(f"Gemini structured call failed: {last_err}")


# ==============================================================================
# 3. TWITCH DISCOVERY (OFFICIAL HELIX API + SELF-HEALING PARAMETERIZED GQL)
# ==============================================================================
def check_clip_eligibility(
    title: str, views: int, dur: float, lang: str, min_views: int
) -> tuple[bool, str]:
    if not (10.0 <= dur <= 60.5):
        return False, "dur"
    if UNSAFE_TITLE_RE.search(title or ""):
        return False, "nsfw"
    if views < min_views:
        return False, "views"

    lang_norm = (lang or "").strip().lower()
    is_en_meta = (not lang_norm) or lang_norm.startswith("en")
    is_en_title = is_mostly_english_text(title)

    if (is_en_meta and is_en_title) or views >= VIRAL_OVERRIDE_VIEWS:
        return True, "ok"
    return False, "lang"


def fetch_clips_via_helix(
    games: list[str], processed: set[str], pool_size: int, days_back: int, min_views: int
) -> list[dict[str, Any]]:
    client_id = os.environ.get("TWITCH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        return []

    try:
        tok_resp = HTTP.post(
            "https://id.twitch.tv/oauth2/token",
            data={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
            timeout=20,
        )
        tok_data = tok_resp.json()
        access_token = tok_data.get("access_token")
        if not access_token:
            log.warning("Twitch Helix token error: %s", tok_data)
            return []

        headers = {"Client-ID": client_id, "Authorization": f"Bearer {access_token}"}
        started_at = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candidates: list[dict[str, Any]] = []
        seen_slugs: set[str] = set(processed)
        stats = {"raw": 0, "dup": 0, "dur": 0, "nsfw": 0, "views": 0, "lang": 0, "ok": 0}

        for game_name in games:
            g_resp = HTTP.get("https://api.twitch.tv/helix/games", headers=headers, params={"name": game_name}, timeout=15)
            g_list = g_resp.json().get("data") or []
            if not g_list:
                continue
            game_id = g_list[0]["id"]
            resolved_name = g_list[0].get("name") or game_name

            c_resp = HTTP.get(
                "https://api.twitch.tv/helix/clips",
                headers=headers,
                params={"game_id": game_id, "started_at": started_at, "first": 50},
                timeout=20,
            )
            for item in c_resp.json().get("data") or []:
                stats["raw"] += 1
                cid = item.get("id")
                if not cid or cid in seen_slugs:
                    stats["dup"] += 1
                    continue
                views = int(item.get("view_count") or 0)
                dur = float(item.get("duration") or 30.0)
                title = (item.get("title") or "").strip()
                lang = str(item.get("language") or "")
                streamer = (item.get("broadcaster_name") or "Twitch").strip()

                ok, reason = check_clip_eligibility(title, views, dur, lang, min_views)
                stats[reason] += 1
                if not ok:
                    continue
                seen_slugs.add(cid)
                candidates.append({
                    "id": cid,
                    "game": resolved_name,
                    "url": item.get("url") or f"https://clips.twitch.tv/{cid}",
                    "title": title or f"Clutch {resolved_name} Play",
                    "streamer": streamer,
                    "views": views,
                    "duration": dur,
                    "language": lang.lower() or "en",
                })

        candidates.sort(key=lambda x: x["views"], reverse=True)
        selected: list[dict[str, Any]] = []
        seen_channels: set[str] = set()
        for c in candidates:
            ch = c["streamer"].lower()
            if ch not in seen_channels:
                seen_channels.add(ch)
                selected.append(c)
                if len(selected) >= pool_size:
                    break
        log.info(
            "Helix (%dd, min_views=%d): raw=%d dup=%d dur=%d views=%d lang=%d nsfw=%d -> kept=%d",
            days_back, min_views, stats["raw"], stats["dup"], stats["dur"],
            stats["views"], stats["lang"], stats["nsfw"], len(selected),
        )
        return selected
    except Exception as exc:
        log.warning("Twitch Helix API error (%s); falling back to parameterized GQL.", exc)
        return []


def fetch_clips_via_gql(
    games: list[str], processed: set[str], pool_size: int, period: str, min_views: int
) -> list[dict[str, Any]]:
    headers = {
        "Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    en_filter_query = f"""
    query GetEnglishGameClips($gameName: String!, $first: Int!) {{
      game(name: $gameName) {{
        clips(first: $first, criteria: {{ filter: {period}, languages: [EN] }}) {{
          edges {{
            node {{
              slug
              title
              viewCount
              durationSeconds
              url
              language
              broadcaster {{
                displayName
              }}
            }}
          }}
        }}
      }}
    }}
    """

    global_query = f"""
    query GetGlobalGameClips($gameName: String!, $first: Int!) {{
      game(name: $gameName) {{
        clips(first: $first, criteria: {{ period: {period} }}) {{
          edges {{
            node {{
              slug
              title
              viewCount
              durationSeconds
              url
              language
              broadcaster {{
                displayName
              }}
            }}
          }}
        }}
      }}
    }}
    """

    minimal_query = f"""
    query GetMinimalGameClips($gameName: String!, $first: Int!) {{
      game(name: $gameName) {{
        clips(first: $first, criteria: {{ period: {period} }}) {{
          edges {{
            node {{
              slug
              title
              viewCount
              durationSeconds
              url
              broadcaster {{
                displayName
              }}
            }}
          }}
        }}
      }}
    }}
    """

    candidates: list[dict[str, Any]] = []
    seen_slugs: set[str] = set(processed)
    stats = {"raw": 0, "dup": 0, "dur": 0, "nsfw": 0, "views": 0, "lang": 0, "ok": 0}

    for game_name in games:
        collected_edges: list[dict[str, Any]] = []

        # 1. Server-side English filter pulls English clips directly
        try:
            p_en = HTTP.post(
                "https://gql.twitch.tv/gql",
                headers=headers,
                json={"query": en_filter_query, "variables": {"gameName": game_name, "first": 40}},
                timeout=20,
            ).json()
            if not p_en.get("errors"):
                collected_edges.extend(
                    (((p_en.get("data") or {}).get("game") or {}).get("clips") or {}).get("edges") or []
                )
        except Exception as exc:
            log.warning("Twitch GQL EN-filter error for '%s': %s", game_name, exc)

        # 2. Global scan catches 100k+ viral non-English clips & acts as schema fallback
        for q_name, q_body in (("global", global_query), ("minimal", minimal_query)):
            try:
                p_gl = HTTP.post(
                    "https://gql.twitch.tv/gql",
                    headers=headers,
                    json={"query": q_body, "variables": {"gameName": game_name, "first": 50}},
                    timeout=20,
                ).json()
                if p_gl.get("errors"):
                    if q_name == "minimal":
                        log.warning("Twitch GQL error for '%s' (%s): %s", game_name, period, p_gl.get("errors"))
                    continue
                collected_edges.extend(
                    (((p_gl.get("data") or {}).get("game") or {}).get("clips") or {}).get("edges") or []
                )
                break
            except Exception as exc:
                log.warning("Twitch GQL %s exception for '%s': %s", q_name, game_name, exc)

        for edge in collected_edges:
            stats["raw"] += 1
            node = edge.get("node") or {}
            slug = node.get("slug")
            if not slug or slug in seen_slugs:
                stats["dup"] += 1
                continue
            views = int(node.get("viewCount") or 0)
            dur = float(node.get("durationSeconds") or 30.0)
            title = (node.get("title") or "").strip()
            lang = str(node.get("language") or "")
            streamer = ((node.get("broadcaster") or {}).get("displayName") or "Twitch").strip()

            ok, reason = check_clip_eligibility(title, views, dur, lang, min_views)
            stats[reason] += 1
            if not ok:
                continue
            seen_slugs.add(slug)
            candidates.append({
                "id": slug,
                "game": game_name,
                "url": node.get("url") or f"https://clips.twitch.tv/{slug}",
                "title": title or f"Clutch {game_name} Moment",
                "streamer": streamer,
                "views": views,
                "duration": dur,
                "language": lang.lower() or "en",
            })

    candidates.sort(key=lambda x: x["views"], reverse=True)
    selected: list[dict[str, Any]] = []
    seen_channels: set[str] = set()
    for c in candidates:
        ch = c["streamer"].lower()
        if ch not in seen_channels:
            seen_channels.add(ch)
            selected.append(c)
            if len(selected) >= pool_size:
                break

    log.info(
        "GQL (%s, min_views=%d): raw=%d dup=%d dur=%d views=%d lang=%d nsfw=%d -> kept=%d",
        period, min_views, stats["raw"], stats["dup"], stats["dur"],
        stats["views"], stats["lang"], stats["nsfw"], len(selected),
    )
    return selected


def fetch_trending_twitch_clips(processed: set[str], pool_size: int = 8) -> list[dict[str, Any]]:
    games = get_target_games()
    tiers = [
        ("LAST_DAY", 1, MIN_CLIP_VIEWS),
        ("LAST_WEEK", 7, MIN_CLIP_VIEWS),
        ("LAST_WEEK", 7, min(200, MIN_CLIP_VIEWS)),
    ]
    for period, days_back, min_views in tiers:
        clips = fetch_clips_via_helix(games, processed, pool_size, days_back, min_views)
        if not clips:
            clips = fetch_clips_via_gql(games, processed, pool_size, period, min_views)
        if clips:
            return clips
    return []


def download_clip(clip: dict[str, Any], index: int) -> Optional[Path]:
    out_mp4 = WORK_DIR / f"raw_twitch_clip_{index}.mp4"
    out_mp4.unlink(missing_ok=True)
    cmd = [
        "yt-dlp", "--no-warnings", "--socket-timeout", "30", "--retries", "3",
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4", "-o", str(out_mp4), clip["url"],
    ]
    try:
        proc = subprocess.run(cmd, timeout=180)
        if proc.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 50_000:
            return out_mp4
    except Exception as exc:
        log.warning("Download error on %s: %s", clip["url"], exc)
    return None


# ==============================================================================
# 4. SMART FRAME SCORING, VERTICAL REEL COVER & HIGH-SPEED 9:16 RENDER ENGINE
# ==============================================================================
def extract_best_frame(video_path: Path, clip_dur: float, out_jpg: Path) -> Image.Image:
    sample_times = [round(max(0.5, clip_dur * f), 2) for f in (0.18, 0.36, 0.54, 0.72, 0.86)]
    best_score = -1.0
    best_img: Optional[Image.Image] = None

    for idx, t in enumerate(sample_times):
        tmp = WORK_DIR / f"frame_cand_{idx}.jpg"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(min(t, max(0.2, clip_dur - 0.5))),
                    "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(tmp),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
            if not tmp.exists():
                continue
            im = Image.open(tmp).convert("RGB")
            arr = np.asarray(im.resize((320, 180)), dtype=np.float32)
            luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            mean_luma = float(np.mean(luma))
            if mean_luma < 24.0:
                continue
            gx = np.abs(np.diff(luma, axis=1)).mean()
            gy = np.abs(np.diff(luma, axis=0)).mean()
            sat_spread = float(np.std(arr[:, :, 0] - arr[:, :, 1]) + np.std(arr[:, :, 1] - arr[:, :, 2]))
            score = (gx + gy) * 1.4 + sat_spread * 0.6 + mean_luma * 0.06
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


def paste_logo_top_right(canvas: Image.Image, max_box: int = 145, margin_right: int = 38, margin_top: int = 48) -> None:
    if not LOGO_PATH.exists():
        return
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
        logo.thumbnail((max_box, max_box), Image.Resampling.LANCZOS)
        r, g, b, a = logo.split()
        a = a.point(lambda p: int(p * 0.90))
        logo = Image.merge("RGBA", (r, g, b, a))
        canvas.paste(logo, (canvas.width - logo.width - margin_right, margin_top), logo)
    except Exception as exc:
        log.warning("Cover thumbnail logo skipped: %s", exc)


def generate_vertical_reel_thumbnail(
    raw_mp4: Path,
    clip_dur: float,
    clip_meta: dict[str, Any],
    headline: str,
    shock_tag: str,
    out_jpg: Path,
) -> Path:
    raw_tmp = WORK_DIR / "reel_cover_raw.jpg"
    base = extract_best_frame(raw_mp4, clip_dur, raw_tmp)
    base_enhanced = ImageEnhance.Contrast(ImageEnhance.Color(base).enhance(1.38)).enhance(1.22)

    bg_ratio = max(1080 / base_enhanced.width, 1920 / base_enhanced.height)
    bg_w, bg_h = int(base_enhanced.width * bg_ratio), int(base_enhanced.height * bg_ratio)
    bg = base_enhanced.resize((bg_w, bg_h), Image.Resampling.LANCZOS)
    left, top = (bg_w - 1080) // 2, (bg_h - 1920) // 2
    bg = bg.crop((left, top, left + 1080, top + 1920)).filter(ImageFilter.GaussianBlur(radius=28))
    bg = ImageEnhance.Brightness(bg).enhance(0.55).convert("RGBA")

    fg = base_enhanced.resize((1080, 608), Image.Resampling.LANCZOS).convert("RGBA")
    fg_y = (1920 - 608) // 2
    bg.paste(fg, (0, fg_y))

    overlay = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    draw.rectangle([0, fg_y - 6, 1080, fg_y], fill=BRAND_ACCENT_RGB + (255,))
    draw.rectangle([0, fg_y + 608, 1080, fg_y + 614], fill=BRAND_ACCENT_RGB + (255,))

    streamer_clean = sanitize_for_render(clip_meta["streamer"], max_len=18).upper() or "TWITCH"
    game_clean = sanitize_for_render(clip_meta["game"], max_len=20).upper()
    top_pill = f"@{streamer_clean} | {game_clean}"
    f_pill, pill_lines, _ = fit_wrapped_text(draw, top_pill, max_width=880, start_size=34, min_size=24, max_lines=1)
    pb = draw.textbbox((0, 0), pill_lines[0], font=f_pill)
    pw = (pb[2] - pb[0]) + 48
    px = (1080 - pw) // 2
    draw.rounded_rectangle([px, 386, px + pw, 446], radius=10, fill=BRAND_TWITCH_RGB + (255,))
    draw.text((px + 24, 398), pill_lines[0], font=f_pill, fill=BRAND_WHITE_RGB + (255,))

    clean_shock = sanitize_for_render(shock_tag, max_len=18).upper() or "VIRAL CLIP"
    f_shock, shock_lines, _ = fit_wrapped_text(draw, clean_shock, max_width=640, start_size=46, min_size=30, max_lines=1)
    sb = draw.textbbox((0, 0), shock_lines[0], font=f_shock)
    bw = (sb[2] - sb[0]) + 56
    bx = (1080 - bw) // 2
    draw.rounded_rectangle([bx, 470, bx + bw, 558], radius=16, fill=BRAND_YELLOW_RGB + (255,), outline=(0, 0, 0, 255), width=5)
    draw.text((bx + 28, 490), shock_lines[0], font=f_shock, fill=BRAND_DARK_RGB + (255,))

    f_hook, hook_lines, hook_step = fit_wrapped_text(draw, headline.upper(), max_width=940, start_size=76, min_size=44, max_lines=2)
    cur_y = 1315
    for ln in hook_lines:
        lb = draw.textbbox((0, 0), ln, font=f_hook)
        lx = (1080 - (lb[2] - lb[0])) // 2
        draw.text((lx + 4, cur_y + 5), ln, font=f_hook, fill=(0, 0, 0, 235))
        draw.text((lx, cur_y), ln, font=f_hook, fill=BRAND_WHITE_RGB + (255,))
        cur_y += hook_step

    f_handle = load_pil_font(30)
    hb = draw.textbbox((0, 0), BRAND_HANDLE, font=f_handle)
    draw.text(((1080 - (hb[2] - hb[0])) // 2, cur_y + 18), BRAND_HANDLE, font=f_handle, fill=BRAND_YELLOW_RGB + (230,))

    combined = Image.alpha_composite(bg, overlay)
    paste_logo_top_right(combined)
    combined.convert("RGB").save(out_jpg, "JPEG", quality=92, optimize=True)
    raw_tmp.unlink(missing_ok=True)
    log.info("Generated vertical Reel/Short thumbnail: %s", out_jpg.name)
    return out_jpg


def trim_yt_tags(tags: list[str], max_count: int = 12, max_total_chars: int = 440) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for t in tags:
        ct = sanitize_for_render(t, max_len=30)
        if not ct or ct.lower() in seen:
            continue
        cost = len(ct) + (1 if out else 0)
        if total + cost > max_total_chars or len(out) >= max_count:
            break
        seen.add(ct.lower())
        out.append(ct)
        total += cost
    return out


def optimize_clip_with_gemini(
    client: Optional[genai.Client],
    model_name: str,
    word_chunks: list[dict[str, Any]],
    clip_meta: dict[str, Any],
    detected_lang: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    game_name = clip_meta["game"]
    streamer = clip_meta["streamer"]
    raw_title = clip_meta["title"]

    clean_game_tag = re.sub(r"[^A-Za-z0-9]", "", game_name)
    clean_streamer_tag = re.sub(r"[^A-Za-z0-9]", "", streamer)
    fallback_hook = sanitize_for_render(raw_title, max_len=26).upper() or f"{game_name.upper()} PLAY"

    fallback_meta: dict[str, Any] = {
        "banner_hook": fallback_hook,
        "thumb_headline": fallback_hook[:24],
        "thumb_shock_tag": "PRO CLIP",
        "yt_title": sanitize_for_platform(f"{fallback_hook} | @{streamer} ({game_name}) #Shorts", 95),
        "social_caption": sanitize_for_platform(
            f"@{streamer} drops a wild moment in {game_name}.\n\n"
            f"Skill or pure luck on this play? Drop your take below! 👇\n"
            f"Credit: @{streamer} on Twitch | Follow {BRAND_HANDLE} for daily clips.\n\n"
            f"#{clean_game_tag} #{clean_streamer_tag} #TwitchClips #Gaming #Shorts"
        ),
        "yt_tags": trim_yt_tags([game_name, streamer, f"{game_name} clips", "twitch highlights", "gaming shorts", "pro play"]),
    }

    if not client:
        return word_chunks, fallback_meta

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "banner_hook": types.Schema(type=types.Type.STRING),
            "thumb_headline": types.Schema(type=types.Type.STRING),
            "thumb_shock_tag": types.Schema(type=types.Type.STRING),
            "yt_title": types.Schema(type=types.Type.STRING),
            "social_caption": types.Schema(type=types.Type.STRING),
            "yt_tags": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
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
            ),
        },
        required=["banner_hook", "thumb_headline", "thumb_shock_tag", "yt_title", "social_caption", "yt_tags", "subs"],
    )

    lines_payload = [{"i": idx, "t": c["text"]} for idx, c in enumerate(word_chunks)]
    prompt = (
        f"Twitch Clip Title: '{raw_title}' | Streamer: @{streamer} | Game: {game_name} | Views: {clip_meta['views']} | Detected Audio Lang: {detected_lang}.\n"
        f"Subtitle chunks: {json.dumps(lines_payload, ensure_ascii=False)}\n\n"
        "You are an expert gaming Shorts/Reels SEO editor. Write EVERYTHING in crisp, natural ENGLISH (translate if needed).\n"
        "Rules:\n"
        "- 'banner_hook': 3-5 word SPECIFIC hook (max 28 chars, ALL CAPS, NO emojis, pure ASCII).\n"
        "- 'thumb_headline': 3-4 word vertical cover headline (max 24 chars, ALL CAPS, NO emojis, pure ASCII).\n"
        "- 'thumb_shock_tag': 2-word punchy badge (max 16 chars, ALL CAPS, NO emojis, pure ASCII).\n"
        "- 'yt_title': High-CTR English YouTube Short title under 88 chars mentioning @{streamer} and {game_name}, ending with #Shorts (NO emojis, NO generic '#1' numbering).\n"
        "- 'social_caption': 1-line specific hook + 1 debate question (avoid generic 'rate 1-10' spam) + Twitch credit for @{streamer} + 4-5 high-intent hashtags (standard emojis allowed here only).\n"
        "- 'yt_tags': 8-12 targeted English search keywords.\n"
        "- 'subs': Clean, punchy ALL CAPS English ASCII text (0 emojis, 2-4 words per entry) matching each input index. Keep word count unchanged when already accurate English so timestamps stay exact."
    )

    try:
        parsed = call_gemini_structured(client, model_name, prompt, schema, retries=1)
        sub_map = {
            int(item["i"]): sanitize_for_render(str(item["t"])).upper()
            for item in parsed.get("subs", [])
            if "i" in item and "t" in item
        }
        for idx, chunk in enumerate(word_chunks):
            new_txt = sub_map.get(idx, "")
            if not new_txt:
                continue
            new_words = [w for w in new_txt.split() if w]
            if not new_words:
                continue
            old_words = chunk["words"]
            if len(new_words) == len(old_words):
                chunk["words"] = [{"w": nw, "s": ow["s"], "e": ow["e"]} for nw, ow in zip(new_words, old_words)]
            else:
                c_s, c_e = chunk["start"], max(chunk["start"] + 0.15, chunk["end"])
                step = (c_e - c_s) / len(new_words)
                chunk["words"] = [
                    {"w": nw, "s": c_s + j * step, "e": (c_s + (j + 1) * step if j < len(new_words) - 1 else c_e)}
                    for j, nw in enumerate(new_words)
                ]
            chunk["text"] = " ".join(new_words)

        yt_title = sanitize_for_platform(parsed.get("yt_title") or fallback_meta["yt_title"], 95)
        if "#shorts" not in yt_title.lower() and len(yt_title) <= 87:
            yt_title = f"{yt_title} #Shorts"

        meta = {
            "banner_hook": sanitize_for_render(parsed.get("banner_hook") or fallback_meta["banner_hook"], max_len=28).upper() or fallback_meta["banner_hook"],
            "thumb_headline": sanitize_for_render(parsed.get("thumb_headline") or fallback_meta["thumb_headline"], max_len=24).upper() or fallback_meta["thumb_headline"],
            "thumb_shock_tag": sanitize_for_render(parsed.get("thumb_shock_tag") or fallback_meta["thumb_shock_tag"], max_len=16).upper() or fallback_meta["thumb_shock_tag"],
            "yt_title": yt_title,
            "social_caption": sanitize_for_platform(parsed.get("social_caption") or fallback_meta["social_caption"], 2100),
            "yt_tags": trim_yt_tags(parsed.get("yt_tags") or fallback_meta["yt_tags"]),
        }
        return word_chunks, meta
    except Exception as exc:
        log.error("Gemini clip optimization failed (%s); using clean fallback.", exc)
        return word_chunks, fallback_meta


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

            parts = []
            for j, cw in enumerate(clean_words):
                if not cw:
                    continue
                if j == active_idx:
                    parts.append(r"{\c&H0000E6FF&\fscx116\fscy116}" + cw + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(cw)
            if parts:
                events.append(
                    f"Dialogue: 2,{format_ass_time(w_start)},{format_ass_time(w_end)},WordSub,,0,0,0,,{' '.join(parts)}"
                )
    return events


def transcribe_and_verify_language(
    raw_mp4: Path, clip_dur: float, clip_meta: dict[str, Any], whisper_model: WhisperModel
) -> tuple[bool, str, list[dict[str, Any]]]:
    if not has_audio_stream(raw_mp4):
        return True, "en", []

    wav_clip = WORK_DIR / "clip_audio.wav"
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(raw_mp4), "-t", str(clip_dur),
                "-vn", "-ac", "1", "-ar", "16000", str(wav_clip),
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
        detected_lang = str(getattr(info, "language", "en") or "en").lower()
        lang_prob = float(getattr(info, "language_probability", 1.0) or 1.0)

        if detected_lang != "en" and lang_prob >= 0.75 and clip_meta["views"] < VIRAL_OVERRIDE_VIEWS:
            log.info(
                "Skipping non-English clip '%s' (detected=%s prob=%.2f, %d views < %d viral override).",
                clip_meta["id"], detected_lang, lang_prob, clip_meta["views"], VIRAL_OVERRIDE_VIEWS,
            )
            return False, detected_lang, []

        word_chunks: list[dict[str, Any]] = []
        for seg in segments_gen:
            if seg.words:
                buf: list[dict[str, Any]] = []
                for w in seg.words:
                    cw = sanitize_for_render(w.word).upper()
                    if not cw:
                        continue
                    buf.append({"w": cw, "s": max(0.0, float(w.start)), "e": min(clip_dur, float(w.end))})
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
                words = sanitize_for_render(seg.text).upper().split()
                if words:
                    s_s, s_e = max(0.0, float(seg.start)), min(clip_dur, float(seg.end))
                    step = max(0.15, s_e - s_s) / len(words)
                    for idx in range(0, len(words), 3):
                        grp = words[idx: idx + 3]
                        objs = [{"w": gw, "s": s_s + (idx + j) * step, "e": s_s + (idx + j + 1) * step} for j, gw in enumerate(grp)]
                        word_chunks.append({
                            "start": objs[0]["s"],
                            "end": objs[-1]["e"],
                            "text": " ".join(grp),
                            "words": objs,
                        })
        log.info("Transcribed clip (%s, prob=%.2f) -> %d subtitle phrases.", detected_lang, lang_prob, len(word_chunks))
        return True, detected_lang, word_chunks
    finally:
        wav_clip.unlink(missing_ok=True)


def render_vertical_short(
    raw_mp4: Path,
    clip_dur: float,
    clip_meta: dict[str, Any],
    word_chunks: list[dict[str, Any]],
    seo_meta: dict[str, Any],
    prepped_logo: Optional[Path],
    out_mp4: Path,
) -> Path:
    """
    Ultra-fast 9:16 renderer (~15-25s on GitHub Actions CPU):
    - Drops 60fps -> 30fps FIRST via fps=30 before splitting background/foreground.
    - Blurs background at 180x320 (36x fewer pixels) then bilinear-scales to 1080x1920.
    - Overlays pre-scaled transparent logo PNG prepared once with Pillow.
    """
    t0 = time.monotonic()
    ass_file = WORK_DIR / "subtitles.ass"
    clean_streamer = sanitize_for_render(clip_meta["streamer"], max_len=20).upper() or "TWITCH"
    clean_game = sanitize_for_render(clip_meta["game"], max_len=22).upper()
    clean_banner = wrap_ass_text(seo_meta["banner_hook"], max_chars_per_line=24, max_lines=2)
    cta_start = max(3.0, clip_dur - 2.8)

    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopBanner,{ASS_FONT_NAME},44,&H00FFFFFF,&H000000FF,&H00000000,&HB4FF4691,-1,0,0,0,100,100,0,0,3,14,0,8,50,50,205,1
Style: WordSub,{ASS_FONT_NAME},68,&H00FFFFFF,&H0000E6FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,4,2,65,65,495,1
Style: Watermark,{ASS_FONT_NAME},28,&HA0FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,2,0,1,3,1,7,38,40,86,1
Style: EndCTA,{ASS_FONT_NAME},40,&H00FFFFFF,&H0000E6FF,&H00000000,&HD8FF7B00,-1,0,0,0,100,100,0,0,3,14,0,8,45,45,435,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = [
        f"Dialogue: 0,0:00:00.00,{format_ass_time(clip_dur)},TopBanner,,0,0,0,,@{clean_streamer} | {clean_game}{ASS_NEWLINE}{clean_banner}",
        f"Dialogue: 0,0:00:00.00,{format_ass_time(clip_dur)},Watermark,,0,0,0,,{BRAND_HANDLE}",
        f"Dialogue: 3,{format_ass_time(cta_start)},{format_ass_time(clip_dur)},EndCTA,,0,0,0,,FOLLOW & SUBSCRIBE{ASS_NEWLINE}{BRAND_HANDLE}",
    ]
    events.extend(build_hormozi_ass_events(word_chunks, clip_dur))
    ass_file.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")

    local_fonts = prepare_ass_fonts_dir()
    ass_filter = "ass=subtitles.ass:fontsdir=fonts" if local_fonts else "ass=subtitles.ass"
    has_logo = bool(prepped_logo and prepped_logo.exists())

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-t", str(clip_dur), "-i", str(raw_mp4)]

    base_graph = (
        "[0:v]fps=30,split=2[vbg][vfg];"
        "[vbg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,"
        "boxblur=8:2,eq=brightness=-0.18:saturation=1.22,"
        "scale=1080:1920:flags=bilinear[bg];"
        "[vfg]scale=1080:-2:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,{ass_filter}"
    )

    if has_logo:
        cmd.extend(["-i", str(prepped_logo)])
        vf_complex = (
            f"{base_graph}[subbed];"
            "[subbed][1:v]overlay=W-w-35:45:shortest=0:eof_action=repeat,format=yuv420p[vout]"
        )
    else:
        vf_complex = f"{base_graph},format=yuv420p[vout]"

    cmd.extend(["-filter_complex", vf_complex, "-map", "[vout]"])
    if has_audio_stream(raw_mp4):
        cmd.extend(["-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"])

    cmd.extend([
        "-t", str(clip_dur),
        "-c:v", "libx264", "-preset", "superfast", "-crf", "24",
        "-maxrate", "3500k", "-bufsize", "7000k",
        "-r", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "0",
        str(out_mp4),
    ])

    proc = subprocess.run(
        cmd, cwd=str(WORK_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=180
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 9:16 render failed: {(proc.stderr or '').strip()[-400:]}")

    log.info(
        "Rendered 9:16 Twitch Short in %.1fs: %s (%.1f MB | %.1fs)",
        time.monotonic() - t0, out_mp4.name, out_mp4.stat().st_size / (1024 * 1024), clip_dur,
    )
    return out_mp4


# ==============================================================================
# 5. ZERO-BLOAT HTTPS STAGING (OPTIONAL VPS/CDN OR ORPHAN GIT PLUMBING BRANCH)
# ==============================================================================
def stage_files_via_orphan_branch(files: list[Path], branch: str = IG_STAGE_BRANCH) -> dict[str, str]:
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

    tree_sha = subprocess.check_output(["git", "mktree"], input="\n".join(sorted(tree_lines)) + "\n", text=True, timeout=30).strip()
    commit_sha = subprocess.check_output(
        ["git", "commit-tree", tree_sha, "-m", "temp: ephemeral ig twitch stage [skip ci]"],
        text=True, timeout=30,
    ).strip()
    subprocess.run(["git", "push", "--force", "origin", f"{commit_sha}:refs/heads/{branch}"], timeout=90, check=True)

    urls: dict[str, str] = {}
    for fname in filenames:
        raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{fname}"
        ready = False
        for attempt in range(5):
            time.sleep(2 + attempt)
            try:
                head = HTTP.head(raw_url, timeout=15, allow_redirects=True)
                if head.status_code == 200:
                    ready = True
                    break
            except Exception as exc:
                log.warning("Staging URL probe error: %s", exc)
        if not ready:
            raise RuntimeError(f"Staging URL unreachable: {raw_url}")
        urls[fname] = raw_url
    return urls


def stage_media_for_instagram(video_path: Path, thumb_path: Optional[Path]) -> tuple[Optional[str], Optional[str]]:
    base_url = os.environ.get("STAGING_BASE_URL", "").strip().rstrip("/")
    upload_cmd_tpl = os.environ.get("STAGING_UPLOAD_CMD", "").strip()

    if base_url and upload_cmd_tpl:
        try:
            vid_url, cov_url = None, None
            for label, fp in [("video", video_path), ("thumb", thumb_path)]:
                if not fp or not fp.exists():
                    continue
                subprocess.run(upload_cmd_tpl.format(file=str(fp.resolve()), name=fp.name), shell=True, timeout=120, check=True)
                if label == "video":
                    vid_url = f"{base_url}/{fp.name}"
                else:
                    cov_url = f"{base_url}/{fp.name}"
            return vid_url, cov_url
        except Exception as exc:
            log.error("External staging failed (%s); falling back to orphan branch.", exc)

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
# 6. MULTI-PLATFORM PUBLISHERS (YOUTUBE SHORTS, FB REELS, IG REELS + COVERS)
# ==============================================================================
def get_youtube_client():
    cid = os.environ.get("YT_CLIENT_ID", "").strip()
    csec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        return None
    creds = Credentials(
        token=None,
        refresh_token=rtok,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cid,
        client_secret=csec,
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def ensure_twitch_shorts_playlist(youtube) -> Optional[str]:
    if not youtube:
        return None
    cache: dict[str, str] = {}
    if PLAYLIST_CACHE_FILE.exists():
        try:
            cache = json.loads(PLAYLIST_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    if cache.get("twitch_daily"):
        return cache["twitch_daily"]

    title = "Best Daily Twitch Gaming Clips & Pro Highlights"
    try:
        res = youtube.playlists().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": title,
                    "description": "Top daily English and viral Twitch gaming highlights curated by The Rippers Gaming.",
                    "defaultLanguage": "en",
                },
                "status": {"privacyStatus": "public"},
            },
        ).execute()
        pl_id = res["id"]
        cache["twitch_daily"] = pl_id
        PLAYLIST_CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        return pl_id
    except Exception as exc:
        log.warning("Playlist creation skipped: %s", exc)
        return None


def upload_youtube_short(
    youtube,
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    thumb_path: Optional[Path],
    playlist_id: Optional[str],
) -> tuple[Optional[str], bool]:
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
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }
        media = MediaFileUpload(str(video_path), chunksize=10 * 1024 * 1024, resumable=True)
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        res = None
        while res is None:
            _, res = req.next_chunk()
        vid_id = res["id"]
        log.info("YouTube Short uploaded: https://youtube.com/shorts/%s", vid_id)

        if thumb_path and thumb_path.exists():
            try:
                youtube.thumbnails().set(
                    videoId=vid_id,
                    media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
                ).execute()
                log.info("Custom YouTube Short thumbnail applied.")
            except Exception as te:
                log.warning("YouTube Short thumbnail note: %s", te)

        if playlist_id:
            try:
                youtube.playlistItems().insert(
                    part="snippet",
                    body={"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": vid_id}}},
                ).execute()
            except Exception as pe:
                log.warning("Playlist insert warning: %s", pe)
        return vid_id, False
    except HttpError as exc:
        err_text = str(exc)
        if "uploadLimitExceeded" in err_text or "quotaExceeded" in err_text:
            log.warning("YouTube daily limit hit; skipping remaining YT uploads so FB & IG continue.")
            return None, True
        log.error("YouTube HttpError: %s", exc)
        return None, False
    except Exception as exc:
        log.error("YouTube upload error: %s", exc)
        return None, False


def upload_to_facebook_reels(video_path: Path, caption: str, thumb_path: Optional[Path]) -> bool:
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (page_id and token):
        return False
    try:
        init_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{page_id}/video_reels"
        init_res = HTTP.post(init_url, data={"upload_phase": "start", "access_token": token}, timeout=30).json()
        if "video_id" not in init_res or "upload_url" not in init_res:
            log.error("FB Reel init failed: %s", init_res)
            return False

        video_id = init_res["video_id"]
        with open(video_path, "rb") as vf:
            up_resp = HTTP.post(
                init_res["upload_url"],
                headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(video_path.stat().st_size)},
                data=vf,
                timeout=180,
            )
        if not up_resp.ok:
            log.error("FB Reel binary upload failed (%d): %s", up_resp.status_code, up_resp.text[:250])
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
                    log.info("Facebook Reel custom thumbnail applied.")
                else:
                    log.warning("FB Reel thumbnail note: %s", t_res)
            except Exception as te:
                log.warning("FB Reel thumbnail skipped: %s", te)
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

        c_res = HTTP.post(f"https://graph.facebook.com/{META_GRAPH_VERSION}/{ig_user_id}/media", data=payload, timeout=30).json()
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
# 7. MAIN EXECUTION PIPELINE
# ==============================================================================
def main() -> None:
    log.info(
        "=== Twitch Daily Clipper (Meta=%s | Gemini=%s | Target=%d | Logo=%s | Font=%s) ===",
        META_GRAPH_VERSION, GEMINI_PREFERRED_MODEL, CLIPS_COUNT, LOGO_PATH.exists(), ASS_FONT_NAME,
    )

    try:
        processed = load_processed_clips()
        candidates = fetch_trending_twitch_clips(processed, pool_size=max(6, CLIPS_COUNT * 4))
        if not candidates:
            log.info("No new eligible English or 100k+ viral Twitch clips found right now.")
            return

        gemini_client, active_model = init_gemini()
        youtube = get_youtube_client()
        playlist_id = ensure_twitch_shorts_playlist(youtube)
        prepped_logo = prepare_video_logo(max_box=140, opacity=0.85)
        yt_quota_hit = False

        log.info("Loading faster-whisper '%s' (cpu/int8)...", WHISPER_MODEL_SIZE)
        whisper_model = WhisperModel(
            WHISPER_MODEL_SIZE,
            device="cpu",
            compute_type="int8",
            cpu_threads=os.cpu_count() or 2,
        )

        published_clips = 0
        for idx, clip_meta in enumerate(candidates):
            if published_clips >= CLIPS_COUNT:
                break

            log.info(
                "Candidate %d/%d: '@%s' (%s | %s views) - %s",
                idx + 1, len(candidates), clip_meta["streamer"], clip_meta["game"],
                f"{clip_meta['views']:,}", clip_meta["title"][:60],
            )
            raw_mp4 = download_clip(clip_meta, idx)
            if not raw_mp4:
                continue

            try:
                clip_dur = min(58.0, get_video_duration(raw_mp4))
                if clip_dur < 10.0:
                    continue

                keep, detected_lang, word_chunks = transcribe_and_verify_language(
                    raw_mp4, clip_dur, clip_meta, whisper_model
                )
                if not keep:
                    mark_clip_processed(clip_meta["id"])
                    continue

                word_chunks, seo_meta = optimize_clip_with_gemini(
                    gemini_client, active_model, word_chunks, clip_meta, detected_lang
                )

                unique_stamp = int(time.time())
                final_short = WORK_DIR / f"twitch_short_{unique_stamp}_{published_clips + 1}.mp4"
                cover_jpg = WORK_DIR / f"twitch_cover_{unique_stamp}_{published_clips + 1}.jpg"

                render_vertical_short(raw_mp4, clip_dur, clip_meta, word_chunks, seo_meta, prepped_logo, final_short)
                generate_vertical_reel_thumbnail(
                    raw_mp4=raw_mp4,
                    clip_dur=clip_dur,
                    clip_meta=clip_meta,
                    headline=seo_meta["thumb_headline"],
                    shock_tag=seo_meta["thumb_shock_tag"],
                    out_jpg=cover_jpg,
                )

                published_any = False
                if not yt_quota_hit:
                    yt_id, yt_quota_hit = upload_youtube_short(
                        youtube=youtube,
                        video_path=final_short,
                        title=seo_meta["yt_title"],
                        description=seo_meta["social_caption"],
                        tags=seo_meta["yt_tags"],
                        thumb_path=cover_jpg,
                        playlist_id=playlist_id,
                    )
                    if yt_id:
                        published_any = True

                if upload_to_facebook_reels(final_short, seo_meta["social_caption"], cover_jpg):
                    published_any = True
                if upload_to_instagram_reels(final_short, seo_meta["social_caption"], cover_jpg):
                    published_any = True

                if published_any:
                    mark_clip_processed(clip_meta["id"])
                    published_clips += 1
                    if published_clips < CLIPS_COUNT:
                        time.sleep(10)

                final_short.unlink(missing_ok=True)
                cover_jpg.unlink(missing_ok=True)
            finally:
                raw_mp4.unlink(missing_ok=True)

        log.info("=== TWITCH DAILY CLIPPER FINISHED (published=%d/%d) ===", published_clips, CLIPS_COUNT)
    finally:
        cleanup_orphan_stage_branch()
        shutil.rmtree(WORK_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
