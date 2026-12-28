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
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageEnhance, ImageFont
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
log = logging.getLogger("twitch_weekly")


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GEMINI_PREFERRED_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
CLIPS_COUNT = max(3, min(12, env_int("CLIPS_COUNT", 8)))
MIN_CLIP_VIEWS = env_int("MIN_CLIP_VIEWS", 2500)
VIRAL_OVERRIDE_VIEWS = env_int("VIRAL_OVERRIDE_VIEWS", 100000)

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

WORK_DIR = Path("work_weekly").resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)
COMPILATION_RECORD = Path("processed_compilation_clips.txt")
PLAYLIST_CACHE_FILE = Path("playlists.json")
LOGO_PATH = Path("logo.png").resolve()
CUSTOM_FONTS_DIR = Path("assets/fonts").resolve()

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
    clean = sanitize_for_render(text) or "BEST OF THE WEEK"
    for sz in range(start_size, min_size - 1, -2):
        font = load_pil_font(sz)
        wrap_chars = max(8, int(max_width / max(6.0, sz * 0.56)))
        lines = textwrap.wrap(clean, width=wrap_chars) or [clean]
        if len(lines) <= max_lines:
            if all((draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0]) <= max_width for ln in lines):
                return font, lines, int(sz * 1.18)

    font = load_pil_font(min_size)
    wrap_chars = max(10, int(max_width / max(6.0, min_size * 0.56)))
    all_lines = textwrap.wrap(clean, width=wrap_chars) or [clean[:26]]
    lines = all_lines[:max_lines]
    if len(all_lines) > max_lines:
        lines[-1] = lines[-1][: max(3, len(lines[-1]) - 3)].rstrip() + "..."
    return font, lines, int(min_size * 1.18)


def prepare_ass_fonts_dir() -> Optional[Path]:
    if FONT_PATH and CUSTOM_FONTS_DIR.exists() and str(FONT_PATH).startswith(str(CUSTOM_FONTS_DIR)):
        local_fonts = WORK_DIR / "fonts"
        local_fonts.mkdir(parents=True, exist_ok=True)
        dst = local_fonts / FONT_PATH.name
        if not dst.exists():
            shutil.copy2(FONT_PATH, dst)
        return local_fonts
    return None


def prepare_video_logo(max_box: int = 150, opacity: float = 0.85) -> Optional[Path]:
    """Pre-scales and applies alpha opacity to logo.png ONCE so FFmpeg never re-processes it per frame."""
    if not LOGO_PATH.exists():
        return None
    out_png = WORK_DIR / "logo_16x9_prepped.png"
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


