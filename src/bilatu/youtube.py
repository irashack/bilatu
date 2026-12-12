"""YouTube videos: the title, channel, length, full description and the transcript.

A plain fetch of a watch page reads the meta description only (174 characters for a music
video). The page's HTML carries the player response (ytInitialPlayerResponse): the
full description and the caption tracks, each with a timedtext URL. Bilatu fetches the watch page
through the lanes, then the chosen track. When YouTube answers that track empty (its web tracks
can ask for a proof-of-origin token), the video is opened in camofox-browser and the track list
is asked of YouTube's player API with the Android client, whose tracks don't, from inside the
page.

The idea of a transcript view for YouTube comes from donsetch (github.com/dondai44423/donsetch,
AGPL-3.0-only); this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import html
import json
import re
from urllib.parse import parse_qs, urlsplit

HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYER = re.compile(r"ytInitialPlayerResponse\s*=\s*\{")
# A transcript paragraph: a new one at least every PARAGRAPH_SECONDS or PARAGRAPH_CHARS.
PARAGRAPH_SECONDS = 30
PARAGRAPH_CHARS = 500
ANDROID_CLIENT = {"clientName": "ANDROID", "clientVersion": "20.10.38", "androidSdkVersion": 30, "hl": "en"}


def video_id(url: str) -> str:
    """The video id `url` names (watch, youtu.be, shorts, live, embed), or ""."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in HOSTS or parts.scheme not in ("http", "https"):
        return ""
    path = parts.path.rstrip("/")
    if host == "youtu.be":
        vid = path.lstrip("/")
    elif path == "/watch":
        vid = (parse_qs(parts.query).get("v") or [""])[0]
    else:
        m = re.match(r"^/(?:shorts|live|embed|v)/([^/]+)$", path)
        vid = m.group(1) if m else ""
    return vid if VIDEO_ID.match(vid) else ""


def watch_url(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}&hl=en"


def player_response(page: str) -> dict:
    """The watch page's ytInitialPlayerResponse, or {}."""
    m = PLAYER.search(page)
    if not m:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(page, m.end() - 1)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _text(node) -> str:
    if not isinstance(node, dict):
        return ""
    if isinstance(node.get("simpleText"), str):
        return node["simpleText"]
    return "".join(str(r.get("text", "")) for r in node.get("runs", []) if isinstance(r, dict))


