"""YouTube videos: the title, channel, length, full description and the transcript.

A plain fetch of a watch page reads the meta description only (174 characters for a music
video). The page's HTML carries the player response (ytInitialPlayerResponse): the
full description and the caption tracks, each with a timedtext URL. Bilatu fetches the watch page
through the lanes, then the chosen track. When YouTube answers that track empty (its web tracks
can ask for a proof-of-origin token), try the next lane. In camofox-browser, ask the player
API as an Android client, then try the watch page's own transcript panel.

The idea of a transcript view for YouTube comes from donsetch (github.com/dondai44423/donsetch,
AGPL-3.0-only); this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import html
import json
import math
import re
from urllib.parse import parse_qs, urlsplit

from .markup import TAG, elements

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
    runs = node.get("runs")
    return "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict)) if isinstance(runs, list) else ""


def _track_list(player: dict):
    captions = player.get("captions")
    renderer = captions.get("playerCaptionsTracklistRenderer") if isinstance(captions, dict) else None
    return renderer.get("captionTracks") if isinstance(renderer, dict) else None


def uncaptioned(player: dict) -> bool:
    status = player.get("playabilityStatus")
    return (isinstance(status, dict) and status.get("status") == "OK"
            and (player.get("captions") in (None, {}) or _track_list(player) == []))


def tracks(player: dict) -> list[dict]:
    """Caption tracks: {url, lang, name, asr}."""
    found = _track_list(player)
    if not isinstance(found, list):
        return []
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
    try:
        parts = urlsplit(url if not url.startswith("/") else "https://www.youtube.com" + url)
    except ValueError:
        return ""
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
        if not isinstance(data.get("events"), list):
            return []
        for ev in data["events"]:
            if not isinstance(ev, dict) or not isinstance(ev.get("segs"), list):
                continue
            words = "".join(s["utf8"] for s in ev["segs"]
                            if isinstance(s, dict) and isinstance(s.get("utf8"), str))
            words = " ".join(words.split())
            if words:
                try:
                    start = float(ev.get("tStartMs")) / 1000
                except (TypeError, ValueError, OverflowError):
                    return []
                if not math.isfinite(start) or start < 0:
                    return []
                out.append((start, words))
        return out
    if not re.match(r"(?:<\?xml[^>]*>\s*)?<(?:transcript|timedtext)\b", body):
        return []
    for tag, attrs, inner in elements(body, "text", "p"):
        start = re.search(r'\b(?:start|t)="([\d.]+)"', attrs)
        if not start:
            continue
        try:
            seconds = float(start.group(1))
        except ValueError:
            return []
        if not math.isfinite(seconds):
            return []
        if tag == "p":
            seconds /= 1000
        words = " ".join(html.unescape(TAG.sub("", inner)).split())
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
    if (location.origin !== 'https://www.youtube.com') return {};
    const page = document.documentElement.innerHTML;
    const key = (page.match(/"INNERTUBE_API_KEY":"([A-Za-z0-9_-]{20,60})"/) || [])[1] || '';
    const r = await fetch('/youtubei/v1/player?prettyPrint=false' + (key ? '&key=' + key : ''), {
      method: 'POST', credentials: 'omit', signal: AbortSignal.timeout(8000), headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({context: {client: CLIENT}, videoId: VIDEO})});
    if (!r.ok || !r.headers.get('content-type')?.includes('application/json')) return {http: r.status};
    const j = await r.json();
    const d = j.videoDetails;
    if (d && d.videoId !== VIDEO) return {};
    const list = (((j || {}).captions || {}).playerCaptionsTracklistRenderer || {}).captionTracks || [];
    const name = n => !n ? '' : (n.simpleText || (n.runs || []).map(x => x.text).join(''));
    return {details: d && {videoId:d.videoId, title:d.title, author:d.author,
                            shortDescription:d.shortDescription, lengthSeconds:d.lengthSeconds},
            http: r.status, status: String(((j || {}).playabilityStatus || {}).status || ''),
            tracks: list.map(t => ({baseUrl: String(t.baseUrl || ''), languageCode: String(t.languageCode || ''),
                                    kind: String(t.kind || ''), name: name(t.name)}))};
  } catch (e) { return {error: String(e && e.message || e).slice(0, 160)}; }
})()"""

