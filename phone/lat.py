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
import http.cookiejar
import json
import re
import time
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
    if url.split("?")[0].lower().endswith(".mp4"):
        # MP4 progresivo (fallback de voe): basta un 200 con ftyp al inicio.
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": ref})
            with urllib.request.urlopen(req, timeout=15) as f:
                return f.status == 200 and b"ftyp" in f.read(64)[:32]
        except Exception:  # noqa: BLE001
            return False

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


# ------------------------------------------------- puertas JS/ALTCHA (voe)
def _voe_decode(blob: str) -> dict | None:
    """Pipeline del loader de voe (`_0x469900`): ROT13 -> pares de símbolos a '_' ->
    fuera '_' -> atob -> -3 por carácter -> reversa -> atob -> JSON."""
    try:
        x = "".join(
            chr((ord(c) - 65 + 13) % 26 + 65) if "A" <= c <= "Z"
            else chr((ord(c) - 97 + 13) % 26 + 97) if "a" <= c <= "z" else c
            for c in blob)
        for pat in ("@$", "^^", "~@", "%?", "*~", "!!", "#&"):
            x = x.replace(pat, "_")
        x = x.replace("_", "")
        b1 = base64.b64decode(x).decode("latin1")
        x2 = "".join(chr(ord(c) - 3) for c in b1)[::-1]
        return json.loads(base64.b64decode(x2).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _opener_get(opener, url: str, ref: str | None = None, data: bytes | None = None,
                ctype: str | None = None) -> tuple[str, str]:
    h = {"User-Agent": UA}
    if ref:
        h["Referer"] = ref
    if ctype:
        h["Content-Type"] = ctype
    req = urllib.request.Request(url, headers=h, data=data)
    with opener.open(req, timeout=25) as f:
        raw = f.read()
        if (f.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return f.geturl(), raw.decode("utf-8", "replace")


def _solve_altcha(opener, html: str, gate_url: str) -> str | None:
    """Puerta ALTCHA de voe (PBKDF2 o SHA-256 clásico): resuelve el reto y
    devuelve la página del reproductor tras el POST del formulario."""
    tok_m = re.search(r'name="_token"\s+value="([^"]+)"', html)
    chal_m = re.search(r'challenge="([^"]+)"', html)
    if not tok_m or not chal_m:
        return None
    try:
        _, ctxt = _opener_get(opener, chal_m.group(1), ref=gate_url)
        c = json.loads(ctxt)
    except Exception:  # noqa: BLE001
        return None
    payload = None
    params = c.get("parameters") or {}
    if params.get("nonce"):
        try:
            algo = (params.get("algorithm") or "").upper()
            hname = "sha512" if "512" in algo else "sha384" if "384" in algo else "sha256"
            nonce = bytes.fromhex(params["nonce"])
            salt = bytes.fromhex(params.get("salt") or "")
            prefix = bytes.fromhex(params.get("keyPrefix") or "00")
            cost = int(params.get("cost") or 10000)
            dklen = int(params.get("keyLength") or 32)
            deadline = time.time() + 25
            found = None
            counter = 0
            while counter < 500000 and time.time() < deadline:
                dk = hashlib.pbkdf2_hmac(hname, nonce + counter.to_bytes(4, "big"), salt, cost, dklen)
                if dk.startswith(prefix):
                    found = (counter, dk.hex())
                    break
                counter += 1
            if not found:
                return None
            obj = {"challenge": {"parameters": params, "signature": c.get("signature", "")},
                   "solution": {"counter": found[0], "derivedKey": found[1], "time": 0}}
            payload = base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()
        except Exception:  # noqa: BLE001
            return None
    elif c.get("challenge") and c.get("salt"):  # SHA-256 clásico
        try:
            salt, target = c["salt"], c["challenge"]
            found = None
            for n in range(int(c.get("maxnumber") or 1000000) + 1):
                if hashlib.sha256(f"{salt}{n}".encode()).hexdigest() == target:
                    found = n
                    break
            if found is None:
                return None
            obj = {"algorithm": c.get("algorithm", "SHA-256"), "challenge": target, "number": found,
                   "salt": salt, "signature": c.get("signature", ""), "took": 0}
            payload = base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()
        except Exception:  # noqa: BLE001
            return None
    if not payload:
        return None
    action_m = re.search(r'<form[^>]*action="([^"]+)"', html)
    target_url = action_m.group(1) if action_m else gate_url
    data = urllib.parse.urlencode({"_token": tok_m.group(1), "access": "0", "altcha": payload}).encode()
    try:
        _, player = _opener_get(opener, target_url, ref=gate_url, data=data,
                                  ctype="application/x-www-form-urlencoded")
        return player
    except Exception:  # noqa: BLE001
        return None


def _gate_candidates(url: str) -> tuple[str, list[str]]:
    """Servidores tras redirección JS / puerta ALTCHA (voe): sigue la redirección,
    resuelve la puerta y decodifica el blob application/json de su reproductor."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    cur, html = url, ""
    try:
        for _ in range(4):
            cur, html = _opener_get(opener, cur, ref=BASE + "/")
            m = re.search(r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]", html)
            if not m or not m.group(1).startswith("http"):
                break
            cur = m.group(1)
        if "altcha-widget" in html:
            player = _solve_altcha(opener, html, cur)
            if player:
                html = player
        cands: list[str] = []
        for bm in re.finditer(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.S | re.I):
            try:
                data = json.loads(bm.group(1))
            except Exception:  # noqa: BLE001
                continue
            for it in (data if isinstance(data, list) else [data]):
                if not isinstance(it, str):
                    continue
                cfg = _voe_decode(it)
                if cfg and cfg.get("source"):
                    # El receptor (CAF) no reproduce el HLS fMP4/CMAF de voe
                    # (init iso6: ni pide el EXT-X-MAP y aborta); su MP4
                    # progresivo de respaldo sí lo reproduce. Va primero.
                    for fb in cfg.get("fallback") or []:
                        if isinstance(fb, dict) and fb.get("file"):
                            cands.append(fb["file"])
                    cands.append(cfg["source"])
        return cur, list(dict.fromkeys(cands))
    except Exception:  # noqa: BLE001
        return url, []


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
                if not cands:
                    final, gcands = _gate_candidates(url)
                    if gcands:
                        cands = gcands
                        url = final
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
