import hashlib
import html
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests
from google import genai
from google.genai import types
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
log = logging.getLogger("gaming_news_poster")


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GEMINI_PREFERRED_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
REQUESTED_POST_TYPE = os.environ.get("POST_TYPE", "auto").strip().lower() or "auto"
FOCUS_GAME_INPUT = os.environ.get("FOCUS_GAME", "auto").strip().lower() or "auto"
DRY_RUN = env_bool("DRY_RUN", False)
MAX_ARTICLE_AGE_HOURS = env_int("MAX_ARTICLE_AGE_HOURS", 72)
IG_STAGE_BRANCH = "ig-stage-tmp"

# Canvas Spec: 4:5 Instagram Feed & Facebook Photo (1080x1350 sRGB JPEG)
CARD_W, CARD_H = 1080, 1350
MARGIN_X = 60

# Brand Palette (The Rippers Gaming)
BRAND_DARK_RGB = (11, 11, 13)
BRAND_PILL_DARK_RGB = (24, 24, 28)
BRAND_ACCENT_RGB = (0, 123, 255)
BRAND_YELLOW_RGB = (255, 224, 0)
BRAND_WHITE_RGB = (255, 255, 255)
BRAND_SUBTEXT_RGB = (212, 212, 216)
BRAND_FOOTER_RGB = (161, 161, 170)
BRAND_HANDLE = "@THERIPPERSGAMING"

POSTED_RECORD_FILE = Path("posted_news.txt")
LOGO_PATH = Path("logo.png").resolve()
CUSTOM_FONTS_DIR = Path("assets/fonts").resolve()
WORK_DIR = Path("work_news").resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)
PREVIEW_DIR = Path("preview_output").resolve()

# ==============================================================================
# 1. VERIFIED AUTHENTIC GAMING & ESPORTS RSS FEEDS
# ==============================================================================
VERIFIED_RSS_FEEDS: list[dict[str, Any]] = [
    {"name": "HLTV", "url": "https://www.hltv.org/rss/news", "default_game": "cs2", "weight": 18},
    {"name": "ESPORTS INSIDER", "url": "https://esportsinsider.com/feed/", "default_game": "esports", "weight": 16},
    {"name": "DEXERTO", "url": "https://www.dexerto.com/feed/", "default_game": "gaming", "weight": 14},
    {"name": "PC GAMER", "url": "https://www.pcgamer.com/rss/", "default_game": "pc_gaming", "weight": 14},
    {"name": "IGN", "url": "https://feeds.feedburner.com/ign/games-all", "default_game": "gaming", "weight": 14},
    {"name": "GAMESPOT", "url": "https://www.gamespot.com/feeds/game-news/", "default_game": "gaming", "weight": 13},
    {"name": "VGC", "url": "https://www.videogameschronicle.com/feed/", "default_game": "gaming", "weight": 13},
    {"name": "EUROGAMER", "url": "https://www.eurogamer.net/feed", "default_game": "gaming", "weight": 12},
    {"name": "GAMESRADAR", "url": "https://www.gamesradar.com/feeds/articletype/news/", "default_game": "gaming", "weight": 11},
    {"name": "POLYGON", "url": "https://www.polygon.com/rss/index.xml", "default_game": "gaming", "weight": 10},
]

# Post-Type Styling Matrix (Consistent Layout, Distinct Category Identity)
POST_TYPE_STYLES: dict[str, dict[str, Any]] = {
    "news": {
        "pill_label": "BREAKING NEWS",
        "pill_bg": (255, 59, 48),       # #FF3B30
        "pill_fg": (255, 255, 255),
        "footer_tag": "ESPORTS NEWS",
    },
    "fact": {
        "pill_label": "GAMING FACT",
        "pill_bg": (255, 224, 0),       # #FFE000
        "pill_fg": (11, 11, 13),
        "footer_tag": "DID YOU KNOW?",
    },
    "info": {
        "pill_label": "PATCH INFO",
        "pill_bg": (0, 123, 255),       # #007BFF
        "pill_fg": (255, 255, 255),
        "footer_tag": "META UPDATE",
    },
}

# Game Accent & Keyword Detection Matrix
GAME_THEMES: dict[str, dict[str, Any]] = {
    "valorant": {
        "label": "VALORANT",
        "accent": (255, 70, 85),        # #FF4655
        "keywords": ["valorant", "vct", "riot games", "masters", "radiant", "duelist", "initiator"],
        "priority": 30,
    },
    "cs2": {
        "label": "CS2",
        "accent": (245, 158, 11),       # #F59E0B
        "keywords": ["cs2", "counter-strike", "counter strike", "hltv", "iem ", "blast premier", "esl pro", "major", "navi", "faze", "vitality"],
        "priority": 30,
    },
    "apex": {
        "label": "APEX LEGENDS",
        "accent": (220, 38, 38),        # #DC2626
        "keywords": ["apex legends", "algs", "respawn"],
        "priority": 24,
    },
    "cod": {
        "label": "WARZONE / COD",
        "accent": (34, 197, 94),        # #22C55E
        "keywords": ["call of duty", "warzone", "black ops", "modern warfare", "cdl"],
        "priority": 22,
    },
    "gta6": {
        "label": "GTA 6",
        "accent": (255, 45, 149),       # #FF2D95
        "keywords": ["gta 6", "gta vi", "grand theft auto", "rockstar", "vice city"],
        "priority": 26,
    },
    "fortnite": {
        "label": "FORTNITE",
        "accent": (56, 189, 248),       # #38BDF8
        "keywords": ["fortnite", "fncs", "epic games"],
        "priority": 20,
    },
    "lol": {
        "label": "LEAGUE OF LEGENDS",
        "accent": (14, 165, 233),       # #0EA5E9
        "keywords": ["league of legends", "lck", "lec", "worlds 202", "faker", "t1 "],
        "priority": 18,
    },
    "pubg": {
        "label": "PUBG",
        "accent": (234, 179, 8),        # #EAB308
        "keywords": ["pubg", "battlegrounds", "krafton"],
        "priority": 16,
    },
    "r6": {
        "label": "R6 SIEGE",
        "accent": (59, 130, 246),       # #3B82F6
        "keywords": ["rainbow six", "r6 siege", "six invitational"],
        "priority": 16,
    },
    "tekken": {
        "label": "TEKKEN 8",
        "accent": (168, 85, 247),       # #A855F7
        "keywords": ["tekken 8", "tekken world tour", "evo "],
        "priority": 16,
    },
    "esports": {
        "label": "ESPORTS",
        "accent": (145, 70, 255),       # #9146FF
        "keywords": ["esports", "tournament", "championship", "roster", "playoffs", "twitch"],
        "priority": 14,
    },
    "pc_gaming": {
        "label": "PC GAMING",
        "accent": (0, 123, 255),        # #007BFF
        "keywords": ["steam", "nvidia", "rtx", "amd", "valve", "pc gamer", "gpu"],
        "priority": 10,
    },
    "gaming": {
        "label": "GAMING",
        "accent": (145, 70, 255),       # #9146FF
        "keywords": ["playstation", "ps5", "ps6", "xbox", "nintendo", "switch", "game"],
        "priority": 8,
    },
}

