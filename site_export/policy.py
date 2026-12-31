"""URL scope, robots rules, and supported response types."""

import math
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx

USER_AGENT = "SiteExport"
LEGACY_ROBOTS_AGENT = "sitecapsule"
MEDIA_SUFFIXES = {
    ".aac", ".avi", ".flac", ".m3u", ".m3u8", ".m4a", ".m4s", ".m4v", ".mkv",
    ".mov", ".mp3", ".mp4", ".mpd", ".mpeg", ".oga", ".ogg", ".ogv", ".opus",
    ".wav", ".webm", ".wma",
}
OTHER_MIME_TYPES = {
    "application/xhtml+xml", "application/javascript", "application/x-javascript",
    "application/ecmascript", "application/json", "application/ld+json",
    "application/xml", "application/rss+xml", "application/atom+xml",
    "application/wasm", "application/pdf", "application/x-font-woff",
    "application/font-woff", "application/font-sfnt", "application/vnd.ms-fontobject",
}
REDIRECT_CODES = {301, 302, 303, 307, 308}
PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
INLINE_MEDIA = re.compile(rb"data:[\t ]*(?:audio|video)/", re.I)


def normalize_url(value: str, base: str = "", *, keep_fragment: bool = False) -> str:
    try:
        candidate = urljoin(base, value.strip())
        if "\\" in candidate or any(ord(char) < 32 for char in candidate):
            raise ValueError("invalid characters in URL")
        parts = urlsplit(candidate)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            raise ValueError("expected an HTTP(S) URL without credentials")
        normalized = httpx.URL(candidate)
        if not urlsplit(str(normalized)).path:
            normalized = normalized.copy_with(path="/")
        if not keep_fragment:
            normalized = normalized.copy_with(fragment=None)
        return str(normalized)
    except (httpx.InvalidURL, ValueError, UnicodeError) as error:
        raise ValueError(f"invalid HTTP(S) URL: {value!r}") from error


def origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def crawl_url(value: str, base: str = "") -> str:
    url = normalize_url(value, base, keep_fragment=True)
    fragment = urlsplit(url).fragment
    return url if fragment.startswith(("/", "!/")) else normalize_url(url)


def media_url(url: str) -> bool:
    tail = unquote(urlsplit(url).path).lower().rsplit("/", 1)[-1]
    suffix = "." + tail.rsplit(".", 1)[-1]
    return suffix in MEDIA_SUFFIXES


def mime_type(header: str) -> str:
    return header.partition(";")[0].strip().lower()


def allowed_mime(value: str) -> bool:
    if value in {"text/event-stream", "text/vtt", "image/vnd.apple.mpegurl"}:
        return False
    return value.startswith(("text/", "image/", "font/")) or value in OTHER_MIME_TYPES


def has_embedded_media(body: bytes, content_type: str) -> bool:
    if any(body.startswith(prefix) for prefix in (b"ID3", b"fLaC", b"OggS", b"#EXTM3U")):
        return True
    if body.startswith(b"RIFF") and body[8:12] in {b"WAVE", b"AVI "}:
        return True
    if body[4:8] == b"ftyp" and content_type not in {"image/avif", "image/heic", "image/heif"}:
        return True
    is_text = content_type.startswith("text/") or content_type in OTHER_MIME_TYPES - {
        "application/pdf", "application/wasm", "application/x-font-woff",
        "application/font-woff", "application/font-sfnt", "application/vnd.ms-fontobject",
    } or content_type == "image/svg+xml"
    return is_text and INLINE_MEDIA.search(body) is not None


def path_matches(prefix: str, url: str) -> bool:
    path = posixpath.normpath("/" + unquote(urlsplit(url).path).lstrip("/")).replace("//", "/")
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def normalize_octets(value: str) -> str:
    def normalize_escape(match: re.Match) -> str:
        byte = chr(int(match[1], 16))
        return byte if byte in UNRESERVED else match[0].upper()

    value = quote(value, safe="/?%!*'();:@&=+$,#[]~")
    return PERCENT_ESCAPE.sub(normalize_escape, value)


@dataclass(frozen=True)
class Rule:
    pieces: tuple[str, ...]
    anchored: bool
    weight: int
    allow: bool

    @classmethod
    def create(cls, value: str, allow: bool) -> "Rule":
        normalized = normalize_octets(value)
        anchored = normalized.endswith("$")
        if anchored:
            normalized = normalized[:-1]
        return cls(tuple(normalized.split("*")), anchored,
                   len(normalized.replace("*", "")), allow)

    def matches(self, path: str) -> bool:
        first, *rest = self.pieces
        if not path.startswith(first):
            return False
        if not rest:
            return not self.anchored or path == first
        start = len(first)
        end = len(path)
        if self.anchored:
            tail = rest.pop()
            if not path.endswith(tail):
                return False
            end -= len(tail)
        for piece in rest:
            match = path.find(piece, start, end)
            if match == -1:
                return False
            start = match + len(piece)
        return start <= end


@dataclass(frozen=True)
class Robots:
    rules: tuple[Rule, ...] = ()
    sitemaps: tuple[str, ...] = ()
    delay: float = 0
    unavailable: bool = False

    def allows(self, url: str) -> bool:
        if self.unavailable:
            return False
        parts = urlsplit(url)
        path = normalize_octets((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        best = max(
            (rule for rule in self.rules if rule.matches(path)),
            key=lambda rule: (rule.weight, rule.allow),
            default=None,
        )
        return best is None or best.allow

    @classmethod
    def parse(cls, body: bytes, agent: str = USER_AGENT) -> "Robots":
        groups: list[tuple[list[str], list[Rule], list[float]]] = []
        sitemaps = []
        agents: list[str] = []
        rules: list[Rule] = []
        delays: list[float] = []
        started_rules = False
        for line in body.decode("utf-8-sig", errors="replace").splitlines():
            key, _, value = line.partition("#")[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "sitemap" and value:
                sitemaps.append(value)
            if key == "user-agent" and value:
                if started_rules:
                    groups.append((agents, rules, delays))
                    agents, rules, delays = [], [], []
                    started_rules = False
                agents.append(value.casefold())
            if agents and key in {"allow", "disallow", "crawl-delay"}:
                started_rules = True
                if value.startswith("/") and key != "crawl-delay":
                    rules.append(Rule.create(value, allow=key == "allow"))
                elif key == "crawl-delay":
                    try:
                        seconds = float(value)
                    except ValueError:
                        continue
                    if math.isfinite(seconds) and seconds >= 0:
                        delays.append(seconds)
        if agents:
            groups.append((agents, rules, delays))
        selected = [group for group in groups if agent.casefold() in group[0]]
        selected = selected or [group for group in groups if LEGACY_ROBOTS_AGENT in group[0]]
        selected = selected or [group for group in groups if "*" in group[0]]
        return cls(
            tuple(rule for _, group_rules, _ in selected for rule in group_rules),
            tuple(sitemaps),
            max((delay for _, _, group_delays in selected for delay in group_delays), default=0),
        )
