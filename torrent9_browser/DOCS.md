# TorrentFr

Browse the latest Torrent9 releases (or search them), filter them, and send
the one you pick to Sonarr (series) or Radarr (movies). Sonarr/Radarr then hand the torrent to qBittorrent and import
the file when it is done, exactly as if they had found it themselves.

## Install (local add-on)

1. Copy the `torrent9_browser` folder into the `/addons` folder of Home
   Assistant (Samba share `addons`, or the SSH / Studio Code Server add-on).
2. **Settings → Add-ons → Add-on store → ⋮ → Check for updates**.
3. Open **Local add-ons → Torrent9 Browser → Install** (the image is built on
   the device, it takes a few minutes).
4. Fill in the **Configuration** tab, start the add-on, and enable
   **Show in sidebar**.

## Configuration

| Option | Notes |
| --- | --- |
| `torrent9_url` | Current Torrent9 domain. Empty = read from the Torrent9 indexer in Prowlarr (so a domain change in Prowlarr is picked up after an add-on restart). |
| `worldtorrent_direct` / `worldtorrent_url` | Read World-torrent directly (see below). Empty URL = read from the World-torrent indexer in Prowlarr. |
| `prowlarr_*` | Optional, only used to read the Torrent9 domain. |
| `sonarr_url` / `radarr_url` | Use the add-on hostname shown on each add-on's Info page (e.g. `http://xxxxxxxx-sonarr:8989`) or `http://<HA LAN IP>:<port>`. |
| `*_api_key` | Settings → General → API Key in each app. |
| `prowlarr_indexer` | Name of the indexer in Prowlarr (`Torrent9`). |
| `*_quality_profile` / `*_root_folder` | Used only when a new series/movie is added. Empty = first one. |
| `default_*`, `hide_*`, `group_by_title` | Initial filter values. The UI remembers your last filters per browser. |

## Where the list comes from

The add-on reads Torrent9 directly: the Films and Series listings (50 releases
per page, newest first, loaded as you scroll), the search pages, and each detail
page for the synopsis ("Description") and the magnet link. Covers come from
Torrent9 and are cached in `/data/posters`.

The month selector jumps straight to the listing pages of that month (binary
search over the pages), then scrolling continues within the month.

## World-torrent (read directly)

With `worldtorrent_direct` on (default), World-torrent (Darkfox, Oxtorrent,
Torrent911... mirrors) is read like Torrent9: Films and Series listings page
by page, search pages, and detail pages for the synopsis, cover and magnet.
The domain is `worldtorrent_url`, or the first URL of the World-torrent indexer
in Prowlarr. World-torrent only shows relative dates ("3 jours", "2 mois"), so
older releases get an approximate date and the month selector is less precise
for them. When read directly, World-torrent is ignored in `extra_indexers`.

A yellow notice appears when a site has published nothing for 3 days or more:
the site has usually moved to a new domain.

## Extra sources (Prowlarr)

`extra_indexers` lists other indexers of your Prowlarr (e.g. `1337x`). Their latest releases and search results are merged with
Torrent9's. The same torrent found on several sites (same release name,
size within 3%) is shown once, with a link per site. Prowlarr only returns
the first page of each indexer, so older months come from Torrent9 only.
Requires `prowlarr_url` and `prowlarr_api_key`.

## What happens when you click "Get"

1. The release title is matched to a series (TVDB) or a movie (TMDB): first
   from your library and saved matches, otherwise a dialog asks you to pick the
   right title. French titles often need this once; the choice is saved in
   `/data/mappings.json` and reused for later releases.
2. The series/movie is added if needed (monitored, **no automatic search**).
   For series, only the episodes of that release are monitored.
3. The magnet link is read from the Torrent9 page and pushed to Sonarr/Radarr
   (`/api/v3/release/push`) with
   a normalised name (canonical title + season/episode + quality/language
   tags) so it can be parsed. Sonarr/Radarr send it to qBittorrent.

## Common rejections

- **"Language is not wanted in profile"** (Radarr): set the quality profile
  language to *Any* or *French*.
- **"Quality is not wanted in profile"**: allow HDTV / WEB / Bluray qualities
  in the profile used.
- **"Movie is not available"**: Radarr's minimum availability for that movie
  is not reached yet (new movies are added with *Announced*).
- **"Existing file on disk is of equal or higher preference"**: you already
  have it.

## "Send to qBittorrent anyway"

When Sonarr/Radarr reject a release (for example *"Full season release
rejected. All episodes haven't aired yet"*, frequent with streaming seasons
whose TVDB air dates are staggered), the result dialog offers to send the
magnet straight to qBittorrent. It uses the category configured on the
qBittorrent download client in Sonarr/Radarr and renames the torrent to the
canonical name, so Sonarr/Radarr import the files when the download
completes. Requires the `qbittorrent_*` options.

## Ratings and trailers

- Movies: IMDb rating and trailer come from Radarr (no key needed).
- Series: Sonarr only has its own rating (shown as ★). Add a free
  `omdb_api_key` (omdbapi.com) to show the IMDb rating instead.
- `tmdb_api_key` (free, themoviedb.org) adds series trailers and prefers
  French trailers for movies.
- Click a cover to play the trailer (YouTube embed). Without a trailer, a
  YouTube search link is offered.

## Filters

- Language chips: MULTI, VF (VFF, VFQ, TRUEFRENCH, FRENCH), VOSTFR, VO.
  Releases without a language tag are always shown.
- Scrolling to the bottom loads the next pages automatically.
- *Hide CAM/TS* hides CAM, TS, TC, screener and "MD" releases.
- *Hide downloaded* hides movies that have a file and series releases whose
  episodes all have files.