INFO_PATCH_KEYWORDS = re.compile(
    r"\b(patch|update|nerf|buff|meta|rework|notes|season\s*\d+|roadmap|balance|hotfix|guide|tier\s*list|settings|schedule|release\s*date|specs|requirements)\b",
    re.IGNORECASE,
)

SKIP_ARTICLE_RE = re.compile(
    r"\b(deal|deals|discount|sale|coupon|black\s*friday|cyber\s*monday|wordle|connections|strands|crossword|horoscope|movie\s*review|tv\s*show|netflix|disney\+|box\s*office|nsfw|nudity|onlyfans|porn|gambling|betting\s*odds)\b",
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
}


# ==============================================================================
# 2. HTTP CLIENT, TEXT SANITIZER & TYPOGRAPHY ENGINE (ZERO MISSING-GLYPH BOXES)
# ==============================================================================
def build_http_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml, text/html, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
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


def sanitize_for_render(text: str, max_len: int = 0) -> str:
    """Strictly produces printable ASCII so Pillow never renders tofu/missing-glyph boxes."""
    if not text:
        return ""
    s = html.unescape(str(text))
    for src, dst in NON_LATIN_CHAR_REPLACEMENTS.items():
        s = s.replace(src, dst)
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rsplit(" ", 1)[0].strip() or s[:max_len].strip()
    return s


def sanitize_for_platform(text: str, max_len: int = 0) -> str:
    if not text:
        return ""
    s = html.unescape(str(text)).replace("\u00a0", " ").replace("\ufeff", "").replace("\u200b", "")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def strip_html_tags(raw_html: str) -> str:
    if not raw_html:
        return ""
    no_scripts = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    plain = re.sub(r"<[^>]+>", " ", no_scripts)
    return sanitize_for_platform(plain)


def find_fonts() -> tuple[Optional[Path], Optional[Path]]:
    """Returns (display_bold_font_path, body_regular_font_path)."""
    bold_candidates: list[Path] = []
    if CUSTOM_FONTS_DIR.exists():
        for name in ("Anton-Regular.ttf", "Montserrat-ExtraBold.ttf", "Montserrat-Bold.ttf", "BebasNeue-Regular.ttf", "Oswald-Bold.ttf"):
            bold_candidates.append(CUSTOM_FONTS_DIR / name)
    bold_candidates.extend([
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
    ])

    body_candidates: list[Path] = []
    if CUSTOM_FONTS_DIR.exists():
        for name in ("Montserrat-Medium.ttf", "Montserrat-Regular.ttf", "Inter-Regular.ttf"):
            body_candidates.append(CUSTOM_FONTS_DIR / name)
    body_candidates.extend([
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
    ])

    bold_path = next((p for p in bold_candidates if p.exists()), None)
    body_path = next((p for p in body_candidates if p.exists()), bold_path)
    return bold_path, body_path


DISPLAY_FONT_PATH, BODY_FONT_PATH = find_fonts()