def tracks(player: dict) -> list[dict]:
    """Caption tracks: {url, lang, name, asr}."""
    found = (((player.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {})
             .get("captionTracks") or [])
    out = []
    for t in found:
        if not isinstance(t, dict) or not isinstance(t.get("baseUrl"), str):
            continue
        out.append({"url": t["baseUrl"], "lang": str(t.get("languageCode") or ""),
                    "name": _text(t.get("name")) or str(t.get("name") or ""), "asr": t.get("kind") == "asr"})
    return out


def browser_tracks(found) -> list[dict]:
    """Tracks as the in-page player call returns them (BROWSER_TRACKS), checked again here."""
    out = []
    for t in found if isinstance(found, list) else []:
        if isinstance(t, dict) and isinstance(t.get("baseUrl"), str):
            out.append({"url": t["baseUrl"], "lang": str(t.get("languageCode") or "")[:20],
                        "name": str(t.get("name") or "")[:80], "asr": t.get("kind") == "asr"})
    return out


def pick(found: list[dict], lang: str = "en") -> dict | None:
    """English written by people, then English auto-captions, then any written track, then any."""
    def is_lang(t):
        return t["lang"].split("-")[0].lower() == lang
    for test in (lambda t: is_lang(t) and not t["asr"], lambda t: is_lang(t),
                 lambda t: not t["asr"], lambda t: True):
        for t in found:
            if test(t):
                return t
    return None


def track_url(url: str) -> str:
    """The track's URL asking for json3 (any fmt it named is replaced), or "" when it isn't
    YouTube's own timedtext endpoint."""
    parts = urlsplit(url if not url.startswith("/") else "https://www.youtube.com" + url)
    if (parts.hostname or "").lower() not in ("www.youtube.com", "youtube.com") or parts.path != "/api/timedtext":
        return ""
    query = re.sub(r"(?:^|&)fmt=[^&]*", "", parts.query).lstrip("&")
    return f"https://www.youtube.com/api/timedtext?{query}&fmt=json3"


def segments(body: str) -> list[tuple[float, str]]:
    """(start seconds, text) of each caption from a json3, srv3 or srv1 track."""
    body = body.strip()
    out: list[tuple[float, str]] = []
    if body.startswith("{"):
        try:
            data = json.loads(body)
        except ValueError:
            return []
        for ev in data.get("events") or []:
            if not isinstance(ev, dict) or not isinstance(ev.get("segs"), list):
                continue
            words = "".join(str(s.get("utf8", "")) for s in ev["segs"] if isinstance(s, dict))
            words = " ".join(words.split())
            if words:
                out.append((float(ev.get("tStartMs") or 0) / 1000, words))
        return out
    for m in re.finditer(r'<(text|p)\b([^>]*)>(.*?)</\1>', body, re.S):
        attrs = m.group(2)
        start = re.search(r'\b(?:start|t)="([\d.]+)"', attrs)
        seconds = float(start.group(1)) if start else 0.0
        if m.group(1) == "p":
            seconds /= 1000
        words = " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(3))).split())
        if words:
            out.append((seconds, words))
    return out


def clock(seconds: float) -> str:
    s = int(seconds)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def transcript(segs: list[tuple[float, str]]) -> str:
    paras, words, start = [], [], 0.0
    for t, text in segs:
        if words and (t - start >= PARAGRAPH_SECONDS or sum(map(len, words)) >= PARAGRAPH_CHARS):
            paras.append(f"[{clock(start)}] " + " ".join(words))
            words = []
        if not words:
            start = t
        words.append(text)
    if words:
        paras.append(f"[{clock(start)}] " + " ".join(words))
    return "\n\n".join(paras)


def markdown(player: dict, track: dict | None, segs: list[tuple[float, str]], why: str) -> str:
    d = player.get("videoDetails") or {}
    micro = ((player.get("microformat") or {}).get("playerMicroformatRenderer") or {})
    out = [f"# {d.get('title') or _text(micro.get('title')) or 'YouTube video'}", ""]
    meta = []
    if d.get("author"):
        meta.append(str(d["author"]))
    if str(d.get("lengthSeconds") or "").isdigit():
        meta.append(clock(int(d["lengthSeconds"])))
    if micro.get("publishDate"):
        meta.append(f"published {str(micro['publishDate'])[:10]}")
    if str(d.get("viewCount") or "").isdigit():
        meta.append(f"{int(d['viewCount']):,} views")
    if meta:
        out += [" · ".join(meta), ""]
    desc = str(d.get("shortDescription") or _text(micro.get("description"))).strip()
    if desc:
        out += ["## Description", "", desc, ""]
    if segs and track:
        kind = "auto-generated" if track["asr"] else "captions"
        label = track["name"] or track["lang"]
        # YouTube names an auto-caption track "English (auto-generated)" already.
        heading = label if kind in label.lower() else f"{label}, {kind}"
        out += [f"## Transcript ({heading})", "", transcript(segs), ""]
    else:
        out += ["## Transcript", "", f"[No transcript: {why}]", ""]
    return "\n".join(out).strip() + "\n"


# In the watch page: the caption tracks as YouTube's player API gives the Android client, or
# {error}. Only plain strings cross back (camofox evaluate). VIDEO and CLIENT are filled in by
# Python (an 11-character id and a JSON object).
BROWSER_TRACKS = r"""(async () => {
  try {
    const page = document.documentElement.innerHTML;
    const key = (page.match(/"INNERTUBE_API_KEY":"([A-Za-z0-9_-]{20,60})"/) || [])[1] || '';
    const r = await fetch('/youtubei/v1/player?prettyPrint=false' + (key ? '&key=' + key : ''), {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({context: {client: CLIENT}, videoId: VIDEO})});
    const j = await r.json();
    const list = (((j || {}).captions || {}).playerCaptionsTracklistRenderer || {}).captionTracks || [];
    const name = n => !n ? '' : (n.simpleText || (n.runs || []).map(x => x.text).join(''));
    return {http: r.status, status: String(((j || {}).playabilityStatus || {}).status || ''),
            tracks: list.map(t => ({baseUrl: String(t.baseUrl || ''), languageCode: String(t.languageCode || ''),
                                    kind: String(t.kind || ''), name: name(t.name)}))};
  } catch (e) { return {error: String(e && e.message || e).slice(0, 160)}; }
})()"""

# In the watch page: the track at URL (same origin), cut under camofox's 1 MiB result cap.
BROWSER_TRACK = r"""(async () => {
  try {
    const r = await fetch(URL);
    const t = await r.text();
    return {http: r.status, body: t.slice(0, 900000)};
  } catch (e) { return {error: String(e && e.message || e).slice(0, 160)}; }
})()"""


def browser_tracks_js(vid: str) -> str:
    if not VIDEO_ID.match(vid):
        raise ValueError("not a video id")
    return BROWSER_TRACKS.replace("CLIENT", json.dumps(ANDROID_CLIENT)).replace("VIDEO", json.dumps(vid))


def browser_track_js(url: str) -> str:
    if not track_url(url):
        raise ValueError("not a timedtext URL")
    return BROWSER_TRACK.replace("URL", json.dumps(track_url(url)))
