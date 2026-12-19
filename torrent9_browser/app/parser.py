"""Release title parser tuned for French public trackers (Torrent9 style names).

Examples it handles:
    "The Penguin S01E05 VOSTFR HDTV"
    "Breaking Bad Saison 2 FRENCH HDTV"
    "Dune : Deuxieme Partie (2024) MULTi TRUEFRENCH 1080p WEB-DL"
    "Gladiator II FRENCH HDTS MD 2024"
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from dataclasses import dataclass, field

# --- token patterns -------------------------------------------------------

EP_RE = re.compile(r"\bS(\d{1,2})\s?E(\d{1,3})(?:(?:-E|-|E)(\d{1,3}))?\b", re.I)
SEASON_RANGE_RE = re.compile(r"\bS(\d{1,2})\s?-\s?S(\d{1,2})\b", re.I)
SEASON_RE = re.compile(r"\bS(\d{1,2})\b(?!\s?E\d)", re.I)
FR_SEASON_RE = re.compile(r"\b(?:saison|season)\s?(\d{1,2})\b", re.I)
FR_EP_RE = re.compile(r"\b(?:[ée]pisode|ep)\s?(\d{1,3})\b", re.I)
COMPLETE_RE = re.compile(r"\b(?:int[ée]grale|complete|compl[èe]te)\b", re.I)
YEAR_RE = re.compile(r"(?<!\d)[(\[]?((?:19|20)\d{2})[)\]]?(?!\d)")
RES_RE = re.compile(r"\b(2160p|4k|uhd|1080p|1080i|720p|576p|540p|480p)\b", re.I)
SOURCE_RE = re.compile(
    r"\b(web[- ]?dl|webrip|web|bluray|blu[- ]?ray|bdrip|brrip|hdlight|4klight|"
    r"mhd|hdrip|hdtv|dvdrip|dvd|remux)\b",
    re.I,
)
CAM_RE = re.compile(
    r"\b(cam|camrip|hdcam|ts|hdts|telesync|tc|hdtc|telecine|scr|screener|dvdscr|md)\b",
    re.I,
)
CODEC_RE = re.compile(r"\b(x264|x265|h264|h265|hevc|avc|10bit|proper|repack)\b", re.I)

# Language groups shown in the UI. Order matters: first match wins per token.
LANG_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("MULTI", re.compile(r"\bmulti\b", re.I)),
    ("VFF", re.compile(r"\b(?:vff|truefrench|vf2)\b", re.I)),
    ("VFQ", re.compile(r"\b(?:vfq|vf2)\b", re.I)),
    ("VOSTFR", re.compile(r"\b(?:vostfr|subfrench|stfr)\b", re.I)),
    ("FRENCH", re.compile(r"\b(?:french|vf|vfi)\b", re.I)),
    ("VO", re.compile(r"\bvo\b", re.I)),
]
# Upper-case language tags used to find where the title ends. Case-sensitive on
# purpose, so "The French Dispatch FRENCH 1080p" keeps "French" in the title.
LANG_CUTOFF_RE = re.compile(
    r"\b(MULTI|MULTi|Multi|TRUEFRENCH|FRENCH|VFF|VFQ|VF2|VFI|VF|VOSTFR|SUBFRENCH|VO)\b"
)

RES_RANK = {"480p": 1, "540p": 1, "576p": 1, "720p": 2, "1080p": 3, "2160p": 4}
LANG_CHOICES = ["MULTI", "VF", "VOSTFR", "VO"]
# UI filter "VF" covers every French dub tag detected by the parser.
LANG_FILTER_GROUPS = {"VF": {"VFF", "VFQ", "FRENCH"}, "MULTI": {"MULTI"}, "VOSTFR": {"VOSTFR"}, "VO": {"VO"}}
LEGACY_LANGS = {"VFF": "VF", "VFQ": "VF", "FRENCH": "VF"}
ARTICLES = ("the ", "le ", "la ", "les ", "l ", "a ", "an ")


@dataclass
class ParsedTitle:
    raw: str
    title: str
    year: int | None = None
    season: int | None = None
    last_season: int | None = None  # for "S01-S03" packs
    episodes: list[int] = field(default_factory=list)
    complete_series: bool = False
    resolution: str | None = None
    source: str | None = None
    is_cam: bool = False
    languages: list[str] = field(default_factory=list)
    tail: str = ""  # quality/language tokens, without title, year, season/episode

    @property
    def res_rank(self) -> int:
        return RES_RANK.get(self.resolution or "", 0)

    @property
    def is_episode(self) -> bool:
        return bool(self.episodes)

    @property
    def is_pack(self) -> bool:
        return not self.episodes and (self.season is not None or self.complete_series)

    @property
    def looks_like_series(self) -> bool:
        return self.is_episode or self.is_pack

    @property
    def se_label(self) -> str:
        if self.episodes and self.season is not None:
            eps = self.episodes
            label = f"S{self.season:02d}E{eps[0]:02d}"
            if len(eps) > 1:
                label += f"-E{eps[-1]:02d}"
            return label
        if self.season is not None and self.last_season:
            return f"S{self.season:02d}-S{self.last_season:02d}"
        if self.season is not None:
            return f"S{self.season:02d}"
        if self.complete_series:
            return "Complete"
        return ""


def clean(raw: str) -> str:
    s = re.sub(r"[._]+", " ", raw)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" -")


def norm(text: str) -> str:
    """Matching key: accents removed, lowercase, leading article dropped, alnum only."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    for art in ARTICLES:
        if s.startswith(art) and len(s) > len(art) + 2:
            s = s[len(art):]
            break
    return s.replace(" ", "")


