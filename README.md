<p align="center">
  <img src="torrent9_browser/logo.png" alt="TorrentFr" width="250">
</p>

<h1 align="center">TorrentFr – Home Assistant app</h1>

<p align="center">
  <img alt="Version" src="https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fyrancillac%2Fha-torrentfr%2Fmain%2Ftorrent9_browser%2Fconfig.yaml&query=%24.version&label=version&color=blue">
  <img alt="Supports aarch64" src="https://img.shields.io/badge/aarch64-yes-green">
  <img alt="Supports amd64" src="https://img.shields.io/badge/amd64-yes-green">
  <img alt="Ingress" src="https://img.shields.io/badge/ingress-sidebar%20panel-41BDF5?logo=homeassistant&logoColor=white">
  <img alt="License" src="https://img.shields.io/github/license/yrancillac/ha-torrentfr">
</p>

Browse and search French torrent sites (Torrent9, World-torrent and any Prowlarr
indexer) from the Home Assistant sidebar, then send the release you pick to
**Sonarr** (series) or **Radarr** (movies) in one click. They hand it to
qBittorrent and import the file when it is done, exactly as if they had found it
themselves.

## Features

- Latest releases and search for Torrent9 and World-torrent, read directly from
  the sites (all pages, infinite scroll, month selector)
- Extra sources from Prowlarr, with duplicates grouped
- Covers, synopsis, IMDb ratings and trailers
- Filters: language (MULTI, VF, VOSTFR, VO), minimum resolution, hide CAM/TS,
  hide what you already have
- One-click "Get": the series or movie is matched and added to Sonarr/Radarr
  if needed, then the release is pushed to them
- "Send to qBittorrent anyway" when Sonarr/Radarr reject a release
- Warning when a site stops publishing (usually a domain change)

## Installation

[![Open your Home Assistant instance and show the add app repository dialog with this repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fyrancillac%2Fha-torrentfr)

Or by hand:

1. In Home Assistant, go to **Settings → Apps → App store**.
2. Open the **⋮** menu (top right) → **Repositories**, add
   `https://github.com/yrancillac/ha-torrentfr` and close the dialog.
3. Find **TorrentFr** in the store and click **Install** (the image is built on
   your device, it takes a few minutes).
4. Fill in the **Configuration** tab (at least Sonarr and Radarr), start the
   app and enable **Show in sidebar**.

Requires Home Assistant OS or Supervised, on amd64 or aarch64.

## Configuration

The full option list and how everything works are in the app's
[documentation](torrent9_browser/DOCS.md) (also shown in the app's
**Documentation** tab in Home Assistant).

Minimum setup:

| Option | Example |
| --- | --- |
| `sonarr_url` / `sonarr_api_key` | `http://a0d7b954-sonarr:8989` + Sonarr → Settings → General → API Key |
| `radarr_url` / `radarr_api_key` | `http://a0d7b954-radarr:7878` + Radarr API key |
| `prowlarr_url` / `prowlarr_api_key` | Optional: reads the current site domains and adds extra indexers |
| `qbittorrent_*` | Optional: only for "Send to qBittorrent anyway" |

## Updates

Home Assistant shows an update for TorrentFr as soon as a new `version` is
pushed in [`torrent9_browser/config.yaml`](torrent9_browser/config.yaml).
See the [changelog](torrent9_browser/CHANGELOG.md).

## Disclaimer

This app only reads public web pages and talks to your own Sonarr, Radarr and
qBittorrent. You are responsible for what you download and for respecting the
law of your country.

## License

[MIT](LICENSE)
