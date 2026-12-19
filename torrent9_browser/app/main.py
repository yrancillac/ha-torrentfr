"""Torrent9 Browser - Home Assistant add-on (Starlette + HTMX)."""
from __future__ import annotations

import logging
import re
from datetime import date
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from clients import ArrError
from core import Filters, GrabResult, Service
from parser import LANG_CHOICES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=BASE / "templates")
# Cache-busting token for static files: changes whenever the add-on is rebuilt/updated.
ASSET_VERSION = str(int(max((BASE / "static" / f).stat().st_mtime for f in ("style.css", "htmx.min.js"))))
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
service: Service | None = None


@asynccontextmanager
async def lifespan(app):
    global service
    service = Service()
    yield
    await service.http.aclose()


def ingress_base(request: Request) -> str:
    # Home Assistant ingress serves the add-on under /api/hassio_ingress/<token>
    return request.headers.get("X-Ingress-Path", "").rstrip("/")


def read_filters(request: Request) -> Filters:
    qp = request.query_params
    return Filters(
        q=qp.get("q", "")[:200],
        kind=qp.get("kind", "all"),
        langs=[lang for lang in qp.getlist("langs") if lang in LANG_CHOICES],
        pack=qp.get("pack", "all"),
        hide_downloaded=qp.get("hide_downloaded") == "1",
        hide_cam=qp.get("hide_cam") == "1",
        group=qp.get("group") == "1",
        month=qp.get("month", "") if re.fullmatch(r"\d{4}-\d{2}", qp.get("month", "")) else "",
        pages=int(qp.get("pages", "1")) if qp.get("pages", "1").isdigit() else 1,
    )


async def index(request: Request):
    today = date.today()
    months = []
    y, m = today.year, today.month
    for _ in range(48):
        months.append((f"{y}-{m:02d}", f"{MONTHS[m - 1]} {y}"))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return templates.TemplateResponse(request, "index.html", {
        "base": ingress_base(request), "f": service.default_filters(), "lang_choices": LANG_CHOICES,
        "months": months, "v": ASSET_VERSION,
    })


async def releases(request: Request):
    f = read_filters(request)
    refresh = request.query_params.get("refresh") == "1"
    ctx = {"error": None, "warnings": [], "groups": [], "shown": 0, "hidden": 0, "more": False, "f": f}
    try:
        rels, more = await service.fetch_releases(f, refresh=refresh)
    except ArrError as exc:
        ctx["error"] = str(exc)
        return templates.TemplateResponse(request, "_results.html", ctx)
    lib = await service.library(refresh=refresh)
    ctx["warnings"] = list(lib.warnings) + list(service.last_warnings)
    try:
        await service.annotate(rels, lib)
    except ArrError as exc:
        ctx["warnings"].append(str(exc))
    visible = [r for r in rels if service.passes(r, f)]
    sources: dict[str, int] = {}
    for r in rels:
        for src in r.sources:
            sources[src.name] = sources.get(src.name, 0) + 1
    if service.extra_indexers_configured:
        for name in service.source_counts:
            sources.setdefault(name, 0)
    groups = service.group(visible, f.group)
    await service.prefetch_descriptions(groups)
    ctx.update(groups=groups, shown=len(visible),
               hidden=len(rels) - len(visible), more=more, sources=sources)
    return templates.TemplateResponse(request, "_results.html", ctx)


async def describe(request: Request):
    rel = service.releases.get(request.query_params.get("id", ""))
    if rel is None:
        return HTMLResponse('<p class="muted">Release expired, refresh the list.</p>')
    try:
        det = await service.describe(rel)
    except ArrError as exc:
        return HTMLResponse(f'<p class="muted">{escape(str(exc))}</p>')
    if not det.description:
        return HTMLResponse('<p class="muted">No description available.</p>')
    return HTMLResponse(f"<p>{escape(det.description)}</p>")


async def meta(request: Request):
    rel = service.releases.get(request.query_params.get("id", ""))
    if rel is None:
        return HTMLResponse("")
    m = await service.meta(rel)
    if not m.rating:
        return HTMLResponse("")
    label = "IMDb" if m.source == "IMDb" else "★"
    votes = f" · {m.votes:,} votes".replace(",", " ") if m.votes else ""
    href = f"https://www.imdb.com/title/{m.imdb_id}/" if m.imdb_id else None
    badge = f'<span class="tag rating {m.source.lower()}" title="{escape(m.source)} rating{votes}">{label} {m.rating:.1f}</span>'
    if href:
        badge = f'<a href="{href}" target="_blank" rel="noopener noreferrer" class="rating-link">{badge}</a>'
    return HTMLResponse(badge)


async def trailer(request: Request):
    rel = service.releases.get(request.query_params.get("id", ""))
    if rel is None:
        return HTMLResponse("")
    m, query = await service.trailer(rel)
    return templates.TemplateResponse(request, "_trailer.html", {"m": m, "rel": rel, "query": query})


async def poster(request: Request):
    rel = service.releases.get(request.query_params.get("id", ""))
    data = await service.poster(rel) if rel else None
    if not data:
        return Response(status_code=404)
    ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
    return Response(data, media_type=ctype, headers={"Cache-Control": "max-age=604800"})


def _release_or_error(request: Request, rid: str):
    rel = service.releases.get(rid)
    if rel is None:
        return None, templates.TemplateResponse(request, "_modal.html", {
            "mode": "result", "res": GrabResult(False, "Release expired", ["Refresh the list and try again."])})
    return rel, None


async def lookup(request: Request):
    rel, err = _release_or_error(request, request.query_params.get("id", ""))
    if err:
        return err
    need = await service.candidates(rel, request.query_params.get("term"))
    return templates.TemplateResponse(request, "_modal.html", {"mode": "match", "rel": rel, "need": need})


async def grab(request: Request):
    form = await request.form()
    rel, err = _release_or_error(request, str(form.get("id", "")))
    if err:
        return err
    target = form.get("target_id")
    result = await service.grab(rel, int(target) if target and str(target).isdigit() else None)
    if isinstance(result, GrabResult) and result.ok:
        return toast(request, result, rel)
    if isinstance(result, GrabResult):
        return templates.TemplateResponse(request, "_modal.html", {"mode": "result", "res": result, "rel": rel})
    return templates.TemplateResponse(request, "_modal.html", {"mode": "match", "rel": rel, "need": result})


async def force(request: Request):
    form = await request.form()
    rel, err = _release_or_error(request, str(form.get("id", "")))
    if err:
        return err
    result = await service.force(rel)
    if result.ok:
        return toast(request, result, rel)
    return templates.TemplateResponse(request, "_modal.html", {"mode": "result", "res": result, "rel": rel})


def toast(request: Request, result: GrabResult, rel):
    """Success: small notification bottom-right instead of a modal (htmx retarget),
    plus out-of-band updates closing the modal and flagging the release row."""
    resp = templates.TemplateResponse(request, "_toast.html", {"res": result, "rel": rel})
    resp.headers["HX-Retarget"] = "#toasts"
    resp.headers["HX-Reswap"] = "beforeend"
    return resp


async def health(request: Request):
    return HTMLResponse("ok")


app = Starlette(
    routes=[
        Route("/", index),
        Route("/releases", releases),
        Route("/lookup", lookup),
        Route("/describe", describe),
        Route("/poster", poster),
        Route("/meta", meta),
        Route("/trailer", trailer),
        Route("/grab", grab, methods=["POST"]),
        Route("/force", force, methods=["POST"]),
        Route("/health", health),
        Mount("/static", StaticFiles(directory=BASE / "static"), name="static"),
    ],
    lifespan=lifespan,
)
