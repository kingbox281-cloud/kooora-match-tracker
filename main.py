import os

# Keep Playwright browsers inside the application environment on Render.
# IMPORTANT: this must be set BEFORE importing Playwright.
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "0"

import re
import time
import threading
import unicodedata
import gc
import resource
from pathlib import Path
from datetime import datetime
import traceback
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from flask import Flask

try:
    from playwright.async_api import (
        async_playwright,
        TimeoutError as PlaywrightTimeoutError,
    )
    PLAYWRIGHT_AVAILABLE = True
except Exception:
    PLAYWRIGHT_AVAILABLE = False

# ============================================================
# KOOORA MATCH TRACKER
# VERSION 3.30 (Render Final Stable)
# ============================================================

def log(message):
    print(message, flush=True)

scanner_state_lock = threading.Lock()
scanner_state = {
    "active": False, "phase": "IDLE", "scan_started_at": None,
    "last_scan_started_at": None, "last_scan_finished_at": None,
    "last_successful_scan_at": None, "last_scan_duration_seconds": None,
    "last_error": None, "last_kooora_matches": 0, "last_bookmaker_results": 0,
}

def update_scanner_state(**updates):
    with scanner_state_lock: scanner_state.update(updates)

def get_scanner_state():
    with scanner_state_lock: return dict(scanner_state)

def memory_mb():
    try: return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except: return 0.0

def cgroup_memory_mb():
    paths = ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes")
    for path in paths:
        try:
            raw = Path(path).read_text().strip()
            if raw and raw.isdigit(): return int(raw) / (1024.0 * 1024.0)
        except: continue
    return 0.0

def log_memory(label):
    log(f"[MEMORY] {label} | peak_rss={memory_mb():.1f} MB | cgroup={cgroup_memory_mb():.1f} MB")

def memory_guarded(limit_mb=480.0):
    current = cgroup_memory_mb()
    if current and current >= limit_mb:
        log(f"[MEMORY GUARD] current={current:.1f} MB >= limit={limit_mb:.1f} MB")
        return True
    return False

APP_VERSION = "KOOORA_BROWSER_V3_30_FINAL"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
KOOORA_URL = "https://www.kooora.com/كرة القدم/مباريات-اليوم"
KOOORA_FALLBACK_URL = "https://www.kooora.com/default.aspx?g=matches"

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "120"))
BROWSER_TIMEOUT_MS = int(os.getenv("BROWSER_TIMEOUT_MS", "40000"))
BROWSER_WAIT_MS = int(os.getenv("BROWSER_WAIT_MS", "10000")) # تم التعديل إلى 10 ثواني
MAX_BROWSER_WORKERS = int(os.getenv("MAX_BROWSER_WORKERS", "1"))
MIN_MATCH_CONFIDENCE = float(os.getenv("MIN_MATCH_CONFIDENCE", "0.92"))
ONE_WORD_EXACT_CONFIDENCE = 0.93
EVENT_WINDOW_CHARS = int(os.getenv("EVENT_WINDOW_CHARS", "900"))

FREE_MODE = os.getenv("FREE_MODE", "1").strip() == "1"
FREE_MEMORY_GUARD_MB = float(os.getenv("FREE_MEMORY_GUARD_MB", "480"))
FREE_BOOKMAKER_BATCH_SIZE = int(os.getenv("FREE_BOOKMAKER_BATCH_SIZE", "2"))
FREE_BOOKMAKER_HARD_TIMEOUT_SECONDS = int(os.getenv("FREE_BOOKMAKER_HARD_TIMEOUT_SECONDS", "60")) # تم التعديل إلى 60
KOOORA_HARD_TIMEOUT_SECONDS = int(os.getenv("KOOORA_HARD_TIMEOUT_SECONDS", "25"))