def load_font(path: Optional[Path], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path and path.exists():
        try:
            return ImageFont.truetype(str(path), size=size)
        except Exception:
            pass
    return ImageFont.load_default()


def fit_wrapped_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: Optional[Path],
    max_width: int,
    start_size: int,
    min_size: int,
    max_lines: int = 3,
    line_spacing: float = 1.14,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, list[str], int]:
    """Dynamically wraps and shrinks text until every line strictly fits inside max_width and max_lines."""
    clean = sanitize_for_render(text)
    if not clean:
        clean = "GAMING UPDATE"

    for sz in range(start_size, min_size - 1, -2):
        font = load_font(font_path, sz)
        # Measure actual average character width on this specific font (critical for condensed fonts like Anton!)
        sample_bb = draw.textbbox((0, 0), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", font=font)
        avg_char_w = max(5.0, (sample_bb[2] - sample_bb[0]) / 26.0)
        wrap_chars = max(8, int(max_width / avg_char_w))

        lines = textwrap.wrap(clean, width=wrap_chars, break_long_words=False, break_on_hyphens=False) or [clean]
        if len(lines) <= max_lines:
            fits = all(
                (draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0]) <= max_width
                for ln in lines
            )
            if fits:
                return font, lines, int(sz * line_spacing)

    font = load_font(font_path, min_size)
    sample_bb = draw.textbbox((0, 0), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", font=font)
    avg_char_w = max(5.0, (sample_bb[2] - sample_bb[0]) / 26.0)
    wrap_chars = max(10, int(max_width / avg_char_w))
    all_lines = textwrap.wrap(clean, width=wrap_chars) or [clean[:30]]
    lines = all_lines[:max_lines]
    if len(all_lines) > max_lines:
        lines[-1] = lines[-1][: max(3, len(lines[-1]) - 3)].rstrip() + "..."
    return font, lines, int(min_size * line_spacing)


# ==============================================================================
# 3. STATE TRACKING & GEMINI 3.5 FLASH-LITE CLIENT
# ==============================================================================
def load_posted_keys() -> list[str]:
    if not POSTED_RECORD_FILE.exists():
        POSTED_RECORD_FILE.write_text("", encoding="utf-8")
        return []
    return [line.strip() for line in POSTED_RECORD_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]


def mark_key_posted(key: str) -> None:
    if not key:
        return
    existing = set(load_posted_keys())
    if key not in existing:
        with open(POSTED_RECORD_FILE, "a", encoding="utf-8") as f:
            f.write(f"{key}\n")
        log.info("Recorded posted item key: %s", key)


def url_dedup_key(url: str) -> str:
    parsed = urlparse(url.strip())
    canonical = f"{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"rss:{digest}"


def init_gemini() -> tuple[Optional[genai.Client], str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.warning("GEMINI_API_KEY missing; captions & headlines will use deterministic fallbacks.")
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
        log.warning("Model list lookup failed (%s); trying %s directly.", exc, GEMINI_PREFERRED_MODEL)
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
# 4. AUTHENTIC RSS AGGREGATOR & ARTICLE IMAGE EXTRACTOR
# ==============================================================================
def local_tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_pub_datetime(raw_date: str) -> Optional[datetime]:
    if not raw_date:
        return None
    s = raw_date.strip()
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def detect_game_key(text: str, default_game: str = "gaming") -> str:
    low = (text or "").lower()
    for g_key, cfg in GAME_THEMES.items():
        if g_key in ("esports", "pc_gaming", "gaming"):
            continue
        if any(kw in low for kw in cfg["keywords"]):
            return g_key
    for g_key in ("esports", "pc_gaming"):
        if any(kw in low for kw in GAME_THEMES[g_key]["keywords"]):
            return g_key
    return default_game if default_game in GAME_THEMES else "gaming"


def extract_image_url_from_xml_item(item: ET.Element, base_link: str) -> Optional[str]:
    best_url: Optional[str] = None
    best_width = -1

    for child in item.iter():
        lname = local_tag_name(child.tag)
        if lname in ("content", "thumbnail", "enclosure"):
            url = (child.attrib.get("url") or child.attrib.get("href") or "").strip()
            mime = (child.attrib.get("type") or "").lower()
            medium = (child.attrib.get("medium") or "").lower()
            if not url:
                continue
            if mime and not mime.startswith("image/"):
                continue
            if lname == "content" and medium and medium != "image":
                continue
            if url.lower().endswith((".svg", ".gif")):
                continue
            try:
                w = int(child.attrib.get("width") or 0)
            except ValueError:
                w = 0
            if w > best_width or best_url is None:
                best_width = w
                best_url = urljoin(base_link, url)

    if best_url:
        return best_url

    # Fallback: scan <img src="..."> inside description / content:encoded
    for child in item:
        lname = local_tag_name(child.tag)
        if lname in ("description", "encoded", "summary", "content") and child.text:
            match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', child.text, flags=re.IGNORECASE)
            if match:
                cand = urljoin(base_link, html.unescape(match.group(1).strip()))
                if not cand.lower().endswith((".svg", ".gif")):
                    return cand
    return None


def scrape_og_image(article_url: str) -> Optional[str]:
    """Extracts og:image or twitter:image from the authentic article page if missing from RSS XML."""
    if not article_url:
        return None
    try:
        resp = HTTP.get(article_url, timeout=15)
        if not resp.ok:
            return None
        head_chunk = resp.text[:45000]
        patterns = [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']',
        ]
        for pat in patterns:
            m = re.search(pat, head_chunk, flags=re.IGNORECASE)
            if m:
                cand = urljoin(article_url, html.unescape(m.group(1).strip()))
                if cand.startswith("http") and not cand.lower().endswith((".svg", ".gif")):
                    return cand
    except Exception as exc:
        log.debug("og:image fetch skipped for %s: %s", article_url, exc)
    return None


def download_valid_hero_image(img_url: str) -> Optional[Image.Image]:
    if not img_url or not img_url.startswith("http"):
        return None
    try:
        resp = HTTP.get(img_url, timeout=20)
        if not resp.ok or len(resp.content) < 8000:
            return None
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "svg" in ctype or "html" in ctype:
            return None
        img = Image.open(io.BytesIO(resp.content))
        img.load()
        img = img.convert("RGB")
        # Require crisp resolution (avoid tiny icons, avatars, or banners)
        if img.width < 560 or img.height < 300:
            return None
        return img
    except Exception as exc:
        log.debug("Image download/decode failed for %s: %s", img_url, exc)
        return None


def fetch_rss_articles(posted_keys: set[str], target_type: str, focus_game: str) -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    articles: list[dict[str, Any]] = []
    seen_keys: set[str] = set(posted_keys)
    ok_feeds = 0

    for feed in VERIFIED_RSS_FEEDS:
        try:
            resp = HTTP.get(feed["url"], timeout=18)
            if not resp.ok or not resp.content:
                log.warning("RSS feed %s returned HTTP %d", feed["name"], resp.status_code)
                continue
            root = ET.fromstring(resp.content)
            ok_feeds += 1
        except Exception as exc:
            log.warning("RSS feed %s skipped (%s)", feed["name"], exc)
            continue

        # Support both RSS 2.0 <item> and Atom <entry>
        entries = [el for el in root.iter() if local_tag_name(el.tag) in ("item", "entry")]
        for entry in entries[:20]:
            title = ""
            link = ""
            summary = ""
            pub_raw = ""

            for child in entry:
                lname = local_tag_name(child.tag)
                if lname == "title" and child.text:
                    title = sanitize_for_platform(child.text)
                elif lname == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href and rel == "alternate" and not link:
                        link = href
                    elif child.text and not link:
                        link = child.text.strip()
                elif lname in ("description", "summary") and child.text and not summary:
                    summary = strip_html_tags(child.text)[:500]
                elif lname in ("pubdate", "published", "updated", "date") and child.text and not pub_raw:
                    pub_raw = child.text.strip()

            if not title or not link:
                continue
            if SKIP_ARTICLE_RE.search(title):
                continue

            dedup_key = url_dedup_key(link)
            if dedup_key in seen_keys:
                continue

            pub_dt = parse_pub_datetime(pub_raw)
            age_hours = 12.0
            if pub_dt:
                age_hours = max(0.0, (now_utc - pub_dt).total_seconds() / 3600.0)
                if age_hours > MAX_ARTICLE_AGE_HOURS:
                    continue

            combined_text = f"{title} {summary}"
            game_key = detect_game_key(combined_text, default_game=feed["default_game"])
            if focus_game != "auto" and focus_game in GAME_THEMES and game_key != focus_game:
                continue

            is_info_story = bool(INFO_PATCH_KEYWORDS.search(title))
            inferred_type = "info" if is_info_story else "news"
            img_url = extract_image_url_from_xml_item(entry, link)

            # Viral + relevance score
            score = float(feed["weight"]) + float(GAME_THEMES[game_key]["priority"])
            score += max(0.0, 36.0 - age_hours) * 0.8
            if img_url:
                score += 12.0
            if target_type == "info" and is_info_story:
                score += 35.0
            elif target_type == "news" and not is_info_story:
                score += 10.0

            seen_keys.add(dedup_key)
            articles.append({
                "key": dedup_key,
                "source": feed["name"],
                "title": title,
                "summary": summary,
                "link": link,
                "game_key": game_key,
                "inferred_type": inferred_type,
                "image_url": img_url,
                "age_hours": round(age_hours, 1),
                "score": round(score, 2),
            })

    articles.sort(key=lambda a: a["score"], reverse=True)
    log.info("Scanned %d/%d verified RSS feeds -> %d fresh candidate stories.", ok_feeds, len(VERIFIED_RSS_FEEDS), len(articles))
    return articles


# ==============================================================================
# 5. GEMINI 3.5 AI CONTENT & CAPTION OPTIMIZER (NEWS / INFO / FACT)
# ==============================================================================
def build_post_from_rss(
    client: Optional[genai.Client],
    model_name: str,
    article: dict[str, Any],
    post_type: str,
) -> dict[str, Any]:
    game_key = article["game_key"]
    game_label = GAME_THEMES[game_key]["label"]
    source_name = article["source"]
    clean_tag = re.sub(r"[^A-Za-z0-9]", "", game_label)

    fallback_headline = sanitize_for_render(article["title"], max_len=56).upper()
    fallback_sub = sanitize_for_render(article["summary"] or f"Latest {game_label} update reported by {source_name}.", max_len=92)
    fallback_ig = sanitize_for_platform(
        f"🚨 {article['title']}\n\n"
        f"{article['summary'][:220]}\n\n"
        f"What is your honest take on this update? Drop your thoughts below! 👇\n"
        f"Source: {source_name} | Follow {BRAND_HANDLE} for daily gaming news & facts.\n\n"
        f"#{clean_tag} #GamingNews #Esports #PCGaming #Gamers #TheRippersGaming"
    )
    fallback_fb = sanitize_for_platform(
        f"{article['title']}\n\n"
        f"{article['summary'][:260]}\n\n"
        f"Do you think this is a win or a miss for {game_label}? Tell us in the comments!\n"
        f"Source: {source_name}\n\n"
        f"#{clean_tag} #GamingNews #Esports"
    )
    fallback = {
        "post_type": post_type,
        "game_key": game_key,
        "game_label": game_label,
        "card_headline": fallback_headline,
        "card_subheadline": fallback_sub,
        "footer_right": f"{POST_TYPE_STYLES[post_type]['footer_tag']} | {source_name}",
        "ig_caption": fallback_ig,
        "fb_caption": fallback_fb,
        "alt_text": sanitize_for_render(f"{game_label} {post_type}: {fallback_headline}. {fallback_sub}", max_len=240),
    }

    if not client:
        return fallback

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "card_headline": types.Schema(type=types.Type.STRING),
            "card_subheadline": types.Schema(type=types.Type.STRING),
            "game_label": types.Schema(type=types.Type.STRING),
            "ig_caption": types.Schema(type=types.Type.STRING),
            "fb_caption": types.Schema(type=types.Type.STRING),
            "alt_text": types.Schema(type=types.Type.STRING),
        },
        required=["card_headline", "card_subheadline", "game_label", "ig_caption", "fb_caption", "alt_text"],
    )

    prompt = (
        f"Authentic RSS Article from {source_name}:\n"
        f"- Title: {article['title']}\n"
        f"- Summary: {article['summary']}\n"
        f"- Detected Game: {game_label} | Post Type: {post_type.upper()}\n\n"
        "You are an elite gaming social media strategist writing for The Rippers Gaming (@TheRippersGaming).\n"
        "Strictly stick to facts present in the article—never invent dates, numbers, or claims.\n"
        "Generate:\n"
        "- 'card_headline': Scroll-stopping, punchy ALL CAPS English headline (5-10 words, max 54 chars, ZERO emojis, pure ASCII).\n"
        "- 'card_subheadline': One crisp factual context line (max 90 chars, ZERO emojis, pure ASCII).\n"
        f"- 'game_label': Short official game badge (max 16 chars, ALL CAPS, e.g. '{game_label}').\n"
        "- 'ig_caption': High-engagement Instagram Feed caption (120-210 words):\n"
        "   * Line 1: Bold hook visible before '...more' (max 110 chars)\n"
        "   * 2-3 tight bullet takeaways summarizing the story\n"
        "   * 1 opinionated debate question to trigger comments and saves\n"
        f"   * Credit line: 'Source: {source_name} | Follow @TheRippersGaming for daily gaming news & facts.'\n"
        "   * 6-8 targeted gaming/esports hashtags on the final line.\n"
        "- 'fb_caption': Tailored Facebook Page caption (80-150 words, conversational tone, strong discussion question, Source credit, 3-4 clean hashtags—not cluttered).\n"
        "- 'alt_text': Concise descriptive English SEO alt text describing the graphic and news topic (max 220 chars, pure ASCII)."
    )

    try:
        parsed = call_gemini_structured(client, model_name, prompt, schema, retries=1)
        clean_head = sanitize_for_render(parsed.get("card_headline") or fallback_headline, max_len=58).upper()
        clean_sub = sanitize_for_render(parsed.get("card_subheadline") or fallback_sub, max_len=96)
        clean_game = sanitize_for_render(parsed.get("game_label") or game_label, max_len=16).upper() or game_label
        return {
            "post_type": post_type,
            "game_key": game_key,
            "game_label": clean_game,
            "card_headline": clean_head or fallback_headline,
            "card_subheadline": clean_sub or fallback_sub,
            "footer_right": f"{POST_TYPE_STYLES[post_type]['footer_tag']} | {source_name}",
            "ig_caption": sanitize_for_platform(parsed.get("ig_caption") or fallback_ig, max_len=2150),
            "fb_caption": sanitize_for_platform(parsed.get("fb_caption") or fallback_fb, max_len=3000),
            "alt_text": sanitize_for_render(parsed.get("alt_text") or fallback["alt_text"], max_len=240),
        }
    except Exception as exc:
        log.error("Gemini RSS optimization failed (%s); using clean fallback.", exc)
        return fallback


