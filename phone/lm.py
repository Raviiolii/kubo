#!/usr/bin/env python3
"""lm - resolvedor de lookmovie2 para Kubo.

Convierte "esta película/serie (imdb tt0816692)" en un HLS reproducible:

    búsqueda  /api/v1/movies/do-search/?q=        -> slug
    ficha     /movies/view/<slug>                 -> link a /movies/play/...
    reproductor /movies/play/<...>                -> id + hash + expires
    acceso    /api/v1/security/movie-access       -> m3u8 (+ subtítulos VTT)

Sin cuenta, sin captcha, sin token de sesión: lo único que caduca es el
`expires` del reproductor (~24 h), y como se pide en el momento, da igual.

Series usan /shows/... y /api/v1/security/episode-access.

    python3 lm.py tt0816692                 # película
    python3 lm.py tt0903747 1 1             # serie, temporada 1 episodio 1
"""

from __future__ import annotations

import gzip
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://www.lookmovie2.to"
CACHE = Path.home() / "agent-workspace/out/castctl/lm_cache.json"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SPANISH = ("spanish", "español", "espanol", "latino", "latam")
_LOCK = threading.Lock()


# --------------------------------------------------------------- http ----
def _get(url: str, ref: str | None = None, xhr: bool = False, timeout: int = 25) -> str:
    h = {
        "User-Agent": UA,
        "Accept-Encoding": "gzip",
        "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
    }
    if ref:
        h["Referer"] = ref
    if xhr:
        h["X-Requested-With"] = "XMLHttpRequest"
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
        if f.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def _json(url: str, ref: str = BASE + "/") -> dict:
    try:
        return json.loads(_get(url, ref=ref, xhr=True))
    except Exception:  # noqa: BLE001
        return {}


