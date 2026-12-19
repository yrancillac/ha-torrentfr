"""Direct scraper for World-torrent (Darkfox / Oxtorrent / Torrent911... mirrors).

URL patterns (www.darkfox8.cc, Dec 2026):
    category listing : /category/films[/<offset>]   (50 rows, newest first, offset 51, 101, ...)
                       /category/series[/<offset>]
    search           : /recherche/<term>[/<offset>]  (newest first)
    detail page      : /detail/<id>   (magnet link, synopsis in #torrentsdesc, cover in #torrentsimage)
Listing dates are relative ("10 heures", "4 jours", "2 mois", "1 an"), so
older releases only get an approximate date.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from torrent9 import Details, Row, Torrent9, parse_size, _int

PER_PAGE = 50
NO_END = 9999  # the pagination only shows the next few pages: "there is more"
CATEGORIES = {"movie": "films", "series": "series"}
TYPE_KIND = {"films": "movie", "séries": "series", "series": "series", "animes": "series"}
OFFSET_RE = re.compile(r"/(\d+)/?$")
REL_RE = re.compile(r"(\d+)\s*(seconde|minute|heure|jour|semaine|mois|an)", re.I)
UNITS = {"seconde": 1, "minute": 60, "heure": 3600, "jour": 86400, "semaine": 7 * 86400,
         "mois": 30 * 86400, "an": 365 * 86400}


def parse_relative(text: str, now: datetime | None = None) -> datetime | None:
    m = REL_RE.search(text or "")
    if not m:
        return None
    now = now or datetime.now(timezone.utc)
    return now - timedelta(seconds=int(m.group(1)) * UNITS[m.group(2).lower()])


def parse_rows(html: str, base: str, page: int) -> tuple[list[Row], int]:
    soup = BeautifulSoup(html, "html.parser")
    rows: list[Row] = []
    now = datetime.now(timezone.utc)
    for tr in soup.select("table.table tbody tr"):
        link = tr.select_one('a[href^="/detail/"]')
        tds = tr.find_all("td", recursive=False)
        if not link or len(tds) < 5:
            continue
        img = link.find("img")
        for span in link.find_all("span"):  # hover card: cover + info block
            span.extract()
        title = re.sub(r"\s+", " ", link.get_text(" ", strip=True)).strip()
        kind = TYPE_KIND.get((tds[0].get("title") or "").strip().lower(), "other")
        date_td = tr.select_one("td.date") or tds[-1]
        rows.append(Row(
            title=title, href=urljoin(base, link["href"]), date=parse_relative(date_td.get_text(" "), now),
            size=parse_size(tds[2].get_text(" ", strip=True)),
            seeders=_int(tds[3].get_text()), leechers=_int(tds[4].get_text()),
            kind_hint=kind, poster=urljoin(base, img["src"]) if img and img.get("src") else None,
        ))
    pag = soup.select_one("ul.pagination")
    last = page
    if pag is not None:
        offsets = [int(m.group(1)) for a in pag.select("a[href]") if (m := OFFSET_RE.search(a["href"]))]
        if offsets:
            last = max(page, max(offsets) // PER_PAGE + 1)
        if any("suivant" in a.get_text().lower() for a in pag.select("a[href]")):
            last = max(last, NO_END)
    return rows, last


def parse_details(html: str, base: str) -> Details:
    soup = BeautifulSoup(html, "html.parser")
    magnet = None
    if a := soup.select_one('a[href^="magnet:?"]'):
        magnet = a["href"]
    poster = None
    if img := soup.select_one("#torrentsimage img[src]"):
        poster = urljoin(base, img["src"])
    description = ""
    if desc := soup.select_one("#torrentsdesc"):
        for junk in desc.select(".maximum, script, style"):
            junk.extract()
        description = re.sub(r"\s+", " ", desc.get_text(" ", strip=True)).strip()
    return Details(description=description[:2500], poster=poster, magnet=magnet)


class WorldTorrent(Torrent9):
    """Same fetching/caching as Torrent9, different URLs and HTML."""

    name = "World-torrent"

    def _url(self, path: str, page: int) -> str:
        return f"{self.base}{path}" + (f"/{(page - 1) * PER_PAGE + 1}" if page > 1 else "")

    async def _wt_page(self, url: str, page: int, refresh: bool) -> tuple[list[Row], int]:
        if not refresh and (hit := self.pages.get(url)) is not None:
            return hit
        result = parse_rows(await self.fetch(url), self.base, page)
        self.pages.set(url, result)
        return result

    async def category_page(self, kind: str, page: int, refresh: bool = False) -> tuple[list[Row], int]:
        rows, last = await self._wt_page(self._url(f"category/{CATEGORIES[kind]}", page), page, refresh)
        for r in rows:
            r.kind_hint = kind
        return rows, last

    async def search_page(self, q: str, page: int, refresh: bool = False) -> tuple[list[Row], int]:
        term = quote(q.strip(), safe="")
        return await self._wt_page(self._url(f"recherche/{term}", page), page, refresh)

    async def details(self, href: str) -> Details:
        if (hit := self.details_cache.get(href)) is not None:
            return hit
        det = parse_details(await self.fetch(href), self.base)
        self.details_cache.set(href, det)
        return det

    def poster_url(self, row_href: str) -> str | None:
        return None  # covers come from the listing (Row.poster) or the detail page