def format_yt_timestamp(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"


def trim_yt_tags(tags: list[str], max_count: int = 15, max_total_chars: int = 460) -> list[str]:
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


# ==============================================================================
# 2. STATE TRACKING & GEMINI 3.5 FLASH-LITE CLIENT
# ==============================================================================
def load_recorded_clips() -> set[str]:
    if not COMPILATION_RECORD.exists():
        COMPILATION_RECORD.write_text("", encoding="utf-8")
        return set()
    return {line.strip() for line in COMPILATION_RECORD.read_text(encoding="utf-8").splitlines() if line.strip()}


def record_clips(clip_ids: list[str]) -> None:
    recorded = load_recorded_clips()
    added = 0
    with open(COMPILATION_RECORD, "a", encoding="utf-8") as f:
        for cid in clip_ids:
            if cid and cid not in recorded:
                f.write(f"{cid}\n")
                recorded.add(cid)
                added += 1
    log.info("Recorded %d processed compilation clip IDs.", added)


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
        log.warning("GEMINI_API_KEY is missing; SEO metadata will use local fallbacks.")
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
                raise ValueError("Gemini returned empty text.")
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
# 3. WEEKLY TWITCH DISCOVERY (OFFICIAL HELIX + SELF-HEALING ENGLISH/VIRAL GQL)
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


def rank_diverse_clips(candidates: list[dict[str, Any]], pool_size: int) -> list[dict[str, Any]]:
    candidates.sort(key=lambda x: x["views"], reverse=True)
    selected: list[dict[str, Any]] = []
    seen_streamers: set[str] = set()

    for c in candidates:
        ch = c["streamer"].lower()
        if ch not in seen_streamers:
            seen_streamers.add(ch)
            selected.append(c)
            if len(selected) >= pool_size:
                return selected

    counts: dict[str, int] = {c["streamer"].lower(): 1 for c in selected}
    for c in candidates:
        if c in selected:
            continue
        ch = c["streamer"].lower()
        if counts.get(ch, 0) < 2:
            counts[ch] = counts.get(ch, 0) + 1
            selected.append(c)
            if len(selected) >= pool_size:
                break
    return selected


def fetch_weekly_clips_via_helix(
    games: list[str], recorded: set[str], pool_size: int, days_back: int, min_views: int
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
        access_token = tok_resp.json().get("access_token")
        if not access_token:
            return []

        headers = {"Client-ID": client_id, "Authorization": f"Bearer {access_token}"}
        started_at = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set(recorded)
        stats = {"raw": 0, "dup": 0, "dur": 0, "nsfw": 0, "views": 0, "lang": 0, "ok": 0}

        for game_name in games:
            g_list = HTTP.get("https://api.twitch.tv/helix/games", headers=headers, params={"name": game_name}, timeout=15).json().get("data") or []
            if not g_list:
                continue
            game_id = g_list[0]["id"]
            resolved_name = g_list[0].get("name") or game_name

            c_data = HTTP.get(
                "https://api.twitch.tv/helix/clips",
                headers=headers,
                params={"game_id": game_id, "started_at": started_at, "first": 50},
                timeout=20,
            ).json().get("data") or []
            for item in c_data:
                stats["raw"] += 1
                cid = item.get("id")
                if not cid or cid in seen_ids:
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
                seen_ids.add(cid)
                candidates.append({
                    "id": cid,
                    "game": resolved_name,
                    "url": item.get("url") or f"https://clips.twitch.tv/{cid}",
                    "title": title or f"Top {resolved_name} Play",
                    "streamer": streamer,
                    "views": views,
                    "duration": dur,
                })

        ranked = rank_diverse_clips(candidates, pool_size)
        log.info(
            "Helix (%dd, min_views=%d): raw=%d dup=%d dur=%d views=%d lang=%d nsfw=%d -> kept=%d",
            days_back, min_views, stats["raw"], stats["dup"], stats["dur"],
            stats["views"], stats["lang"], stats["nsfw"], len(ranked),
        )
        return ranked
    except Exception as exc:
        log.warning("Twitch Helix API failed (%s); falling back to parameterized GQL.", exc)
        return []


def fetch_weekly_clips_via_gql(
    games: list[str], recorded: set[str], pool_size: int, period: str, min_views: int
) -> list[dict[str, Any]]:
    headers = {
        "Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    en_filter_query = f"""
    query GetEnglishWeeklyClips($gameName: String!, $first: Int!) {{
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
    query GetGlobalWeeklyClips($gameName: String!, $first: Int!) {{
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
    query GetMinimalWeeklyClips($gameName: String!, $first: Int!) {{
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
    seen_ids: set[str] = set(recorded)
    stats = {"raw": 0, "dup": 0, "dur": 0, "nsfw": 0, "views": 0, "lang": 0, "ok": 0}

    for game_name in games:
        collected_edges: list[dict[str, Any]] = []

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
            if not slug or slug in seen_ids:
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
            seen_ids.add(slug)
            candidates.append({
                "id": slug,
                "game": game_name,
                "url": node.get("url") or f"https://clips.twitch.tv/{slug}",
                "title": title or f"Top {game_name} Highlight",
                "streamer": streamer,
                "views": views,
                "duration": dur,
            })

    ranked = rank_diverse_clips(candidates, pool_size)
    log.info(
        "GQL (%s, min_views=%d): raw=%d dup=%d dur=%d views=%d lang=%d nsfw=%d -> kept=%d",
        period, min_views, stats["raw"], stats["dup"], stats["dur"],
        stats["views"], stats["lang"], stats["nsfw"], len(ranked),
    )
    return ranked


def fetch_weekly_top_clips(pool_size: int) -> list[dict[str, Any]]:
    recorded = load_recorded_clips()
    games = get_target_games()
    tiers = [
        ("LAST_WEEK", 7, MIN_CLIP_VIEWS),
        ("LAST_WEEK", 7, min(500, MIN_CLIP_VIEWS)),
        ("LAST_MONTH", 30, MIN_CLIP_VIEWS),
    ]
    for period, days_back, min_views in tiers:
        clips = fetch_weekly_clips_via_helix(games, recorded, pool_size, days_back, min_views)
        if len(clips) < 3:
            clips = fetch_weekly_clips_via_gql(games, recorded, pool_size, period, min_views)
        if len(clips) >= 3:
            return clips
    return []


def download_raw_clip(clip: dict[str, Any], index: int) -> Optional[Path]:
    raw_mp4 = WORK_DIR / f"raw_clip_{index}.mp4"
    raw_mp4.unlink(missing_ok=True)
    cmd = [
        "yt-dlp", "--no-warnings", "--socket-timeout", "30", "--retries", "3",
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4", "-o", str(raw_mp4), clip["url"],
    ]
    try:
        proc = subprocess.run(cmd, timeout=180)
        if proc.returncode == 0 and raw_mp4.exists() and raw_mp4.stat().st_size > 50_000:
            return raw_mp4
    except Exception as exc:
        log.warning("Download failed for %s: %s", clip["url"], exc)
    return None


# ==============================================================================
# 4. GEMINI 3.5 AI SEO & ENGLISH TRANSLATION ENGINE
# ==============================================================================
def generate_weekly_seo_and_translations(
    client: Optional[genai.Client], model_name: str, clips: list[dict[str, Any]]
) -> dict[str, Any]:
    streamers_preview = ", ".join(list(dict.fromkeys(c["streamer"] for c in clips))[:4])
    games_preview = ", ".join(list(dict.fromkeys(c["game"] for c in clips))[:3])

    fallback_titles = [
        sanitize_for_render(c["title"], max_len=40) or f"Clutch {c['game']} Play"
        for c in clips
    ]
    fallback: dict[str, Any] = {
        "english_clip_titles": fallback_titles,
        "thumb_headline": f"TOP {clips[0]['game'].upper()} CLIPS"[:24],
        "thumb_shock_tag": "WEEKLY BEST",
        "yt_title": sanitize_for_platform(f"Best Twitch Gaming Clips of the Week ft. {streamers_preview}", 95),
        "yt_description": sanitize_for_platform(
            f"Weekly roundup of the most-watched {games_preview} highlights on Twitch featuring {streamers_preview} and more.\n\n"
            f"Which play took the #1 spot this week? Drop the timestamp in the comments and subscribe to {BRAND_HANDLE} for weekly compilations!\n\n"
            f"#TwitchClips #GamingHighlights #Esports #ViralGaming #TheRippersGaming"
        ),
        "yt_tags": trim_yt_tags(
            ["twitch clips", "best twitch clips of the week", "gaming compilation", "pro gaming highlights"]
            + [c["game"] for c in clips[:4]]
            + [c["streamer"] for c in clips[:4]]
        ),
    }

    if not client:
        return fallback

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "english_clip_titles": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
            "thumb_headline": types.Schema(type=types.Type.STRING),
            "thumb_shock_tag": types.Schema(type=types.Type.STRING),
            "yt_title": types.Schema(type=types.Type.STRING),
            "yt_description": types.Schema(type=types.Type.STRING),
            "yt_tags": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
        },
        required=["english_clip_titles", "thumb_headline", "thumb_shock_tag", "yt_title", "yt_description", "yt_tags"],
    )

    payload = [
        {"i": idx, "title": c["title"], "streamer": c["streamer"], "game": c["game"], "views": c["views"]}
        for idx, c in enumerate(clips)
    ]
    prompt = (
        f"Weekly 16:9 YouTube Twitch Compilation Clips ({len(clips)} total):\n"
        f"{json.dumps(payload, ensure_ascii=False)}\n\n"
        "You are an expert gaming YouTube SEO editor. Translate ANY foreign clip titles into natural, punchy ENGLISH.\n"
        "Rules:\n"
        f"- 'english_clip_titles': Exactly {len(clips)} clean English titles in order (max 40 chars each, NO emojis, pure ASCII).\n"
        "- 'thumb_headline': 3-4 word ALL CAPS thumbnail headline referencing the biggest moment/streamers (max 24 chars, NO emojis, pure ASCII).\n"
        "- 'thumb_shock_tag': 2-3 word ALL CAPS yellow badge (max 18 chars, NO emojis, pure ASCII).\n"
        "- 'yt_title': High-CTR English YouTube title (55-92 chars) featuring top streamers/games + weekly compilation angle (0 emojis).\n"
        "- 'yt_description': 2 unique English SEO paragraphs highlighting the featured creators & games + 1 discussion question + 4-5 relevant hashtags.\n"
        "- 'yt_tags': 12-15 high-intent English search keywords (featured streamers, games, weekly clips)."
    )

    try:
        parsed = call_gemini_structured(client, model_name, prompt, schema, retries=1)
        merged = {**fallback, **parsed}

        raw_titles = merged.get("english_clip_titles") or []
        cleaned_titles: list[str] = []
        for idx in range(len(clips)):
            t = raw_titles[idx] if idx < len(raw_titles) else fallback_titles[idx]
            cleaned_titles.append(sanitize_for_render(t, max_len=40) or fallback_titles[idx])

        merged["english_clip_titles"] = cleaned_titles
        merged["thumb_headline"] = sanitize_for_render(merged["thumb_headline"], max_len=24).upper() or fallback["thumb_headline"]
        merged["thumb_shock_tag"] = sanitize_for_render(merged["thumb_shock_tag"], max_len=18).upper() or fallback["thumb_shock_tag"]
        merged["yt_title"] = sanitize_for_platform(merged["yt_title"], max_len=95)
        merged["yt_description"] = sanitize_for_platform(merged["yt_description"], max_len=4200)
        merged["yt_tags"] = trim_yt_tags(merged.get("yt_tags") or fallback["yt_tags"])
        return merged
    except Exception as exc:
        log.error("Gemini weekly SEO failed (%s); using clean fallback.", exc)
        return fallback


# ==============================================================================
# 5. SMART THUMBNAIL FRAME SCORER & HIGH-SPEED 16:9 RENDERER
# ==============================================================================
def extract_best_frame(raw_mp4: Path, clip_dur: float, out_jpg: Path) -> Image.Image:
    sample_times = [round(max(0.5, clip_dur * f), 2) for f in (0.18, 0.36, 0.54, 0.72, 0.85)]
    best_score = -1.0
    best_img: Optional[Image.Image] = None

    for idx, t in enumerate(sample_times):
        tmp = WORK_DIR / f"wk_frame_{idx}.jpg"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(min(t, max(0.2, clip_dur - 0.5))),
                    "-i", str(raw_mp4), "-frames:v", "1", "-q:v", "2", str(tmp),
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


def paste_logo_top_right(canvas: Image.Image, max_box: int = 150, margin_right: int = 36, margin_top: int = 30) -> None:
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
        log.warning("Weekly thumbnail logo skipped: %s", exc)


def generate_weekly_thumbnail(clean_frame_jpg: Path, headline: str, shock_tag: str, out_jpg: Path) -> Path:
    try:
        img = Image.open(clean_frame_jpg).convert("RGBA").resize((1280, 720), Image.Resampling.LANCZOS)
    except Exception:
        img = Image.new("RGBA", (1280, 720), BRAND_DARK_RGB + (255,))

    img = ImageEnhance.Color(img).enhance(1.38)
    img = ImageEnhance.Contrast(img).enhance(1.22)

    overlay = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    for y in range(380, 720):
        alpha = int(((y - 380) / 340.0) ** 1.35 * 240)
        draw.line([(0, y), (1280, y)], fill=BRAND_DARK_RGB + (alpha,))

    draw.rectangle([0, 0, 1280, 720], outline=BRAND_ACCENT_RGB + (255,), width=12)

    clean_shock = sanitize_for_render(shock_tag, max_len=18).upper() or "WEEKLY BEST"
    f_shock, shock_lines, _ = fit_wrapped_text(draw, clean_shock, max_width=460, start_size=38, min_size=26, max_lines=1)
    sb = draw.textbbox((0, 0), shock_lines[0], font=f_shock)
    badge_w = (sb[2] - sb[0]) + 44
    draw.rounded_rectangle([32, 32, 32 + badge_w, 98], radius=12, fill=BRAND_YELLOW_RGB + (255,), outline=(0, 0, 0, 255), width=4)
    draw.text((54, 46), shock_lines[0], font=f_shock, fill=BRAND_DARK_RGB + (255,))

    tag_label = "BEST OF THE WEEK"
    f_tag = load_pil_font(26)
    tb = draw.textbbox((0, 0), tag_label, font=f_tag)
    pill_w = (tb[2] - tb[0]) + 34
    draw.rounded_rectangle([42, 462, 42 + pill_w, 506], radius=8, fill=BRAND_TWITCH_RGB + (255,))
    draw.text((59, 470), tag_label, font=f_tag, fill=BRAND_WHITE_RGB + (255,))

    f_main, main_lines, main_step = fit_wrapped_text(draw, headline.upper(), max_width=1180, start_size=68, min_size=40, max_lines=2)
    cur_y = 524
    for ln in main_lines:
        draw.text((46, cur_y + 4), ln, font=f_main, fill=(0, 0, 0, 220))
        draw.text((42, cur_y), ln, font=f_main, fill=BRAND_WHITE_RGB + (255,))
        cur_y += main_step

    f_sub = load_pil_font(26)
    sub_label = f"TWITCH HIGHLIGHTS | {BRAND_HANDLE}"
    sb2 = draw.textbbox((0, 0), sub_label, font=f_sub)
    draw.text((1236 - (sb2[2] - sb2[0]), 670), sub_label, font=f_sub, fill=BRAND_YELLOW_RGB + (255,))

    combined = Image.alpha_composite(img, overlay)
    paste_logo_top_right(combined)
    combined.convert("RGB").save(out_jpg, "JPEG", quality=92, optimize=True)
    log.info("Generated 16:9 weekly compilation thumbnail: %s", out_jpg.name)
    return out_jpg


def format_clip_16x9(
    raw_mp4: Path,
    clip: dict[str, Any],
    eng_title: str,
    dur: float,
    index: int,
    is_last: bool,
    prepped_logo: Optional[Path],
) -> Optional[Path]:
    """
    Ultra-fast 16:9 clip renderer (~10-20s per clip on GitHub Actions CPU):
    - Drops 60fps -> 30fps FIRST via fps=30 before any scaling/overlay/ASS work.
    - Uses instant dark pad (#0B0B0D) instead of full-HD boxblur on 16:9 clips.
    - Overlays pre-scaled transparent logo PNG once prepared with Pillow.
    """
    t0 = time.monotonic()
    ass_file = WORK_DIR / "clip_overlay.ass"
    clean_streamer = sanitize_for_render(clip["streamer"], max_len=22).upper() or "TWITCH"
    clean_game = sanitize_for_render(clip["game"], max_len=24).upper()
    clean_eng = sanitize_for_render(eng_title, max_len=40).upper() or "PRO HIGHLIGHT"

    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: CreditCard,{ASS_FONT_NAME},32,&H00FFFFFF,&H0000E6FF,&H00000000,&HB8120D0D,-1,0,0,0,100,100,0,0,3,14,0,1,45,45,42,1
Style: Watermark,{ASS_FONT_NAME},26,&H90FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,2,0,1,3,1,7,40,40,36,1
Style: EndCTA,{ASS_FONT_NAME},40,&H00FFFFFF,&H0000E6FF,&H00000000,&HD8FF7B00,-1,0,0,0,100,100,0,0,3,16,0,2,40,40,72,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = [
        f"Dialogue: 1,0:00:00.00,{format_ass_time(dur)},CreditCard,,0,0,0,,@{clean_streamer} | {clean_game}{ASS_NEWLINE}{clean_eng}",
        f"Dialogue: 0,0:00:00.00,{format_ass_time(dur)},Watermark,,0,0,0,,{BRAND_HANDLE}",
    ]
    if is_last and dur > 4.0:
        events.append(
            f"Dialogue: 2,{format_ass_time(dur - 3.8)},{format_ass_time(dur)},EndCTA,,0,0,0,,SUBSCRIBE FOR WEEKLY COMPILATIONS | {BRAND_HANDLE}"
        )

    ass_file.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")

    local_fonts = prepare_ass_fonts_dir()
    ass_filter = "ass=clip_overlay.ass:fontsdir=fonts" if local_fonts else "ass=clip_overlay.ass"
    formatted_mp4 = WORK_DIR / f"formatted_clip_{index:02d}.mp4"
    src_has_audio = has_audio_stream(raw_mp4)
    has_logo = bool(prepped_logo and prepped_logo.exists())

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw_mp4)]
    next_input_idx = 1

    base_chain = (
        "[0:v]fps=30,"
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=#0B0B0D,"
        f"setsar=1,{ass_filter}"
    )

    if has_logo:
        cmd.extend(["-i", str(prepped_logo)])
        logo_idx = next_input_idx
        next_input_idx += 1
        vf = (
            f"{base_chain}[subbed];"
            f"[subbed][{logo_idx}:v]overlay=W-w-40:35:shortest=0:eof_action=repeat,format=yuv420p[vout]"
        )
    else:
        vf = f"{base_chain},format=yuv420p[vout]"

    if not src_has_audio:
        cmd.extend(["-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=48000:cl=stereo"])
        audio_idx = next_input_idx
    else:
        audio_idx = 0

    cmd.extend(["-filter_complex", vf, "-map", "[vout]"])
    if src_has_audio:
        cmd.extend(["-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11"])
    else:
        cmd.extend(["-map", f"{audio_idx}:a:0"])

    cmd.extend([
        "-c:v", "libx264", "-preset", "superfast", "-crf", "22",
        "-r", "30", "-video_track_timescale", "30000", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-threads", "0",
        str(formatted_mp4),
    ])

    try:
        proc = subprocess.run(
            cmd, cwd=str(WORK_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=180
        )
        if proc.returncode != 0:
            log.error("FFmpeg error on clip %d: %s", index, (proc.stderr or "").strip()[-400:])
            return None
        log.info("  -> Rendered clip %d in %.1fs (%.1f MB)", index + 1, time.monotonic() - t0, formatted_mp4.stat().st_size / (1024 * 1024))
        return formatted_mp4
    except subprocess.TimeoutExpired:
        log.error("FFmpeg timed out (>180s) on clip %d (%s).", index, clip["id"])
        return None
    except Exception as exc:
        log.error("Failed formatting clip %d: %s", index, exc)
        return None


# ==============================================================================
# 6. YOUTUBE & FACEBOOK PAGE PUBLISHERS (META GRAPH API v27.0)
# ==============================================================================
def get_youtube_client():
    cid = os.environ.get("YT_CLIENT_ID", "").strip()
    csec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        log.warning("YouTube credentials incomplete; skipping YouTube upload.")
        return None
    creds = Credentials(
        token=None,
        refresh_token=rtok,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cid,
        client_secret=csec,
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def ensure_weekly_playlist(youtube) -> Optional[str]:
    if not youtube:
        return None
    cache: dict[str, str] = {}
    if PLAYLIST_CACHE_FILE.exists():
        try:
            cache = json.loads(PLAYLIST_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    if cache.get("weekly_twitch"):
        return cache["weekly_twitch"]

    title = "Best Twitch Gaming Clips of the Week | Compilations"
    try:
        res = youtube.playlists().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": title,
                    "description": "Weekly compilations of the most-watched English & viral Twitch gaming clips by The Rippers Gaming.",
                    "defaultLanguage": "en",
                },
                "status": {"privacyStatus": "public"},
            },
        ).execute()
        pl_id = res["id"]
        cache["weekly_twitch"] = pl_id
        PLAYLIST_CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        return pl_id
    except Exception as exc:
        log.warning("Weekly playlist creation skipped: %s", exc)
        return None


def post_youtube_link_to_facebook_page(yt_vid_id: str, title: str) -> bool:
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (page_id and token and yt_vid_id):
        return False
    try:
        url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{page_id}/feed"
        resp = HTTP.post(
            url,
            data={
                "message": f"{title}\n\nWatch the Full Weekly Twitch Compilation on YouTube: https://www.youtube.com/watch?v={yt_vid_id}",
                "link": f"https://www.youtube.com/watch?v={yt_vid_id}",
                "access_token": token,
            },
            timeout=30,
        )
        data = resp.json()
        if not resp.ok or "error" in data:
            log.error("FB Page link post error: %s", data)
            return False
        log.info("Facebook Page link posted: %s", data.get("id"))
        return True
    except Exception as exc:
        log.error("FB Page share exception: %s", exc)
        return False


# ==============================================================================
# 7. MAIN EXECUTION PIPELINE
# ==============================================================================
def main() -> None:
    log.info(
        "=== Weekly Twitch Compilation (Meta=%s | Gemini=%s | Target=%d clips | Logo=%s | Font=%s) ===",
        META_GRAPH_VERSION, GEMINI_PREFERRED_MODEL, CLIPS_COUNT, LOGO_PATH.exists(), ASS_FONT_NAME,
    )

    try:
        candidates = fetch_weekly_top_clips(pool_size=max(16, CLIPS_COUNT * 2))
        if len(candidates) < 3:
            log.info("Fewer than 3 new eligible English/viral clips found; skipping weekly compilation.")
            return

        downloaded_entries: list[dict[str, Any]] = []
        clean_thumb_frame = WORK_DIR / "clean_thumb_frame.jpg"

        for idx, clip in enumerate(candidates):
            if len(downloaded_entries) >= CLIPS_COUNT:
                break
            log.info(
                "Downloading candidate %d/%d: '@%s' (%s | %s views)",
                len(downloaded_entries) + 1, CLIPS_COUNT, clip["streamer"], clip["game"], f"{clip['views']:,}",
            )
            raw_mp4 = download_raw_clip(clip, idx)
            if not raw_mp4:
                continue
            try:
                dur = get_video_duration(raw_mp4)
                if dur < 8.0:
                    raw_mp4.unlink(missing_ok=True)
                    continue
                if not clean_thumb_frame.exists():
                    extract_best_frame(raw_mp4, dur, clean_thumb_frame)
                downloaded_entries.append({"clip": clip, "raw_mp4": raw_mp4, "dur": dur})
            except Exception as exc:
                log.warning("Invalid clip skipped (%s): %s", clip["id"], exc)
                raw_mp4.unlink(missing_ok=True)

        if len(downloaded_entries) < 3:
            log.warning("Only %d valid clips downloaded (minimum 3 required); aborting cleanly.", len(downloaded_entries))
            return

        gemini_client, active_model = init_gemini()
        seo = generate_weekly_seo_and_translations(
            gemini_client, active_model, [e["clip"] for e in downloaded_entries]
        )
        eng_titles = seo["english_clip_titles"]
        prepped_logo = prepare_video_logo(max_box=150, opacity=0.85)

        formatted_files: list[Path] = []
        clip_ids: list[str] = []
        chapters: list[str] = []
        running_time = 0.0

        for idx, entry in enumerate(downloaded_entries):
            clip = entry["clip"]
            raw_mp4 = entry["raw_mp4"]
            dur = entry["dur"]
            eng_t = eng_titles[idx] if idx < len(eng_titles) else clip["title"]
            is_last = (idx == len(downloaded_entries) - 1)

            log.info("Rendering 16:9 clip %d/%d: @%s - %s", idx + 1, len(downloaded_entries), clip["streamer"], eng_t)
            f_mp4 = format_clip_16x9(raw_mp4, clip, eng_t, dur, idx, is_last, prepped_logo)
            raw_mp4.unlink(missing_ok=True)

            if f_mp4 and f_mp4.exists():
                actual_dur = get_video_duration(f_mp4)
                chapters.append(f"{format_yt_timestamp(running_time)} @{clip['streamer']} - {eng_t[:45]} ({clip['game']})")
                running_time += actual_dur
                formatted_files.append(f_mp4)
                clip_ids.append(clip["id"])

        if len(formatted_files) < 3:
            log.error("Fewer than 3 formatted clips succeeded; aborting upload.")
            return

        concat_list = WORK_DIR / "concat.txt"
        concat_list.write_text("\n".join(f"file '{fp.resolve()}'" for fp in formatted_files) + "\n", encoding="utf-8")

        master_mp4 = WORK_DIR / "weekly_compilation_master.mp4"
        log.info("Stitching master 16:9 compilation across %d clips...", len(formatted_files))
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c", "copy", "-movflags", "+faststart", str(master_mp4),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True,
        )
        for fp in formatted_files:
            fp.unlink(missing_ok=True)

        thumb_jpg = WORK_DIR / "weekly_thumb.jpg"
        generate_weekly_thumbnail(
            clean_frame_jpg=clean_thumb_frame,
            headline=seo["thumb_headline"],
            shock_tag=seo["thumb_shock_tag"],
            out_jpg=thumb_jpg,
        )

        full_description = f"{seo['yt_description']}\n\nTIMESTAMPS & CREATORS:\n" + "\n".join(chapters) + "\n"

        youtube = get_youtube_client()
        if youtube:
            try:
                log.info("Uploading Weekly Compilation to YouTube (%.1f MB)...", master_mp4.stat().st_size / (1024 * 1024))
                body = {
                    "snippet": {
                        "title": sanitize_for_platform(seo["yt_title"], 99),
                        "description": sanitize_for_platform(full_description, 4900),
                        "tags": trim_yt_tags(seo["yt_tags"]),
                        "categoryId": "20",
                        "defaultLanguage": "en",
                        "defaultAudioLanguage": "en",
                    },
                    "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
                }
                media = MediaFileUpload(str(master_mp4), chunksize=10 * 1024 * 1024, resumable=True)
                req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
                res = None
                while res is None:
                    _, res = req.next_chunk()

                vid_id = res["id"]
                log.info("Weekly Compilation uploaded: https://youtu.be/%s", vid_id)

                if thumb_jpg.exists():
                    try:
                        youtube.thumbnails().set(
                            videoId=vid_id,
                            media_body=MediaFileUpload(str(thumb_jpg), mimetype="image/jpeg"),
                        ).execute()
                        log.info("Applied custom 16:9 weekly thumbnail with logo.")
                    except Exception as te:
                        log.warning("Thumbnail upload warning: %s", te)

                pl_id = ensure_weekly_playlist(youtube)
                if pl_id:
                    try:
                        youtube.playlistItems().insert(
                            part="snippet",
                            body={"snippet": {"playlistId": pl_id, "resourceId": {"kind": "youtube#video", "videoId": vid_id}}},
                        ).execute()
                    except Exception as pe:
                        log.warning("Playlist insert warning: %s", pe)

                post_youtube_link_to_facebook_page(vid_id, seo["yt_title"])
                record_clips(clip_ids)
            except HttpError as exc:
                err_str = str(exc)
                if "uploadLimitExceeded" in err_str or "quotaExceeded" in err_str:
                    log.warning("YouTube daily limit hit; clips NOT marked processed so you can re-run later.")
                else:
                    log.error("YouTube HttpError: %s", exc)
            except Exception as exc:
                log.error("YouTube upload error: %s", exc)

        log.info("=== WEEKLY COMPILATION PIPELINE FINISHED ===")
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
