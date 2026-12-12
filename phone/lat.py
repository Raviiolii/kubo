"""Voz en español (latino) desde embed69.org.

lookmovie sólo trae audio en inglés. embed69 publica, para el mismo título, un
bloque por idioma (`video_language`): 'LAT' es doblaje latino y 'SUB' el
original. Este módulo resuelve el bloque LAT a un HLS reproducible:

  /f/<imdb>[-<s>x<ee>]  ->  let dataLink = [...]        (bloques por idioma)
                        ->  LINK_CHALLENGE / LINK_SALT   (llave AES)
                        ->  sortedEmbeds[].link          (base64 cifrado)
                        ->  página del servidor          (js empaquetado)
                        ->  master.m3u8

Los enlaces caducan (~36 h), así que se cachean pocos minutos y se reintenta.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://embed69.org"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _get(url: str, ref: str = BASE + "/", timeout: float = 25.0) -> str:
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*",
        "Accept-Language": "es-MX,es;q=0.9,en;q=0.6",
        "Accept-Encoding": "gzip",
        "Referer": ref,
    }
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
        if f.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- desempaquetar
def _unpack(html: str) -> str:
    """Deshace el empaquetado Dean Edwards (eval(function(p,a,c,k,e,d)…))."""
    m = re.search(
        r"eval\(function\(p,a,c,k,e,[dr]\)\{.*?\}\('(.*?)',(\d+),(\d+),'(.*?)'"
        r"\.split\('\|'\)", html, re.S)
    if not m:
        return html
    payload, radix, count, words = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).split("|")
    payload = payload.replace("\\'", "'").replace("\\\\", "\\")

    def sub(mo: re.Match) -> str:
        tok = mo.group(0)
        try:
            idx = int(tok, radix)
        except ValueError:
            return tok
        if 0 <= idx < count and idx < len(words) and words[idx]:
            return words[idx]
        return tok

    return re.sub(r"\b[0-9a-zA-Z_]+\b", sub, payload)


def _streams_from(js: str) -> list[str]:
    """Saca urls de video del js ya desempaquetado (varias formas)."""
    out: list[str] = []
    for pat in (
        r'"(?:hls4|hls2|hls3|hls|file|src)"\s*:\s*"(https?://[^"]+)"',
        r'sources\s*:\s*\[\s*\{[^}]*?"file"\s*:\s*"(https?://[^"]+)"',
        r'file\s*:\s*"(https?://[^"]+?\.(?:m3u8|mp4)[^"]*)"',
        r'"(https?://[^"\']+?\.m3u8[^"\']*)"',
        r'"(https?://[^"\']+?\.mp4[^"\']*)"',
    ):
        out += re.findall(pat, js)
    # variantes sin hijos (':' en el nombre) primero: suelen ser las buenas
    seen, uniq = set(), []
    for u in out:
        u = u.replace("\\/", "/")
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    uniq.sort(key=lambda u: ("urlset" not in u, "master" not in u))
    return uniq


def _alive(url: str, ref: str) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": ref})
        with urllib.request.urlopen(req, timeout=15) as f:
            return f.status == 200 and b"#EXTM3U" in f.read(4096)
    except Exception:  # noqa: BLE001
        return False


def _alive_deep(url: str, ref: str) -> bool:
    """Master vivo no basta: hay servidores cuyo master responde pero cuyos
    segmentos dan 404 (p. ej. el master.txt sin token de vidhide). Se exige
    master -> variante -> primer segmento, todo con el mismo Referer."""
    def fetch_text(u: str) -> str | None:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Referer": ref})
            with urllib.request.urlopen(req, timeout=15) as f:
                if f.status != 200:
                    return None
                return f.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return None

    text = fetch_text(url)
    if text is None or "#EXTM3U" not in text[:4096]:
        return False
    variant = next((ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")), None)
    if not variant:
        return True
    vurl = urllib.parse.urljoin(url, variant)
    vtext = fetch_text(vurl)
    if vtext is None or "#EXTM3U" not in vtext[:4096]:
        return False
    seg = next((ln.strip() for ln in vtext.splitlines() if ln.strip() and not ln.startswith("#")), None)
    if not seg:
        return True
    try:
        req = urllib.request.Request(urllib.parse.urljoin(vurl, seg), headers={"User-Agent": UA, "Referer": ref})
        with urllib.request.urlopen(req, timeout=15) as f:
            return f.status == 200 and len(f.read(4096)) > 0
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------- resolver
def _page(imdb: str, season: int, episode: int) -> str:
    path = f"/f/{imdb}" + (f"-{season}x{episode:02d}" if season else "")
    return _get(BASE + path)


def _blocks(html: str) -> list[dict]:
    m = re.search(r"let dataLink\s*=\s*(\[.*?\]);", html, re.S)
    return json.loads(m.group(1)) if m else []


def _decoder(html: str):
    ch = re.search(r"LINK_CHALLENGE\s*=\s*'([0-9a-fA-F]+)'", html)
    salt = re.search(r"LINK_SALT\s*=\s*'([0-9a-fA-F]+)'", html)
    if not ch or not salt:
        return None
    key = hashlib.sha256((ch.group(1) + salt.group(1)).encode()).digest()

    def dec(b64: str) -> str:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        raw = base64.b64decode(b64)
        iv, ct = raw[:16], raw[16:]
        d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        out = d.update(ct) + d.finalize()
        return out[:-out[-1]].decode("utf-8", "replace").replace("`", "").strip()

    return dec


def resolve(imdb: str, season: int = 0, episode: int = 0) -> dict:
    """Devuelve {'ok', 'url', 'referer', 'server', 'lang'} con voz latina."""
    try:
        html = _page(imdb, season, episode)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"embed69: {exc}"[:110]}
    blocks = _blocks(html)
    if not blocks:
        return {"ok": False, "error": "embed69 no publicó bloques para este título"}
    dec = _decoder(html)
    if dec is None:
        return {"ok": False, "error": "embed69 cambió la llave de los enlaces"}
    order = [b for b in blocks if (b.get("video_language") or "").upper() == "LAT"]
    order += [b for b in blocks if (b.get("video_language") or "").upper() != "LAT"]
    if not order:
        return {"ok": False, "error": "sin bloques"}
    tried = []
    for block in order:
        lang = (block.get("video_language") or "").upper()
        for srv in block.get("sortedEmbeds") or []:
            name = srv.get("servername") or "?"
            try:
                url = dec(srv["link"])
            except Exception:  # noqa: BLE001
                continue
            if url.startswith("//"):
                url = "https:" + url
            cands: list[str] = []
            if re.search(r"\.(m3u8|mp4)(\?|$)", url):
                cands = [url]
            else:
                try:
                    page = _get(url, ref=BASE + "/")
                except Exception:  # noqa: BLE001
                    tried.append(f"{name}:no-page")
                    continue
                cands = _streams_from(_unpack(page))
                if not cands:
                    m = re.search(r"https?://[^\"'\\\s]+?\.m3u8[^\"'\\\s]*", page)
                    if m:
                        cands = [m.group(0)]
            for cand in cands:
                if cand.startswith("/"):
                    cand = urllib.parse.urljoin(url, cand)
                if _alive_deep(cand, ref=url):
                    return {"ok": True, "url": cand, "referer": url,
                            "server": name, "lang": lang, "page": url}
                tried.append(f"{name}:dead")
    return {"ok": False, "error": "ningún servidor latino respondió", "tried": tried[-6:]}


def has_lat(imdb: str, season: int = 0, episode: int = 0) -> bool:
    """Rápido: ¿este título/episodio tiene bloque latino?"""
    try:
        blocks = _blocks(_page(imdb, season, episode))
    except Exception:  # noqa: BLE001
        return False
    return any((b.get("video_language") or "").upper() == "LAT" for b in blocks)


if __name__ == "__main__":
    import sys
    imdb = sys.argv[1]
    s = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    e = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    r = resolve(imdb, s, e)
    print(json.dumps({k: (v if k != "url" else v[:110] + "…") for k, v in r.items()},
                     ensure_ascii=False, indent=1))
