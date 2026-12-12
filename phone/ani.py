#!/usr/bin/env python3
"""ani - resolvedor de doblaje en inglés vía AniHQ para Kubo.

AniHQ publica cada episodio con servidores SUB y DUB ya embebidos en la
página: el atributo data-embed-id trae "<etiqueta>:<url>" en base64 por
servidor (p. ej. "Stream-1-dub" -> https://voe.sx/e/...). El doblaje suele
ser voe, que lat.py ya sabe abrir (redirección JS, puerta ALTCHA y blob del
reproductor; el MP4 progresivo va primero porque la tele no reproduce el
HLS fMP4). Si el servidor es de los clásicos (vidhide/streamwish), se usa
la extracción normal de lat.

    ficha de la serie:  /anime/<slug>[-<temporada>]/      (one-punch-man-3)
    página del episodio: /watch/<slug>-episode-<n>/       (numeración por temporada)

    python3 ani.py "One Punch Man" 3 1
"""

from __future__ import annotations

import base64
import re
import sys
import urllib.parse
import urllib.request

import lat

BASE = "https://anihq.cc"
UA = lat.UA


def _get(url: str, ref: str | None = None) -> str:
    h = {"User-Agent": UA}
    if ref:
        h["Referer"] = ref
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=30) as f:
        return f.read().decode("utf-8", "replace")


def _slugify(title: str) -> str:
    t = (title or "").lower().split(":")[0]
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def _series_slugs(title: str, season: int) -> list[str]:
    base = _slugify(title)
    cands = []
    if season and season > 1:
        cands.append(f"{base}-{season}")
    cands += [base, f"{base}-1"]
    return list(dict.fromkeys(c for c in cands if c))


def _episode_page(title: str, season: int, episode: int) -> str | None:
    for slug in _series_slugs(title, season):
        try:
            html = _get(f"{BASE}/anime/{slug}/")
        except Exception:  # noqa: BLE001
            continue
        pat = rf'href="((?:https://anihq\.cc)?/watch/{re.escape(slug)}-episode-{int(episode)}/)"'
        m = re.search(pat, html)
        if m:
            return urllib.parse.urljoin(BASE + "/", m.group(1))
        guess = f"{BASE}/watch/{slug}-episode-{int(episode)}/"
        try:
            if 'data-embed-id="' in _get(guess):
                return guess
        except Exception:  # noqa: BLE001
            continue
    return None


def _dub_embeds(html: str) -> list[tuple[str, str]]:
    """[(etiqueta, url)] de los servidores DUB de la página."""
    out = []
    for m in re.finditer(r'data-embed-id="([^"]+)"', html):
        parts = m.group(1).split(":")
        if len(parts) != 2:
            continue
        try:
            label = base64.b64decode(parts[0]).decode("utf-8", "replace")
            url = base64.b64decode(parts[1]).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            continue
        if "dub" in label.lower() and url.startswith("http"):
            out.append((label, url))
    return out


def resolve_en(title: str, season: int = 1, episode: int = 1) -> dict:
    """Devuelve {'ok','url','referer','server','lang'} con el doblaje en inglés."""
    try:
        page_url = _episode_page(title, season, episode)
        if not page_url:
            return {"ok": False, "error": "AniHQ: sin página del episodio"}
        html = _get(page_url, ref=BASE + "/")
        tried = []
        for label, url in _dub_embeds(html):
            cands: list[str] = []
            ref = url
            try:
                page = lat._get(url, ref=BASE + "/")
                cands = lat._streams_from(lat._unpack(page))
                if not cands:
                    mm = re.search(r"https?://[^\"'\\\s]+?\.m3u8[^\"'\\\s]*", page)
                    if mm:
                        cands = [mm.group(0)]
            except Exception:  # noqa: BLE001
                cands = []
            if not cands:
                final, gcands = lat._gate_candidates(url)
                if gcands:
                    cands, ref = gcands, final
            for cand in cands:
                if lat._alive_deep(cand, ref=ref):
                    return {"ok": True, "url": cand, "referer": ref,
                            "server": f"anihq:{label}", "lang": "en", "page": page_url}
                tried.append(label)
        return {"ok": False, "error": "AniHQ: doblaje sin stream vivo", "tried": tried[-4:]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"AniHQ: {exc}"[:110]}


if __name__ == "__main__":
    import json
    print(json.dumps(resolve_en(sys.argv[1], int(sys.argv[2]), int(sys.argv[3])), ensure_ascii=False)[:400])
