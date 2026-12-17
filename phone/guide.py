#!/usr/bin/env python3
"""guide - buscador unificado de Kubo.

Una sola caja de texto en el teléfono: escribes un título y dice en qué
servicio está disponible **en México**, si es gratis con anuncios o de paga, y
te deja abrir la app de la tele con un toque.

Los datos son metadatos públicos de JustWatch (el mismo catálogo que usan las
búsquedas de "dónde ver"). Kubo no aloja nada: manda a la app oficial.

    python3 guide.py "interestelar"
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request
from functools import lru_cache
from pathlib import Path

CACHE_DIR = Path(os.environ.get("KUBO_CACHE", str(Path.home() / "agent-workspace/out/castctl")))
CACHE = CACHE_DIR / "guide_cache.json"
API = "https://apis.justwatch.com/graphql"

# clearName de JustWatch -> id de la app en la Roku TV (ver /query/apps).
ROKU_APPS = {
    "netflix": "12",
    "amazon prime video": "13",
    "amazon prime video with ads": "13",
    "amazon video": "13",
    "prime video": "13",
    "disney plus": "291097",
    "disney+": "291097",
    "hbo max": "61322",
    "hbo max amazon channel": "61322",
    "max": "61322",
    "youtube": "837",
    "tubi tv": "41468",
    "tubi": "41468",
    "pluto tv": "252585",
    "vix": "552828",
    "vix gratis": "552828",
    "vix premium": "552828",
    "apple tv": "551012",
    "apple tv store": "551012",
    "apple tv+": "551012",
    "the roku channel": "151908",
    "canela.tv": "584171",
    "universal+": "781423",
}

# Etiquetas cortas para la interfaz.
SHORT = {
    "Netflix": "Netflix",
    "Amazon Prime Video": "Prime",
    "Amazon Prime Video with Ads": "Prime",
    "Amazon Video": "Prime",
    "Disney Plus": "Disney+",
    "HBO Max": "HBO Max",
    "HBO Max Amazon Channel": "HBO Max",
    "Max": "Max",
    "Tubi TV": "Tubi",
    "Tubi": "Tubi",
    "Pluto TV": "Pluto",
    "ViX": "ViX",
    "ViX Gratis": "ViX",
    "Apple TV": "Apple TV",
    "Apple TV Store": "Apple TV",
    "The Roku Channel": "Roku",
    "Canela.TV": "Canela",
    "Universal+": "Universal+",
    "YouTube": "YouTube",
    "Plex": "Plex",
}

# Orden: primero lo que se ve gratis, luego suscripción, al final renta/compra.
ORDER = {"FREE": 0, "ADS": 1, "FLATRATE": 2, "RENT": 3, "BUY": 4}

# Escaparates: (shortName de JustWatch, etiqueta, app de la tele, gratis?)
PROVIDERS = [
    ("nfx", "Netflix", "12", False),
    ("mxx", "HBO Max", "61322", False),
    ("dnp", "Disney+", "291097", False),
    ("prv", "Prime", "13", False),
    ("pmp", "Paramount+", None, False),
    ("atp", "Apple TV", "551012", False),
    ("vix", "ViX", "552828", True),
    ("tbv", "Tubi", "41468", True),
    ("ptv", "Pluto TV", "252585", True),
    ("plx", "Plex", None, True),
]

BY_PROVIDER = """
query B($c: Country!, $l: Language!, $l2: Language!, $n: Int!, $o: Int!, $p: [String!]) {
  popularTitles(country: $c, first: $n, offset: $o, sortBy: POPULAR, filter: {packages: $p}) {
    totalCount
    edges {
      node {
        objectType
        content(country: $c, language: $l) {
          title
          originalYear: originalReleaseYear
          originalTitle
          shortDescription
          posterUrl
          externalIds { imdbId tmdbId }
        }
        en: content(country: $c, language: $l2) { title }
        offers(country: $c, platform: WEB) {
          monetizationType
          standardWebURL
          package { clearName }
        }
      }
    }
  }
}
"""

POPULAR_QUERY = """
query P($c: Country!, $l: Language!, $l2: Language!, $n: Int!) {
  popularTitles(country: $c, first: $n, sortBy: POPULAR) {
    edges {
      node {
        objectType
        content(country: $c, language: $l) {
          title
          originalYear: originalReleaseYear
          originalTitle
          shortDescription
          posterUrl
          externalIds { imdbId tmdbId }
        }
        en: content(country: $c, language: $l2) { title }
        offers(country: $c, platform: WEB) {
          monetizationType
          standardWebURL
          package { clearName }
        }
      }
    }
  }
}
"""

QUERY = """
query S($c: Country!, $l: Language!, $l2: Language!, $q: String!, $n: Int!) {
  popularTitles(country: $c, first: $n, filter: {searchQuery: $q}) {
    edges {
      node {
        objectType
        content(country: $c, language: $l) {
          title
          originalYear: originalReleaseYear
          originalTitle
          shortDescription
          posterUrl
          externalIds { imdbId tmdbId }
        }
        en: content(country: $c, language: $l2) { title }
        offers(country: $c, platform: WEB) {
          monetizationType
          standardWebURL
          package { clearName }
        }
      }
    }
  }
}
"""


def _post(payload: dict) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def canon(name: str) -> str:
    """Normaliza los clearName de JustWatch: 'VIX ', 'Netflix Standard with Ads'…"""
    n = " ".join((name or "").lower().split())
    for tail in (
        " premium amazon channel",
        " amazon channel",
        " standard with ads",
        " basic with ads",
        " with ads",
        " (with ads)",
        " ad tier",
    ):
        if n.endswith(tail):
            n = n[: -len(tail)].strip()
    return n


def app_for(name: str) -> str | None:
    n = canon(name)
    if n in ROKU_APPS:
        return ROKU_APPS[n]
    # "hbo max premium amazon channel" -> se ve dentro de Prime Video
    if "amazon channel" in (name or "").lower():
        return ROKU_APPS.get("amazon prime video")
    return None


def label(name: str) -> str:
    n = canon(name)
    for k, v in SHORT.items():
        if canon(k) == n:
            return v
    clean = " ".join((name or "").split())
    for tail in (" Amazon Channel", " Standard with Ads", " with Ads", " Premium Amazon Channel"):
        if clean.endswith(tail):
            clean = clean[: -len(tail)]
    return clean


PROMO = re.compile(
    r"(¿Buscas películas y series gratis.*?(Google|google)|Ver\s*.?cineo[^.]*?Google)", re.S
)
INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")


def clean(t: str) -> str:
    """JustWatch mete publicidad de 'vercineo' en algunas sinopsis."""
    t = INVISIBLE.sub("", t or "")
    t = PROMO.sub(" ", t)
    return " ".join(t.split())


def poster(url: str | None) -> str:
    """JustWatch devuelve una plantilla: /poster/ID/{profile}/slug.{format}"""
    if not url:
        return ""
    return "https://images.justwatch.com" + url.replace("{profile}", "s332").replace("{format}", "jpg")


def offerings(offers: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for o in offers or []:
        name = (o.get("package") or {}).get("clearName") or ""
        if not name.strip():
            continue
        kind = o.get("monetizationType") or ""
        key = (kind, canon(name))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "type": kind,
                "provider": label(name),
                "url": o.get("standardWebURL") or "",
                "app": app_for(name),
            }
        )
    out.sort(key=lambda o: (ORDER.get(o["type"], 9), o["provider"]))
    # Dos nombres distintos de JustWatch pueden ser la misma app ("Apple TV" y
    # "Apple TV Store"): para el usuario es un solo botón.
    uniq: list[dict] = []
    seen2: set[tuple[str, str]] = set()
    for o in out:
        k = (o["type"], o["provider"])
        if k in seen2:
            continue
        seen2.add(k)
        uniq.append(o)
    return uniq


# Caché con caducidad: en un servidor 24/7 un lru_cache congela "lo popular"
# hasta el siguiente reinicio. Tendencias=3 h, bûsqueda=24 h.
_TTL_CACHE: dict = {}
_TTL_LOCK = threading.Lock()


def _ttl_cached(name: str, ttl: float, fn):
    now = time.time()
    with _TTL_LOCK:
        hit = _TTL_CACHE.get(name)
        if hit and hit[0] > now - ttl:
            return hit[1]
    val = fn()
    with _TTL_LOCK:
        _TTL_CACHE[name] = (now, val)
    return val


def _search_cached(q: str, n: int) -> tuple:
    def go():
        data = _post({"query": QUERY, "variables": {"c": "MX", "l": "es", "l2": "en", "q": q, "n": n}})
        edges = ((data.get("data") or {}).get("popularTitles") or {}).get("edges") or []
        return _shape(edges)
    return _ttl_cached(f"search:{q}:{n}", 86400, go)


def popular(n: int = 24) -> tuple:
    """Lo más visto en México, de todas las plataformas."""
    def go():
        data = _post({"query": POPULAR_QUERY, "variables": {"c": "MX", "l": "es", "l2": "en", "n": n}})
        edges = ((data.get("data") or {}).get("popularTitles") or {}).get("edges") or []
        return _shape(edges)
    return _ttl_cached(f"popular:{n}", 3 * 3600, go)


def _shape(edges: list[dict]) -> tuple:
    out = []
    for e in edges:
        node = e.get("node") or {}
        content = node.get("content") or {}
        title = " ".join((content.get("title") or "").split())
        if not title:
            continue
        offs = offerings(node.get("offers"))
        ext = content.get("externalIds") or {}
        out.append(
            {
                "title": title,
                "en": " ".join(((node.get("en") or {}).get("title") or content.get("originalTitle") or title).split()),
                "imdb": ext.get("imdbId") or "",
                "tmdb": ext.get("tmdbId") or "",
                "year": content.get("originalYear"),
                "type": node.get("objectType"),
                "overview": clean(content.get("shortDescription") or "")[:220],
                "poster": poster(content.get("posterUrl")),
                "offers": offs,
                "free": any(o["type"] in ("FREE", "ADS") for o in offs),
                "apps": sorted({o["app"] for o in offs if o["app"]}),
            }
        )
    return tuple(out)


def search(q: str, n: int = 12, fresh: bool = False) -> list[dict]:
    """fresh=True se salta la caché: para preguntar "¿ya está gratis?"."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    if fresh:
        return _search_live(q, n)
    try:
        return list(_search_cached(q.lower(), n))
    except Exception:  # noqa: BLE001
        return []