def generate_gaming_fact_post(
    client: Optional[genai.Client],
    model_name: str,
    posted_keys: list[str],
    focus_game: str,
) -> tuple[str, dict[str, Any]]:
    fact_games = ["valorant", "cs2", "apex", "gta6", "cod", "fortnite", "lol"]
    recent_fact_slugs = [k.replace("fact:", "") for k in posted_keys if k.startswith("fact:")][-25:]

    if focus_game != "auto" and focus_game in GAME_THEMES:
        chosen_game = focus_game
    else:
        chosen_game = fact_games[len(recent_fact_slugs) % len(fact_games)]

    game_label = GAME_THEMES[chosen_game]["label"]

    fallback_facts: dict[str, tuple[str, str]] = {
        "cs2": ("DUST 2 WAS BUILT IN JUST ONE WEEK", "Creator Dave Johnston designed Counter-Strike's most iconic map in 2001."),
        "valorant": ("VALORANT WAS CODENAMED PROJECT A", "Riot first teased the tactical shooter in October 2019 before its 2020 launch."),
        "apex": ("APEX LEGENDS LAUNCHED WITH ZERO PRE-HYPE", "Respawn shadow-dropped the game in February 2019 and hit 25M players in a week."),
        "gta6": ("GTA V TOOK OVER 12 YEARS FOR A SEQUEL", "Grand Theft Auto V became the second best-selling video game in history."),
        "cod": ("CALL OF DUTY STARTED ON THE QUAKE 3 ENGINE", "Infinity Ward built the original 2003 hit on heavily modified id Tech 3."),
        "fortnite": ("BATTLE ROYALE WAS BUILT IN TWO MONTHS", "Epic Games created Fortnite Battle Royale in 2017 after Save the World."),
        "lol": ("LEAGUE OF LEGENDS LAUNCHED WITH 40 CHAMPIONS", "Riot's MOBA debuted in October 2009 and grew into the world's largest esport."),
    }
    fb_head, fb_sub = fallback_facts.get(chosen_game, fallback_facts["cs2"])
    clean_tag = re.sub(r"[^A-Za-z0-9]", "", game_label)
    fallback_slug = re.sub(r"[^a-z0-9]+", "_", fb_head.lower()).strip("_")[:40]
    fallback = {
        "post_type": "fact",
        "game_key": chosen_game,
        "game_label": game_label,
        "card_headline": fb_head,
        "card_subheadline": fb_sub,
        "footer_right": POST_TYPE_STYLES["fact"]["footer_tag"],
        "ig_caption": sanitize_for_platform(
            f"🤯 Did you know this about {game_label}?\n\n"
            f"{fb_sub}\n\n"
            f"Were you playing back then, or did you join later? Comment below! 👇\n"
            f"Save this post & follow {BRAND_HANDLE} for daily gaming facts & esports news.\n\n"
            f"#{clean_tag} #GamingFacts #DidYouKnow #Esports #Gamers #TheRippersGaming"
        ),
        "fb_caption": sanitize_for_platform(
            f"Did you know this {game_label} fact?\n\n"
            f"{fb_sub}\n\n"
            f"What is your favorite memory from {game_label}? Share it in the comments!\n\n"
            f"#{clean_tag} #GamingFacts #Esports"
        ),
        "alt_text": sanitize_for_render(f"{game_label} gaming fact: {fb_head}. {fb_sub}", max_len=240),
    }

    if not client:
        return f"fact:{fallback_slug}", fallback

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "fact_slug": types.Schema(type=types.Type.STRING),
            "card_headline": types.Schema(type=types.Type.STRING),
            "card_subheadline": types.Schema(type=types.Type.STRING),
            "ig_caption": types.Schema(type=types.Type.STRING),
            "fb_caption": types.Schema(type=types.Type.STRING),
            "alt_text": types.Schema(type=types.Type.STRING),
        },
        required=["fact_slug", "card_headline", "card_subheadline", "ig_caption", "fb_caption", "alt_text"],
    )

    prompt = (
        f"Create ONE 100% historically verified, mind-blowing gaming/esports fact about {game_label} "
        "(development trivia, legendary tournament record, iconic map/weapon origin, or player milestone).\n"
        f"DO NOT repeat any of these previously used topics: {json.dumps(recent_fact_slugs)}\n\n"
        "Rules:\n"
        "- Only state well-documented, verifiable facts (no rumors or made-up stats).\n"
        "- 'fact_slug': Short lowercase snake_case topic ID (3-5 words, e.g. 'dust2_built_one_week').\n"
        "- 'card_headline': Punchy ALL CAPS hook headline (4-9 words, max 50 chars, ZERO emojis, pure ASCII).\n"
        "- 'card_subheadline': One crisp supporting sentence explaining the fact (max 90 chars, ZERO emojis, pure ASCII).\n"
        "- 'ig_caption': Scroll-stopping Instagram Feed caption (100-180 words) with opening hook, extra real backstory in 2-3 short lines, a nostalgic/debate question, 'Follow @TheRippersGaming' CTA, and 6-8 targeted hashtags.\n"
        "- 'fb_caption': Engaging Facebook Page caption (70-130 words) with strong comment prompt and 3-4 clean hashtags.\n"
        "- 'alt_text': Concise descriptive SEO alt text (max 220 chars, pure ASCII)."
    )

    try:
        parsed = call_gemini_structured(client, model_name, prompt, schema, retries=1)
        slug = re.sub(r"[^a-z0-9_]+", "_", str(parsed.get("fact_slug") or fallback_slug).lower()).strip("_")[:48] or fallback_slug
        head = sanitize_for_render(parsed.get("card_headline") or fb_head, max_len=56).upper()
        sub = sanitize_for_render(parsed.get("card_subheadline") or fb_sub, max_len=96)
        return f"fact:{slug}", {
            "post_type": "fact",
            "game_key": chosen_game,
            "game_label": game_label,
            "card_headline": head or fb_head,
            "card_subheadline": sub or fb_sub,
            "footer_right": POST_TYPE_STYLES["fact"]["footer_tag"],
            "ig_caption": sanitize_for_platform(parsed.get("ig_caption") or fallback["ig_caption"], max_len=2150),
            "fb_caption": sanitize_for_platform(parsed.get("fb_caption") or fallback["fb_caption"], max_len=3000),
            "alt_text": sanitize_for_render(parsed.get("alt_text") or fallback["alt_text"], max_len=240),
        }
    except Exception as exc:
        log.error("Gemini fact generation failed (%s); using verified fallback fact.", exc)
        return f"fact:{fallback_slug}", fallback


