"""Business logic: fetch releases from Prowlarr, match them against the
Sonarr/Radarr libraries, filter/group them, and grab a selected release."""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from clients import ArrClient, ArrError, QBittorrent
from parser import LANG_CHOICES, LANG_FILTER_GROUPS, LEGACY_LANGS, ParsedTitle, norm, parse_release
from torrent9 import Details, Row, Torrent9, magnet_hash
from worldtorrent import WorldTorrent

log = logging.getLogger("torrent9_browser")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
OPTIONS_FILE = DATA_DIR / "options.json"
MAPPINGS_FILE = DATA_DIR / "mappings.json"
POSTER_DIR = DATA_DIR / "posters"

DEFAULT_OPTIONS: dict[str, Any] = {
    "torrent9_url": "", "worldtorrent_direct": True, "worldtorrent_url": "", "prowlarr_url": "", "prowlarr_api_key": "", "prowlarr_indexer": "Torrent9",
    "sonarr_url": "", "sonarr_api_key": "", "sonarr_quality_profile": "", "sonarr_root_folder": "",
    "qbittorrent_url": "", "qbittorrent_username": "", "qbittorrent_password": "",
    "omdb_api_key": "", "tmdb_api_key": "", "extra_indexers": [],
    "radarr_url": "", "radarr_api_key": "", "radarr_quality_profile": "", "radarr_root_folder": "",
    "default_languages": [], "hide_downloaded": True,
    "hide_cam": True, "group_by_title": True, "cache_minutes": 5,
}


def load_options() -> dict[str, Any]:
    opts = dict(DEFAULT_OPTIONS)
    if OPTIONS_FILE.exists():
        try:
            opts.update(json.loads(OPTIONS_FILE.read_text()))
        except (OSError, ValueError) as exc:
            log.error("Cannot read %s: %s", OPTIONS_FILE, exc)
    for key in DEFAULT_OPTIONS:  # env overrides, handy for local development
        env = os.environ.get(key.upper())
        if env is not None:
            opts[key] = env.split(",") if isinstance(DEFAULT_OPTIONS[key], list) else env
    return opts


class TTLCache:
    def __init__(self, ttl: float):
        self.ttl = ttl
        self._data: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any) -> Any:
        hit = self._data.get(key)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        return None

    def age(self, key: Any) -> float | None:
        hit = self._data.get(key)
        return time.monotonic() - hit[0] if hit else None

    def set(self, key: Any, value: Any) -> None:
        self._data[key] = (time.monotonic(), value)

    def clear(self) -> None:
        self._data.clear()


# --- models -----------------------------------------------------------------

@dataclass
class Source:
    name: str
    info_url: str | None
    seeders: int | None
    is_t9: bool = False
    site: str | None = None  # name of the site scraped directly (Torrent9, World-torrent)


@dataclass
class Release:
    id: str
    parsed: ParsedTitle
    kind: str  # "series" | "movie"
    size: int
    seeders: int | None
    leechers: int | None
    published: datetime | None
    download_url: str | None
    magnet_url: str | None
    info_url: str | None
    indexer: str
    poster: str | None = None
    sources: list[Source] = field(default_factory=list)
    push_title: str | None = None  # set by grab(), reused by force()
    push_app: str | None = None
    # filled by annotate()
    match: dict | None = None
    match_id: int | None = None
    present: bool = False
    state: str = ""  # "" | "downloaded" | "downloading" | "sent"
    progress: float | None = None

    @property
    def state_label(self) -> str:
        if self.state == "downloaded":
            return "Already downloaded"
        if self.state == "downloading":
            pct = f" ({self.progress:.0%})" if self.progress is not None else ""
            return f"Downloading{pct}"
        if self.state == "sent":
            return "Sent to the download client"
        return ""

    @property
    def raw(self) -> str:
        return self.parsed.raw

    @property
    def has_t9(self) -> bool:
        return any(src.is_t9 for src in self.sources)

    @property
    def scraped(self) -> list[Source]:
        """Sources read directly from a site (detail page gives magnet, synopsis, cover)."""
        return [src for src in self.sources if src.site]

    def merge(self, other: "Release") -> None:
        """Same torrent seen on another site: keep one row, remember every source."""
        self.sources += other.sources
        self.seeders = max(self.seeders or 0, other.seeders or 0) or self.seeders
        self.leechers = max(self.leechers or 0, other.leechers or 0) or self.leechers
        self.magnet_url = self.magnet_url or other.magnet_url
        self.download_url = self.download_url or other.download_url
        self.poster = self.poster or other.poster
        if other.published and (not self.published or other.published < self.published):
            self.published = other.published

    @property
    def size_label(self) -> str:
        size = float(self.size or 0)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.1f} {unit}" if unit not in ("B", "KB") else f"{size:.0f} {unit}"
            size /= 1024
        return ""

    @property
    def age_label(self) -> str:
        return self.published.strftime("%d/%m/%Y") if self.published else ""


@dataclass
class Group:
    key: str
    kind: str
    title: str
    year: int | None
    in_library: bool
    releases: list[Release] = field(default_factory=list)
    description: str | None = None  # prefetched synopsis (None = load lazily)

    @property
    def latest(self) -> float:
        return max((r.published.timestamp() for r in self.releases if r.published), default=0)


@dataclass
class Library:
    series_by_key: dict[str, dict] = field(default_factory=dict)
    series_by_tvdb: dict[int, dict] = field(default_factory=dict)
    movies_by_key: dict[str, list[dict]] = field(default_factory=dict)
    movies_by_tmdb: dict[int, dict] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Filters:
    q: str = ""
    kind: str = "all"
    langs: list[str] = field(default_factory=list)
    pack: str = "all"
    hide_downloaded: bool = True
    hide_cam: bool = True
    group: bool = True
    month: str = ""  # "YYYY-MM" or ""
    pages: int = 1


@dataclass
class GrabResult:
    ok: bool
    headline: str
    details: list[str]
    can_force: bool = False


@dataclass
class Meta:
    rating: float | None = None
    votes: int | None = None
    source: str = "IMDb"  # "IMDb" or "TVDB" (Sonarr's own rating when no OMDb key)
    imdb_id: str | None = None
    trailer: str | None = None  # YouTube video id
    title: str = ""
    year: int | None = None
    yt_searched: bool = False
    overview: str = ""
    poster: str | None = None


@dataclass
class NeedMatch:
    kind: str
    term: str
    candidates: list[dict]
    error: str | None = None


# --- service ----------------------------------------------------------------