MAX_DISCOVERY_LINKS = int(os.getenv("MAX_DISCOVERY_LINKS", "5" if FREE_MODE else "30"))
MAX_CANDIDATE_PAGES_PER_MATCH = int(os.getenv("MAX_CANDIDATE_PAGES_PER_MATCH", "3" if FREE_MODE else "25"))
MAX_SEARCH_VARIANTS = int(os.getenv("MAX_SEARCH_VARIANTS", "1" if FREE_MODE else "3"))
MAX_SEARCH_INPUTS = int(os.getenv("MAX_SEARCH_INPUTS", "1" if FREE_MODE else "3"))

PREFLIGHT_CONNECT_TIMEOUT = float(os.getenv("PREFLIGHT_CONNECT_TIMEOUT", "6.0"))
PREFLIGHT_READ_TIMEOUT = float(os.getenv("PREFLIGHT_READ_TIMEOUT", "8.0"))
BOOKMAKER_CAPTCHA_COOLDOWN_SECONDS = int(os.getenv("BOOKMAKER_CAPTCHA_COOLDOWN_SECONDS", "180"))
BOOKMAKER_TIMEOUT_COOLDOWN_SECONDS = int(os.getenv("BOOKMAKER_TIMEOUT_COOLDOWN_SECONDS", "30"))
BOOKMAKER_ERROR_COOLDOWN_SECONDS = int(os.getenv("BOOKMAKER_ERROR_COOLDOWN_SECONDS", "60"))

bookmaker_cooldowns = {}
bookmaker_cooldown_lock = threading.Lock()

def set_bookmaker_cooldown(bookmaker, seconds, reason):
    with bookmaker_cooldown_lock: bookmaker_cooldowns[bookmaker] = {"until": time.monotonic() + max(1, seconds), "reason": reason}

def bookmaker_cooldown_remaining(bookmaker):
    with bookmaker_cooldown_lock:
        item = bookmaker_cooldowns.get(bookmaker)
        if not item: return 0.0, ""
        remaining = item["until"] - time.monotonic()
        if remaining <= 0:
            bookmaker_cooldowns.pop(bookmaker, None)
            return 0.0, ""
        return remaining, item["reason"]

BOOKMAKER_PREFLIGHT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

REAL_BLOCK_MARKERS = ["verify you are human", "verify human", "are you a robot", "security check", "bot detection", "unusual traffic", "zugriff verweigert", "sicherheitsprüfung"]
FAST_BLOCK_URL_MARKERS = ("/restrict/block", "/access-denied", "/access_denied", "/forbidden", "/blocked", "/block/index", "accessdenied", "zugriff-verweigert")

def bookmaker_preflight(bookmaker, url):
    started = time.monotonic()
    try:
        r = requests.get(url, headers={"User-Agent": BOOKMAKER_PREFLIGHT_UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "de,en;q=0.8", "Connection": "close"}, timeout=(PREFLIGHT_CONNECT_TIMEOUT, PREFLIGHT_READ_TIMEOUT), allow_redirects=True, stream=True)
        status = int(r.status_code)
        final_url = str(r.url or url)
        snippet = ""
        try:
            snippet = next(r.iter_content(chunk_size=8192), b"")
            if isinstance(snippet, bytes): snippet = snippet.decode("utf-8", errors="ignore")
            snippet = clean_text(snippet)[:1200]
        except: pass
        finally:
            try: r.close()
            except: pass

        low_url, low_text = final_url.lower(), snippet.lower()
        blocked_status = status in {401, 403, 429, 451}
        blocked_url = any(marker in low_url for marker in FAST_BLOCK_URL_MARKERS)
        captcha = any(marker in low_text for marker in REAL_BLOCK_MARKERS) or (len(low_text) < 1000 and "captcha" in low_text)

        if blocked_status or blocked_url or captcha:
            reason = "CAPTCHA" if (captcha or blocked_url) else f"HTTP_{status}"
            log(f"[PREFLIGHT] {bookmaker} | HTTP={status} | final={final_url} | reason={reason} | elapsed={time.monotonic()-started:.2f}s")
            return {"skip": True, "status": "CAPTCHA", "final_url": final_url, "reason": reason}

        log(f"[PREFLIGHT] {bookmaker} | HTTP={status} | final={final_url} | continue=YES | elapsed={time.monotonic()-started:.2f}s")
        return {"skip": False, "status": "OK", "final_url": final_url, "reason": ""}
    except Exception as exc:
        log(f"[PREFLIGHT] {bookmaker} | ERROR -> continue browser | {exc}")
        return {"skip": False, "status": "PREFLIGHT_ERROR", "final_url": url, "reason": str(exc)}