# ==============================================================================
# 6. LOCKED 4:5 (1080x1350) CARD RENDERER WITH GITHUB LOGO & ZERO BOXES
# ==============================================================================
def build_procedural_esports_backdrop(game_accent: tuple[int, int, int], game_label: str) -> Image.Image:
    """
    Renders a sleek, copyright-safe studio esports backdrop when a Fact post has no matching RSS photo:
    deep obsidian canvas, radial game-color glow, subtle tactical grid, and dramatic watermark typography.
    """
    canvas = Image.new("RGBA", (CARD_W, CARD_H), BRAND_DARK_RGB + (255,))
    glow_layer = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)

    # Ambient radial spotlight in upper-center
    cx, cy = CARD_W // 2, 430
    for r in range(560, 40, -20):
        alpha = int(((560 - r) / 520.0) ** 2.1 * 95)
        gdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=game_accent + (alpha,))

    # Secondary subtle diagonal rim glow
    for r in range(420, 40, -25):
        alpha = int(((420 - r) / 380.0) ** 2.2 * 50)
        gdraw.ellipse([980 - r, 140 - r, 980 + r, 140 + r], fill=BRAND_ACCENT_RGB + (alpha,))

    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=45))
    canvas = Image.alpha_composite(canvas, glow_layer)

    # Subtle tactical grid overlay
    grid = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(grid)
    for x in range(0, CARD_W, 54):
        draw.line([(x, 0), (x, 860)], fill=(255, 255, 255, 11), width=1)
    for y in range(0, 860, 54):
        draw.line([(0, y), (CARD_W, y)], fill=(255, 255, 255, 11), width=1)

    # Diagonal tactical accent lines
    for offset in range(-400, 1200, 140):
        draw.line([(offset, 0), (offset + 520, 820)], fill=game_accent + (24,), width=2)

    # Bold ghosted watermark text in upper background
    wm_text = sanitize_for_render(game_label, max_len=14).upper() or "GAMING"
    wm_font = load_font(DISPLAY_FONT_PATH, 190)
    wb = draw.textbbox((0, 0), wm_text, font=wm_font)
    wx = (CARD_W - (wb[2] - wb[0])) // 2
    wy = 330
    draw.text((wx, wy), wm_text, font=wm_font, fill=(255, 255, 255, 22))

    return Image.alpha_composite(canvas, grid).convert("RGB")


