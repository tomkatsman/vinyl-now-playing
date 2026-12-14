# main.py — unified output (one JSON), GitHub-safe (env vars), robust I/O

import os
import json
import re
import time
import base64
import hashlib
import hmac
import warnings
import subprocess
import signal
from difflib import SequenceMatcher
from datetime import datetime
from threading import Thread, RLock

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, Response, jsonify, request, send_from_directory

warnings.filterwarnings("ignore", category=DeprecationWarning)

# ---------- Env / Config (NO SECRETS IN CODE) ----------
ACR_HOST          = os.getenv("ACR_HOST", "identify-eu-west-1.acrcloud.com")
ACR_ACCESS_KEY    = os.environ["ACR_ACCESS_KEY"]
ACR_ACCESS_SECRET = os.environ["ACR_ACCESS_SECRET"]
DISCOGS_USERNAME  = os.environ["DISCOGS_USERNAME"]
DISCOGS_TOKEN     = os.environ["DISCOGS_TOKEN"]

ICECAST_URL       = os.getenv("ICECAST_URL", "http://localhost:8000/vinyl.mp3")
NOW_PLAYING_PATH  = os.getenv(
    "NOW_PLAYING_PATH",
    os.path.join(os.path.dirname(__file__), "now_playing.json"),
)
NOW_PLAYING_POST_URL = os.getenv("NOW_PLAYING_POST_URL")  # optional: push to your API

DEFAULT_TIMEOUT = int(os.getenv("DEFAULT_TIMEOUT", "12"))
IDLE_AFTER          = int(os.getenv("IDLE_AFTER", "300"))   # seconds of silence before idle (default 5 min)
NEEDLE_LIFT_TICKS   = int(os.getenv("NEEDLE_LIFT_TICKS", "8"))  # silent ticks (~3s each) before assuming needle lifted

# ---------- HTTP session with retries ----------
session = requests.Session()
session.headers.update({"User-Agent": "VinylNowPlaying/1.0"})
retry = Retry(total=5, backoff_factor=0.4, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))
session.mount("http://", HTTPAdapter(max_retries=retry))

# ---------- Globals ----------
current_album = None
current_track_index = 0
_stop = False
_restart = False
_skip = False
_audible = False  # True when volume is above silence threshold

CMD_FILE = os.getenv("CMD_FILE", "/tmp/vinyl_cmd")

# "Not in your collection" prompt shown on the Apple TV. Set by the main loop,
# cleared by the main loop or by the web server (add / dismiss), so every write
# of now_playing.json goes through _write_now_playing() under _state_lock.
_state_lock = RLock()
_prompt = None              # dict | None — see _make_prompt()
_dismissed = set()          # prompt ids the user chose to ignore (until restart)
_reload_requested = False   # set by the web server after adding a release
_last_heard = None          # last recognition of an album NOT in the collection (for instant "now playing" after add)
_adopted = None             # album the web server just added + showed; the main loop takes over tracking it

# ---------- Utils ----------
def log(level, message):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{level}] {ts} {message}", flush=True)

def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)

def _write_now_playing(data):
    """Write now_playing.json (+ optional POST), always carrying the current prompt."""
    with _state_lock:
        data = dict(data)
        if _prompt:
            data["prompt"] = _prompt
        else:
            data.pop("prompt", None)
        _atomic_write(NOW_PLAYING_PATH, data)
    _post_json(NOW_PLAYING_POST_URL, data)

def _read_now_playing_file():
    try:
        with open(NOW_PLAYING_PATH, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def _set_prompt(prompt):
    """Show (dict) or hide (None) the collection prompt and push it to the TV."""
    global _prompt
    with _state_lock:
        if prompt == _prompt:
            return
        _prompt = prompt
        _write_now_playing(_read_now_playing_file())
    if prompt:
        log("INFO", f"Prompt op TV: '{prompt['artist']} — {prompt['album']}' "
                    f"niet in collectie ({len(prompt['candidates'])} persingen)")
    else:
        log("INFO", "Prompt verborgen.")

def _post_json(url, payload):
    if not url:
        return
    try:
        r = session.post(url, json=payload, timeout=DEFAULT_TIMEOUT)
        if r.status_code >= 400:
            log("WARNING", f"POST {url} -> {r.status_code}: {r.text[:160]}")
    except Exception as e:
        log("WARNING", f"POST {url} failed: {e}")

def clean_title(title):
    return re.sub(r"(\[.*?\]|\(.*?\)|Remaster|Deluxe|\bLive\b|Edition|Official Video|\d{4})", "", title or "").strip()

def _normalize(title):
    """Lowercase, strip punctuation and filler words for loose comparison."""
    t = clean_title(title).lower()
    t = re.sub(r"[&''\-]", " ", t)   # & ' - → space
    t = re.sub(r"\bn\b", "", t)       # standalone 'n' → remove
    t = re.sub(r"[^\w\s]", "", t)     # remaining punctuation
    return re.sub(r"\s+", " ", t).strip()

_last_status: tuple = (None, None)

def set_playing_status(code: int):
    global _last_status
    try:
        with _state_lock:
            data = _read_now_playing_file()
            data["status"] = _audible
            data["code"] = code
            _write_now_playing(data)
        if (_audible, code) != _last_status:
            log("INFO", f"Status -> {_audible} ({code})")
            _last_status = (_audible, code)
    except Exception as e:
        log("WARNING", f"Couldn't write status: {e}")

# ---------- Audio I/O ----------
def capture_stream(duration=8):
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", ICECAST_URL,
        "-t", str(duration),
        "-ac", "1",           # mono
        "-ar", "16000",       # 16kHz
        "-acodec", "pcm_s16le",
        "-f", "wav", "pipe:1"
    ]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    wav_bytes = p.stdout
    if not wav_bytes:
        log("ERROR", f"ffmpeg produced no audio. stderr: {p.stderr.decode(errors='ignore')}")
        return b"", None
    return wav_bytes, None

