"""Direct scraper for Torrent9 listings, search pages and detail pages.

URL patterns (www7.torrent9.to, Nov 2026):
    category listing : /torrents_films.html,page-N   (50 rows, newest first)
                       /torrents_series.html,page-N
    search           : /search_torrent/<term>/page-N,trie-date-d  (20 rows)
    detail page      : /torrent/<id>/<slug>   (magnet link + synopsis)
    poster           : /pictures/<slug>.jpg
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString

from clients import ArrError

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CATEGORIES = {"movie": "films", "series": "series"}
ICON_KIND = {"fa-video-camera": "movie", "fa-tv": "series", "fa-desktop": "series"}
SIZE_RE = re.compile(r"([\d.,]+)\s*([KMGT]?)[oB]", re.I)
PAGE_RE = re.compile(r"page-(\d+)")
DATE_RE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")
RELEASE_NAME_RE = re.compile(r"^\S+\.\S+\.\S+$")  # Some.Release.Name-GRP


@dataclass
class Row:
    title: str
    href: str  # absolute detail page URL
    date: datetime | None
    size: int
    seeders: int | None
    leechers: int | None
    kind_hint: str | None  # "movie" | "series" | "other" | None
    poster: str | None = None  # cover URL when the listing shows one

    @property
    def slug(self) -> str:
        return urlparse(self.href).path.rstrip("/").rsplit("/", 1)[-1]


@dataclass
class Details:
    description: str
    poster: str | None
    magnet: str | None


class LRU:
    def __init__(self, ttl: float, size: int):
        self.ttl, self.size = ttl, size
        self._d: OrderedDict = OrderedDict()

    def get(self, key):
        hit = self._d.get(key)
        if hit and time.monotonic() - hit[0] < self.ttl:
            self._d.move_to_end(key)
            return hit[1]
        return None

    def set(self, key, value):
        self._d[key] = (time.monotonic(), value)
        self._d.move_to_end(key)
        while len(self._d) > self.size:
            self._d.popitem(last=False)


def parse_size(text: str) -> int:
    m = SIZE_RE.search(text or "")
    if not m:
        return 0
    num = float(m.group(1).replace(",", "."))
    return int(num * 1024 ** "_KMGT".index((m.group(2) or "_").upper()))


def parse_date(text: str) -> datetime | None:
    m = DATE_RE.search(text or "")
    if not m:
        return None
    d, mo, y = map(int, m.groups())
    try:
        return datetime(y, mo, d, tzinfo=timezone.utc)
    except ValueError:
        return None


def _int(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def parse_rows(html: str, base: str) -> tuple[list[Row], int]:
    """Return the rows of a listing/search page and the last page number."""
    soup = BeautifulSoup(html, "html.parser")
    rows: list[Row] = []
    for tr in soup.select("table.table-striped tbody tr, table.table tbody tr"):
        tds = tr.find_all("td")
        link = tds[0].find("a", href=True) if tds else None
        if not link or len(tds) < 3:
            continue
        title = (link.get("title") or link.get_text(" ", strip=True)).strip()
        icon = tds[0].find("i")
        kind = None
        if icon:
            classes = " ".join(icon.get("class") or [])
            kind = next((k for c, k in ICON_KIND.items() if c in classes), "other")
        # Layout: name | date | size | seed | leech (date column may be missing)
        cells = [td.get_text(" ", strip=True) for td in tds[1:]]
        date = parse_date(cells[0]) if cells and "/" in cells[0] else None
        if date is not None:
            cells = cells[1:]
        rows.append(Row(
            title=title, href=urljoin(base, link["href"]), date=date,
            size=parse_size(cells[0]) if cells else 0,
            seeders=_int(cells[1]) if len(cells) > 1 else None,
            leechers=_int(cells[2]) if len(cells) > 2 else None,
            kind_hint=kind,
        ))
    pages = [int(n) for a in soup.select("a[href*='page-']") for n in PAGE_RE.findall(a["href"])]
    return rows, max(pages, default=1)


def parse_details(html: str, base: str) -> Details:
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "noscript"]):
        junk.extract()
    magnet = None
    if a := soup.select_one('a[href^="magnet:?"]'):
        magnet = a["href"]
    else:
        m = re.search(r"'(magnet:\?[^']+)'", html)
        magnet = m.group(1) if m else None
    h1 = soup.find("h1")
    poster = None
    # The poster is the first image after the H1 (images before it are the "Top" sidebar).
    for el in (h1.find_all_next("img") if h1 else soup.select("img[src*='/pictures/']")):
        if el.get("src"):
            poster = urljoin(base, el["src"])
            break
    return Details(description=_description(soup, h1), poster=poster, magnet=magnet)


META_LABEL_RE = re.compile(
    r"^(seed|leech|poids du torrent|taille|date d'ajout|date|cat[ée]gories?|sous-cat[ée]gories?)\b", re.I)


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).lower()


def _description(soup: BeautifulSoup, h1) -> str:
    """Detail page layout (Nov 2026), in reading order:
        H1 release name > poster > Seed / Leech / Poids / Date d'ajout / Catégories
        > release name repeated (plain or bold) > SYNOPSIS > <h3>Aide</h3> > magnet links
    The synopsis is the text between the repeated release name and the "Aide" heading.
    """
    if h1 is None:
        return ""
    h1_key = _squash(h1.get_text(" ", strip=True))
    texts: list[str] = []
    for el in h1.next_elements:
        name = getattr(el, "name", None)
        if name in ("h1", "h2", "h3", "h4"):
            break  # "Aide" heading (or any next section)
        if name == "a" and str(el.get("href", "")).startswith("magnet:"):
            break
        if name is not None or not isinstance(el, NavigableString) or isinstance(el, Comment):
            continue
        if h1 in el.parents or el.find_parent("a") is not None:
            continue  # H1 text itself, category links, poster link
        text = re.sub(r"\s+", " ", str(el)).strip(" :\u00a0")
        if text:
            texts.append(text)
    # Synopsis starts after the last release-name-like line or metadata label.
    cut = -1
    for i, text in enumerate(texts):
        key = _squash(text)
        if RELEASE_NAME_RE.match(text) or (h1_key and key == h1_key) or META_LABEL_RE.match(text):
            cut = i
        elif cut == i - 1 and re.fullmatch(r"[\d.,\s]+(?:[KMGT]?[oB])?|\d{2}/\d{2}/\d{4}", text, re.I):
            cut = i  # value right after a metadata label ("302", "4.1Go", "28/11/2026")
    synopsis = " ".join(texts[cut + 1:]).strip()
    return synopsis[:2500]


def magnet_hash(magnet: str | None) -> str | None:
    m = re.search(r"btih:([A-Za-z0-9]{32,40})", magnet or "")
    return m.group(1).upper() if m else None


class Torrent9:
    name = "Torrent9"

    def __init__(self, http: httpx.AsyncClient, base: str, page_ttl: float):
        self.http = http
        self.base = base.rstrip("/") + "/"
        self.pages = LRU(page_ttl, 400)
        self.details_cache = LRU(24 * 3600, 2000)
        self.sem = asyncio.Semaphore(6)

    async def fetch(self, url: str) -> str:
        try:
            async with self.sem:
                resp = await self.http.get(url, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                                           timeout=30, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise ArrError(f"{self.name}: cannot reach {self.base} ({exc.__class__.__name__})") from exc
        if resp.status_code >= 400:
            raise ArrError(f"{self.name}: HTTP {resp.status_code} on {url}")
        return resp.text

    def is_own_url(self, url: str) -> bool:
        return urlparse(url).netloc == urlparse(self.base).netloc

    async def _page(self, url: str, refresh: bool) -> tuple[list[Row], int]:
        if not refresh and (hit := self.pages.get(url)) is not None:
            return hit
        result = parse_rows(await self.fetch(url), self.base)
        self.pages.set(url, result)
        return result

    async def category_page(self, kind: str, page: int, refresh: bool = False) -> tuple[list[Row], int]:
        cat = CATEGORIES[kind]
        url = f"{self.base}torrents_{cat}.html" + (f",page-{page}" if page > 1 else "")
        rows, last = await self._page(url, refresh)
        for r in rows:
            r.kind_hint = kind
        return rows, last

    async def search_page(self, q: str, page: int, refresh: bool = False) -> tuple[list[Row], int]:
        term = quote(re.sub(r"\s+", "-", q.strip()), safe="-")
        url = f"{self.base}search_torrent/{term}/page-{page},trie-date-d" if page > 1 \
            else f"{self.base}search_torrent/{term}.html,trie-date-d"
        return await self._page(url, refresh)

    async def details(self, href: str) -> Details:
        if (hit := self.details_cache.get(href)) is not None:
            return hit
        det = parse_details(await self.fetch(href), self.base)
        self.details_cache.set(href, det)
        return det

    async def fetch_image(self, url: str) -> bytes | None:
        if urlparse(url).scheme not in ("http", "https"):
            return None
        try:
            resp = await self.http.get(url, headers={"User-Agent": UA, "Referer": self.base},
                                       timeout=20, follow_redirects=True)
        except httpx.HTTPError:
            return None
        ctype = resp.headers.get("content-type", "")
        if resp.status_code == 200 and ctype.startswith("image/") and len(resp.content) > 500:
            return resp.content
        return None

    def poster_url(self, row_href: str) -> str:
        slug = urlparse(row_href).path.rstrip("/").rsplit("/", 1)[-1]
        return f"{self.base}pictures/{slug}.jpg"