def center_crop_cover(photo: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Scales and center-crops any landscape or square photo to fill 1080x1350 cleanly (top-weighted for subjects)."""
    scale = max(target_w / photo.width, target_h / photo.height)
    nw, nh = max(target_w, int(math.ceil(photo.width * scale))), max(target_h, int(math.ceil(photo.height * scale)))
    resized = photo.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - target_w) // 2
    top = int((nh - target_h) * 0.30)  # bias slightly upward so heads/subjects sit above lower scrim
    return resized.crop((left, top, left + target_w, top + target_h))


def paste_github_logo_top_right(canvas: Image.Image) -> None:
    """Overlays repo logo.png in top-right corner with soft contrast shadow so it pops on any hero photo."""
    if not LOGO_PATH.exists():
        log.warning("logo.png not found at %s; rendering without logo overlay.", LOGO_PATH)
        return
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
        logo.thumbnail((138, 138), Image.Resampling.LANCZOS)

        # Build soft dark drop shadow from logo alpha channel
        r, g, b, a = logo.split()
        shadow_alpha = a.point(lambda p: int(p * 0.55))
        shadow = Image.new("RGBA", (logo.width + 24, logo.height + 24), (0, 0, 0, 0))
        shadow.paste(Image.new("RGBA", logo.size, (0, 0, 0, 255)), (12, 14), shadow_alpha)
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=8))

        # Apply crisp 92% opacity to logo
        a_final = a.point(lambda p: int(p * 0.92))
        logo_final = Image.merge("RGBA", (r, g, b, a_final))

        x = CARD_W - logo.width - 56
        y = 48
        canvas.paste(shadow, (x - 12, y - 12), shadow)
        canvas.paste(logo_final, (x, y), logo_final)
    except Exception as exc:
        log.warning("Could not overlay logo.png: %s", exc)


def render_4x5_post_card(
    hero_photo: Optional[Image.Image],
    post_data: dict[str, Any],
    out_jpg: Path,
) -> Path:
    post_type = post_data["post_type"]
    type_style = POST_TYPE_STYLES.get(post_type, POST_TYPE_STYLES["news"])
    game_key = post_data["game_key"]
    game_accent = GAME_THEMES.get(game_key, GAME_THEMES["gaming"])["accent"]
    game_label = sanitize_for_render(post_data["game_label"], max_len=18).upper()

    if hero_photo is not None:
        base = center_crop_cover(hero_photo, CARD_W, CARD_H)
        base = ImageEnhance.Color(base).enhance(1.18)
        base = ImageEnhance.Contrast(base).enhance(1.10)
    else:
        base = build_procedural_esports_backdrop(game_accent, game_label)

    canvas = base.convert("RGBA")
    overlay = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # 1. Subtle top vignette so top pills & GitHub logo always read clearly
    for y in range(0, 230):
        alpha = int(((230 - y) / 230.0) ** 1.6 * 155)
        draw.line([(0, y), (CARD_W, y)], fill=BRAND_DARK_RGB + (alpha,))

    # 2. Smooth lower dark gradient scrim (#0B0B0D) rising into solid base floor
    scrim_start = 520
    scrim_solid = 940
    for y in range(scrim_start, CARD_H):
        if y < scrim_solid:
            ratio = (y - scrim_start) / float(scrim_solid - scrim_start)
            alpha = int((ratio ** 1.55) * 246)
        else:
            alpha = 250
        draw.line([(0, y), (CARD_W, y)], fill=BRAND_DARK_RGB + (alpha,))

    # 3. Top-Left Dual Pill Badges (Type Pill + Game Pill with Game Accent Outline)
    pill_y = 64
    pill_h = 56
    pill_font = load_font(DISPLAY_FONT_PATH, 26)
    type_label = type_style["pill_label"]
    tb1 = draw.textbbox((0, 0), type_label, font=pill_font)
    p1_w = (tb1[2] - tb1[0]) + 46
    draw.rounded_rectangle(
        [MARGIN_X, pill_y, MARGIN_X + p1_w, pill_y + pill_h],
        radius=pill_h // 2,
        fill=type_style["pill_bg"] + (255,),
    )
    t1_y = pill_y + (pill_h - (tb1[3] - tb1[1])) // 2 - tb1[1]
    draw.text((MARGIN_X + 23, t1_y), type_label, font=pill_font, fill=type_style["pill_fg"] + (255,))

    # Second pill: Game Name (capped so it never collides with Top-Right logo.png!)
    p2_x = MARGIN_X + p1_w + 18
    max_p2_w = (CARD_W - 230) - p2_x
    if max_p2_w > 110 and game_label:
        g_font, g_lines, _ = fit_wrapped_text(draw, game_label, DISPLAY_FONT_PATH, max_p2_w - 44, 26, 18, max_lines=1)
        g_txt = g_lines[0]
        tb2 = draw.textbbox((0, 0), g_txt, font=g_font)
        p2_w = (tb2[2] - tb2[0]) + 44
        draw.rounded_rectangle(
            [p2_x, pill_y, p2_x + p2_w, pill_y + pill_h],
            radius=pill_h // 2,
            fill=BRAND_PILL_DARK_RGB + (235,),
            outline=game_accent + (255,),
            width=3,
        )
        t2_y = pill_y + (pill_h - (tb2[3] - tb2[1])) // 2 - tb2[1]
        draw.text((p2_x + 22, t2_y), g_txt, font=g_font, fill=BRAND_WHITE_RGB + (255,))

    # 4. Bottom-Up Anchored Typography (Guarantees zero overlap between headline, subheadline & footer)
    text_max_w = CARD_W - (MARGIN_X * 2)
    divider_y = 1236
    footer_y = 1266

    # Measure subheadline (1-2 lines)
    sub_font, sub_lines, sub_step = fit_wrapped_text(
        draw, post_data["card_subheadline"], BODY_FONT_PATH, text_max_w, start_size=34, min_size=24, max_lines=2, line_spacing=1.28
    )
    sub_block_h = len(sub_lines) * sub_step

    # Measure bold condensed uppercase headline (1-3 lines)
    head_font, head_lines, head_step = fit_wrapped_text(
        draw, post_data["card_headline"].upper(), DISPLAY_FONT_PATH, text_max_w, start_size=82, min_size=48, max_lines=3, line_spacing=1.12
    )
    head_block_h = len(head_lines) * head_step

    sub_start_y = divider_y - 36 - sub_block_h
    head_start_y = sub_start_y - 24 - head_block_h
    bar_y = head_start_y - 34

    # Accent bar directly above headline
    draw.rounded_rectangle([MARGIN_X, bar_y, MARGIN_X + 148, bar_y + 9], radius=4, fill=game_accent + (255,))

    # Draw headline with subtle shadow
    cur_y = head_start_y
    for ln in head_lines:
        draw.text((MARGIN_X + 3, cur_y + 4), ln, font=head_font, fill=(0, 0, 0, 210))
        draw.text((MARGIN_X, cur_y), ln, font=head_font, fill=BRAND_WHITE_RGB + (255,))
        cur_y += head_step

    # Draw subheadline
    cur_y = sub_start_y
    for ln in sub_lines:
        draw.text((MARGIN_X, cur_y), ln, font=sub_font, fill=BRAND_SUBTEXT_RGB + (255,))
        cur_y += sub_step

    # 5. Divider & Footer (@THERIPPERSGAMING on left, category/source on right)
    draw.line([(MARGIN_X, divider_y), (CARD_W - MARGIN_X, divider_y)], fill=(255, 255, 255, 38), width=2)
    footer_font = load_font(BODY_FONT_PATH, 25)
    draw.text((MARGIN_X, footer_y), BRAND_HANDLE, font=footer_font, fill=BRAND_FOOTER_RGB + (255,))

    right_label = sanitize_for_render(post_data["footer_right"], max_len=36).upper()
    rb = draw.textbbox((0, 0), right_label, font=footer_font)
    draw.text((CARD_W - MARGIN_X - (rb[2] - rb[0]), footer_y), right_label, font=footer_font, fill=BRAND_FOOTER_RGB + (255,))

    # Composite layers & overlay GitHub logo.png in top-right corner
    final_img = Image.alpha_composite(canvas, overlay)
    paste_github_logo_top_right(final_img)

    # Save crisp sRGB JPEG (well under 8 MB Instagram & 10 MB Facebook limits)
    final_img.convert("RGB").save(out_jpg, "JPEG", quality=93, optimize=True, progressive=True)
    log.info("Rendered 4:5 post card: %s (%.1f KB | %s | %s)", out_jpg.name, out_jpg.stat().st_size / 1024.0, post_type.upper(), game_label)
    return out_jpg


# ==============================================================================
# 7. ZERO-BLOAT HTTPS STAGING & META GRAPH API v27.0 PUBLISHERS (FB + IG)
# ==============================================================================
def stage_image_via_orphan_branch(image_path: Path, branch: str = IG_STAGE_BRANCH) -> Optional[str]:
    """Stages the JPEG onto an isolated single-commit orphan branch so main repo history stays clean."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo or not image_path.exists():
        return None

    blob_sha = subprocess.check_output(["git", "hash-object", "-w", str(image_path.resolve())], timeout=60).decode().strip()
    tree_input = f"100644 blob {blob_sha}\t{image_path.name}\n"
    tree_sha = subprocess.check_output(["git", "mktree"], input=tree_input, text=True, timeout=30).strip()
    commit_sha = subprocess.check_output(
        ["git", "commit-tree", tree_sha, "-m", "temp: ephemeral ig post image stage [skip ci]"],
        text=True, timeout=30,
    ).strip()
    subprocess.run(["git", "push", "--force", "origin", f"{commit_sha}:refs/heads/{branch}"], timeout=90, check=True)

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{image_path.name}"
    for attempt in range(5):
        time.sleep(2 + attempt)
        try:
            head = HTTP.head(raw_url, timeout=15, allow_redirects=True)
            if head.status_code == 200:
                return raw_url
        except Exception as exc:
            log.warning("Staging URL probe %d warning: %s", attempt + 1, exc)
    raise RuntimeError(f"Staged image URL unreachable (HTTP != 200): {raw_url}")


def stage_image_for_instagram(image_path: Path) -> Optional[str]:
    base_url = os.environ.get("STAGING_BASE_URL", "").strip().rstrip("/")
    upload_cmd_tpl = os.environ.get("STAGING_UPLOAD_CMD", "").strip()

    if base_url and upload_cmd_tpl:
        try:
            subprocess.run(upload_cmd_tpl.format(file=str(image_path.resolve()), name=image_path.name), shell=True, timeout=90, check=True)
            return f"{base_url}/{image_path.name}"
        except Exception as exc:
            log.error("External staging command failed (%s); falling back to orphan branch.", exc)

    try:
        return stage_image_via_orphan_branch(image_path)
    except Exception as exc:
        log.error("Orphan branch IG staging failed: %s", exc)
        return None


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


def publish_facebook_photo(image_path: Path, fb_caption: str) -> bool:
    """Direct multipart JPEG upload to Facebook Page via Graph API v27.0 /{page_id}/photos."""
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (page_id and token):
        log.warning("Skipping Facebook Photo: Missing FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN.")
        return False

    try:
        url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{page_id}/photos"
        with open(image_path, "rb") as img_f:
            resp = HTTP.post(
                url,
                data={
                    "caption": sanitize_for_platform(fb_caption, max_len=5000),
                    "published": "true",
                    "access_token": token,
                },
                files={"source": (image_path.name, img_f, "image/jpeg")},
                timeout=60,
            )
        data = resp.json()
        if not resp.ok or "error" in data:
            log.error("Facebook Photo publish failed: %s", data)
            return False
        log.info("Facebook Page Photo published! post_id=%s photo_id=%s", data.get("post_id"), data.get("id"))
        return True
    except Exception as exc:
        log.error("Facebook Photo exception: %s", exc)
        return False


def publish_instagram_photo(image_path: Path, ig_caption: str, alt_text: str) -> bool:
    """Publishes a 4:5 JPEG image post to Instagram Feed via Graph API v27.0 with alt_text SEO."""
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not (ig_user_id and token):
        log.warning("Skipping Instagram Post: Missing IG_USER_ID or FB_PAGE_ACCESS_TOKEN.")
        return False

    try:
        public_url = stage_image_for_instagram(image_path)
        if not public_url:
            log.error("Instagram staging failed; skipping IG post.")
            return False

        container_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{ig_user_id}/media"
        payload = {
            "image_url": public_url,
            "caption": sanitize_for_platform(ig_caption, max_len=2150),
            "alt_text": sanitize_for_render(alt_text, max_len=250),
            "access_token": token,
        }
        c_resp = HTTP.post(container_url, data=payload, timeout=30)
        c_res = c_resp.json()
        if "id" not in c_res:
            log.error("IG Image container error: %s", c_res)
            return False

        creation_id = c_res["id"]
        status_url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{creation_id}"
        for attempt in range(1, 13):
            time.sleep(5)
            s_res = HTTP.get(status_url, params={"fields": "status_code,status", "access_token": token}, timeout=30).json()
            code = s_res.get("status_code", "")
            log.info("  [IG Image Poll %d/12] status=%s", attempt, code or "OK")
            if code in ("FINISHED", ""):
                break
            if code in ("ERROR", "EXPIRED"):
                log.error("IG Image container failed: %s", s_res)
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
        log.info("Instagram Feed Image published! id=%s", pub_res.get("id"))
        return True
    except Exception as exc:
        log.error("Instagram Feed Image exception: %s", exc)
        return False


# ==============================================================================
# 8. MAIN EXECUTION PIPELINE
# ==============================================================================
def choose_post_type(posted_count: int) -> str:
    if REQUESTED_POST_TYPE in ("news", "fact", "info"):
        return REQUESTED_POST_TYPE
    # Balanced rotation: Breaking News -> Gaming Fact -> Patch Info -> Breaking News
    cycle = ("news", "fact", "info", "news")
    return cycle[posted_count % len(cycle)]


def main() -> None:
    log.info(
        "=== Gaming News/Fact/Info Poster (Meta=%s | Gemini=%s | Logo=%s | Font=%s | DryRun=%s) ===",
        META_GRAPH_VERSION,
        GEMINI_PREFERRED_MODEL,
        LOGO_PATH.exists(),
        DISPLAY_FONT_PATH.name if DISPLAY_FONT_PATH else "default",
        DRY_RUN,
    )

    try:
        posted_list = load_posted_keys()
        posted_set = set(posted_list)
        target_type = choose_post_type(len(posted_list))
        log.info("Selected post type: %s (focus_game=%s)", target_type.upper(), FOCUS_GAME_INPUT)

        gemini_client, active_model = init_gemini()

        dedup_key = ""
        post_data: Optional[dict[str, Any]] = None
        hero_photo: Optional[Image.Image] = None

        # Fetch authentic RSS pool (used directly for News/Info, and optionally for matching Fact art)
        rss_articles = fetch_rss_articles(posted_set, target_type, FOCUS_GAME_INPUT)

        if target_type in ("news", "info"):
            selected_article: Optional[dict[str, Any]] = None
            # Prefer matching articles that have a valid, high-resolution hero image
            for cand in rss_articles[:15]:
                if target_type == "info" and cand["inferred_type"] != "info":
                    continue
                img_url = cand["image_url"] or scrape_og_image(cand["link"])
                photo = download_valid_hero_image(img_url) if img_url else None
                if photo is not None:
                    selected_article = cand
                    hero_photo = photo
                    break

            # If 'info' had no patch story right now, fall back to top fresh 'news' story with hero photo
            if selected_article is None:
                for cand in rss_articles[:15]:
                    img_url = cand["image_url"] or scrape_og_image(cand["link"])
                    photo = download_valid_hero_image(img_url) if img_url else None
                    if photo is not None:
                        selected_article = cand
                        hero_photo = photo
                        target_type = cand["inferred_type"]
                        break

            if selected_article is not None:
                dedup_key = selected_article["key"]
                log.info(
                    "Selected RSS story [%s | %s | %.1fh old]: %s",
                    selected_article["source"],
                    GAME_THEMES[selected_article["game_key"]]["label"],
                    selected_article["age_hours"],
                    selected_article["title"][:80],
                )
                post_data = build_post_from_rss(gemini_client, active_model, selected_article, target_type)
            else:
                log.warning("No RSS story with valid hero photo available; switching cleanly to Gaming Fact.")
                target_type = "fact"

        if target_type == "fact" or post_data is None:
            dedup_key, post_data = generate_gaming_fact_post(gemini_client, active_model, posted_list, FOCUS_GAME_INPUT)
            # Optionally pair Fact with a matching real RSS game photo if one exists, else crisp procedural backdrop
            for cand in rss_articles[:15]:
                if cand["game_key"] == post_data["game_key"]:
                    img_url = cand["image_url"] or scrape_og_image(cand["link"])
                    photo = download_valid_hero_image(img_url) if img_url else None
                    if photo is not None:
                        hero_photo = photo
                        break

        unique_stamp = int(time.time())
        card_jpg = WORK_DIR / f"ripper_{post_data['post_type']}_{unique_stamp}.jpg"
        render_4x5_post_card(hero_photo, post_data, card_jpg)

        if DRY_RUN:
            PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            preview_img = PREVIEW_DIR / "preview_card.jpg"
            preview_meta = PREVIEW_DIR / "preview_captions.txt"
            shutil.copy2(card_jpg, preview_img)
            preview_meta.write_text(
                f"TYPE: {post_data['post_type'].upper()} | GAME: {post_data['game_label']}\n"
                f"HEADLINE: {post_data['card_headline']}\n"
                f"SUBHEADLINE: {post_data['card_subheadline']}\n\n"
                f"--- INSTAGRAM CAPTION ---\n{post_data['ig_caption']}\n\n"
                f"--- INSTAGRAM ALT TEXT ---\n{post_data['alt_text']}\n\n"
                f"--- FACEBOOK CAPTION ---\n{post_data['fb_caption']}\n",
                encoding="utf-8",
            )
            log.info("DRY_RUN enabled: saved preview card & captions to preview_output/ (not published).")
            return

        fb_ok = publish_facebook_photo(card_jpg, post_data["fb_caption"])
        ig_ok = publish_instagram_photo(card_jpg, post_data["ig_caption"], post_data["alt_text"])

        if fb_ok or ig_ok:
            mark_key_posted(dedup_key)
            log.info("=== POST PUBLISHED SUCCESSFULLY (FB=%s | IG=%s) ===", fb_ok, ig_ok)
        else:
            log.error("Neither Facebook nor Instagram succeeded; item was NOT marked posted.")
            sys.exit(1)
    finally:
        cleanup_orphan_stage_branch()
        shutil.rmtree(WORK_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