def _search_live(q: str, n: int) -> list[dict]:
    try:
        data = _post({"query": QUERY, "variables": {"c": "MX", "l": "es", "l2": "en", "q": q, "n": n}})
    except Exception:  # noqa: BLE001
        return []
    edges = ((data.get("data") or {}).get("popularTitles") or {}).get("edges") or []
    return list(_shape(edges))


def norm_title(t: str) -> str:
    t = (t or "").lower()
    for ch in "áàäâãéèëêíìïîóòöôõúùüûñç:;,.!?'\"()-–—":
        t = t.replace(ch, " " if ch in ":;,.!?'\"()-–—" else ch)
    return " ".join(t.split())


def availability(title: str) -> dict | None:
    """¿Se puede ver gratis hoy? Busca el título exacto y resume sus ofertas."""
    want = norm_title(title)
    best = None
    for item in _search_live(title, 8):
        if norm_title(item["title"]) == want:
            best = item
            break
    if best is None:
        return None
    free = [o for o in best["offers"] if o["type"] in ("FREE", "ADS")]
    return {
        "title": best["title"],
        "year": best.get("year"),
        "type": best.get("type"),
        "overview": best.get("overview"),
        "poster": best.get("poster"),
        "free": bool(free),
        "where": free[0]["provider"] if free else "",
        "offers": best["offers"],
        "apps": best["apps"],
    }