# In the watch page: the track at URL (same origin), cut under camofox's 1 MiB result cap.
BROWSER_TRACK = r"""(async () => {
  try {
    const r = await fetch(URL, {credentials: 'omit', signal: AbortSignal.timeout(8000)});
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


# Let YouTube populate its own transcript panel. Only click the description
# controls on the requested watch page. Read both generations of segment UI.
PANEL = r"""(async () => {
  const onVideo = () => location.origin === 'https://www.youtube.com' && location.pathname === '/watch'
      && new URL(location.href).searchParams.get('v') === VIDEO;
  if (!onVideo()) return {};
  const sleep = () => new Promise(resolve => setTimeout(resolve, 250));
  const query = selector => document.querySelector(selector);
  query('ytd-watch-metadata #description-inline-expander #expand')?.click();
  let clicked = false, previous = 0;
  for (let i = 0; i < 40; ++i) {
    if (!onVideo()) return {};
    const rows = document.querySelectorAll('ytd-transcript-segment-renderer, transcript-segment-view-model');
    if (rows.length && previous === rows.length) {
      const cues = Array.from(rows, row => [
        row.querySelector('.segment-timestamp, .ytwTranscriptSegmentViewModelTimestamp')?.textContent.trim(),
        row.querySelector('.segment-text, span[role="text"]')?.textContent.trim()
      ]);
      const player = query('#movie_player')?.getPlayerResponse?.();
      const tracks = player?.captions?.playerCaptionsTracklistRenderer?.captionTracks;
      const automatic = !!tracks?.length && tracks.every(t => t.kind === 'asr');
      const details = player?.videoDetails
        || {videoId: VIDEO, title: query('ytd-watch-metadata h1')?.textContent,
            shortDescription: query('#description-inline-expander')?.textContent};
      const name = query('ytd-transcript-renderer #footer button, ytd-transcript-renderer #menu button')?.textContent;
      return {cues, automatic, name: name?.trim(), details: details && {videoId: details.videoId,
        title: details.title, author: details.author, shortDescription: details.shortDescription,
        lengthSeconds: details.lengthSeconds}};
    }
    previous = rows.length;
    if (!clicked && !rows.length) {
      const button = query('ytd-video-description-transcript-section-renderer button, '
                           + 'ytd-watch-metadata button[aria-label="Show transcript"]');
      if (button) { button.click(); clicked = true; }
    }
    await sleep();
  }
  return {};
})()"""


def panel_js(vid: str) -> str:
    if not VIDEO_ID.fullmatch(vid):
        raise ValueError("not a video id")
    return PANEL.replace("VIDEO", json.dumps(vid))


def details(result: dict, vid: str) -> dict:
    data = result.get("details")
    return data if isinstance(data, dict) and data.get("videoId") == vid else {}


def panel_result(result, vid: str):
    failure = None, [], "the browser could not read the caption track or transcript panel"
    if not isinstance(result, dict) or not isinstance(result.get("cues"), list):
        return failure
    out = []
    if result.get("details") and not details(result, vid):
        return failure
    for row in result["cues"]:
        if not isinstance(row, list) or len(row) != 2 or not all(isinstance(s, str) for s in row):
            return failure
        stamp, words = row
        if not re.fullmatch(r"[0-9]{1,4}(?::[0-5][0-9]){1,2}", stamp):
            return failure
        seconds = 0
        for part in stamp.split(":"):
            seconds = seconds * 60 + int(part)
        if words.strip():
            out.append((seconds, " ".join(words.split())))
    if not out:
        return failure
    name = str(result.get("name") or "")[:80]
    automatic = result.get("automatic") is True or "auto-generated" in name.lower()
    return {"name": name, "lang": "YouTube", "asr": automatic, "details": details(result, vid)}, out, ""