def get_stream_volume():
    """Return mean_volume (dBFS) via FFmpeg volumedetect, or None if unavailable."""
    try:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info",
               "-i", ICECAST_URL, "-t", "2", "-af", "volumedetect", "-f", "null", "-"]
        r = subprocess.run(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        for line in r.stderr.split("\n"):
            if "mean_volume" in line:
                return float(re.search(r"mean_volume: ([\-\d\.]+) dB", line).group(1))
        log("WARNING", "Kon geen volume meten met FFmpeg.")
        return None
    except Exception as e:
        log("ERROR", f"Fout bij het meten van volume: {e}")
        return None

# ---------- ACR ----------
def recognize_audio(audio_bytes):
    timestamp = int(time.time())
    signature_string = f"POST\n/v1/identify\n{ACR_ACCESS_KEY}\naudio\n1\n{timestamp}"
    signature = base64.b64encode(
        hmac.new(ACR_ACCESS_SECRET.encode(), signature_string.encode(), hashlib.sha1).digest()
    ).decode()

    response = requests.post(
        f"https://{ACR_HOST}/v1/identify",
        files={'sample': ('sample.wav', audio_bytes)},
        data={
            'access_key': ACR_ACCESS_KEY,
            'sample_bytes': len(audio_bytes),
            'timestamp': timestamp,
            'signature': signature,
            'data_type': 'audio',
            'signature_version': '1'
        },
        timeout=DEFAULT_TIMEOUT
    )

    try:
        return response.json()
    except Exception as e:
        log("ERROR", f"ACRCloud response parse error: {e} — {response.text[:200]}")
        return {}

def extract_metadata(result):
    md = result.get('metadata', {})
    music = md.get('music') or []
    if not music:
        humming = md.get('humming') or []
        if humming and humming[0].get('score', 0) >= 0.75:
            music = humming
            log("WARNING", f"Geen fingerprint match, humming fallback (score {humming[0]['score']:.2f}).")
        else:
            if humming:
                log("WARNING", f"Humming score te laag ({humming[0].get('score', 0):.2f}) — genegeerd.")
            log("WARNING", "Geen herkenbare muziek gevonden.")
            return "Unknown", "Unknown", "Unknown", 0, 0, "none"
    m = music[0]
    title  = clean_title(m.get('title', 'Unknown'))
    artist = m['artists'][0]['name'] if m.get('artists') else "Unknown Artist"
    album  = clean_title(m['album'].get('name', 'Unknown Album') if m.get('album') else "Unknown Album")
    play_offset_ms = m.get('play_offset_ms', 0)
    duration_ms    = int(m.get('duration_ms', 0))
    score          = m.get('score', '?')
    log("INFO", f"ACRCloud: {artist} — {title} ({album}) offset={play_offset_ms//1000}s score={score}")
    return title, artist, album, play_offset_ms, duration_ms, "music"

# ---------- Discogs ----------
_discogs_release_cache = {}

EXCLUDE_FOLDER_NAMES = {"?"}

def fetch_discogs_folders():
    headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    r = session.get(
        f"https://api.discogs.com/users/{DISCOGS_USERNAME}/collection/folders",
        headers=headers, timeout=DEFAULT_TIMEOUT
    )
    if r.status_code != 200:
        return set()
    folders = {f['name']: f['id'] for f in r.json().get('folders', [])}
    excluded_ids = {folders[name] for name in EXCLUDE_FOLDER_NAMES if name in folders}
    for name in EXCLUDE_FOLDER_NAMES:
        if name in folders:
            log("INFO", f"Discogs folder '{name}' uitgesloten (id={folders[name]})")
    return excluded_ids

def fetch_discogs_collection():
    excluded_ids = fetch_discogs_folders()
    releases, page = [], 1
    headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    while True:
        r = session.get(
            f"https://api.discogs.com/users/{DISCOGS_USERNAME}/collection/folders/0/releases",
            headers=headers, params={"page": page, "per_page": 100}, timeout=DEFAULT_TIMEOUT
        )
        if r.status_code != 200:
            break
        raw = r.json().get("releases", [])
        releases.extend(rel for rel in raw if rel.get('folder_id') not in excluded_ids)
        if len(raw) < 100:
            break
        page += 1
    log("INFO", f"Fetched {len(releases)} releases from Discogs (excl. {excluded_ids}).")
    return releases

def find_album_and_tracklist(artist, album, collection, track_title):
    headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    cand = [r for r in collection if
        artist.lower() in r['basic_information']['artists'][0]['name'].lower() or
        r['basic_information']['artists'][0]['name'].lower() in artist.lower()]
    for rel in cand:
        rid = rel['id']
        rel_title = rel['basic_information'].get('title', '?')
        if rid not in _discogs_release_cache:
            rr = session.get(f"https://api.discogs.com/releases/{rid}", headers=headers, timeout=DEFAULT_TIMEOUT)
            if rr.status_code != 200:
                continue
            _discogs_release_cache[rid] = rr.json()
        details = _discogs_release_cache[rid]
        best_ratio, best_title = 0, ""
        acr = _normalize(track_title)
        for t in details.get('tracklist', []):
            discogs = _normalize(t.get('title', ''))
            ratio = SequenceMatcher(None, discogs, acr).ratio()
            if ratio > best_ratio:
                best_ratio, best_title = ratio, t.get('title', '')
            if ratio > 0.8 or (acr and acr in discogs) or (discogs and discogs in acr):
                log("INFO", f"Discogs match: '{rel_title}' — '{t['title']}' (score {ratio:.2f})")
                return details
        log("DEBUG", f"Beste match in '{rel_title}': '{best_title}' (score {best_ratio:.2f})")
    log("WARNING", f"Geen Discogs match voor: {artist} - {track_title}")
    return None

def search_discogs_candidates(artist, album, limit=8):
    """Search Discogs for vinyl pressings of an album, most-owned first.

    Only vinyl results — no format-less fallback, so a CD or cassette can
    never be offered. Returns a list of small dicts for the TV.
    """
    headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    results = []
    for params in [
        {"artist": artist, "release_title": album, "type": "release", "format": "Vinyl", "per_page": 50},
        {"q": f"{artist} {album}", "type": "release", "format": "Vinyl", "per_page": 50},
    ]:
        try:
            r = session.get("https://api.discogs.com/database/search",
                            params=params, headers=headers, timeout=DEFAULT_TIMEOUT)
            if r.status_code == 200:
                results = r.json().get("results", [])
        except Exception as e:
            log("WARNING", f"Discogs zoeken mislukt: {e}")
        if results:
            break

    results.sort(key=lambda res: (res.get("community") or {}).get("have", 0), reverse=True)
    candidates, seen = [], set()
    for res in results:
        rid = res.get("id")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        formats = list(dict.fromkeys(res.get("format") or []))  # dedupe, keep order
        candidates.append({
            "release_id": rid,
            "title":   res.get("title", ""),            # "Artist - Album"
            "year":    str(res.get("year") or ""),
            "country": res.get("country") or "",
            "label":   (res.get("label") or [""])[0],
            "catno":   res.get("catno") or "",
            "format":  ", ".join(formats),
            "thumb":   res.get("cover_image") or res.get("thumb") or "",
        })
        if len(candidates) >= limit:
            break
    return candidates

def collection_has_album(artist, album, collection):
    """True if the collection already holds this artist + album title (any pressing)."""
    a, t = _normalize(artist), _normalize(album)
    if not a or not t:
        return False
    for rel in collection:
        info = rel.get("basic_information", {})
        rel_artist = _normalize((info.get("artists") or [{}])[0].get("name", ""))
        rel_title = _normalize(info.get("title", ""))
        if not rel_artist or not rel_title:
            continue
        if (a in rel_artist or rel_artist in a) and (t in rel_title or rel_title in t):
            return True
    return False

def _prompt_id(artist, album):
    return f"{_normalize(artist)}|{_normalize(album)}"

def add_to_discogs_collection(release_id):
    """Add a release to Discogs collection folder 1 (Uncategorized). Returns True on success."""
    headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    try:
        r = session.post(
            f"https://api.discogs.com/users/{DISCOGS_USERNAME}/collection/folders/1/releases/{release_id}",
            headers=headers, timeout=DEFAULT_TIMEOUT
        )
        if r.status_code in (200, 201):
            log("INFO", f"Toegevoegd aan collectie: release {release_id}")
            return True
        log("WARNING", f"Toevoegen aan collectie mislukt: HTTP {r.status_code} {r.text[:160]}")
        return False
    except Exception as e:
        log("WARNING", f"Toevoegen aan collectie mislukt: {e}")
        return False

def fetch_track_duration(artist, title):
    """Look up track duration via iTunes, then MusicBrainz as fallback. Returns ms or 0."""
    norm = _normalize(title)

    # 1. iTunes
    try:
        r = session.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {title}", "entity": "song", "limit": 10},
            timeout=DEFAULT_TIMEOUT
        )
        for result in r.json().get("results", []):
            if _normalize(result.get("trackName", "")) == norm and result.get("trackTimeMillis"):
                ms = result["trackTimeMillis"]
                log("INFO", f"iTunes duur voor '{title}': {ms//60000}:{(ms//1000)%60:02}")
                return ms
    except Exception as e:
        log("WARNING", f"iTunes duur opzoeken mislukt voor '{title}': {e}")

    # 2. MusicBrainz
    try:
        r = session.get(
            "https://musicbrainz.org/ws/2/recording",
            params={"query": f'artist:"{artist}" recording:"{title}"', "fmt": "json", "limit": 5},
            headers={"User-Agent": "VinylNowPlaying/1.0"},
            timeout=DEFAULT_TIMEOUT
        )
        for rec in r.json().get("recordings", []):
            if _normalize(rec.get("title", "")) == norm and rec.get("length"):
                ms = rec["length"]
                log("INFO", f"MusicBrainz duur voor '{title}': {ms//60000}:{(ms//1000)%60:02}")
                return ms
    except Exception as e:
        log("WARNING", f"MusicBrainz duur opzoeken mislukt voor '{title}': {e}")

    return 0