MAX_SEARCH_LINKS = int(os.getenv("MAX_SEARCH_LINKS", "2" if FREE_MODE else "20"))
MAX_EVENT_BLOCKS_FREE = int(os.getenv("MAX_EVENT_BLOCKS_FREE", "120"))
MAX_EVENT_BLOCKS = int(os.getenv("MAX_EVENT_BLOCKS", str(MAX_EVENT_BLOCKS_FREE if FREE_MODE else 500)))
HTTP_TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "20"))

BOOKMAKERS = [
    ("Tipico", "https://www.tipico.de/"), ("Tipwin", "https://www.tipwin.de/"), ("Merkur Bets", "https://www.merkurbets.de/"), ("sportwetten.de", "https://www.sportwetten.de/"), ("NEO.bet", "https://neobet.de/"), ("bet365", "https://www.bet365.de/"), ("Winamax", "https://www.winamax.de/"), ("bwin", "https://sports.bwin.de/"), ("Betano", "https://www.betano.de/"), ("Bet-at-home", "https://www.bet-at-home.de/"), ("ODDSET", "https://www.oddset.de/"), ("Interwetten", "https://www.interwetten.de/"), ("DAZN Bet", "https://www.daznbet.de/"), ("AdmiralBet", "https://www.admiralbet.de/"), ("Betway", "https://betway.de/"), ("LeoVegas", "https://www.leovegas.de/"), ("VBET", "https://www.vbet.de/"), ("Bet3000", "https://www.bet3000.de/"), ("WettArena", "https://www.wettarena.de/"), ("LetsBet", "https://www.letsbet.de/"), ("TipTorro", "https://www.tiptorro.de/"), ("Sportingbet", "https://www.sportingbet.de/"), ("888sport", "https://www.888sport.de/"), ("Merkur Sports", "https://www.merkur-sports.de/"), ("B-Premium", "https://www.bpremium.de/"), ("Betstar", "https://betstar.sportwetten.de/"), ("Intertops", "https://www.intertops.de/"),
]

CAPTCHA_MARKERS = ["captcha", "recaptcha", "hcaptcha", "verify you are human", "verify human", "security check", "bot detection", "access denied", "cloudflare", "unusual traffic", "robot check", "are you a robot", "zugriff verweigert", "sicherheitsprüfung"]
LIVE_MARKERS = ["live", "livewetten", "live betting", "in-play", "in play", "spiel läuft", "spiel läuft!", "läuft", "canli", "مباشر", "حي"]
HT_MARKERS = ["ht", "half time", "halftime", "half-time", "halbzeit", "pause", "ht.", "الشوط الأول", "بين الشوطين"]
POSTMATCH_MARKERS = ["ft", "full time", "full-time", "finished", "finish", "final", "ended", "completed", "match ended", "spiel beendet", "beendet", "endstand", "abpfiff", "ergebnis", "result", "ergebnisse", "النهاية", "انتهت", "النتيجة"]
PREMATCH_MARKERS = ["pre-match", "prematch", "pre match", "upcoming", "not started", "not begun", "scheduled", "before the match", "match starts", "starts in", "starting in", "kickoff", "kick-off", "vor dem spiel", "noch nicht begonnen", "noch nicht gestartet", "bevorstehend", "angesetzt", "geplant", "قبل المباراة", "لم تبدأ", "لم تبدأ بعد", "موعد المباراة"]
TEAM_STOPWORDS = {"fc", "cf", "sc", "ac", "fk", "sk", "sv", "vfb", "tsv", "afc", "bsc", "ssc", "us", "as", "rc", "cd", "ud", "ca", "u19", "u20", "u21", "u23", "ii", "iii"}