def _first(pattern: re.Pattern, text: str, start: int = 1) -> int | None:
    m = pattern.search(text, start)
    return m.start() if m else None


def parse_release(raw: str) -> ParsedTitle:
    s = clean(raw)

    # Where does the title end? Earliest "technical" marker (not a year).
    markers = [
        _first(EP_RE, s), _first(SEASON_RANGE_RE, s), _first(SEASON_RE, s),
        _first(FR_SEASON_RE, s), _first(RES_RE, s), _first(SOURCE_RE, s),
        _first(CAM_RE, s), _first(CODEC_RE, s), _first(LANG_CUTOFF_RE, s),
        _first(COMPLETE_RE, s),
    ]
    cutoff = min([m for m in markers if m is not None], default=len(s))

    # Year: last year before the cutoff wins ("Blade Runner 2049 (2017)"),
    # otherwise the first year after it ("Gladiator II FRENCH HDTS 2024").
    # A "year" in the future is part of the title ("Blade Runner 2099", "2112").
    max_year = datetime.now().year + 1
    years = [m for m in YEAR_RE.finditer(s) if int(m.group(1)) <= max_year]
    years_before = [m for m in years if 0 < m.start() < cutoff]
    year_match = years_before[-1] if years_before else None
    if year_match:
        title_end = year_match.start()
    else:
        title_end = cutoff
        year_match = next((m for m in years if m.start() >= cutoff), None)
    year = int(year_match.group(1)) if year_match else None

    title = s[:title_end].strip(" -:([") or s
    rest = s[title_end:]

    p = ParsedTitle(raw=raw, title=title, year=year)

    # Season / episode
    if m := EP_RE.search(rest):
        p.season = int(m.group(1))
        first, last = int(m.group(2)), int(m.group(3) or m.group(2))
        p.episodes = list(range(first, max(first, last) + 1))
    elif m := SEASON_RANGE_RE.search(rest):
        p.season, p.last_season = int(m.group(1)), int(m.group(2))
    elif m := FR_SEASON_RE.search(rest):
        p.season = int(m.group(1))
        if e := FR_EP_RE.search(rest, m.end()):
            p.episodes = [int(e.group(1))]
        elif e := re.compile(r"\bE(\d{1,3})\b", re.I).search(rest, m.end()):
            p.episodes = [int(e.group(1))]
    elif m := SEASON_RE.search(rest):
        p.season = int(m.group(1))
    if COMPLETE_RE.search(rest) and p.season is None:
        p.complete_series = True

    if m := RES_RE.search(rest):
        r = m.group(1).lower()
        p.resolution = {"4k": "2160p", "uhd": "2160p", "1080i": "1080p"}.get(r, r)
    if m := SOURCE_RE.search(rest):
        p.source = m.group(1).upper().replace(" ", "-")
    if m := CAM_RE.search(rest):
        p.is_cam = True
        p.source = p.source or m.group(1).upper()

    langs: list[str] = []
    for name, pat in LANG_PATTERNS:
        if pat.search(rest) and name not in langs:
            langs.append(name)
    p.languages = langs

    # Tail = rest without year and season/episode tokens, used to rebuild a
    # scene-style name that Sonarr/Radarr can parse.
    tail = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", rest)  # drop "(Titre francais)" notes
    for pat in (EP_RE, SEASON_RANGE_RE, FR_SEASON_RE, FR_EP_RE, SEASON_RE, COMPLETE_RE):
        tail = pat.sub(" ", tail)
    tail = YEAR_RE.sub(lambda m: m.group(0) if int(m.group(1)) > max_year else " ", tail)
    p.tail = re.sub(r"\s+", " ", tail).strip(" -")
    return p
