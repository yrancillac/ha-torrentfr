"""Remove a movie from Radarr after it was deleted in Emby.

Install: copy to /config/pyscript/ (pyscript reloads it by itself).
Called by an HA automation that receives Emby's "library.deleted" webhook.
No secret in this file: the Radarr URL and API key come from the call.
"""

@pyscript_executor
def _radarr_request(method, url, api_key):
    import json
    import urllib.request

    req = urllib.request.Request(url, method=method, headers={"X-Api-Key": api_key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else None


@pyscript_executor
def _folder_has_video(path):
    import os

    video_ext = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv", ".iso", ".m2ts")
    if not path or not os.path.isdir(path):
        return False
    for _root, _dirs, files in os.walk(path):
        for name in files:
            if name.lower().endswith(video_ext):
                return True
    return False


def _norm(path):
    return (path or "").replace("\\", "/").rstrip("/").lower()


@service(supports_response="optional")
def radarr_delete_movie(
    radarr_url=None,
    api_key=None,
    tmdb_id=None,
    imdb_id=None,
    path=None,
    title=None,
    add_exclusion=True,
    dry_run=False,
):
    """yaml
name: Remove a movie from Radarr
description: Finds the movie in Radarr (TMDB id, IMDb id or folder) and deletes it with its files, unless a video file is still on disk.
fields:
  radarr_url: {description: "e.g. http://192.168.50.135:7878", required: true, selector: {text: {}}}
  api_key: {description: Radarr API key, required: true, selector: {text: {}}}
  tmdb_id: {selector: {text: {}}}
  imdb_id: {selector: {text: {}}}
  path: {description: Path Emby gave for the deleted item, selector: {text: {}}}
  title: {selector: {text: {}}}
  add_exclusion: {description: Block Radarr lists from adding it again, default: true, selector: {boolean: {}}}
  dry_run: {description: Only report what would be deleted, default: false, selector: {boolean: {}}}
"""
    base = (radarr_url or "").rstrip("/") + "/api/v3"
    tmdb_id = str(tmdb_id or "").strip()
    imdb_id = str(imdb_id or "").strip().lower()
    movie = None

    if tmdb_id.isdigit():
        found = _radarr_request("GET", f"{base}/movie?tmdbId={tmdb_id}", api_key) or []
        movie = found[0] if found else None

    if movie is None and (imdb_id or path):
        all_movies = _radarr_request("GET", f"{base}/movie", api_key) or []
        emby_path = _norm(path)
        for m in all_movies:
            if imdb_id and (m.get("imdbId") or "").lower() == imdb_id:
                movie = m
                break
            file_path = _norm((m.get("movieFile") or {}).get("path"))
            folder = _norm(m.get("path"))
            if emby_path and (emby_path == file_path or emby_path == folder or (folder and emby_path.startswith(folder + "/"))):
                movie = m
                break

    if movie is None:
        log.info(f"emby_radarr_cleanup: not in Radarr: {title} tmdb={tmdb_id} imdb={imdb_id} path={path}")
        return {"result": "not_found", "title": title}

    name = f"{movie.get('title')} ({movie.get('year')})"
    # A video still on disk means Emby only lost track of the file
    # (Radarr upgrade or rename), not that the movie was deleted.
    if _folder_has_video(movie.get("path")):
        log.warning(f"emby_radarr_cleanup: kept {name}, a video file is still in {movie.get('path')}")
        return {"result": "kept_file_on_disk", "title": name, "path": movie.get("path")}

    if dry_run:
        return {"result": "would_delete", "title": name, "radarr_id": movie["id"]}

    exclusion = "true" if add_exclusion else "false"
    _radarr_request("DELETE", f"{base}/movie/{movie['id']}?deleteFiles=true&addImportExclusion={exclusion}", api_key)
    log.warning(f"emby_radarr_cleanup: deleted {name} from Radarr (exclusion={exclusion})")
    return {"result": "deleted", "title": name, "radarr_id": movie["id"]}
