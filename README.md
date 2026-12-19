# TorrentFr – Home Assistant app

Browse and search French torrent sites (Torrent9, World-torrent + Prowlarr indexers),
then send releases to Sonarr/Radarr and qBittorrent. Opens in the Home Assistant sidebar (Ingress).

## Install
1. Settings → Apps → App store → ⋮ → Repositories → add `https://github.com/yrancillac/ha-torrentfr`
2. Install **TorrentFr**, fill in the options (Prowlarr, Sonarr, Radarr, qBittorrent), start it.

Updates appear in the App store when `version` in `torrent9_browser/config.yaml` is raised.
See [torrent9_browser/DOCS.md](torrent9_browser/DOCS.md).