# -------------------------------------------------------------- cache ----
def cache_read() -> dict:
    try:
        return json.loads(CACHE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def cache_write(data: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(CACHE)


# ------------------------------------------------------------ búsqueda ----
def _fold(t: str) -> str:
    """minúsculas + sin acentos, para comparar títulos."""
    t = (t or "").lower()
    for a, b in zip("áàäâãéèëêíìïîóòöôõúùüûñç", "aaaaaeeeeiiiiooooouuuunc"):
        t = t.replace(a, b)
    return " ".join(t.split())


def imdb_of(slug: str) -> str:
    m = re.match(r"(\d{5,9})-", slug or "")
    return "tt" + m.group(1) if m else ""


def search(q: str, kind: str = "movie") -> list[dict]:
    """Busca en el catálogo de lookmovie (títulos en inglés)."""
    q = " ".join((q or "").split())
    if len(q) < 2:
        return []
    ep = "movies" if kind == "movie" else "shows"
    d = _json(f"{BASE}/api/v1/{ep}/do-search/?" + urllib.parse.urlencode({"q": q}))
    out = []
    for r in d.get("result") or []:
        slug = r.get("slug") or ""
        if not slug:
            continue
        out.append(
            {
                "slug": slug,
                "id": r.get("id_movie") or r.get("id_show"),
                "title": r.get("title") or "",
                "year": r.get("year"),
                "imdb": imdb_of(slug),
            }
        )
    return out


def find(imdb: str, title: str = "", kind: str = "movie", fresh: bool = False) -> dict | None:
    """Slug de lookmovie para un imdb id.

    Prefiere emparejar por imdb (exacto); si no, por título. Guarda el "no
    existe" también, para no repetir la consulta en cada tarjeta.
    """
    imdb = (imdb or "").strip()
    key = f"{kind}:{imdb or _fold(title)}"
    with _LOCK:
        data = cache_read()
        hit = data.get(key)
        fresh_enough = hit and hit.get("ts", 0) > time.time() - 3 * 86400
    if hit and not fresh:
        if hit.get("ok"):
            return hit
        if fresh_enough:
            return None

    found = None
    if imdb:
        for r in search(title or imdb, kind):
            if r["imdb"] == imdb:
                found = r
                break
    if not found and title:
        cand = search(title, kind)
        want = _fold(title)
        exact = [r for r in cand if _fold(r["title"]) == want]
        found = exact[0] if exact else None
        if not found and cand:
            first = cand[0]
            # "Interstellar Wars" no es "Interstellar": hace falta el año
            if want and _fold(first["title"]).startswith(want):
                found = first

    rec = {"ok": True, "slug": found["slug"], "imdb": found["imdb"], "ts": time.time()} if found else None
    with _LOCK:
        data = cache_read()
        data[key] = rec or {"ok": False, "ts": time.time()}
        cache_write(data)
    return rec


# ------------------------------------------------------------ reproductor ----
def _storage(html: str, var: str) -> dict:
    i = html.find(var)
    if i < 0:
        return {}
    blob = html[i : i + 200_000]
    out: dict = {}
    for field, rx in (
        ("id_movie", r"id_movie:\s*(\d+)"),
        ("id_show", r"id_show:\s*(\d+)"),
        ("hash", r"hash:\s*['\"]([^'\"]+)['\"]"),
        ("expires", r"expires:\s*(\d+)"),
    ):
        m = re.search(rx, blob)
        if m:
            out[field] = m.group(1)
    out["_blob"] = blob
    return out


def _episodes(blob: str) -> list[dict]:
    out = []
    for m in re.finditer(
        r"id_episode:\s*(\d+).*?episode:\s*'(\d+)'.*?season:\s*'(\d+)'", blob, re.S
    ):
        out.append({"id": m.group(1), "episode": int(m.group(2)), "season": int(m.group(3))})
    return out


def _pick(streams: dict) -> str:
    for q in ("1080p", "720p", "480p", "360p"):
        if streams.get(q):
            return streams[q]
    for v in streams.values():
        if v:
            return v
    return ""


def _subs(items: list[dict]) -> list[dict]:
    out = []
    for s in items or []:
        f = s.get("file") or ""
        if isinstance(f, list):  # en episodios viene una lista por fuente
            f = next((x for x in f if isinstance(x, str) and x), "")
        if not isinstance(f, str) or not f:
            continue
        out.append(
            {
                "lang": s.get("language") or "",
                "url": f if f.startswith("http") else BASE + f,
                "es": (s.get("language") or "").lower() in SPANISH,
            }
        )
    out.sort(key=lambda s: (not s["es"], s["lang"]))
    return out


def stream(slug: str, kind: str = "movie", season: int = 1, episode: int = 1) -> dict:
    """Devuelve {url, subs, title, season, episode} para castear."""
    view = f"{BASE}/{'movies' if kind == 'movie' else 'shows'}/view/{slug}"
    html = _get(view)
    m = re.search(r'href="(/(?:movies|shows)/play/[^"]+)"', html)
    if not m:
        raise RuntimeError("sin enlace de reproducción")
    play_url = m.group(1)
    page = _get(BASE + play_url, ref=view)
    st = _storage(page, "movie_storage" if kind == "movie" else "show_storage")
    if not st.get("hash"):
        raise RuntimeError("sin hash de reproducción")

    if kind == "movie":
        acc = _json(
            f"{BASE}/api/v1/security/movie-access?id_movie={st.get('id_movie')}"
            f"&hash={st['hash']}&expires={st['expires']}",
            ref=BASE + play_url,
        )
    else:
        eps = _episodes(st.get("_blob") or "")
        want = [e for e in eps if e["season"] == int(season) and e["episode"] == int(episode)]
        if not want:
            want = eps[:1]
        if not want:
            raise RuntimeError("sin episodios")
        acc = _json(
            f"{BASE}/api/v1/security/episode-access?id_episode={want[0]['id']}"
            f"&hash={st['hash']}&expires={st['expires']}",
            ref=BASE + play_url,
        )

    if not acc.get("success"):
        raise RuntimeError(acc.get("message") or "sin acceso al stream")
    url = _pick(acc.get("streams") or {})
    if not url:
        raise RuntimeError("sin stream disponible")

    title = ""
    mt = re.search(r"<title>([^<]*)</title>", page)
    if mt:
        title = mt.group(1)
    return {
        "url": url,
        "subs": _subs(acc.get("subtitles") or []),
        "title": title,
        "season": season if kind != "movie" else None,
        "episode": episode if kind != "movie" else None,
        "referer": BASE + "/",
    }


def play(imdb: str, title: str = "", kind: str = "movie", season: int = 1, episode: int = 1) -> dict:
    """imdb/título -> stream listo para el proxy. Levanta RuntimeError si no está."""
    hit = find(imdb, title, kind)
    if not hit:
        raise RuntimeError("no está en la videoteca")
    return stream(hit["slug"], kind, season, episode)


def check(imdb: str, title: str = "", kind: str = "movie") -> bool:
    return bool(find(imdb, title, kind))


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        raise SystemExit(0)
    imdb = args[0]
    kind = "show" if len(args) > 2 else "movie"
    t = ""
    try:
        t = _get(BASE + "/")  # calienta cookies
    except Exception:  # noqa: BLE001
        pass
    s, e = (int(args[1]), int(args[2])) if kind == "show" else (1, 1)
    r = play(imdb, "", kind, s, e)
    print("url:", r["url"][:160])
    print("subs:", [(x["lang"], x["es"]) for x in r["subs"][:6]])