class Service:
    def __init__(self) -> None:
        self.options = load_options()
        ttl = max(1, int(self.options.get("cache_minutes") or 5)) * 60
        self.http = httpx.AsyncClient(follow_redirects=True)
        o = self.options
        self.prowlarr = ArrClient("Prowlarr", o["prowlarr_url"], o["prowlarr_api_key"], "v1", self.http)
        self.sonarr = ArrClient("Sonarr", o["sonarr_url"], o["sonarr_api_key"], "v3", self.http)
        self.radarr = ArrClient("Radarr", o["radarr_url"], o["radarr_api_key"], "v3", self.http)
        self.qbit = QBittorrent(o.get("qbittorrent_url") or "", o.get("qbittorrent_username") or "",
                                o.get("qbittorrent_password") or "", self.http)
        self.page_ttl = ttl
        self.month_cache = TTLCache(3600)
        self.meta_cache = TTLCache(24 * 3600)
        self.prowlarr_cache = TTLCache(ttl)
        self._extra_ids: dict[int, str] | None = None
        self.last_warnings: list[str] = []
        self.source_counts: dict[str, int] = {}
        self.source_errors: list[str] = []
        self.queue_cache = TTLCache(30)
        self.sent_ids: set[str] = set()
        self.meta_sem = asyncio.Semaphore(4)
        self.t9: Torrent9 | None = None
        self.wt: WorldTorrent | None = None
        self.library_cache = TTLCache(ttl)
        self.episode_cache = TTLCache(ttl)
        self.releases: dict[str, Release] = {}
        self.mappings = self._load_mappings()

    def default_filters(self) -> Filters:
        o = self.options
        return Filters(
            langs=sorted({LEGACY_LANGS.get(lang, lang) for lang in (o.get("default_languages") or [])}
                         & set(LANG_CHOICES)),
            hide_downloaded=bool(o.get("hide_downloaded", True)),
            hide_cam=bool(o.get("hide_cam", True)),
            group=bool(o.get("group_by_title", True)),
        )

    # mappings: release title key -> tvdbId/tmdbId chosen by the user ------

    def _load_mappings(self) -> dict[str, dict[str, int]]:
        try:
            data = json.loads(MAPPINGS_FILE.read_text())
            return {"series": data.get("series", {}), "movie": data.get("movie", {})}
        except (OSError, ValueError):
            return {"series": {}, "movie": {}}

    def _save_mapping(self, kind: str, title: str, target_id: int) -> None:
        self.mappings[kind][norm(title)] = int(target_id)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = MAPPINGS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.mappings, indent=1, ensure_ascii=False))
            tmp.replace(MAPPINGS_FILE)
        except OSError as exc:
            log.warning("Cannot save mappings: %s", exc)

    # Torrent9 site ------------------------------------------------------------

    async def _prowlarr_indexer_url(self, wanted: str) -> str:
        """Current domain of an indexer configured in Prowlarr ("" if unknown)."""
        if not self.prowlarr.configured:
            return ""
        try:
            wanted = wanted.lower()
            indexers = await self.prowlarr.get("/indexer") or []
            idx = next((i for i in indexers if i["name"].lower() == wanted), None) or \
                next((i for i in indexers if wanted in i["name"].lower()), None)
            if idx:
                fields = {f.get("name"): f.get("value") for f in idx.get("fields") or []}
                return fields.get("baseUrl") or next(iter(idx.get("indexerUrls") or []), "") or ""
        except ArrError as exc:
            log.warning("Cannot read the %s URL from Prowlarr: %s", wanted, exc)
        return ""

    async def site(self) -> Torrent9:
        if self.t9 is not None:
            return self.t9
        base = (self.options.get("torrent9_url") or "").strip() or \
            await self._prowlarr_indexer_url(self.options.get("prowlarr_indexer") or "Torrent9")
        base = base or "https://www7.torrent9.to/"
        log.info("Using Torrent9 at %s", base)
        self.t9 = Torrent9(self.http, base, self.page_ttl)
        return self.t9

    @property
    def wt_enabled(self) -> bool:
        return bool(self.options.get("worldtorrent_direct", True))

    async def wt_site(self) -> WorldTorrent | None:
        if not self.wt_enabled:
            return None
        if self.wt is not None:
            return self.wt
        base = (self.options.get("worldtorrent_url") or "").strip() or \
            await self._prowlarr_indexer_url("World-torrent")
        base = base or "https://www.darkfox8.cc/"
        log.info("Using World-torrent at %s", base)
        self.wt = WorldTorrent(self.http, base, self.page_ttl)
        return self.wt

    async def sites(self) -> list[Torrent9]:
        wt = await self.wt_site()
        return [await self.site()] + ([wt] if wt else [])

    def site_for(self, src: Source) -> Torrent9 | None:
        return {"Torrent9": self.t9, "World-torrent": self.wt}.get(src.site or "")

    async def _site_rows(self, site: Torrent9, f: Filters, kinds: list[str], pages: int,
                         refresh: bool) -> tuple[list[Row], bool]:
        rows: list[Row] = []
        more = False
        if f.q.strip():
            last = 1
            for p in range(1, pages + 1):
                r, last = await site.search_page(f.q, p, refresh and p == 1)
                rows += r
                if p >= last:
                    break
            more = pages < last
        elif f.month:
            y, m = (int(x) for x in f.month.split("-"))
            start = datetime(y, m, 1, tzinfo=timezone.utc)
            end = datetime(y, m, calendar.monthrange(y, m)[1], 23, 59, 59, tzinfo=timezone.utc)
            for r, mo in await asyncio.gather(*(self._month_rows(site, k, start, end, pages, refresh) for k in kinds)):
                rows += r
                more = more or mo
        else:
            for r, mo in await asyncio.gather(*(self._latest_rows(site, k, pages, refresh) for k in kinds)):
                rows += r
                more = more or mo
        return rows, more

    @staticmethod
    def _stale_warning(site: Torrent9, rows: list[Row]) -> str | None:
        newest = max((r.date for r in rows if r.date), default=None)
        if newest is None:
            return None
        days = (datetime.now(timezone.utc) - newest).days
        if days < 3:
            return None
        return (f"{site.name} ({urlparse(site.base).netloc}) has published nothing since {newest:%d/%m/%Y} "
                f"({days} days): the site may have moved to a new domain.")

    async def fetch_releases(self, f: Filters, refresh: bool = False) -> tuple[list[Release], bool]:
        """Rows for the current filters, plus whether more pages are available."""
        kinds = [k for k in ("movie", "series") if f.kind in ("all", k)]
        pages = max(1, min(f.pages, 30))
        sites = await self.sites()
        results = await asyncio.gather(*(self._site_rows(s, f, kinds, pages, refresh) for s in sites),
                                       return_exceptions=True)
        found: list[Release] = []
        warnings: list[str] = []
        more = False
        errors: list[ArrError] = []
        for site, res in zip(sites, results):
            if isinstance(res, ArrError):
                errors.append(res)
                warnings.append(str(res))
                continue
            if isinstance(res, BaseException):
                raise res
            rows, site_more = res
            more = more or site_more
            if not f.q.strip() and not f.month and (w := self._stale_warning(site, rows)):
                warnings.append(w)
            for row in rows:
                rel = self._to_release(row, site)
                if rel and rel.kind in kinds:
                    found.append(rel)
        if len(errors) == len(sites):
            raise errors[0]
        if self.extra_indexers_configured:
            try:
                extra = await self._prowlarr_releases(f.q.strip(), refresh)
                warnings += [f"Prowlarr search failed on {e}" for e in self.source_errors]
            except ArrError as exc:
                extra = []
                warnings.append(str(exc))
            if f.month:
                y, m = (int(x) for x in f.month.split("-"))
                extra = [r for r in extra if r.published and (r.published.year, r.published.month) == (y, m)]
            found += [r for r in extra if r.kind in kinds]
        out = self._dedupe(found)
        out.sort(key=lambda r: r.published or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        for rel in out:
            self.releases[rel.id] = rel
        if len(self.releases) > 5000:  # keep memory bounded
            for old in list(self.releases)[:2000]:
                self.releases.pop(old, None)
        self.last_warnings = warnings
        return out, more

    @staticmethod
    def _dedupe(releases: list[Release]) -> list[Release]:
        """Group identical torrents found on several sites: same release name
        (punctuation and "(Titre français)" notes ignored) and a size within 3%."""
        buckets: dict[str, list[Release]] = {}
        out: list[Release] = []
        for rel in releases:
            key = re.sub(r"[\W_]+", "", re.sub(r"\([^)]*\)|\[[^\]]*\]", "", rel.raw)).lower()
            same = None
            for cand in buckets.get(key, []):
                if cand.id == rel.id:
                    same = cand
                    break
                a, b = cand.size or 0, rel.size or 0
                if not a or not b or abs(a - b) <= 0.03 * max(a, b):
                    same = cand
                    break
            if same is None:
                buckets.setdefault(key, []).append(rel)
                out.append(rel)
            elif same.id != rel.id:
                same.merge(rel)
        return out

    def _extra_names(self) -> list[str]:
        """Prowlarr indexers to merge (one name per entry, or several in one entry
        "a", "b" / a, b). Sites already read directly are skipped."""
        names = [n.strip(" \"'") for entry in self.options.get("extra_indexers") or [] for n in str(entry).split(",")]
        direct = ["world"] if self.wt_enabled else []
        return [n for n in names if n and not any(d in n.lower() for d in direct)]

    @property
    def extra_indexers_configured(self) -> bool:
        return bool(self._extra_names()) and self.prowlarr.configured

    async def _extra_indexer_ids(self) -> dict[int, str]:
        if self._extra_ids is not None:
            return self._extra_ids
        indexers = await self.prowlarr.get("/indexer") or []
        ids: dict[int, str] = {}
        for wanted in self._extra_names():
            w = wanted.lower()
            idx = next((i for i in indexers if i["name"].lower() == w), None) or \
                next((i for i in indexers if w in i["name"].lower()), None)
            if idx:
                ids[idx["id"]] = idx["name"]
            else:
                log.warning("Prowlarr indexer %r not found", wanted)
        if not ids:
            raise ArrError("Prowlarr: none of the extra_indexers were found "
                           f"(available: {', '.join(i['name'] for i in indexers)})")
        self._extra_ids = ids
        return ids

    async def _prowlarr_releases(self, q: str, refresh: bool) -> list[Release]:
        """Latest releases (empty query) or search results from the extra
        Prowlarr indexers. Prowlarr only returns one page per indexer."""
        key = ("prowlarr", q.lower())
        if not refresh and (hit := self.prowlarr_cache.get(key)) is not None:
            self.source_errors = []
            return hit
        ids = await self._extra_indexer_ids()
        # One call per indexer, so a failing site does not hide the others.
        # No category filter: some definitions (e.g. "cpasbien clone") only map
        # "Other". Non-video categories are dropped below instead.
        async def one(idx: int) -> list:
            params = [("query", q), ("type", "search"), ("limit", 100), ("indexerIds", idx)]
            return await self.prowlarr.get("/search", params=params, timeout=90) or []
        results = await asyncio.gather(*(one(i) for i in ids), return_exceptions=True)
        raw, errors = [], []
        for (idx, name), res in zip(ids.items(), results):
            if isinstance(res, Exception):
                msg = str(res).replace("Prowlarr: ", "")
                errors.append(f"{name}: {msg[:300]}")
                log.warning("Prowlarr search failed on %s: %s", name, msg)
            else:
                raw += res
        self.source_errors = errors
        out = []
        self.source_counts = {name: 0 for name in ids.values()}
        for item in raw:
            title = item.get("title") or ""
            if not title or item.get("protocol") not in (None, "torrent"):
                continue
            parsed = parse_release(title)
            cats = [c.get("id", 0) for c in item.get("categories") or []]
            is_tv = any(5000 <= c < 6000 for c in cats)
            is_movie = any(2000 <= c < 3000 for c in cats)
            non_video = cats and all(1000 <= c < 2000 or 3000 <= c < 5000 or 6000 <= c < 8000 for c in cats)
            looks_video = parsed.looks_like_series or parsed.resolution or parsed.source or parsed.year
            if non_video or not (is_tv or is_movie or looks_video):
                continue
            published = None
            if item.get("publishDate"):
                try:
                    published = datetime.fromisoformat(item["publishDate"].replace("Z", "+00:00"))
                    published = published if published.tzinfo else published.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
            name = item.get("indexer") or ids.get(item.get("indexerId"), "Prowlarr")
            self.source_counts[name] = self.source_counts.get(name, 0) + 1
            guid = item.get("guid") or item.get("infoUrl") or item.get("downloadUrl") or title
            out.append(Release(
                id=hashlib.sha1(guid.encode()).hexdigest()[:16], parsed=parsed,
                kind="series" if (is_tv or parsed.looks_like_series) else "movie",
                size=item.get("size") or 0, seeders=item.get("seeders"), leechers=item.get("leechers"),
                published=published, download_url=item.get("downloadUrl"), magnet_url=item.get("magnetUrl"),
                info_url=item.get("infoUrl"), indexer=name,
                sources=[Source(name, item.get("infoUrl"), item.get("seeders"))],
            ))
        log.info("Extra sources for %r: %s", q or "latest", self.source_counts)
        if not errors:
            self.prowlarr_cache.set(key, out)
        return out

    async def _latest_rows(self, t9: Torrent9, kind: str, pages: int, refresh: bool) -> tuple[list[Row], bool]:
        rows, last = await t9.category_page(kind, 1, refresh)
        rest = await asyncio.gather(*(t9.category_page(kind, p, refresh) for p in range(2, min(pages, last) + 1)))
        for r, _ in rest:
            rows = rows + r
        return rows, pages < last

    async def _month_rows(self, t9: Torrent9, kind: str, start: datetime, end: datetime,
                          pages: int, refresh: bool) -> tuple[list[Row], bool]:
        _, last = await t9.category_page(kind, 1, refresh)
        first = max(1, await self._month_start_page(t9, kind, end, last) - 1)
        rows: list[Row] = []
        page, more = first, False
        for page in range(first, min(last, first + pages) + 1):
            r, _ = await t9.category_page(kind, page)
            rows += [x for x in r if x.date and start <= x.date <= end]
            dates = [x.date for x in r if x.date]
            if dates and min(dates) < start:
                break
        else:
            more = page < last
        return rows, more

    async def _month_start_page(self, t9: Torrent9, kind: str, end: datetime, last: int) -> int:
        """Binary search (listing is newest first) for the first page reaching `end`."""
        key = (t9.name, kind, end.date())
        if (hit := self.month_cache.get(key)) is not None:
            return hit
        lo, hi = 1, max(1, last)
        while lo < hi:
            mid = (lo + hi) // 2
            try:
                rows, _ = await t9.category_page(kind, mid)
            except ArrError:  # past the last page on sites that do not tell where it is
                rows = []
            dates = [r.date for r in rows if r.date]
            if not dates or min(dates) <= end:
                hi = mid
            else:
                lo = mid + 1
        self.month_cache.set(key, lo)
        return lo

    @staticmethod
    def _to_release(row: Row, site: Torrent9) -> Release | None:
        if row.kind_hint == "other" or not row.title:
            return None
        parsed = parse_release(row.title)
        kind = "series" if (row.kind_hint == "series" or parsed.looks_like_series) else "movie"
        is_t9 = not isinstance(site, WorldTorrent)
        return Release(
            id=hashlib.sha1(row.href.encode()).hexdigest()[:16], parsed=parsed, kind=kind,
            size=row.size, seeders=row.seeders, leechers=row.leechers, published=row.date,
            download_url=None, magnet_url=None, info_url=row.href, indexer=site.name,
            poster=row.poster or site.poster_url(row.href),
            sources=[Source(site.name, row.href, row.seeders, is_t9=is_t9, site=site.name)],
        )

    # Ratings & trailers ---------------------------------------------------------

    def _meta_key(self, rel: Release) -> str:
        if rel.match_id:
            return f"{rel.kind}:id:{rel.match_id}"
        mapped = self.mappings[rel.kind].get(norm(rel.parsed.title))
        if mapped:
            return f"{rel.kind}:id:{mapped}"
        return f"{rel.kind}:{norm(rel.parsed.title)}:{rel.parsed.year or ''}"

    async def meta(self, rel: Release) -> Meta:
        key = self._meta_key(rel)
        if (hit := self.meta_cache.get(key)) is not None:
            return hit
        async with self.meta_sem:
            try:
                meta = await (self._movie_meta(rel) if rel.kind == "movie" else self._series_meta(rel))
            except (ArrError, httpx.HTTPError, ValueError, KeyError) as exc:
                log.info("No metadata for %s: %s", rel.parsed.title, exc)
                meta = Meta(title=rel.parsed.title, year=rel.parsed.year)
        self.meta_cache.set(key, meta)
        return meta

    async def _movie_meta(self, rel: Release) -> Meta:
        item = rel.match
        tmdb = rel.match_id or self.mappings["movie"].get(norm(rel.parsed.title))
        if item is None and tmdb:
            item = await self.radarr.get("/movie/lookup/tmdb", params={"tmdbId": tmdb})
        if item is None:
            term = f"{rel.parsed.title} {rel.parsed.year}" if rel.parsed.year else rel.parsed.title
            found = await self.radarr.get("/movie/lookup", params={"term": term}) or []
            if rel.parsed.year:  # prefer a result from the right year
                found = sorted(found, key=lambda m: abs((m.get("year") or 0) - rel.parsed.year))
            item = found[0] if found else {}
        imdb = (item.get("ratings") or {}).get("imdb") or {}
        meta = Meta(rating=imdb.get("value") or None, votes=imdb.get("votes") or None,
                    imdb_id=item.get("imdbId") or None, trailer=item.get("youTubeTrailerId") or None,
                    title=item.get("title") or rel.parsed.title, year=item.get("year") or rel.parsed.year)
        meta.overview, meta.poster = item.get("overview") or "", _poster_of(item)
        if not meta.rating and meta.imdb_id:
            await self._omdb_rating(meta)
        if item.get("tmdbId"):
            meta.trailer = await self._tmdb_trailer(f"/movie/{item['tmdbId']}/videos") or meta.trailer
            fr = await self._tmdb(f"/movie/{item['tmdbId']}", {"language": "fr-FR"})
            meta.overview = (fr or {}).get("overview") or meta.overview  # French synopsis when available
        return meta

    async def _series_meta(self, rel: Release) -> Meta:
        item = rel.match
        tvdb = rel.match_id or self.mappings["series"].get(norm(rel.parsed.title))
        if item is None:
            term = f"tvdb:{tvdb}" if tvdb else rel.parsed.title
            found = await self.sonarr.get("/series/lookup", params={"term": term}) or []
            item = found[0] if found else {}
        ratings = item.get("ratings") or {}
        meta = Meta(rating=ratings.get("value") or None, votes=ratings.get("votes") or None, source="TVDB",
                    imdb_id=item.get("imdbId") or None,
                    title=item.get("title") or rel.parsed.title, year=item.get("year") or None)
        meta.overview, meta.poster = item.get("overview") or "", _poster_of(item)
        if meta.imdb_id:
            await self._omdb_rating(meta)
        if self.options.get("tmdb_api_key") and item.get("tvdbId"):
            found = await self._tmdb(f"/find/{item['tvdbId']}", {"external_source": "tvdb_id"})
            tv = (found or {}).get("tv_results") or []
            if tv:
                meta.trailer = await self._tmdb_trailer(f"/tv/{tv[0]['id']}/videos")
                fr = await self._tmdb(f"/tv/{tv[0]['id']}", {"language": "fr-FR"})
                meta.overview = (fr or {}).get("overview") or meta.overview
        return meta

    async def trailer(self, rel: Release) -> tuple[Meta, str]:
        """Trailer id for the player: Radarr/TMDB first, then the first YouTube
        search result for "<title> <year> bande annonce" (no API key needed)."""
        meta = await self.meta(rel)
        query = f"{meta.title or rel.parsed.title} {meta.year or ''} bande annonce".replace("  ", " ")
        if not meta.trailer and not getattr(meta, "yt_searched", False):
            meta.yt_searched = True
            meta.trailer = await self._youtube_search(query)
        return meta, query

    async def _youtube_search(self, query: str) -> str | None:
        try:
            resp = await self.http.get(
                "https://www.youtube.com/results", params={"search_query": query, "hl": "fr"},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                         "Accept-Language": "fr-FR,fr;q=0.9"},
                cookies={"CONSENT": "YES+cb", "SOCS": "CAI"}, timeout=15, follow_redirects=True)
        except httpx.HTTPError as exc:
            log.info("YouTube search failed for %r: %s", query, exc.__class__.__name__)
            return None
        m = re.search(r'"videoRenderer":\{"videoId":"([\w-]{11})"', resp.text) or \
            re.search(r'"videoId":"([\w-]{11})"', resp.text)
        return m.group(1) if m else None

    async def _omdb_rating(self, meta: Meta) -> None:
        key = self.options.get("omdb_api_key")
        if not key or not meta.imdb_id:
            return
        resp = await self.http.get("https://www.omdbapi.com/", params={"i": meta.imdb_id, "apikey": key}, timeout=15)
        data = resp.json() if resp.status_code == 200 else {}
        try:
            meta.rating = float(data.get("imdbRating"))
            meta.votes = int(str(data.get("imdbVotes", "0")).replace(",", "") or 0)
            meta.source = "IMDb"
        except (TypeError, ValueError):
            pass

    async def _tmdb(self, path: str, params: dict) -> dict | None:
        key = self.options.get("tmdb_api_key")
        if not key:
            return None
        headers, params = {}, dict(params)
        if key.startswith("ey"):  # v4 read access token
            headers["Authorization"] = f"Bearer {key}"
        else:
            params["api_key"] = key
        resp = await self.http.get(f"https://api.themoviedb.org/3{path}", params=params, headers=headers, timeout=15)
        return resp.json() if resp.status_code == 200 else None

    async def _tmdb_trailer(self, path: str) -> str | None:
        """French trailer first ("bande-annonce VF"), then any language."""
        for lang in ("fr-FR", "en-US", None):
            data = await self._tmdb(path, {"language": lang} if lang else {})
            if data is None:
                return None
            vids = [v for v in data.get("results") or [] if v.get("site") == "YouTube"]
            vids.sort(key=lambda v: (v.get("type") != "Trailer", not v.get("official", False)))
            if vids:
                return vids[0]["key"]
        return None

    async def prefetch_descriptions(self, groups: list["Group"], budget: float = 8.0) -> None:
        """Fetch synopses together with the list so the cards do not change
        height while scrolling. Whatever is not ready within `budget` seconds
        keeps loading in the background (cached) and is loaded lazily."""
        tasks = {asyncio.ensure_future(self.describe(g.releases[0])): g for g in groups if g.releases}
        if not tasks:
            return
        done, _pending = await asyncio.wait(tasks, timeout=budget)
        for task in done:
            g = tasks[task]
            if task.exception() is None:
                g.description = task.result().description or ""

    async def describe(self, rel: Release) -> Details:
        for src in rel.scraped:
            if site := self.site_for(src):
                return await site.details(src.info_url)
        # Other sources: synopsis and poster from Radarr/Sonarr metadata.
        m = await self.meta(rel)
        return Details(description=m.overview or "", poster=m.poster, magnet=None)

    async def poster(self, rel: Release) -> bytes | None:
        POSTER_DIR.mkdir(parents=True, exist_ok=True)
        path, miss = POSTER_DIR / f"{rel.id}.img", POSTER_DIR / f"{rel.id}.none"
        if path.exists():
            return path.read_bytes()
        if miss.exists() and time.time() - miss.stat().st_mtime < 86400:
            return None
        scraped = next(((src, site) for src in rel.scraped if (site := self.site_for(src))), None)
        t9 = scraped[1] if scraped else await self.site()
        candidates = [rel.poster] if rel.poster else []
        if not candidates:
            m = await self.meta(rel)
            candidates = [m.poster] if m.poster else []
        data = None
        for i in range(2 if scraped else 1):
            for url in candidates:
                if url and (data := await t9.fetch_image(url)):
                    break
            if data or i:
                break
            try:  # fall back to the image shown on the detail page
                det = await t9.details(scraped[0].info_url)
                candidates = [det.poster] if det.poster and det.poster != rel.poster else []
            except ArrError:
                break
        if not data:
            miss.touch()
            return None
        path.write_bytes(data)
        files = sorted(POSTER_DIR.glob("*.img"), key=lambda p: p.stat().st_mtime)
        for old in files[:-3000]:  # keep the cache bounded
            old.unlink(missing_ok=True)
        return data


    # Library ------------------------------------------------------------------

    async def library(self, refresh: bool = False) -> Library:
        if not refresh and (cached := self.library_cache.get("lib")) is not None:
            return cached
        lib = Library()
        series, movies = await asyncio.gather(
            self.sonarr.get("/series") if self.sonarr.configured else _none(),
            self.radarr.get("/movie") if self.radarr.configured else _none(),
            return_exceptions=True,
        )
        if isinstance(series, Exception):
            lib.warnings.append(str(series))
        elif series:
            for s in series:
                lib.series_by_tvdb[s.get("tvdbId") or 0] = s
                titles = [s.get("title"), s.get("sortTitle")] + \
                    [a.get("title") for a in s.get("alternateTitles") or []]
                for t in filter(None, titles):
                    lib.series_by_key.setdefault(norm(t), s)
                    bare = t.rsplit("(", 1)[0] if t.endswith(")") else None
                    if bare:
                        lib.series_by_key.setdefault(norm(bare), s)
        if isinstance(movies, Exception):
            lib.warnings.append(str(movies))
        elif movies:
            for m in movies:
                lib.movies_by_tmdb[m.get("tmdbId") or 0] = m
                titles = {m.get("title"), m.get("originalTitle")} | \
                    {a.get("title") for a in m.get("alternateTitles") or []}
                for t in filter(None, titles):
                    lib.movies_by_key.setdefault(norm(t), []).append(m)
        if not self.sonarr.configured:
            lib.warnings.append("Sonarr is not configured: series cannot be matched or grabbed.")
        if not self.radarr.configured:
            lib.warnings.append("Radarr is not configured: movies cannot be matched or grabbed.")
        self.library_cache.set("lib", lib)
        return lib

    async def episodes(self, series_id: int, refresh: bool = False) -> list[dict]:
        if not refresh and (cached := self.episode_cache.get(series_id)) is not None:
            return cached
        eps = await self.sonarr.get("/episode", params={"seriesId": series_id}) or []
        self.episode_cache.set(series_id, eps)
        return eps

    def match_series(self, p: ParsedTitle, lib: Library) -> tuple[dict | None, int | None]:
        key = norm(p.title)
        if tvdb := self.mappings["series"].get(key):
            return lib.series_by_tvdb.get(tvdb), tvdb
        keys = [key] + ([norm(f"{p.title} {p.year}")] if p.year else [])
        for k in keys:
            if s := lib.series_by_key.get(k):
                return s, s.get("tvdbId")
        return None, None

    def match_movie(self, p: ParsedTitle, lib: Library) -> tuple[dict | None, int | None]:
        key = norm(p.title)
        if tmdb := self.mappings["movie"].get(key):
            return lib.movies_by_tmdb.get(tmdb), tmdb
        cands = lib.movies_by_key.get(key) or []
        if p.year:
            cands = [m for m in cands if abs((m.get("year") or 0) - p.year) <= 1]
        if len(cands) == 1 or (cands and p.year):
            return cands[0], cands[0].get("tmdbId")
        return None, None

    @staticmethod
    def target_episodes(p: ParsedTitle, eps: list[dict]) -> list[dict]:
        if p.episodes and p.season is not None:
            return [e for e in eps if e["seasonNumber"] == p.season and e["episodeNumber"] in p.episodes]
        if p.season is not None and p.last_season:
            return [e for e in eps if p.season <= e["seasonNumber"] <= p.last_season and e["episodeNumber"] > 0]
        if p.season is not None:
            return [e for e in eps if e["seasonNumber"] == p.season and e["episodeNumber"] > 0]
        if p.complete_series:
            return [e for e in eps if e["seasonNumber"] > 0]
        return []

    async def _queue(self, client: ArrClient, key: str) -> dict[int, float]:
        """episodeId/movieId -> download progress (0..1) from the Sonarr/Radarr queue."""
        if not client.configured:
            return {}
        if (hit := self.queue_cache.get(client.name)) is not None:
            return hit
        out: dict[int, float] = {}
        try:
            data = await client.get("/queue", params={"page": 1, "pageSize": 1000}) or {}
        except ArrError as exc:
            log.info("Cannot read %s queue: %s", client.name, exc)
            data = {}
        for rec in data.get("records", []) if isinstance(data, dict) else []:
            if rec.get(key):
                size = rec.get("size") or 0
                left = rec.get("sizeleft") or 0
                out[rec[key]] = max(0.0, min(1.0, 1 - left / size)) if size else 0.0
        self.queue_cache.set(client.name, out)
        return out

    async def annotate(self, releases: list[Release], lib: Library) -> None:
        series_ids: set[int] = set()
        ep_queue, movie_queue = await asyncio.gather(self._queue(self.sonarr, "episodeId"),
                                                     self._queue(self.radarr, "movieId"))
        for r in releases:
            if r.kind == "series":
                r.match, r.match_id = self.match_series(r.parsed, lib)
                if r.match:
                    series_ids.add(r.match["id"])
            else:
                r.match, r.match_id = self.match_movie(r.parsed, lib)
                r.present = bool(r.match and r.match.get("hasFile"))
                if r.present:
                    r.state = "downloaded"
                elif r.match and r.match.get("id") in movie_queue:
                    r.state, r.progress = "downloading", movie_queue[r.match["id"]]
        if series_ids:
            results = await asyncio.gather(*(self.episodes(sid) for sid in series_ids), return_exceptions=True)
            eps_by_series = {sid: res for sid, res in zip(series_ids, results) if not isinstance(res, Exception)}
            for r in releases:
                if r.kind == "series" and r.match and (eps := eps_by_series.get(r.match["id"])):
                    targets = self.target_episodes(r.parsed, eps)
                    r.present = bool(targets) and all(e.get("hasFile") for e in targets)
                    queued = [ep_queue[e["id"]] for e in targets if e["id"] in ep_queue]
                    if r.present:
                        r.state = "downloaded"
                    elif queued:
                        r.state, r.progress = "downloading", sum(queued) / len(queued)
        for r in releases:  # grabbed from this app, not (yet) seen in a queue
            if not r.state and r.id in self.sent_ids:
                r.state = "sent"

    # Filtering & grouping -------------------------------------------------------

    @staticmethod
    def passes(r: Release, f: Filters) -> bool:
        p = r.parsed
        if f.kind in ("movie", "series") and r.kind != f.kind:
            return False
        if f.langs and p.languages:
            wanted = set().union(*(LANG_FILTER_GROUPS.get(lang, {lang}) for lang in f.langs))
            if not set(p.languages) & wanted:
                return False
        if r.kind == "series" and f.pack == "season" and not p.is_pack:
            return False
        if r.kind == "series" and f.pack == "episode" and not p.is_episode:
            return False
        if f.hide_cam and p.is_cam:
            return False
        if f.hide_downloaded and r.present:
            return False
        return True

    @staticmethod
    def group(releases: list[Release], grouped: bool) -> list[Group]:
        groups: dict[str, Group] = {}
        for r in releases:
            if r.match:
                key = f"{r.kind}:id:{r.match_id}"
                title, year = r.match.get("title") or r.parsed.title, r.match.get("year")
            else:
                year = r.parsed.year if r.kind == "movie" else None
                key = f"{r.kind}:{norm(r.parsed.title)}:{year or ''}"
                title = r.parsed.title
            if not grouped:
                key = r.id
            g = groups.setdefault(key, Group(key, r.kind, title, year, bool(r.match)))
            g.releases.append(r)
        for g in groups.values():
            g.releases.sort(key=lambda r: (r.parsed.season or 0, max(r.parsed.episodes or [0]),
                                           r.parsed.res_rank, r.seeders or 0), reverse=True)
        return sorted(groups.values(), key=lambda g: g.latest, reverse=True)

    # Grab ----------------------------------------------------------------------

    async def candidates(self, rel: Release, term: str | None = None) -> NeedMatch:
        term = (term or rel.parsed.title).strip()
        client = self.sonarr if rel.kind == "series" else self.radarr
        try:
            lookup_term = term if rel.kind == "series" or not rel.parsed.year or term != rel.parsed.title \
                else f"{term} {rel.parsed.year}"
            items = await client.get(f"/{'series' if rel.kind == 'series' else 'movie'}/lookup",
                                     params={"term": lookup_term}) or []
        except ArrError as exc:
            return NeedMatch(rel.kind, term, [], self._metadata_hint(str(exc), client.name))
        cands = []
        for it in items[:8]:
            target_id = it.get("tvdbId") if rel.kind == "series" else it.get("tmdbId")
            if not target_id:
                continue
            cands.append({
                "id": target_id, "title": it.get("title"), "year": it.get("year"),
                "overview": it.get("overview") or "", "poster": it.get("remotePoster"),
                "extra": it.get("network") or it.get("studio") or "", "in_library": bool(it.get("id")),
            })
        return NeedMatch(rel.kind, term, cands)

    @staticmethod
    def _metadata_hint(msg: str, app: str) -> str:
        if "skyhook" in msg.lower() or "radarr.video" in msg.lower() or "HTTP 503" in msg:
            server = "SkyHook (skyhook.sonarr.tv)" if app == "Sonarr" else "its metadata server (api.radarr.video)"
            return (f"{app} cannot reach {server} right now, so it cannot look up new titles. "
                    f"Titles already in {app} still work. Retry in a few minutes, or check that "
                    f"“Add New” search works in {app} itself. Details: {msg}")
        return msg

    async def grab(self, rel: Release, target_id: int | None) -> GrabResult | NeedMatch:
        lib = await self.library()
        if target_id is None:
            if rel.match_id is None:
                rel.match, rel.match_id = (self.match_series if rel.kind == "series" else self.match_movie)(rel.parsed, lib)
            target_id = rel.match_id
        if target_id is None:
            return await self.candidates(rel)
        if not rel.magnet_url and rel.scraped:
            try:
                rel.magnet_url = (await self.describe(rel)).magnet
            except ArrError as exc:
                if not rel.download_url:
                    return GrabResult(False, f"Cannot read the {rel.scraped[0].name} page", [str(exc)])
        if not rel.magnet_url and not rel.download_url:
            return GrabResult(False, "No magnet link found", [f"Nothing to download on {rel.info_url}"])
        try:
            if rel.kind == "series":
                result = await self._grab_series(rel, int(target_id), lib)
            else:
                result = await self._grab_movie(rel, int(target_id), lib)
            if result.ok:
                self.sent_ids.add(rel.id)
                rel.state = "sent"
        except ArrError as exc:
            app = "Sonarr" if rel.kind == "series" else "Radarr"
            return GrabResult(False, "Something went wrong", [self._metadata_hint(str(exc), app)])
        finally:
            self.library_cache.clear()
            self.episode_cache.clear()
            self.queue_cache.clear()
        return result

    async def _grab_series(self, rel: Release, tvdb: int, lib: Library) -> GrabResult:
        s, o, details = self.sonarr, self.options, []
        series = lib.series_by_tvdb.get(tvdb)
        if not series:
            lookup = await s.get("/series/lookup", params={"term": f"tvdb:{tvdb}"}) or []
            if not lookup:
                return GrabResult(False, "Series not found", [f"Sonarr found nothing for TVDB id {tvdb}."])
            item = lookup[0]
            if item.get("id"):
                series = await s.get(f"/series/{item['id']}")
            else:
                body = dict(item)
                body.update({
                    "qualityProfileId": await s.resolve_quality_profile(o.get("sonarr_quality_profile")),
                    "rootFolderPath": await s.resolve_root_folder(o.get("sonarr_root_folder")),
                    "monitored": True, "seasonFolder": True,
                    "addOptions": {"monitor": "none", "searchForMissingEpisodes": False,
                                   "searchForCutoffUnmetEpisodes": False},
                })
                try:  # Sonarr v3 only; v4 ignores language profiles
                    profiles = await s.get("/languageprofile")
                    if profiles:
                        body["languageProfileId"] = profiles[0]["id"]
                except ArrError:
                    pass
                series = await s.post("/series", body)
                details.append(f"Added “{series['title']}” to Sonarr.")
        else:
            details.append(f"“{series['title']}” is already in Sonarr.")
        self._save_mapping("series", rel.parsed.title, tvdb)

        # Sonarr v4 applies the add options (monitor: none => series unmonitored)
        # at the end of its first refresh: wait for it, then fix monitoring.
        await self._wait_series_refresh(series["id"])
        series = await s.get(f"/series/{series['id']}")
        if not series.get("monitored"):
            series["monitored"] = True
            series = await s.put(f"/series/{series['id']}", series)
            details.append("Series set to monitored.")

        # Sonarr refreshes episodes asynchronously right after an add.
        targets: list[dict] = []
        for _ in range(20):
            eps = await self.episodes(series["id"], refresh=True)
            targets = self.target_episodes(rel.parsed, eps)
            if targets or eps:
                break
            await asyncio.sleep(1.5)
        if targets:
            to_monitor = [e["id"] for e in targets if not e.get("monitored")]
            if to_monitor:
                await s.put("/episode/monitor", {"episodeIds": to_monitor, "monitored": True})
                details.append(f"Monitored {len(to_monitor)} episode(s).")
        else:
            details.append("Sonarr does not list these episodes yet; the release may be rejected.")

        name = series["title"].replace(":", "")
        se = rel.parsed.se_label if rel.parsed.se_label != "Complete" else self._season_range(targets)
        push_title = _scene(name, se, rel.parsed.tail)
        rel.push_title, rel.push_app = push_title, "Sonarr"
        payload = self._push_payload(rel, push_title) | {"tvdbId": tvdb}
        return self._push_result(await s.post("/release/push", payload, timeout=90), "Sonarr", push_title, details)

    async def _grab_movie(self, rel: Release, tmdb: int, lib: Library) -> GrabResult:
        r, o, details = self.radarr, self.options, []
        movie = lib.movies_by_tmdb.get(tmdb)
        if not movie:
            item = await r.get("/movie/lookup/tmdb", params={"tmdbId": tmdb})
            if not item:
                return GrabResult(False, "Movie not found", [f"Radarr found nothing for TMDB id {tmdb}."])
            if item.get("id"):
                movie = await r.get(f"/movie/{item['id']}")
            else:
                body = dict(item)
                body.update({
                    "qualityProfileId": await r.resolve_quality_profile(o.get("radarr_quality_profile")),
                    "rootFolderPath": await r.resolve_root_folder(o.get("radarr_root_folder")),
                    "monitored": True, "minimumAvailability": "announced",
                    "addOptions": {"searchForMovie": False, "monitor": "movieOnly"},
                })
                movie = await r.post("/movie", body)
                details.append(f"Added “{movie['title']}” to Radarr.")
        else:
            details.append(f"“{movie['title']}” is already in Radarr.")
        self._save_mapping("movie", rel.parsed.title, tmdb)

        if not movie.get("monitored"):
            movie["monitored"] = True
            movie = await r.put(f"/movie/{movie['id']}", movie)

        name = movie["title"].replace(":", "")
        push_title = _scene(name, str(movie.get("year") or ""), rel.parsed.tail)
        rel.push_title, rel.push_app = push_title, "Radarr"
        payload = self._push_payload(rel, push_title) | {"tmdbId": tmdb}
        # Radarr's release resource expects imdbId as a number ("tt0816692" -> 816692)
        if imdb_digits := re.sub(r"\D", "", movie.get("imdbId") or ""):
            payload["imdbId"] = int(imdb_digits)
        return self._push_result(await r.post("/release/push", payload, timeout=90), "Radarr", push_title, details)

    async def _wait_series_refresh(self, series_id: int) -> None:
        await asyncio.sleep(1)
        for _ in range(40):
            try:
                cmds = await self.sonarr.get("/command") or []
            except ArrError:
                return
            busy = False
            for c in cmds:
                if c.get("name") not in ("RefreshSeries", "RescanSeries") or \
                        c.get("status") not in ("queued", "started"):
                    continue
                body = c.get("body") or {}
                ids = body.get("seriesIds") or ([body["seriesId"]] if body.get("seriesId") else [])
                if not ids or series_id in ids:
                    busy = True
            if not busy:
                return
            await asyncio.sleep(1.5)

    @staticmethod
    def _season_range(targets: list[dict]) -> str:
        seasons = sorted({e["seasonNumber"] for e in targets})
        if not seasons:
            return ""
        return f"S{seasons[0]:02d}" if len(seasons) == 1 else f"S{seasons[0]:02d}-S{seasons[-1]:02d}"

    @staticmethod
    def _push_payload(rel: Release, title: str) -> dict:
        published = rel.published or datetime.now(timezone.utc)
        return {
            "title": title, "downloadUrl": rel.download_url or rel.magnet_url, "magnetUrl": rel.magnet_url,
            "infoHash": magnet_hash(rel.magnet_url),
            "infoUrl": rel.info_url, "protocol": "torrent", "indexer": rel.indexer,
            "size": rel.size, "seeders": rel.seeders, "leechers": rel.leechers,
            "publishDate": published.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    @staticmethod
    def _push_result(resp: Any, app: str, push_title: str, details: list[str]) -> GrabResult:
        decisions = resp if isinstance(resp, list) else [resp] if resp else []
        approved = [d for d in decisions if d.get("approved")]
        details.append(f"Pushed as “{push_title}”.")
        if approved:
            return GrabResult(True, f"Sent to qBittorrent via {app}", details)  # caller marks it sent
        reasons: list[str] = []
        for d in decisions:
            for rej in d.get("rejections") or []:
                reasons.append(rej.get("reason", str(rej)) if isinstance(rej, dict) else str(rej))
        return GrabResult(False, f"{app} rejected the release", details + (reasons or ["No reason given."]),
                          can_force=True)

    # Force: bypass Sonarr/Radarr decision rules -------------------------------

    async def _arr_category(self, app: str) -> str:
        client = self.sonarr if app == "Sonarr" else self.radarr
        field = "tvCategory" if app == "Sonarr" else "movieCategory"
        try:
            for dc in await client.get("/downloadclient") or []:
                if dc.get("implementation") == "QBittorrent" and dc.get("enable", True):
                    for f in dc.get("fields") or []:
                        if f.get("name") == field and f.get("value"):
                            return str(f["value"])
        except ArrError as exc:
            log.warning("Cannot read %s download client category: %s", app, exc)
        return "tv-sonarr" if app == "Sonarr" else "radarr"

    async def force(self, rel: Release) -> GrabResult:
        """Send the magnet straight to qBittorrent in the Sonarr/Radarr category.
        The torrent is renamed to the canonical name so the app can map and
        import it when the download completes (Completed Download Handling)."""
        link = rel.magnet_url or rel.download_url
        if not rel.push_title or not rel.push_app or not link:
            return GrabResult(False, "Click Get first", ["The release must be matched before forcing it."])
        if not self.qbit.configured:
            return GrabResult(False, "qBittorrent is not configured",
                              ["Set qbittorrent_url / username / password in the add-on options."])
        category = await self._arr_category(rel.push_app)
        try:
            await self.qbit.add_magnet(link, category=category, rename=rel.push_title)
        except ArrError as exc:
            return GrabResult(False, "qBittorrent refused the torrent", [str(exc)])
        self.sent_ids.add(rel.id)
        rel.state = "sent"
        self.queue_cache.clear()
        return GrabResult(True, "Sent directly to qBittorrent", [
            f"Category “{category}”, name “{rel.push_title}”.",
            f"{rel.push_app} did not grab it itself: it will import the files when the download "
            f"completes (check Activity > Queue; use Manual Import if it cannot match them).",
        ])


def _scene(*parts: str) -> str:
    """Scene-style name (dots), e.g. "R.J.Decker.S02E06.Vff.Web.Eac3.5.1.H264":
    Sonarr/Radarr parse quality and language more reliably from it."""
    text = " ".join(p for p in parts if p)
    text = re.sub(r"[^\w\-+&'()\[\]]+", ".", text, flags=re.UNICODE)
    return re.sub(r"\.{2,}", ".", text).strip(".")


def _poster_of(item: dict) -> str | None:
    if item.get("remotePoster"):
        return item["remotePoster"]
    for img in item.get("images") or []:
        if img.get("coverType") == "poster" and img.get("remoteUrl"):
            return img["remoteUrl"]
    return None


async def _none() -> None:
    return None