sent_alerts = set()
sent_alerts_lock = threading.Lock()
scan_lock = threading.Lock()
browser_launch_lock = threading.Lock()
bookmaker_rotation_lock = threading.Lock()
bookmaker_rotation_index = 0

app = Flask(__name__)

@app.route("/")
def home(): return f"{APP_VERSION} is running and monitoring Kooora HT/FT matches."

@app.route("/health")
def health():
    state = get_scanner_state()
    return {"status": "ok", "version": APP_VERSION, "playwright": PLAYWRIGHT_AVAILABLE, "scanner": state}

@app.route("/version")
def version(): return {"version": APP_VERSION, "playwright_available": PLAYWRIGHT_AVAILABLE}

def clean_text(value):
    if value is None: return ""
    value = str(value)
    value = unicodedata.normalize("NFKC", value)
    value = value.replace("\u200f", " ").replace("\u200e", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip()

def normalize_for_search(value):
    value = clean_text(value).lower()
    value = re.sub(r"[\u2010-\u2015\-_/|:;,(){}\[\].]+", " ", value)
    value = re.sub(r"\b\d{1,2}\s*[-:]\s*\d{1,2}\b", " ", value)
    value = re.sub(r"\b(?:ft|ht|live|result|fixture)\b", " ", value, flags=re.I)
    return re.sub(r"\s+", " ", value).strip()

def normalize_team(value):
    value = normalize_for_search(value)
    tokens = re.findall(r"[a-z0-9\u0600-\u06ff]+", value, flags=re.I)
    if not tokens: return ""
    collapsed = []
    for token in tokens:
        if not collapsed or token != collapsed[-1]: collapsed.append(token)
    if len(collapsed) >= 4 and len(collapsed) % 2 == 0:
        half = len(collapsed) // 2
        if collapsed[:half] == collapsed[half:]: collapsed = collapsed[:half]
    return " ".join(collapsed)

def meaningful_tokens(value):
    return [t for t in normalize_team(value).split() if t not in TEAM_STOPWORDS and len(t) >= 3]

def team_match_score(team, local_text):
    team_norm, local_norm = normalize_team(team), normalize_team(local_text)
    if not team_norm or not local_norm: return 0.0
    if team_norm == local_norm: return 1.0
    tokens = meaningful_tokens(team)
    if not tokens: return 0.0
    local_tokens = set(meaningful_tokens(local_text))
    if len(tokens) == 1: return ONE_WORD_EXACT_CONFIDENCE if tokens[0] in local_tokens else 0.0
    if team_norm in local_norm: return 0.95
    return 0.93 if all(token in local_tokens for token in tokens) else 0.0

def pair_match_score(home, away, local_text):
    home_score, away_score = team_match_score(home, local_text), team_match_score(away, local_text)
    if home_score < MIN_MATCH_CONFIDENCE or away_score < MIN_MATCH_CONFIDENCE: return 0.0
    return min(home_score, away_score)

def contains_marker(text, markers):
    low = clean_text(text).lower()
    if not low: return False
    for marker in markers:
        marker = clean_text(marker).lower()
        if not marker: continue
        if marker in {"ft", "ht", "live"}:
            if re.search(rf"(?<![\w]){re.escape(marker)}(?![\w])", low): return True
            continue
        if marker in low: return True
    return False

def has_explicit_match_time(text):
    return bool(re.search(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", text)) if text else False

def fetch_kooora_html():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "ar,en;q=0.8", "Connection": "close"}
    urls = [KOOORA_URL, KOOORA_FALLBACK_URL]
    timeout = max(5, min(20, int(KOOORA_HARD_TIMEOUT_SECONDS)))
    for url in urls:
        started = time.monotonic()
        try:
            log(f"[KOOORA] DIRECT REQUEST START url={url} timeout={timeout}s")
            response = requests.get(url, headers=headers, timeout=(min(8, timeout), timeout), allow_redirects=True)
            elapsed = time.monotonic() - started
            html = response.text or ""
            log(f"[KOOORA] HTTP={response.status_code} url={response.url} length={len(html)} elapsed={elapsed:.2f}s")
            if response.status_code == 200 and len(html) >= 1000: return html
        except Exception as exc: log(f"[KOOORA] ERROR url={url} error={exc}")
    return ""

def extract_score(text):
    match = re.search(r"\b(\d{1,2})\s*[-:]\s*(\d{1,2})\b", clean_text(text))
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)

def _kooora_attribute_text(tag):
    values = []
    try:
        for key in ("data-match-status", "data-status", "data-phase", "data-period", "data-state", "data-match-state", "data-match-phase", "aria-label", "title", "alt", "class"):
            value = tag.get(key, "")
            if value: values.append(str(value))
    except: pass
    try:
        for child in tag.find_all(True):
            attrs = " ".join(str(child.get(k, "")) for k in ("class", "id", "data-status", "data-phase", "data-period", "data-state")).lower()
            if any(x in attrs for x in ("status", "phase", "period", "state", "minute", "timer")):
                txt = clean_text(child.get_text(" ", strip=True))
                if txt: values.append(txt)
    except: pass
    return clean_text(" | ".join(values))

def detect_kooora_phase(card, status, text):
    if status == "RESULT": return "FT"
    combined = clean_text(f"{_kooora_attribute_text(card)} | {text}").lower()
    ht_markers = ["ht", "half time", "halftime", "half-time", "halbzeit", "pause", "الشوط الأول", "الشوط الاول", "بين الشوطين", "استراحة", "نهاية الشوط الأول", "نهاية الشوط الاول", "نصف الوقت"]
    ft_markers = ["انتهت", "انتهى", "full time", "full-time", "finished", "match ended", "spiel beendet", "beendet", "endstand", "abpfiff", "النهاية", "انتهت المباراة", "انتهى اللقاء", "نهاية المباراة"]
    if status == "LIVE":
        if contains_marker(combined, ht_markers): return "HT"
        if contains_marker(combined, ft_markers): return "FT"
        return ""
    if contains_marker(combined, ht_markers): return "HT"
    if contains_marker(combined, ft_markers): return "FT"
    return ""

def extract_kooora_score(card, text):
    score = extract_score(text)
    if score != (None, None): return score
    try:
        for child in card.find_all(True):
            attrs = " ".join(str(child.get(k, "")) for k in ("class", "id", "data-score", "data-home-score", "data-away-score")).lower()
            if not any(x in attrs for x in ("score", "result", "goals")): continue
            values = [str(child.get(k, "")) for k in ("data-score", "data-home-score", "data-away-score") if child.get(k, "") != ""]
            values.append(child.get_text(" ", strip=True))
            sc = extract_score(clean_text(" ".join(values)))
            if sc != (None, None): return sc
    except: pass
    return None, None

def extract_team_pair(card):
    for hk, ak in [("data-home-team", "data-away-team"), ("data-home", "data-away"), ("data-home-team-name", "data-away-team-name"), ("data-team-home", "data-team-away")]:
        try:
            h, a = clean_text(card.get(hk, "")), clean_text(card.get(ak, ""))
            if h and a: return h, a
        except: pass

    home_nodes, away_nodes = [], []
    selectors = [".fco-team-name", ".fco-team-name a", "[class*='team-name']", "[class*='teamName']", "[class*='fco-team']", "[class*='team']", "[data-team-name]", "[data-home-team]", "[data-away-team]"]
    
    def add_unique(arr, value):
        value = clean_text(value)
        if value and normalize_team(value) not in {normalize_team(x) for x in arr}: arr.append(value)

    try:
        for el in card.find_all(True):
            attrs = " ".join(str(el.get(k, "")) for k in ("class", "id", "data-team-name", "data-home-team", "data-away-team")).lower()
            text = clean_text(el.get("data-team-name", "") or el.get_text(" ", strip=True))
            if not text: continue
            if any(x in attrs for x in ("away-team", "team-away", "awayteam", "visitor")): add_unique(away_nodes, text)
            elif any(x in attrs for x in ("home-team", "team-home", "hometeam", "host")): add_unique(home_nodes, text)
    except: pass

    if home_nodes and away_nodes: return home_nodes[0], away_nodes[0]

    candidates, seen = [], set()
    bad = {"مباريات اليوم", "النتائج", "والنتائج", "الدوري", "الإنجليزي", "الممتاز", "today", "matches", "results", "football", "soccer"}
    for selector in selectors:
        try:
            for el in card.select(selector):
                value = clean_text(el.get("data-team-name", "") or el.get_text(" ", strip=True))
                value = clean_text(re.sub(r"\b(?:FT|HT|LIVE|FIXTURE|RESULT|PREMATCH|SCHEDULED)\b", " ", value, flags=re.I))
                norm = normalize_team(value)
                if not value or len(norm) < 2 or norm in seen or norm.lower() in bad or re.fullmatch(r"\d{1,2}\s*[-:]\s*\d{1,2}", value): continue
                seen.add(norm)
                candidates.append(value)
        except: continue
        if len(candidates) >= 2: return candidates[0], candidates[1]

    try:
        for el in card.find_all("a"):
            attrs = " ".join(str(el.get(k, "")) for k in ("class", "id", "href")).lower()
            if any(x in attrs for x in ("team", "participant", "competitor", "club")):
                value = clean_text(el.get_text(" ", strip=True))
                norm = normalize_team(value)
                if value and len(norm) >= 2 and norm not in seen and norm.lower() not in bad:
                    seen.add(norm)
                    candidates.append(value)
                    if len(candidates) >= 2: return candidates[0], candidates[1]
    except: pass
    return None, None

def _strip_team_code(value):
    return re.sub(r"\s+[A-Z]{2,5}$", "", clean_text(value)).strip()

def _remove_repeated_team_name(value):
    value = clean_text(value)
    if not value: return value
    tokens = normalize_team(value).split()
    if len(tokens) >= 2 and len(tokens) % 2 == 0:
        half = len(tokens) // 2
        if tokens[:half] == tokens[half:]: return " ".join(tokens[:half]).strip()
    return value

def extract_match_link_details(card):
    try: anchors = card.find_all("a")
    except: return None, None, None, None
    for el in anchors:
        text = clean_text(el.get_text(" ", strip=True))
        if not text or len(text) < 8: continue
        low = text.lower()
        if not any(marker in low for marker in ("استراحة", "انتهت", "full time", "finished", "'", "’")): continue
        m = re.match(r"^(?P<home>.+?)\s+(?P<hscore>\d{1,2})\s+(?P<away>.+?)\s+(?P<ascore>\d{1,2})\s*(?P<tail>.*)$", text, flags=re.S)
        if not m: continue
        home = _remove_repeated_team_name(_strip_team_code(m.group("home")))
        away = _remove_repeated_team_name(_strip_team_code(m.group("away")))
        try: home_score, away_score = int(m.group("hscore")), int(m.group("ascore"))
        except: continue
        home_norm, away_norm = normalize_team(home), normalize_team(away)
        if len(home_norm) < 2 or len(away_norm) < 2 or home_norm == away_norm: continue
        bad = {"استراحة", "انتهت", "مباشر", "شاهد مباشرة", "مباريات اليوم", "النتائج", "والنتائج"}
        if home_norm.lower() in bad or away_norm.lower() in bad: continue
        return home, away, home_score, away_score
    return None, None, None, None

def parse_kooora(html):
    if not html: return []
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".fco-match-list-item") or soup.select("[data-match-status]")
    if not cards: return []

    matches = []
    counts = {"FIXTURE": 0, "LIVE": 0, "RESULT": 0}

    for card in cards:
        try:
            status = clean_text(card.get("data-match-status", "")).upper()
            if status in counts: counts[status] += 1
            text = clean_text(card.get_text(" ", strip=True))
            phase = detect_kooora_phase(card, status, text)

            home, away = None, None
            link_home_score, link_away_score = None, None
            if phase in {"HT", "FT"}: (home, away, link_home_score, link_away_score) = extract_match_link_details(card)
            if not home or not away: home, away = extract_team_pair(card)
            if not home or not away: continue
            
            home_norm, away_norm = normalize_team(home), normalize_team(away)
            if not home_norm or not away_norm or home_norm == away_norm: continue

            if link_home_score is not None and link_away_score is not None: home_score, away_score = link_home_score, link_away_score
            else: home_score, away_score = extract_kooora_score(card, text)

            if phase == "FT" and (home_score is None or away_score is None): continue
            if phase not in {"HT", "FT"}: continue

            matches.append({"home": home, "away": away, "home_norm": home_norm, "away_norm": away_norm, "home_score": home_score, "away_score": away_score, "phase": phase})
        except Exception as exc: log(f"[KOOORA] card parse error: {exc}")

    unique = {}
    for match in matches: unique[(match["home_norm"], match["away_norm"], match["phase"], match["home_score"], match["away_score"])] = match
    result = list(unique.values())
    log(f"[KOOORA] cards={len(cards)} FIXTURE={counts['FIXTURE']} LIVE={counts['LIVE']} RESULT={counts['RESULT']} HT/FT={len(result)}")
    return result

