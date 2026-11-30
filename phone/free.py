#!/usr/bin/env python3
"""free - el catálogo que sí se puede ver aquí, gratis y en español.

Pluto TV publica su videoteca completa por API: ~2 200 películas y ~1 500
series en español, cada una con su URL HLS lista para el Chromecast. No hace
falta cuenta, ni anuncios de terceros, ni abrir la app del Roku: Kubo resuelve
el episodio y lo manda a la tele.

    free.py list                 # primeras 20
    free.py search chavo         # buscar
    free.py play <id|nombre>     # imprimir la URL que se le mandaría al dongle
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import re
import urllib.request
from functools import lru_cache
from pathlib import Path

CACHE_DIR = Path(os.environ.get("KUBO_CACHE", str(Path.home() / "agent-workspace/out/castctl")))
CACHE = CACHE_DIR / "pluto_vod_es.json"
CACHE_TTL = 24 * 3600

VOD_URL = (
    "https://api.pluto.tv/v3/vod/categories?includeItems=true&deviceType=web&lang=es"
)
SEASONS_URL = "https://api.pluto.tv/v3/vod/series/{id}/seasons?lang=es&deviceType=web"
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Mobile Safari/537.36"


def _get(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _fresh() -> bool:
    try:
        return CACHE.exists() and time.time() - CACHE.stat().st_mtime < CACHE_TTL
    except OSError:
        return False


def _download() -> dict:
    raw = _get(VOD_URL, timeout=60)
    items: list[dict] = []
    cats: list[str] = []
    for cat in raw.get("categories", []):
        cats.append(cat.get("name") or "")
        items += cat.get("items", [])
    seen: set[str] = set()
    keep: list[dict] = []
    for it in items:
        _id = it.get("_id")
        if not _id or _id in seen:
            continue
        seen.add(_id)
        poster = (it.get("poster16_9") or {}) if isinstance(it.get("poster16_9"), dict) else {}
        covers = it.get("covers") or []
        img = poster.get("url") or ""
        if not img and covers:
            img = covers[0].get("url") or ""
        stitched = it.get("stitched") or {}
        urls = stitched.get("urls") or []
        keep.append(
            {
                "id": _id,
                "name": (it.get("name") or "").strip(),
                "type": it.get("type"),
                "summary": (it.get("summary") or "")[:280],
                "genre": it.get("genre") or "",
                "poster": img,
                "duration": it.get("duration") or 0,
                "url": urls[0].get("url") if urls else "",
            }
        )
    data = {"at": int(time.time()), "categories": cats, "items": keep}
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(data))
    return data


def catalogue(refresh: bool = False) -> dict:
    if not refresh and _fresh():
        try:
            return json.loads(CACHE.read_text())
        except Exception:  # noqa: BLE001
            pass
    try:
        return _download()
    except Exception:  # noqa: BLE001
        try:
            return json.loads(CACHE.read_text())
        except Exception:  # noqa: BLE001
            return {"at": 0, "categories": [], "items": []}


def norm(t: str) -> str:
    """'El Chavo Animado' == 'el chavo animado' == 'El Chavo Animado (2006)'."""
    t = (t or "").lower()
    src = "áàäâãéèëêíìïîóòöôõúùüûñç" + ",.:;!?¡¿()[]-\"'"
    dst = "aaaaaeeeeiiiiooooouuuunc" + " " * 15
    trans = str.maketrans(src, dst)
    return " ".join(t.translate(trans).split())


@lru_cache(maxsize=1)
def _index() -> dict[str, dict]:
    idx: dict[str, dict] = {}
    for it in catalogue().get("items", []):
        key = norm(it["name"])
        if key and key not in idx:
            idx[key] = it
    return idx


def find(name: str) -> dict | None:
    """¿Está este título en la videoteca gratis?

    Exacto primero; luego por contención ("Underworld" vs "Underworld: Guerras
    de sangre") y por palabras en común, que es como se cruzan los títulos de
    JustWatch (en español) con los de Pluto (a veces en inglés).
    """
    n = norm(name)
    if not n:
        return None
    idx = _index()
    if n in idx:
        return idx[n]

    words = set(n.split())
    best, best_score = None, 0.0
    for key, it in idx.items():
        if len(key) < 4:
            continue
        if key.startswith(n + " ") or n.startswith(key + " "):
            score = 0.9 - abs(len(key) - len(n)) / 100
        else:
            kw = set(key.split())
            if not kw or not words:
                continue
            inter = len(words & kw)
            score = inter / max(len(words), len(kw))
            if inter < 2 and len(words) > 1:
                continue
        if score > best_score:
            best, best_score = it, score
    return best if best_score >= 0.6 else None


def search(q: str, limit: int = 40, only: str = "") -> list[dict]:
    q = norm(q)
    out = []
    for it in catalogue().get("items", []):
        if only and it.get("type") != only:
            continue
        if not q or q in norm(it["name"]):
            out.append(it)
            if len(out) >= limit:
                break
    return out


def fix_url(url: str) -> str:
    """El stitcher exige deviceModel/appName no vacíos; la API los manda en blanco."""
    if not url:
        return url
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    q["deviceModel"] = ["web"]
    q["deviceMake"] = ["Chrome"]
    q["appName"] = ["web"]
    q["appVersion"] = ["5.2.2"]
    q["deviceVersion"] = ["1"]
    q["deviceId"] = ["kubo-" + (q.get("deviceId", [""])[0] or "1")]
    q["plutotv-device-model"] = ["web"]
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q, doseq=True), parts.fragment)
    )


def is_slate(url: str, proxied: str = "") -> bool:
    """Pluto deja "lajas" (takedown slate) donde ya quitó el título."""
    try:
        base = proxied or url
        with urllib.request.urlopen(base, timeout=15) as r:
            text = r.read().decode("utf-8", "replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if "#EXT-X-STREAM-INF" in text:
            var = [ln for ln in lines if not ln.startswith("#")][-1]
            with urllib.request.urlopen(var, timeout=15) as r:
                text = r.read().decode("utf-8", "replace")
        for ln in text.splitlines():
            if ln and not ln.startswith("#") and "takedownslate" in ln.lower():
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def best_variant(proxied_url: str) -> str:
    """El DMR a veces tira el master multi-bitrate de Pluto: le damos una sola variante."""
    try:
        with urllib.request.urlopen(proxied_url, timeout=20) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return proxied_url
    if "#EXT-X-STREAM-INF" not in text:
        return proxied_url
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    pairs = []
    bw = 0
    for ln in lines:
        if ln.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"BANDWIDTH=(\d+)", ln)
            bw = int(m.group(1)) if m else 0
        elif not ln.startswith("#"):
            pairs.append((bw, ln))
    if not pairs:
        return proxied_url
    pairs.sort()
    return pairs[-1][1]          # la de más bitrate que el dongle aguante


def resolve(item_id: str) -> dict | None:
    """Devuelve {title, url, note} listo para castear."""
    idx = {it["id"]: it for it in catalogue().get("items", [])}
    it = idx.get(item_id)
    if it is None:
        it = find(item_id)
    if it is None:
        return None
    if it.get("url"):
        return {"title": it["name"], "url": fix_url(it["url"]), "note": "película"}
    try:
        data = _get(SEASONS_URL.format(id=it["id"]))
    except Exception:  # noqa: BLE001
        return None
    for season in data.get("seasons") or []:
        for ep in season.get("episodes") or []:
            urls = (ep.get("stitched") or {}).get("urls") or []
            if urls:
                return {
                    "title": f"{it['name']} · T{season.get('number')}E{ep.get('number')}",
                    "url": fix_url(urls[0]["url"]),
                    "note": "serie",
                }
    return None


def stats() -> dict:
    items = catalogue().get("items", [])
    return {
        "total": len(items),
        "movies": sum(1 for i in items if i.get("type") == "movie"),
        "series": sum(1 for i in items if i.get("type") == "series"),
        "at": catalogue().get("at", 0),
    }


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    arg = " ".join(sys.argv[2:])
    if cmd == "list":
        for it in catalogue().get("items", [])[:20]:
            print(f'{it["type"]:<7} {it["name"][:60]}')
    elif cmd == "stats":
        print(stats())
    elif cmd == "search":
        for it in search(arg):
            print(f'{it["type"]:<7} {it["name"][:60]}')
    elif cmd == "play":
        got = resolve(arg)
        print(got["title"] if got else "no encontrado")
        if got:
            print(got["url"])
    else:
        print("uso: free.py list | stats | search <q> | play <id|nombre>")
