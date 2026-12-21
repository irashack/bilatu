"""Search-result identity, publication dates, and ranking preferences."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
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
MERGE_CANDIDATES_PER_BACKEND = 100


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


def combine_results(lists: list[list[dict]], *, rank_fusion: bool = False) -> list[dict]:
    """Interleave results or fuse backend ranks. Count a URL at most once per backend."""
    rows_by_url = {}
    scores = {}
    seen_by_backend = [set() for _ in lists]
    for rank in range(max(map(len, lists), default=0)):
        for rows, seen in zip(lists, seen_by_backend):
            if rank >= len(rows):
                continue
            row = rows[rank]
            key = url_key(row["url"])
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
            if rank_fusion and key not in seen:
                scores[key] = scores.get(key, 0.0) + 1 / (21 + rank)
                seen.add(key)
    if rank_fusion:
        return [rows_by_url[key] for key in sorted(rows_by_url, key=scores.__getitem__, reverse=True)]
    return list(rows_by_url.values())


def _date_bound(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if _DATE.fullmatch(value) and (day := _published_day(value)):
        return day
    raise ValueError(f"{field} must be a valid YYYY-MM-DD date")


@dataclass(frozen=True)
class SearchOptions:
    date_from: str | None
    date_to: str | None
    include_undated: bool
    prefer_domains: tuple[str, ...]
    prefer_official: bool

    @classmethod
    def parse(cls, date_from: str | None, date_to: str | None, include_undated: bool,
              prefer_domains: list[str] | None, prefer_official: bool) -> SearchOptions:
        start = _date_bound(date_from, "date_from")
        end = _date_bound(date_to, "date_to")
        if start and end and start > end:
            raise ValueError("date_from must be on or before date_to")
        domains = tuple(sorted({domain.strip().lower().rstrip(".") for domain in prefer_domains or ()}))
        if any(not _HOSTNAME.fullmatch(domain) for domain in domains):
            raise ValueError("prefer_domains must contain hostnames such as docs.python.org")
        return cls(start, end, include_undated, domains, prefer_official)

    @property
    def date_filtered(self) -> bool:
        return self.date_from is not None or self.date_to is not None

    def filter_rows(self, rows: list[dict]) -> list[dict]:
        if not self.date_filtered:
            return rows
        start = self.date_from or date.min.isoformat()
        end = self.date_to or date.max.isoformat()
        return [row for row in rows
                if (start <= day <= end if (day := row.get("published_at")) else self.include_undated)]

    def rank(self, rows: list[dict]) -> list[dict]:
        if not (self.prefer_domains or self.prefer_official):
            return rows

        def priority(row: dict) -> int:
            try:
                host = (urlsplit(row["url"]).hostname or "").rstrip(".")
            except ValueError:
                return 0
            if any(host == domain or host.endswith("." + domain) for domain in self.prefer_domains):
                return 2
            if self.prefer_official and (host in _OFFICIAL_HOSTS or host.endswith(".gov")):
                return 1
            return 0

        return sorted(rows, key=priority, reverse=True)
