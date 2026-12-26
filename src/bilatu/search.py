"""Search-result identity, publication dates, and ranking preferences."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_TRACKING = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "utm_source_platform", "utm_creative_format", "utm_marketing_tactic",
    "gclid", "dclid", "fbclid", "msclkid", "mc_cid", "mc_eid",
})
_OFFICIAL_HOSTS = frozenset({
    "developer.apple.com", "developer.chrome.com", "developer.mozilla.org", "docs.aws.amazon.com",
    "docs.docker.com", "docs.github.com", "docs.python.org", "docs.rust-lang.org", "go.dev",
    "kubernetes.io", "learn.microsoft.com", "nodejs.org", "react.dev", "sqlite.org",
    "w3.org", "ietf.org", "rfc-editor.org",
})
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# A bound counted back from today: 7d, 2w, 3mo, 1y.
_AGO = re.compile(r"([0-9]{1,3})(d|w|mo|y)")
_AGO_DAYS = {"d": 1, "w": 7, "mo": 30, "y": 365}
MERGE_CANDIDATES_PER_BACKEND = 100
MAX_DOMAINS = 20
# With more names than this, a `site:` clause is longer than engines accept: only the filter applies.
SITE_CLAUSE_DOMAINS = 4
# What a row's day rests on when no backend sent a publication field (`date_source`).
FROM_SNIPPET, FROM_URL, FROM_RANGE = "snippet", "url", "engine_range"
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
# An engine prints the page's date before the snippet and sets it off with an ellipsis or a middle
# dot. A date followed by anything else is the page's own text and says nothing about publication.
_SNIPPET_DATE = re.compile(
    r"\s*(?:" + _MONTH + r"\s+(?P<day>[0-9]{1,2}),?\s+(?P<year>[0-9]{4})|"
    r"(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})|"
    r"(?P<ago>[0-9]{1,3})\s+(?P<unit>minute|hour|day)s?\s+ago)\s*(?:\.\.\.|\u2026|\u00b7)", re.I)
_URL_DATE = re.compile(r"/(20[0-9]{2})/([0-9]{1,2})/([0-9]{1,2})(?:/|$)")


def _url_parts(url: str):
    parts = urlsplit(url)
    query = "&".join(pair for pair in parts.query.split("&")
                     if unquote_plus(pair.partition("=")[0]).lower() not in _TRACKING)
    return parts, query


def url_key(url: str) -> tuple | str:
    """Ignore common analytics parameters and origin spelling without merging distinct resources."""
    try:
        parts, query = _url_parts(url)
        port = parts.port
    except ValueError:
        return url
    default_port = {"http": 80, "https": 443}.get(parts.scheme)
    # Authentication, subdomains, path case and trailing slash, nontracking query order/values,
    # and fragments (including hash routes) can identify different resources.
    return (parts.scheme, parts.hostname, None if port == default_port else port,
            parts.username, parts.password, parts.path or "/", query, parts.fragment)


def _clean_url(url: str) -> str:
    try:
        parts, query = _url_parts(url)
    except ValueError:
        return url
    return urlunsplit(parts._replace(query=query)) if query != parts.query else url


def _published_day(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            return None
    if not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ]", value):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(timezone.utc)
        return timestamp.date().isoformat()
    except (ValueError, OverflowError):
        return None


def publication_fields(row: dict) -> dict:
    """Read only explicit publication fields. Preserve conflicts when combining duplicate rows."""
    days = {day for field in ("published_at", "publishedAt", "publishedDate", "published_date")
            if (day := _published_day(row.get(field))) is not None}
    if not days:
        return {}
    return {"published_at": days.pop() if len(days) == 1 else None}


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _snippet_day(snippet: str) -> date | None:
    m = _SNIPPET_DATE.match(snippet)
    if not m:
        return None
    try:
        if m["ago"]:
            return (datetime.now(timezone.utc) - timedelta(**{m["unit"].lower() + "s": int(m["ago"])})).date()
        if m["iso"]:
            return date.fromisoformat(m["iso"])
        return date(int(m["year"]), _MONTHS.index(m["month"][:3].lower()) + 1, int(m["day"]))
    except ValueError:
        return None


def _url_day(url: str) -> date | None:
    try:
        m = _URL_DATE.search(urlsplit(url).path)
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def inferred_date(row: dict) -> dict:
    """The day an engine printed before the snippet, or a full date in the URL's path. A day after
    tomorrow is an event or an archive address, not a publication date."""
    today = _today()
    for day, source in ((_snippet_day(row.get("snippet") or ""), FROM_SNIPPET),
                        (_url_day(row["url"]), FROM_URL)):
        if day and day <= today + timedelta(days=1):
            return {"published_at": day.isoformat(), "date_source": source}
    return {}


def combine_results(lists: list[list[dict]], *, rank_fusion: bool = False) -> list[dict]:
    """Interleave results or fuse backend ranks. Count a URL at most once per backend."""
    rows_by_url = {}
    scores = {}
    inferred = {}
    seen_by_backend = [set() for _ in lists]
    for rank in range(max(map(len, lists), default=0)):
        for rows, seen in zip(lists, seen_by_backend):
            if rank >= len(rows):
                continue
            row = rows[rank]
            key = url_key(row["url"])
            found = inferred_date(row)
            if row.get("date_source") in (FROM_SNIPPET, FROM_URL):
                # Combined once already (the lane search's rows are): still no publication field.
                found = {name: row[name] for name in ("published_at", "date_source")}
                row = {name: value for name, value in row.items() if name not in found}
            # The duplicate that carries a date need not be the one whose snippet is kept.
            if key not in inferred or inferred[key].get("date_source") != FROM_SNIPPET:
                inferred[key] = found or inferred.get(key, {})
            if key not in rows_by_url:
                rows_by_url[key] = dict(row, url=_clean_url(row["url"]), engines=list(dict.fromkeys(row["engines"])))
            else:
                kept = rows_by_url[key]
                kept["engines"] = list(dict.fromkeys(kept["engines"] + row["engines"]))
                for field in ("title", "snippet"):
                    kept[field] = kept[field] or row[field]
                if "published_at" in row:
                    kept.setdefault("published_at", row["published_at"])
                    if kept["published_at"] != row["published_at"]:
                        kept["published_at"] = None
                if "date_source" in row:
                    kept.setdefault("date_source", row["date_source"])
            if rank_fusion and key not in seen:
                scores[key] = scores.get(key, 0.0) + 1 / (21 + rank)
                seen.add(key)
    for key, row in rows_by_url.items():
        # A publication field wins, also when two of them conflict (None).
        if "published_at" in row:
            row.pop("date_source", None)
        else:
            row.update(inferred[key])
    if rank_fusion:
        return [rows_by_url[key] for key in sorted(rows_by_url, key=scores.__getitem__, reverse=True)]
    return list(rows_by_url.values())


def _host(url: str) -> str:
    """The host a browser opens for `url` (it reads a backslash as a slash), or ""."""
    try:
        return (urlsplit(url.strip().replace("\\", "/")).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def host_matches(url: str, domains) -> bool:
    """Whether `url` is on one of `domains` or a subdomain: bare names, `*.name` or URLs."""
    host = _host(url)
    for domain in domains:
        name = _host(domain if "//" in domain else "//" + domain).removeprefix("*.")
        if name and host and (host == name or host.endswith("." + name)):
            return True
    return False


def _hostnames(domains: list[str] | None, field: str) -> tuple[str, ...]:
    names = tuple(sorted({domain.strip().lower().rstrip(".") for domain in domains or ()}))
    if any(not _HOSTNAME.fullmatch(name) for name in names):
        raise ValueError(f"{field} must contain hostnames such as docs.python.org")
    if len(names) > MAX_DOMAINS:
        raise ValueError(f"{field} takes at most {MAX_DOMAINS} hostnames")
    return names


def _date_bound(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if _DATE.fullmatch(value) and (day := _published_day(value)):
        return day
    if m := _AGO.fullmatch(value.strip().lower()):
        return (_today() - timedelta(days=int(m[1]) * _AGO_DAYS[m[2]])).isoformat()
    raise ValueError(f"{field} must be a valid YYYY-MM-DD date, or a time ago such as 7d, 2w, 3mo or 1y")


@dataclass(frozen=True)
class SearchOptions:
    date_from: str | None
    date_to: str | None
    include_undated: bool
    prefer_domains: tuple[str, ...]
    prefer_official: bool
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()

    @classmethod
    def parse(cls, date_from: str | None, date_to: str | None, include_undated: bool,
              prefer_domains: list[str] | None, prefer_official: bool,
              include_domains: list[str] | None = None,
              exclude_domains: list[str] | None = None) -> SearchOptions:
        start = _date_bound(date_from, "date_from")
        end = _date_bound(date_to, "date_to")
        if start and end and start > end:
            raise ValueError("date_from must be on or before date_to")
        return cls(start, end, include_undated, _hostnames(prefer_domains, "prefer_domains"), prefer_official,
                   _hostnames(include_domains, "include_domains"), _hostnames(exclude_domains, "exclude_domains"))

    @property
    def date_filtered(self) -> bool:
        return self.date_from is not None or self.date_to is not None

    @property
    def filtered(self) -> bool:
        """Whether a backend's results may be left out, so that a later backend should add to them."""
        return self.date_filtered or bool(self.include_domains or self.exclude_domains)

    def engine_query(self, query: str) -> str:
        """The query the engines get: limited to `include_domains` with their `site:` operator."""
        if not 0 < len(self.include_domains) <= SITE_CLAUSE_DOMAINS:
            return query
        sites = " OR ".join(f"site:{domain}" for domain in self.include_domains)
        return f"{query} ({sites})" if len(self.include_domains) > 1 else f"{query} {sites}"

    @property
    def date_range(self) -> tuple[str, str] | None:
        """Both ends of the asked range, for engines that need them."""
        if not self.date_filtered:
            return None
        end = self.date_to or max(_today().isoformat(), self.date_from or "")
        return self.date_from or min("1990-01-01", end), end

    def filter_rows(self, rows: list[dict]) -> list[dict]:
        if self.include_domains:
            rows = [row for row in rows if host_matches(row["url"], self.include_domains)]
        if self.exclude_domains:
            rows = [row for row in rows if not host_matches(row["url"], self.exclude_domains)]
        if not self.date_filtered:
            return rows
        start = self.date_from or date.min.isoformat()
        end = self.date_to or date.max.isoformat()
        return [row for row in rows
                if (start <= day <= end if (day := row.get("published_at"))
                    else self.include_undated or row.get("date_source") == FROM_RANGE)]

    def rank(self, rows: list[dict]) -> list[dict]:
        if not (self.prefer_domains or self.prefer_official):
            return rows

        def priority(row: dict) -> int:
            if host_matches(row["url"], self.prefer_domains):
                return 2
            try:
                host = (urlsplit(row["url"]).hostname or "").rstrip(".")
            except ValueError:
                return 0
            if self.prefer_official and (host in _OFFICIAL_HOSTS or host.endswith(".gov")):
                return 1
            return 0

        return sorted(rows, key=priority, reverse=True)