def protection_detected(title, text, url):
    return contains_marker(clean_text(f"{title} {text} {url}"), CAPTCHA_MARKERS)

async def safe_body_text(page):
    try: return clean_text(await page.locator("body").inner_text(timeout=2000))
    except: return ""

async def get_event_blocks(page):
    script = """
    () => {
        const selectors = ['[data-testid*="event"]', '[data-testid*="match"]', '[data-testid*="fixture"]', '[data-testid*="game"]', '[class*="event"]', '[class*="Event"]', '[class*="match"]', '[class*="Match"]', '[class*="fixture"]', '[class*="Fixture"]', '[class*="game"]', '[class*="Game"]', '[class*="participant"]', '[class*="competitor"]', '[data-event-id]', '[data-match-id]', '[data-fixture-id]'];
        const output = []; const seen = new Set();
        for (const selector of selectors) {
            let nodes = [];
            try { nodes = Array.from(document.querySelectorAll(selector)); } catch (_) { continue; }
            for (const node of nodes) {
                try {
                    const text = (node.innerText || "").replace(/\\s+/g, " ").trim();
                    if (!text || text.length < 20 || text.length > 2500) continue;
                    const rect = node.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const links = Array.from(node.querySelectorAll("a[href]")).map(a => ({ href: a.href, text: (a.innerText || "").replace(/\\s+/g, " ").trim() })).filter(x => x.href);
                    const key = text + "|" + (links[0]?.href || "");
                    if (seen.has(key)) continue;
                    seen.add(key);
                    output.push({ text: text, href: links[0]?.href || "", selector: selector });
                    if (output.length >= 500) return output;
                } catch (_) { continue; }
            }
        }
        return output;
    }
    """
    try:
        blocks = await page.evaluate(script)
        return blocks[:MAX_EVENT_BLOCKS] if isinstance(blocks, list) else []
    except: return []

def strict_event_window_candidates(match, event_blocks, page_text):
    candidates = []
    for block in event_blocks:
        text = clean_text(block.get("text", ""))
        if not text: continue
        score = pair_match_score(match["home"], match["away"], text)
        if score < MIN_MATCH_CONFIDENCE: continue
        candidates.append({"text": text, "href": clean_text(block.get("href", "")), "score": score, "source": "DOM_EVENT"})

    if candidates: return candidates

    normalized_page = clean_text(page_text)
    if not normalized_page: return []

    home_tokens, away_tokens = meaningful_tokens(match["home"]), meaningful_tokens(match["away"])
    if not home_tokens or not away_tokens: return []

    text_norm = normalize_team(normalized_page)
    positions = []
    for token in set(home_tokens + away_tokens):
        if not token: continue
        pattern = re.compile(rf"(?<![\w]){re.escape(token)}(?![\w])", flags=re.I)
        for found in pattern.finditer(text_norm): positions.append((found.start(), token))

    if not positions: return []

    home_positions = [pos for pos, token in positions if token in home_tokens]
    away_positions = [pos for pos, token in