def trending(n: int = 24) -> list[dict]:
    try:
        return [x for x in popular(n) if x["offers"]]
    except Exception:  # noqa: BLE001
        return []


def _provider_cached(short: str, n: int) -> tuple:
    def go():
        data = _post({"query": BY_PROVIDER, "variables": {"c": "MX", "l": "es", "l2": "en", "n": n, "o": 0, "p": [short]}})
        edges = ((data.get("data") or {}).get("popularTitles") or {}).get("edges") or []
        return _shape(edges)
    return _ttl_cached(f"prov:{short}:{n}", 3 * 3600, go)


def by_provider(short: str, n: int = 24) -> list[dict]:
    """Lo más visto *dentro* de una plataforma: el estante de cada servicio."""
    known = {p[0] for p in PROVIDERS}
    if short not in known:
        return []
    try:
        return [x for x in _provider_cached(short, n) if x["offers"]]
    except Exception:  # noqa: BLE001
        return []


BROWSE = """
query B($c: Country!, $l: Language!, $l2: Language!, $n: Int!, $o: Int!, $p: [String!], $q: String) {
  popularTitles(country: $c, first: $n, offset: $o, sortBy: POPULAR, filter: {packages: $p, searchQuery: $q}) {
    totalCount
    edges {
      node {
        objectType
        content(country: $c, language: $l) {
          title
          originalYear: originalReleaseYear
          originalTitle
          shortDescription
          posterUrl
          externalIds { imdbId tmdbId }
        }
        en: content(country: $c, language: $l2) { title }
        offers(country: $c, platform: WEB) {
          monetizationType
          standardWebURL
          package { clearName }
        }
      }
    }
  }
}
"""