def _discogs_duration_ms(track):
    """Return duration in ms from a Discogs track dict, or 0 if unavailable."""
    dur_str = (track.get('duration', '') or '').strip()
    if re.match(r"^\d+:\d+$", dur_str):
        m, s = map(int, dur_str.split(":"))
        return (m * 60 + s) * 1000
    return 0

def fetch_release(release_id):
    """Full Discogs release (tracklist, images), cached."""
    if release_id not in _discogs_release_cache:
        headers = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
        try:
            rr = session.get(f"https://api.discogs.com/releases/{release_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
        except Exception as e:
            log("WARNING", f"Release {release_id} ophalen mislukt: {e}")
            return None
        if rr.status_code != 200:
            log("WARNING", f"Release {release_id} ophalen mislukt: HTTP {rr.status_code}")
            return None
        _discogs_release_cache[release_id] = rr.json()
    return _discogs_release_cache[release_id]

def find_track_index(title, tracklist):
    for i, t in enumerate(tracklist):
        if SequenceMatcher(None, clean_title(t.get('title','')).lower(), clean_title(title).lower()).ratio() > 0.7:
            return i
    return 0

# ---------- Unified output ----------
def update_now_playing(
    status=False,
    code=204,
    title="",
    artist="",
    cover="",
    play_offset_ms=0,
    duration_ms=0,
    source="",
    tracklist=None
):
    data = {
        "status": status,
        "code": code,
        "title": title,
        "artist": artist,
        "cover": cover,
        "play_offset_ms": play_offset_ms,
        "play_offset_at": int(time.time() * 1000),
        "duration_ms": duration_ms,
        "source": source,
    }
    if tracklist:
        data["tracklist"] = [
            {"position": t.get("position", ""), "title": clean_title(t.get("title", ""))}
            for t in tracklist if "title" in t and "position" in t
        ]
    _write_now_playing(data)
    log("INFO", f"Updated now_playing.json: {title or 'Idle'}")

def show_current_track(album, idx, play_offset_ms=0, duration_ms=0):
    track = album['tracklist'][idx]
    title = clean_title(track['title'])
    cover = album.get('images', [{}])[0].get('uri', '')
    time_until_next = (duration_ms - play_offset_ms) // 1000
    log("INFO", f"Now playing: {album['artists'][0]['name']} - {title} (Track {idx+1}/{len(album['tracklist'])}, {play_offset_ms//60000:02}:{(play_offset_ms//1000)%60:02})")
    log("INFO", f"Time until next track: {time_until_next//60:02}:{time_until_next%60:02}")
    update_now_playing(
        status=True, code=200, title=title, artist=album['artists'][0]['name'],
        cover=cover, play_offset_ms=play_offset_ms, duration_ms=duration_ms,
        source="music", tracklist=album['tracklist']
    )
    return time_until_next

def _read_cmd():
    """Read and clear the command file. Returns command string or None."""
    try:
        if os.path.exists(CMD_FILE):
            with open(CMD_FILE, "r") as f:
                cmd = f.read().strip()
            os.remove(CMD_FILE)
            return cmd or None
    except Exception:
        pass
    return None

# ---------- Signal handlers ----------
def _handle_stop(signum, frame):
    global _stop
    _stop = True

def _handle_restart(signum, frame):
    global _restart
    _restart = True
    log("INFO", "Restart signaal ontvangen — herkenning opnieuw starten.")

def _handle_skip(signum, frame):
    global _skip
    _skip = True
    log("INFO", "Skip signaal ontvangen — volgende track.")

signal.signal(signal.SIGINT,  _handle_stop)
signal.signal(signal.SIGTERM, _handle_stop)
signal.signal(signal.SIGUSR1, _handle_restart)
signal.signal(signal.SIGUSR2, _handle_skip)

# ---------- Main ----------
def main():
    global current_album, current_track_index, _restart, _skip, _audible, _reload_requested
    global _last_heard, _adopted

    FLIP_TIMEOUT = int(os.getenv("FLIP_TIMEOUT", "600"))

    collection = fetch_discogs_collection()
    was_silent = False
    waiting_for_flip = False
    flip_since = None
    _unrecognized = {}  # (_normalize(artist), _normalize(album)) -> count
    kantwissel_album = None
    kantwissel_side = None
    kantwissel_retries = 0
    silent_since = None  # start of the current silence, to auto-hide a stale prompt

    while not _stop:
        cmd = _read_cmd()
        if cmd == "reload" or _reload_requested:
            _reload_requested = False
            _unrecognized.clear()
            log("INFO", "Discogs collectie opnieuw ophalen...")
            collection = fetch_discogs_collection()
            _discogs_release_cache.clear()
        elif cmd == "prev":
            if current_album:
                current_track_index = max(-1, current_track_index - 2)
                _skip = True
                log("INFO", "Vorige track.")
            else:
                log("WARNING", "Prev commando genegeerd — geen album actief.")

        if _restart:
            _restart = False
            current_album = None
            waiting_for_flip = False
            flip_since = None
            was_silent = False
            _unrecognized.clear()
            _set_prompt(None)
            set_playing_status(204)
            continue

        volume = get_stream_volume()
        if volume is None:
            set_playing_status(503)
            time.sleep(5)
            continue

        _audible = volume >= -45

        if not _audible:
            if not was_silent:
                log("INFO", "Stilte gedetecteerd. Wachten op nieuwe track…")
            was_silent = True
            silent_since = silent_since or time.time()
            if _prompt and time.time() - silent_since > IDLE_AFTER:
                log("INFO", f"{IDLE_AFTER}s stilte — prompt vervalt.")
                _set_prompt(None)
                _unrecognized.clear()
            set_playing_status(202 if (waiting_for_flip and current_album) else 204)
            time.sleep(2)
            continue

        silent_since = None

        if waiting_for_flip:
            if flip_since and time.time() - flip_since > FLIP_TIMEOUT:
                log("INFO", f"Kantwissel timeout ({FLIP_TIMEOUT}s) — terug naar idle.")
                waiting_for_flip = False
                flip_since = None
                current_album = None
                set_playing_status(204)
                time.sleep(2)
                continue

            if was_silent:
                log("INFO", "Volumeherstel na kantwissel — herkenning kant B...")
                waiting_for_flip = False
                flip_since = None
                was_silent = False
                set_playing_status(102)
            else:
                set_playing_status(202)
                time.sleep(2)
                continue

        if was_silent:
            log("INFO", "Volumeherstel na stilte — nieuwe track vermoedelijk gestart.")
            was_silent = False
            set_playing_status(102)

        # Just added via the TV (/collection/add)? It's already shown as now
        # playing; take over tracking it without a new recognition round.
        with _state_lock:
            adopted, _adopted = _adopted, None
        fallback_recognized = False
        if adopted:
            heard = adopted["heard"]
            kantwissel_album = None
            kantwissel_side = None
            kantwissel_retries = 0
            _unrecognized.clear()
            current_album = adopted["album"]
            current_track_index = adopted["idx"]
            current_pos = (current_album["tracklist"][current_track_index].get("position", "") or "").strip()
            side_match = re.match(r"([A-Z])", current_pos)
            last_side = side_match.group(1) if side_match else None
            offset = heard["offset"] + int((time.time() - heard["capture_start"]) * 1000)
            log("INFO", f"Toegevoegd album overgenomen: track {current_track_index+1}, offset {offset}ms")
            wait_seconds = show_current_track(current_album, current_track_index, offset, heard["duration"])
            fallback_recognized = True

        if not fallback_recognized:
            log("INFO", "Start herkenning via ACRCloud…")
            set_playing_status(102)
            capture_start = time.time()
            sample, _ = capture_stream(10)

            if not sample:
                time.sleep(4)
                continue

            if _skip:
                _skip = False
                log("INFO", "Track overgeslagen (tijdens herkenning).")
                continue

            try:
                result = recognize_audio(sample)
            except Exception as e:
                log("WARNING", f"ACRCloud error: {e}")
                time.sleep(4)
                continue

            if _skip:
                _skip = False
                log("INFO", "Track overgeslagen (na herkenning).")
                continue

            title, artist, album, offset, duration, _ = extract_metadata(result)

            if title == "Unknown":
                if kantwissel_album and kantwissel_side:
                    kantwissel_retries += 1
                    log("WARNING", f"Herkenning mislukt na kantwissel ({kantwissel_retries}x).")

                    if kantwissel_retries >= 3:
                        idx = next(
                            (
                                i for i, t in enumerate(kantwissel_album["tracklist"])
                                if re.match(rf"^{kantwissel_side}\d", (t.get("position", "") or "").strip())
                            ),
                            None
                        )

                        if idx is not None:
                            log("INFO", f"Kantwissel fallback: start kant {kantwissel_side} vanaf track {idx+1}.")

                            current_album = kantwissel_album
                            current_track_index = idx
                            last_side = kantwissel_side

                            kantwissel_album = None
                            kantwissel_side = None
                            kantwissel_retries = 0

                            duration_ms = _discogs_duration_ms(current_album["tracklist"][idx])
                            wait_seconds = show_current_track(current_album, current_track_index, 0, duration_ms)

                            fallback_recognized = True

                if not fallback_recognized:
                    time.sleep(4)
                    continue

        if not fallback_recognized:
            album_data = find_album_and_tracklist(artist, album, collection, title)
            if not album_data:
                # Not in the collection: after 2 matching recognitions, offer the
                # likely vinyl pressings on the TV. Nothing is added automatically —
                # the user picks one there (POST /collection/add/<id>).
                key = _prompt_id(artist, album)
                _last_heard = {"key": key, "title": title, "offset": offset,
                               "capture_start": capture_start, "duration": duration}
                _unrecognized[key] = _unrecognized.get(key, 0) + 1
                count = _unrecognized[key]
                log("INFO", f"Album niet in collectie ({count}/2): {artist} — {album}")
                if count >= 2 and key not in _dismissed and (not _prompt or _prompt["id"] != key):
                    if collection_has_album(artist, album, collection):
                        log("INFO", "Album staat wél in collectie (alleen tracktitel matcht niet) — geen prompt.")
                        _dismissed.add(key)  # don't check/log again every loop
                    else:
                        candidates = search_discogs_candidates(artist, album)
                        if candidates:
                            _set_prompt({
                                "id": key,
                                "artist": artist,
                                "album": album,
                                "track": title,
                                "candidates": candidates,
                            })
                        else:
                            log("WARNING", f"Geen vinyl-persingen gevonden op Discogs voor {artist} — {album}.")
                            _dismissed.add(key)  # don't search again every loop
                if not album_data:
                    time.sleep(3)
                    continue

            kantwissel_album = None
            kantwissel_side = None
            kantwissel_retries = 0
            _unrecognized.clear()
            _set_prompt(None)

            elapsed_ms = int((time.time() - capture_start) * 1000)
            offset = offset + elapsed_ms
            log("DEBUG", f"Herkenning duurde {elapsed_ms}ms, gecorrigeerde offset: {offset}ms")

            current_album = album_data
            current_track_index = find_track_index(title, current_album["tracklist"])

            current_pos = (current_album["tracklist"][current_track_index].get("position", "") or "").strip()
            side_match = re.match(r"([A-Z])", current_pos)
            last_side = side_match.group(1) if side_match else None

            wait_seconds = show_current_track(current_album, current_track_index, offset, duration)

        while not _stop:
            if _restart:
                break

            if _skip:
                _skip = False
                log("INFO", "Track overgeslagen.")

            elif wait_seconds > 0:
                log("INFO", f"Wacht {wait_seconds//60:02}:{wait_seconds%60:02} op basis van trackduur...")
                deadline = time.time() + wait_seconds
                silent_ticks = 0
                next_heartbeat = time.time() + 60

                while not _stop and not _skip and not _restart and time.time() < deadline:
                    time.sleep(1)

                    inner_cmd = _read_cmd()
                    if inner_cmd == "prev" and current_album:
                        current_track_index = max(-1, current_track_index - 2)
                        _skip = True
                        log("INFO", "Vorige track.")
                        log("INFO", "Vorige track.")
                        break
                    elif inner_cmd == "reload":
                        log("INFO", "Discogs collectie opnieuw ophalen...")
                        collection = fetch_discogs_collection()
                        _discogs_release_cache.clear()

                    if time.time() >= next_heartbeat:
                        remaining = int(deadline - time.time())
                        log("INFO", f"Wacht nog {remaining//60:02}:{remaining%60:02}...")
                        next_heartbeat = time.time() + 60

                    v = get_stream_volume()
                    if v is not None and v < -45:
                        silent_ticks += 1
                        if silent_ticks >= NEEDLE_LIFT_TICKS:
                            is_last_track = current_album and current_track_index >= len(current_album['tracklist']) - 1
                            if is_last_track:
                                log("INFO", "Plaat klaar — einde laatste track.")
                            else:
                                log("INFO", "Naald van plaat gehaald — herkenning opnieuw starten.")
                            _audible = False
                            current_album = None
                            waiting_for_flip = False
                            flip_since = None
                            set_playing_status(205 if is_last_track else 204)
                            break
                    else:
                        silent_ticks = 0

            elif wait_seconds < 0:
                log("INFO", "Offset voorbij trackduur — direct naar volgende track.")

            else:
                log("INFO", "Geen trackduur beschikbaar, monitoren op stilte...")
                while not _stop:
                    v = get_stream_volume()
                    if v is None:
                        time.sleep(1)
                        continue
                    if v < -45:
                        log("INFO", f"Stilte gedetecteerd ({v} dBFS) — breek uit voor herkenning.")
                        set_playing_status(204)
                        break
                    time.sleep(1)

                current_album = None
                waiting_for_flip = False
                flip_since = None
                break

            if _stop:
                break
            if current_album is None:
                break

            current_track_index += 1

            if current_track_index >= len(current_album["tracklist"]):
                log("INFO", "Einde album — plaat klaar.")
                current_album = None
                waiting_for_flip = False
                flip_since = None
                _audible = False
                set_playing_status(205)
                time.sleep(5)
                break

            next_track = current_album["tracklist"][current_track_index]
            pos = (next_track.get("position", "") or "").strip()
            m = re.match(r"([A-Z])", pos)
            current_side = m.group(1) if m else None

            log("DEBUG", f"Track {current_track_index+1}: pos='{pos}' → kant={current_side}, vorige kant={last_side}")

            if last_side and current_side and current_side != last_side:
                log("INFO", f"Kantwissel {last_side}→{current_side}. Wacht op herkenning kant {current_side}…")
                waiting_for_flip = True
                flip_since = time.time()
                kantwissel_album = current_album
                kantwissel_side = current_side
                kantwissel_retries = 0
                set_playing_status(202)
                break

            if current_side is not None:
                last_side = current_side

            dur_str = (next_track.get("duration", "") or "").strip()
            if re.match(r"^\d+:\d+$", dur_str):
                minutes, seconds = map(int, dur_str.split(":"))
                duration_ms = (minutes * 60 + seconds) * 1000
            else:
                track_artist = current_album["artists"][0]["name"]
                track_title = next_track.get("title", "")
                duration_ms = fetch_track_duration(track_artist, track_title)
                if not duration_ms:
                    log("WARNING", f"Geen duur gevonden voor '{track_title}', val terug op stiltedetectie.")

            wait_seconds = show_current_track(current_album, current_track_index, 0, duration_ms)

    log("INFO", "Stopping main loop.")

# ---------- Web server ----------
FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5000"))

_flask_app = Flask(__name__)

IDLE_DEFAULT = {
    "title": "Kies een plaat uit en zet hem aan",
    "artist": "",
    "cover": "https://img.freepik.com/free-vector/vinyl-retro-music-illustration_24877-60144.jpg",
    "play_offset_ms": 0,
    "play_offset_at": 0,
    "duration_ms": 0,
    "source": "",
    "status": False,
    "code": 204
}

def _load_now_playing():
    try:
        with open(NOW_PLAYING_PATH, "r") as f:
            return json.load(f)
    except Exception:
        return IDLE_DEFAULT

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")

@_flask_app.route("/")
@_flask_app.route("/listen")
def _route_listen():
    """Web player: plays the Icecast stream with now-playing metadata (lock screen / AirPlay)."""
    resp = send_from_directory(WEB_DIR, "listen.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@_flask_app.route("/now-playing")
def _route_now_playing():
    return jsonify(_load_now_playing())

LOG_PATH = os.path.expanduser("~/vinyl.log")

@_flask_app.route("/logs")
def _route_logs():
    lines = int(request.args.get("lines", 100))
    try:
        with open(LOG_PATH, "r") as f:
            all_lines = f.readlines()
        return jsonify({"lines": [l.rstrip() for l in all_lines[-lines:]]})
    except Exception as e:
        return jsonify({"lines": [], "error": str(e)})

@_flask_app.route("/logs/stream")
def _route_logs_stream():
    def tail():
        try:
            with open(LOG_PATH, "r") as f:
                f.seek(0, 2)  # seek to end
                last_heartbeat = time.time()
                while True:
                    line = f.readline()
                    if line:
                        yield f"data: {json.dumps(line.rstrip())}\n\n"
                        last_heartbeat = time.time()
                    else:
                        if time.time() - last_heartbeat > 15:
                            yield ": heartbeat\n\n"
                            last_heartbeat = time.time()
                        time.sleep(0.2)
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
    return Response(tail(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })

@_flask_app.route("/command/<cmd>", methods=["POST"])
def _route_command(cmd):
    global _restart, _skip, _stop
    log("INFO", f"Commando ontvangen: {cmd}")
    if cmd == "restart":
        _restart = True
    elif cmd == "skip":
        _skip = True
    elif cmd == "stop":
        _stop = True
    elif cmd in ("prev", "reload"):
        try:
            with open(CMD_FILE, "w") as f:
                f.write(cmd)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
    elif cmd == "reboot":
        # Let systemd restart us (see systemd/vinyl.service); --no-block so
        # this request can still return before the process is stopped.
        subprocess.Popen(["sudo", "systemctl", "restart", "--no-block", "vinyl"], close_fds=True)
        return jsonify({"ok": True, "command": cmd})
    else:
        return jsonify({"ok": False, "error": "unknown command"}), 400
    return jsonify({"ok": True, "command": cmd})

@_flask_app.route("/collection/add/<int:release_id>", methods=["POST"])
def _route_collection_add(release_id):
    """Add the pressing the user picked on the TV, show it as now playing right
    away, and let the main loop take over tracking it."""
    global _reload_requested, _adopted
    prompt = _prompt
    allowed = {c["release_id"] for c in (prompt or {}).get("candidates", [])}
    if release_id not in allowed:
        return jsonify({"ok": False, "error": "release is not one of the offered pressings"}), 400
    log("INFO", f"TV: toevoegen aan collectie, release {release_id}")
    if not add_to_discogs_collection(release_id):
        return jsonify({"ok": False, "error": "Discogs refused the add"}), 502

    _dismissed.add(prompt["id"])  # it's in the collection now; never prompt for it again
    heard = _last_heard if _last_heard and _last_heard["key"] == prompt["id"] else None
    _set_prompt(None)
    _reload_requested = True

    # Instant "now playing" from the last recognition of this album.
    details = fetch_release(release_id) if heard else None
    if details and details.get("tracklist"):
        idx = find_track_index(heard["title"], details["tracklist"])
        offset_now = heard["offset"] + int((time.time() - heard["capture_start"]) * 1000)
        show_current_track(details, idx, offset_now, heard["duration"])
        with _state_lock:
            _adopted = {"album": details, "idx": idx, "heard": heard}
    else:
        log("INFO", "Geen recente herkenning bruikbaar — volgende herkenning toont de plaat.")
    return jsonify({"ok": True, "command": "add"})

@_flask_app.route("/collection/dismiss", methods=["POST"])
def _route_collection_dismiss():
    """User chose 'Ignore': hide the prompt and don't ask again for this album."""
    if _prompt:
        _dismissed.add(_prompt["id"])
        log("INFO", f"TV: prompt genegeerd voor {_prompt['artist']} — {_prompt['album']}")
    _set_prompt(None)
    return jsonify({"ok": True, "command": "dismiss"})

@_flask_app.route("/events")
def _route_events():
    def stream():
        last_mtime = None
        last_heartbeat = time.time()
        while True:
            try:
                mtime = os.path.getmtime(NOW_PLAYING_PATH)
                if mtime != last_mtime:
                    last_mtime = mtime
                    yield f"data: {json.dumps(_load_now_playing())}\n\n"
                    last_heartbeat = time.time()
            except Exception:
                pass
            if time.time() - last_heartbeat > 15:
                yield ": heartbeat\n\n"
                last_heartbeat = time.time()
            time.sleep(0.5)
    return Response(stream(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })

def _start_webserver():
    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    _flask_app.run(host=FLASK_HOST, port=FLASK_PORT, threaded=True)

if __name__ == "__main__":
    Thread(target=_start_webserver, daemon=True).start()
    log("INFO", f"Webserver gestart op {FLASK_HOST}:{FLASK_PORT}")
    main()
