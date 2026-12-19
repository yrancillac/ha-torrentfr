"""Thin async clients for the Prowlarr, Sonarr and Radarr REST APIs."""
from __future__ import annotations

from typing import Any

import httpx


class ArrError(Exception):
    """Readable error raised for any upstream failure."""


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(data, list):  # FluentValidation errors
        return "; ".join(str(e.get("errorMessage", e)) for e in data if isinstance(e, dict)) or str(data)[:200]
    if isinstance(data, dict):
        return str(data.get("message") or data.get("error") or data)[:200]
    return str(data)[:200]


class ArrClient:
    def __init__(self, name: str, base_url: str, api_key: str, api_version: str, http: httpx.AsyncClient):
        self.name = name
        self.root = (base_url or "").rstrip("/")
        self.base = f"{self.root}/api/{api_version}"
        self.api_key = api_key or ""
        self.http = http

    @property
    def configured(self) -> bool:
        return bool(self.root) and bool(self.api_key) and "change-me" not in self.root

    async def request(self, method: str, path: str, *, params: Any = None, json: Any = None,
                      timeout: float = 30) -> Any:
        if not self.configured:
            raise ArrError(f"{self.name} is not configured (URL and API key in the add-on options)")
        try:
            resp = await self.http.request(
                method, self.base + path, params=params, json=json,
                headers={"X-Api-Key": self.api_key}, timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise ArrError(f"{self.name}: cannot reach {self.root} ({exc.__class__.__name__})") from exc
        if resp.status_code >= 400:
            raise ArrError(f"{self.name}: HTTP {resp.status_code} on {path}: {_error_text(resp)}")
        if not resp.content:
            return None
        return resp.json()

    async def get(self, path: str, **kw) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, json: Any, **kw) -> Any:
        return await self.request("POST", path, json=json, **kw)

    async def put(self, path: str, json: Any, **kw) -> Any:
        return await self.request("PUT", path, json=json, **kw)

    # --- shared helpers (same API shape on Sonarr and Radarr) -------------

    async def resolve_quality_profile(self, wanted: str | None) -> int:
        profiles = await self.get("/qualityprofile")
        if not profiles:
            raise ArrError(f"{self.name}: no quality profile found")
        if wanted:
            for prof in profiles:
                if prof["name"].lower() == wanted.lower():
                    return prof["id"]
            raise ArrError(f"{self.name}: quality profile '{wanted}' not found "
                           f"(available: {', '.join(p['name'] for p in profiles)})")
        return profiles[0]["id"]

    async def resolve_root_folder(self, wanted: str | None) -> str:
        folders = await self.get("/rootfolder")
        if not folders:
            raise ArrError(f"{self.name}: no root folder configured")
        if wanted:
            for f in folders:
                if f["path"].rstrip("/") == wanted.rstrip("/"):
                    return f["path"]
            raise ArrError(f"{self.name}: root folder '{wanted}' not found "
                           f"(available: {', '.join(f['path'] for f in folders)})")
        return folders[0]["path"]


class QBittorrent:
    """Minimal qBittorrent Web API v2 client (login + add magnet)."""

    def __init__(self, base_url: str, username: str, password: str, http: httpx.AsyncClient):
        self.root = (base_url or "").rstrip("/")
        self.username, self.password, self.http = username, password, http
        self.cookies: dict[str, str] = {}

    @property
    def configured(self) -> bool:
        return bool(self.root) and "change-me" not in self.root

    def _headers(self) -> dict[str, str]:
        return {"Referer": self.root + "/", "Origin": self.root}

    async def login(self) -> None:
        try:
            resp = await self.http.post(f"{self.root}/api/v2/auth/login", headers=self._headers(),
                                        data={"username": self.username, "password": self.password}, timeout=20)
        except httpx.HTTPError as exc:
            raise ArrError(f"qBittorrent: cannot reach {self.root} ({exc.__class__.__name__})") from exc
        if resp.status_code == 403:
            raise ArrError("qBittorrent: login refused (IP banned after too many failures?)")
        body = resp.text.strip()[:120]
        if "fail" in body.lower():
            raise ArrError(f"qBittorrent: wrong username or password (login at {self.root} answered “{body}”)")
        if resp.status_code >= 400:
            raise ArrError(f"qBittorrent: login refused, HTTP {resp.status_code} “{body}” at {self.root}. "
                           "Check http/https, the port and the Web UI credentials (same as in Sonarr's "
                           "download client settings).")
        self.cookies = dict(resp.cookies)

    async def add_magnet(self, magnet: str, category: str, rename: str | None = None) -> None:
        fields = {"urls": (None, magnet), "category": (None, category)}
        if rename:
            fields["rename"] = (None, rename)
        # First try without logging in: the HA qBittorrent add-on whitelists the
        # local/Supervisor subnets, so no password may be needed at all.
        for attempt in range(2):
            if attempt:
                await self.login()
            try:
                resp = await self.http.post(f"{self.root}/api/v2/torrents/add", headers=self._headers(),
                                            cookies=self.cookies, files=fields, timeout=30)
            except httpx.HTTPError as exc:
                raise ArrError(f"qBittorrent: cannot reach {self.root} ({exc.__class__.__name__})") from exc
            if resp.status_code in (401, 403) and not attempt:
                continue  # not whitelisted or session expired: log in, then retry
            if resp.status_code >= 400 or resp.text.strip().lower().startswith("fail"):
                raise ArrError(f"qBittorrent: HTTP {resp.status_code} {resp.text[:120]}")
            return