@lru_cache(maxsize=256)
def _browse_cached(short: str, offset: int, n: int, q: str) -> tuple:
    data = _post(
        {
            "query": BROWSE,
            "variables": {
                "c": "MX",
                "l": "es",
                "l2": "en",
                "n": n,
                "o": offset,
                "p": [short],
                "q": q or None,
            },
        }
    )
    block = ((data.get("data") or {}).get("popularTitles") or {})
    return block.get("totalCount") or 0, _shape(block.get("edges") or [])


def browse(short: str, offset: int = 0, n: int = 42, q: str = "") -> dict:
    """El catálogo completo de una plataforma, por páginas (para la app)."""
    known = {p[0] for p in PROVIDERS}
    if short not in known:
        return {"items": [], "total": 0, "offset": offset}
    try:
        total, items = _browse_cached(short, max(0, offset), max(1, min(60, n)), (q or "").strip().lower())
    except Exception:  # noqa: BLE001
        return {"items": [], "total": 0, "offset": offset, "error": "sin datos"}
    return {"items": list(items), "total": total, "offset": offset}


def provider_list() -> list[dict]:
    return [{"id": s, "name": name, "app": app, "free": free} for s, name, app, free in PROVIDERS]


# Géneros (slugs cortos reales de JustWatch: drm/cmy/hrr/… verificados en vivo).
# (géneros, object_types) — None en ambos = todo el catálogo MX por popularidad.
GENRE_FILTERS: dict[str, tuple] = {
    "peliculas":    (None, ["MOVIE"]),
    "series":       (None, ["SHOW"]),
    "documentales": (["doc"], None),
    "drama":        (["drm"], None),
    "comedia":      (["cmy"], None),
    "terror":       (["hrr"], None),
    "scifi":        (["scf"], None),
    "accion":       (["act"], None),
    "animacion":    (["ani"], None),
    "romance":      (["rma"], None),
    "infantil":     (["fml"], None),
    "musica":       (["msc"], None),
    "historia":     (["hst"], None),
    "fantasia":     (["fnt"], None),
}

GBROWSE = """
query GB($c: Country!, $l: Language!, $l2: Language!, $n: Int!, $o: Int!, $g: [String!], $ots: [ObjectType!]) {
  popularTitles(country: $c, first: $n, offset: $o, sortBy: POPULAR, filter: {genres: $g, objectTypes: $ots}) {
    totalCount
    edges {
      node {
        objectType
        content(country: $c, language: $l) {
          title
          originalYear: originalReleaseYear
          originalTitle
          shortDescription
          posterUrl
          externalIds { imdbId tmdbId }
        }
        en: content(country: $c, language: $l2) { title }
        offers(country: $c, platform: WEB) {
          monetizationType
          standardWebURL
          package { clearName }
        }
      }
    }
  }
}
"""


def browse_genre(key: str, offset: int = 0, n: int = 42) -> dict:
    """Catálogo paginado por género o tipo (para las categorías de inicio)."""
    if key not in GENRE_FILTERS:
        return {"items": [], "total": 0, "offset": offset, "error": "género desconocido"}
    genres, types = GENRE_FILTERS[key]

    def fetch():
        data = _post(
            {
                "query": GBROWSE,
                "variables": {
                    "c": "MX", "l": "es", "l2": "en",
                    "n": max(1, min(60, n)), "o": max(0, offset),
                    "g": genres, "ots": types,
                },
            }
        )
        block = ((data.get("data") or {}).get("popularTitles") or {})
        return block.get("totalCount") or 0, _shape(block.get("edges") or [])

    try:
        total, items = _ttl_cached(f"gb:{key}:{offset}:{n}", 3 * 3600, fetch)
    except Exception:  # noqa: BLE001
        return {"items": [], "total": 0, "offset": offset, "error": "sin datos"}
    return {"items": list(items), "total": total, "offset": offset}


def warm() -> None:
    """Deja la caché caliente para que la primera búsqueda no tarde."""
    for t in ("interstellar", "coco", "el chavo", "novela", "terror"):
        search(t, 6)


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "interestelar"
    for r in search(q):
        free = " [GRATIS]" if r["free"] else ""
        print(f"{r['title']} ({r['year']}) {r['type']}{free}")
        for o in r["offers"][:6]:
            print(f"    {o['type']:<8} {o['provider']:<12} app={o['app']}")
