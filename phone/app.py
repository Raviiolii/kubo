#!/usr/bin/env python3
"""kubo-phone - the Kubo remote, opened from the phone.

Serves a mobile web app on the LAN and does the actual work server-side:
  * casts to the Chromecast on the TV (and switches the Roku TV input)
  * drives the Roku over ECP (d-pad, apps, inputs)
  * drives Kodi on this machine over JSON-RPC

    python3 app.py [--port 8899]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
ROKU = HOME / "bin/roku"
ROKU_IP = "192.168.68.101"
CAST_IP = "192.168.68.110"  # la IP se resuelve en cast_ip(); esto es solo un arranque
CAST_FIND = HOME / "agent-workspace/bin/castfind.py"
KODI = "http://[::1]:8080/jsonrpc"
CATALOG = HOME / "kubo/roku/app/data/catalog.json"
PLUTO_CACHE = HOME / "agent-workspace/out/castctl/pluto_es.json"
PROXY = "http://192.168.68.113:8766"
PLUTO_API = "https://api.pluto.tv/v2/channels?lang=es"
PLUTO_HLS = (
    "https://service-stitcher.clusters.pluto.tv/stitch/hls/channel/{id}/master.m3u8"
    "?advertisingId=&appName=web&appVersion=5.2.2&deviceDNT=0&deviceId=&deviceMake=Chrome"
    "&deviceModel=web&deviceType=web&deviceVersion=1&includeExtendedEvents=false&sid="
    "&userId=&serverSideAds=true"
)
PLUTO_WANTED = ("novela", "series", "cine", "mexic", "drama", "comedia", "retro", "kanal d")

LOCK = threading.Lock()
CAST = None


def cast_ip() -> str:
    """El dongle cambia de IP por DHCP: se pregunta a castfind y se cachea 60 s."""
    global CAST_IP, CAST_IP_AT
    if time.time() - CAST_IP_AT < 60 and CAST_IP:
        return CAST_IP
    try:
        out = subprocess.run(
            [sys.executable, str(CAST_FIND), "--json"],
            capture_output=True, text=True, timeout=40,
        ).stdout.strip()
        ip = json.loads(out).get("ip")
        if ip:
            CAST_IP = ip
    except Exception:  # noqa: BLE001
        pass
    CAST_IP_AT = time.time()
    return CAST_IP


CAST_IP_AT = 0.0

HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"
STATE_LOCK = threading.Lock()

MANIFEST = {
    "name": "Kubo — dónde verlo",
    "short_name": "Kubo",
    "description": "Busca una serie o película, mira en qué app está en México y ábrela en la tele.",
    "lang": "es-MX",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#05070c",
    "theme_color": "#05070c",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

SW = """
const CACHE='kubo-v1';
const SHELL=['/','/manifest.webmanifest','/icon-192.png','/icon-512.png'];
self.addEventListener('install',e=>{e.waitUntil(caches.open(CACHE).then(c=>c.addAll(SHELL)).then(()=>self.skipWaiting()))});
self.addEventListener('activate',e=>{e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim()))});
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.pathname.startsWith('/api/'))return;   // la API siempre va a la red
  e.respondWith(fetch(e.request).then(r=>{const c=r.clone();caches.open(CACHE).then(x=>x.put(e.request,c));return r})
    .catch(()=>caches.match(e.request).then(m=>m||caches.match('/'))));
});
"""


def store() -> dict:
    """Estado pequeño y persistente: mi lista + lo último que abriste."""
    with STATE_LOCK:
        try:
            data = json.loads(STATE.read_text())
        except Exception:  # noqa: BLE001
            data = {}
    data.setdefault("favs", [])
    data.setdefault("recent", [])
    data.setdefault("services", ["nfx", "mxx", "dnp", "prv"])
    return data


def store_save(data: dict) -> None:
    with STATE_LOCK:
        STATE.write_text(json.dumps(data, ensure_ascii=False, indent=1))


def fav_toggle(item: dict) -> dict:
    data = store()
    title = (item.get("title") or "").strip()
    if not title:
        return data
    favs = [f for f in data["favs"] if f.get("title") != title]
    if len(favs) == len(data["favs"]):
        favs.insert(0, {k: item.get(k) for k in ("title", "year", "type", "poster")})
        favs = favs[:80]
    data["favs"] = favs
    store_save(data)
    return data


def favs_check() -> dict:
    """Pregunta por cada título de Mi lista si ya se puede ver gratis."""
    data = store()
    for f in data["favs"]:
        try:
            av = guide.availability(f["title"])
        except Exception:  # noqa: BLE001
            continue
        if not av:
            f["checked"] = int(time.time())
            continue
        f["free"] = av["free"]
        f["where"] = av["where"]
        f["checked"] = int(time.time())
        if av["free"]:
            f.setdefault("free_since", int(time.time()))
        if av.get("poster") and not f.get("poster"):
            f["poster"] = av["poster"]
    store_save(data)
    return data


def recent_add(item: dict) -> dict:
    data = store()
    title = (item.get("title") or "").strip()
    if not title:
        return data
    rec = [r for r in data["recent"] if r.get("title") != title]
    rec.insert(0, {k: item.get(k) for k in ("title", "year", "type", "poster")})
    data["recent"] = rec[:20]
    store_save(data)
    return data

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guide  # noqa: E402  (buscador unificado, vive junto a este archivo)
import free  # noqa: E402  (videoteca gratis que sí se reproduce aquí)


# ---------------------------------------------------------------- cast ----
def home_feed() -> list[dict]:
    """Tendencias de los servicios que eligió el usuario, intercaladas."""
    picked = store().get("services") or ["nfx"]
    rows: list[list[dict]] = []
    threads = []

    def pull(short: str) -> None:
        try:
            rows.append(guide.by_provider(short, 18))
        except Exception:  # noqa: BLE001
            rows.append([])

    for short in picked:
        t = threading.Thread(target=pull, args=(short,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=25)

    merged: list[dict] = []
    seen: set[str] = set()
    for i in range(max((len(r) for r in rows), default=0)):
        for row in rows:
            if i < len(row):
                it = row[i]
                key = it["title"].lower()
                if key in seen:
                    continue
                seen.add(key)
                hit = free.find(it["title"])
                if hit:
                    it["free_id"] = hit["id"]
                merged.append(it)
    return merged[:60]


def cast_device(wait: float = 12.0):
    from pychromecast import get_chromecasts

    global CAST
    with LOCK:
        if CAST is not None:
            try:
                _ = CAST.status
                return CAST
            except Exception:  # noqa: BLE001
                CAST = None
        casts, browser = get_chromecasts(known_hosts=[cast_ip()], timeout=6)
        if not casts:
            browser.stop_discovery()
            return None
        cast = casts[0]
        cast.wait(timeout=wait)
        CAST = cast
        return cast


def cast_play(url: str, ctype: str, title: str) -> tuple[bool, str]:
    cast = cast_device()
    if cast is None:
        return False, "chromecast offline"
    try:
        cast.media_controller.play_media(url, ctype, title=title)
    except Exception as exc:  # noqa: BLE001
        global CAST
        CAST = None
        return False, str(exc)
    deadline = time.time() + 35
    while time.time() < deadline:
        time.sleep(2)
        st = cast.media_controller.status
        if st.player_state in ("PLAYING", "BUFFERING"):
            return True, st.player_state
        if st.idle_reason == "ERROR":
            return False, "load failed"
    return True, "loading"


GUESS_TYPE = {
    ".m3u8": "application/x-mpegURL",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ts": "video/mp2t",
    ".mp3": "audio/mpeg",
    ".aac": "audio/aac",
}


def guess_type(url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    for ext, ctype in GUESS_TYPE.items():
        if path.endswith(ext):
            return ctype
    return "video/mp4"


def proxied(url: str, referer: str = "", ua: str = "") -> str:
    """Mete cualquier enlace por el proxy: HLS reescrito, AES descifrado, CORS."""
    if url.startswith(PROXY):
        return url
    q = "u=" + urllib.parse.quote(url, safe="")
    if referer:
        q += "&r=" + urllib.parse.quote(referer, safe="")
    if ua:
        q += "&ua=" + urllib.parse.quote(ua, safe="")
    if url.split("?")[0].lower().endswith(".m3u8"):
        return f"{PROXY}/h/x.m3u8?{q}"
    return f"{PROXY}/p/x.bin?{q}"


def probe(url: str, referer: str = "", ua: str = "") -> dict:
    q = "u=" + urllib.parse.quote(url, safe="")
    if referer:
        q += "&r=" + urllib.parse.quote(referer, safe="")
    if ua:
        q += "&ua=" + urllib.parse.quote(ua, safe="")
    try:
        with urllib.request.urlopen(f"{PROXY}/probe?{q}", timeout=20) as r:
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def chromecast_input() -> str:
    """Qué HDMI trae el Chromecast: los dos pueden llamarse igual en el menú."""
    try:
        apps = roku_apps()
    except Exception:  # noqa: BLE001
        apps = []
    ports = [a["id"] for a in apps if a["id"].startswith("tvinput.hdmi")]
    if not ports:
        return "tvinput.hdmi1"
    # El dongle reporta standby=False solo cuando ve una pantalla encendida.
    try:
        import pychromecast

        casts, browser = pychromecast.get_chromecasts(known_hosts=[cast_ip()], timeout=5)
        browser.stop_discovery()
        if casts:
            return "tvinput.hdmi1"
    except Exception:  # noqa: BLE001
        pass
    return ports[0]


def cast_control(action: str, value: float) -> tuple[bool, str]:
    cast = cast_device()
    if cast is None:
        return False, "chromecast offline"
    mc = cast.media_controller
    if action == "play":
        mc.play()
    elif action == "pause":
        mc.pause()
    elif action == "stop":
        mc.stop()
    elif action == "seek":
        mc.seek(value)
    elif action == "vol":
        cast.set_volume(max(0.0, min(1.0, value)))
    else:
        return False, "unknown action"
    return True, action


# ---------------------------------------------------------------- roku ----
def roku(path: str) -> bool:
    try:
        req = urllib.request.Request(f"http://{ROKU_IP}:8060{path}", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001
        return False


def roku_apps() -> list[dict]:
    """Las apps que de verdad están instaladas en la tele."""
    import re

    try:
        with urllib.request.urlopen(f"http://{ROKU_IP}:8060/query/apps", timeout=5) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return []
    apps = []
    for m in re.finditer(r'<app id="([^"]+)"[^>]*>([^<]+)</app>', body):
        name = m.group(2).replace("&amp;", "&").replace("&#39;", "'").strip()
        apps.append({"id": m.group(1), "name": name})
    return apps


def tv_input() -> str:
    try:
        with urllib.request.urlopen(f"http://{ROKU_IP}:8060/query/active-app", timeout=4) as r:
            body = r.read().decode("utf-8", "replace")
        import re

        m = re.search(r'id="([^"]+)"', body)
        return m.group(1) if m else "?"
    except Exception:  # noqa: BLE001
        return "offline"


# ---------------------------------------------------------------- kodi ----
def kodi(method: str, params: dict | None = None) -> dict:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    req = urllib.request.Request(KODI, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


# ------------------------------------------------------------- catalog ----
def pluto_items() -> list[dict]:
    try:
        if PLUTO_CACHE.exists():
            data = json.loads(PLUTO_CACHE.read_text())
        else:
            req = urllib.request.Request(PLUTO_API, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read())
            PLUTO_CACHE.parent.mkdir(parents=True, exist_ok=True)
            PLUTO_CACHE.write_text(json.dumps(data))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for ch in data:
        name = ch.get("name") or ""
        if not any(k in name.lower() for k in PLUTO_WANTED):
            continue
        target = urllib.parse.quote(PLUTO_HLS.format(id=ch["_id"]), safe="")
        out.append(
            {
                "kind": "pluto",
                "title": name,
                "url": f"{PROXY}/h/x.m3u8?u={target}",
                "ctype": "application/x-mpegURL",
                "poster": ch.get("colorLogoPNG") or "",
            }
        )
    return out


def ensure_proxy() -> None:
    """The dongle needs the HLS proxy for Pluto (it rejects AES-128 playlists)."""
    import socket

    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex(("192.168.68.113", 8766)) == 0:
            return
    subprocess.Popen(
        [sys.executable, str(HOME / "agent-workspace/bin/castproxy.py"), "--port", "8766"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def catalog() -> list[dict]:
    items: list[dict] = pluto_items() or []
    if CATALOG.exists():
        raw = json.loads(CATALOG.read_text())
        for it in raw.get("items", raw):
            if it.get("video"):
                items.append(
                    {
                        "kind": "film",
                        "title": it["title"],
                        "url": it["video"],
                        "ctype": "video/mp4",
                        "poster": it.get("poster", ""),
                    }
                )
    items.append(
        {
            "kind": "live",
            "title": "DW Español (noticias)",
            "url": "https://dwamdstream102.akamaized.net/hls/live/2015525/dwstream102/index.m3u8",
            "ctype": "application/x-mpegURL",
            "poster": "",
        }
    )
    items.append(
        {
            "kind": "live",
            "title": "France 24 Español",
            "url": "https://static.france24.com/live/F24_ES_HI_HLS/live_tv.m3u8",
            "ctype": "application/x-mpegURL",
            "poster": "",
        }
    )
    return items


# ------------------------------------------------------------------ web ----
PAGE = r"""<!DOCTYPE html>
<html lang="es"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#05070c">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon-192.png" sizes="192x192">
<link rel="apple-touch-icon" href="/icon-192.png">
<meta name="apple-mobile-web-app-title" content="Kubo">
<title>Kubo</title>
<style>
:root{--bg:#07080d;--card:#12151f;--line:#1f2433;--txt:#f4f6fb;--muted:#8b93a7;--acc:#7a63ff}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--txt);font:16px/1.4 -apple-system,"Segoe UI",Roboto,sans-serif;padding-bottom:76px}
header{position:sticky;top:0;z-index:20;background:#07080de8;backdrop-filter:blur(16px);padding:12px 16px 8px;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.logo{width:28px;height:28px;border-radius:8px;background:linear-gradient(140deg,#a06bff,#6d8cff);display:grid;place-items:center;font-weight:800;font-size:15px}
h1{font-size:17px;margin:0;font-weight:700;letter-spacing:.3px}
#nowmini{margin-left:auto;font-size:11px;color:var(--muted);text-align:right;max-width:45%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
section{display:none;padding:12px 16px 8px}
section.on{display:block}
h2{font-size:12px;text-transform:uppercase;letter-spacing:1.2px;color:var(--muted);margin:14px 0 8px;font-weight:600}
.svc{display:flex;gap:8px;overflow-x:auto;padding:2px 0 8px;scrollbar-width:none}
.svc::-webkit-scrollbar{display:none}
.svc button{flex:none;border:1px solid var(--line);background:var(--card);color:var(--txt);border-radius:11px;padding:9px 13px;font-size:13px;font-weight:600;white-space:nowrap}
.svc button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(104px,1fr));gap:10px}
.card{position:relative;background:var(--card);border:1px solid var(--line);border-radius:11px;overflow:hidden;padding:0;text-align:left}
.card img{width:100%;aspect-ratio:2/3;object-fit:cover;background:#0d1018;display:block}
.card .t{font-size:12px;line-height:1.25;padding:6px 7px 8px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:40px}
.card .play{position:absolute;top:6px;right:6px;background:#000a;border:1px solid #ffffff33;color:#fff;border-radius:8px;font-size:11px;padding:3px 6px;backdrop-filter:blur(4px)}
.card .play.free{background:#0f8a4ae6;border-color:#0f8a4a}
input.q{width:100%;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:12px 14px;font-size:16px;outline:none}
input.q:focus{border-color:var(--acc)}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:9px}
button.b{background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:12px 14px;font-size:14px;flex:1;min-width:88px}
button.b:active{background:#1a2032}
button.pri{background:var(--acc);border-color:var(--acc);font-weight:700}
.hint{color:var(--muted);font-size:13px;padding:8px 0}
#sheet{position:fixed;inset:0;background:#07080df5;backdrop-filter:blur(10px);z-index:60;display:none;overflow-y:auto;padding:18px 16px 90px}
#sheet.on{display:block}
#sheet .x{position:absolute;right:14px;top:12px;background:none;border:0;color:var(--txt);font-size:24px}
#sheet .hero{display:flex;gap:14px;padding-right:28px}
#sheet .hero img{width:96px;height:144px;border-radius:10px;object-fit:cover;background:#0d1018;flex:none}
#sheet h3{margin:0 0 4px;font-size:18px;line-height:1.2}
#sheet .meta2{color:var(--muted);font-size:13px}
#sheet .ov{color:#c3c9d8;font-size:14px;line-height:1.5;margin:14px 0}
.chip{display:inline-block;border:1px solid var(--line);background:#161b28;border-radius:999px;padding:6px 11px;font-size:12px;margin:0 6px 6px 0;color:var(--txt)}
.chip.free{border-color:#0f8a4a;background:#0c2a1b;color:#8ff0bd;font-weight:600}
.chip:disabled{opacity:.4}
nav{position:fixed;bottom:0;left:0;right:0;background:#07080df2;border-top:1px solid var(--line);display:flex;padding:6px 4px calc(6px + env(safe-area-inset-bottom));z-index:30}
nav a{flex:1;text-align:center;font-size:10px;color:var(--muted);padding:6px 0;border-radius:9px;letter-spacing:.3px}
nav a.on{color:var(--txt);background:#131826}
nav a span{display:block;font-size:19px;line-height:1.25}
#toast{position:fixed;left:50%;bottom:86px;transform:translateX(-50%) translateY(16px);background:#1a2032;border:1px solid var(--line);padding:10px 16px;border-radius:12px;font-size:13px;opacity:0;transition:.22s;pointer-events:none;z-index:70}
#toast.on{opacity:1;transform:translateX(-50%)}
input[type=range]{width:100%;accent-color:var(--acc)}
</style></head><body>

<header>
  <div class="brand"><div class="logo">K</div><h1>Kubo</h1><div id="nowmini">—</div></div>
</header>

<section id="s-inicio" class="on">
  <h2>Tus servicios</h2>
  <div class="svc" id="svc"></div>
  <h2>Tendencias</h2>
  <div id="feed" class="grid"></div>
</section>

<section id="s-buscar">
  <h2>Buscar</h2>
  <input id="q" class="q" type="search" enterkeyhint="search" placeholder="película o serie…"
    onkeydown="if(event.key==='Enter'){this.blur();buscar()}">
  <div class="row"><button class="b pri" onclick="buscar()">Buscar</button></div>
  <div id="res" class="grid" style="margin-top:12px"></div>
</section>

<section id="s-tele">
  <h2>En la tele</h2>
  <div id="playing" class="hint">nada reproduciéndose</div>
  <div class="row">
    <button class="b" onclick="ctl('pause')">⏸</button>
    <button class="b" onclick="ctl('play')">▶</button>
    <button class="b" onclick="ctl('stop')">⏹</button>
  </div>
  <h2>Volumen</h2>
  <input id="vol" type="range" min="0" max="100" value="100" onchange="ctl('vol',this.value/100)">
  <h2>Pegar enlace</h2>
  <input id="link" class="q" type="url" inputmode="url" placeholder="https://…/video.m3u8">
  <div class="row">
    <button class="b" onclick="pegar()">📋 Pegar</button>
    <button class="b pri" onclick="castear()">📡 Mandar</button>
  </div>
  <div id="linkinfo" class="hint"></div>
</section>

<div id="sheet"></div>
<nav>
  <a class="on" data-s="inicio" onclick="tab(this)"><span>🏠</span>Inicio</a>
  <a data-s="buscar" onclick="tab(this)"><span>🔎</span>Buscar</a>
  <a data-s="tele" onclick="tab(this)"><span>📺</span>Tele</a>
</nav>
<div id="toast"></div>

<script>
const $=s=>document.querySelector(s);
const esc=s=>(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function toast(m){const t=$('#toast');t.textContent=m;t.classList.add('on');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('on'),2200)}
async function api(p,body){const r=await fetch(p,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});return r.json().catch(()=>({}))}
function tab(a){document.querySelectorAll('nav a').forEach(x=>x.classList.remove('on'));a.classList.add('on');
  document.querySelectorAll('section').forEach(s=>s.classList.remove('on'));$('#s-'+a.dataset.s).classList.add('on')}

let SERVICES=[], PICKED=[], FEED=[], RESULTS=[];

function cardHTML(it,i,which){
  const free=!!it.free_id;
  const badge=free?'<div class="play free">▶</div>':(it.offers&&it.offers[0]?'<div class="play">'+esc(it.offers[0].provider)+'</div>':'');
  return `<button class="card" onclick="detalle('${which}',${i})">
    ${it.poster?`<img loading="lazy" src="${esc(it.poster)}" alt="">`:'<img alt="">'}
    ${badge}<div class="t">${esc(it.title)}</div></button>`;
}

async function loadHome(){
  const r=await api('/api/services');
  SERVICES=r.all||[];PICKED=r.services||[];
  paintServices();
  const h=await api('/api/home');
  FEED=h.items||[];
  $('#feed').innerHTML=FEED.map((it,i)=>cardHTML(it,i,'fem')).join('')||'<p class="hint">nada</p>';
}
function paintServices(){
  $('#svc').innerHTML=SERVICES.map(s=>`<button class="${PICKED.includes(s.id)?'on':''}" onclick="toggleSvc('${s.id}')">${esc(s.name)}</button>`).join('');
}
async function toggleSvc(id){
  PICKED=PICKED.includes(id)?PICKED.filter(x=>x!==id):PICKED.concat([id]);
  paintServices();
  $('#feed').innerHTML='<p class="hint">cargando…</p>';
  const r=await api('/api/services',{services:PICKED});
  FEED=r.items||[];
  $('#feed').innerHTML=FEED.map((it,i)=>cardHTML(it,i,'fem')).join('')||'<p class="hint">elige al menos un servicio</p>';
}

async function buscar(){
  const q=$('#q').value.trim();
  if(q.length<2){$('#res').innerHTML='<p class="hint">escribe al menos dos letras</p>';return}
  $('#res').innerHTML='<p class="hint">buscando…</p>';
  const r=await api('/api/search?q='+encodeURIComponent(q));
  RESULTS=r.items||[];
  $('#res').innerHTML=RESULTS.map((it,i)=>cardHTML(it,i,'res')).join('')||'<p class="hint">nada</p>';
}

async function detalle(which,i){
  const it=(which==='fem'?FEED:RESULTS)[i];if(!it)return;
  const sh=$('#sheet');sh.className='on';
  const offers=(it.offers||[]).map(o=>{
    const cls=(o.type==='FREE'||o.type==='ADS')?'chip free':'chip';
    const act=o.app?` onclick="abrirApp('${o.app}')"`:' disabled';
    return `<button class="${cls}"${act}>${esc(o.provider)}${o.type==='ADS'||o.type==='FREE'?' · gratis':''}</button>`}).join('');
  sh.innerHTML=`<button class="x" onclick="cerrar()">×</button>
    <div class="hero">${it.poster?`<img src="${esc(it.poster)}" alt="">`:''}
      <div><h3>${esc(it.title)}</h3>
      <div class="meta2">${it.year||''} · ${it.type==='SHOW'?'serie':'película'}</div>
      <div style="margin-top:10px">${offers}</div></div></div>
    <p class="ov" id="ov">${esc(it.overview||'')}</p>
    <div class="row">
      ${it.free_id?`<button class="b pri" onclick="verGratis('${it.free_id}')">▶ Ver gratis</button>`:''}
      <button class="b" onclick="fav(this,'${esc(it.title)}','${esc(it.poster||'')}','${it.year||''}','${it.type||''}')">☆ Mi lista</button>
    </div>`;
  if(!it.overview){
    const r=await api('/api/title?t='+encodeURIComponent(it.title));
    if(r.item&&r.item.overview){$('#ov').textContent=r.item.overview;it.overview=r.item.overview}
  }
}
function cerrar(){$('#sheet').className=''}

async function verGratis(id){
  toast('mandando a la tele…');
  const r=await api('/api/free/play',{id});
  toast(r.ok?'▶ reproduciendo':'no jaló: '+(r.error||r.msg||''));
  if(r.ok){cerrar();refresh()}
}
async function abrirApp(id){const r=await api('/api/roku/app',{id});toast(r.ok?'abriendo app':'no pude')}
async function fav(btn,title,poster,year,type){
  const r=await api('/api/fav',{title,poster,year,type});
  btn.textContent=(r.items||[]).some(f=>f.title===title)?'★ En mi lista':'☆ Mi lista';
  toast('ok');
}
async function ctl(action,value){const r=await api('/api/control',{action,value:value||0});toast(r.ok?'ok':(r.error||''));refresh()}
async function pegar(){try{const t=await navigator.clipboard.readText();if(t)$('#link').value=t.trim()}catch(e){toast('sin permiso del portapapeles')}}
async function castear(){
  const u=$('#link').value.trim();if(!u){toast('pega un enlace');return}
  toast('mandando…');
  const r=await api('/api/castlink',{url:u,title:u.split('/').pop().slice(0,60)});
  toast(r.ok?'▶ reproduciendo':'falló: '+(r.error||r.msg||''));refresh();
}
async function refresh(){
  const s=await api('/api/state');
  const m=(s.dongle&&s.dongle.media)||{};
  const txt=m.title?(m.title+' · '+(m.state||'')):(s.dongle&&s.dongle.online?'tele conectada':'tele apagada');
  $('#nowmini').textContent=txt;
  $('#playing').textContent=m.title?(m.title+' — '+(m.state||'')):(s.dongle&&s.dongle.online?'nada reproduciéndose':'la tele no responde');
}
loadHome();refresh();setInterval(refresh,8000);
</script></body></html>
"""


def kodi_current_file() -> str | None:
    res = kodi("Player.GetItem", {"playerid": 0, "properties": ["file"]})
    item = (res.get("result") or {}).get("item") or {}
    return item.get("file")


def media_url(host: str, path: str) -> str:
    return f"http://{host}/media?p={urllib.parse.quote(path, safe='')}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _json(self, obj, code: int = 200, ctype: str = "application/json"):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            payload = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return
        if path in ("/icon-192.png", "/icon-512.png"):
            f = HERE / path.lstrip("/")
            if not f.is_file():
                self.send_error(404, "sin icono")
                return
            blob = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(blob)
            return
        if path == "/manifest.webmanifest":
            self._json(MANIFEST, ctype="application/manifest+json")
            return
        if path == "/sw.js":
            blob = SW.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(blob)
            return
        if path == "/api/favs":
            self._json({"ok": True, "items": store()["favs"]})
            return
        if path == "/api/probe":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            u = (qs.get("u", [""])[0] or "").strip()
            r = (qs.get("r", [""])[0] or "").strip()
            self._json(probe(u, r) if u else {"ok": False, "error": "falta u"})
            return
        if path == "/api/title":
            t = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("t", [""])[0]
            if not t.strip():
                self._json({"ok": False, "error": "falta el titulo"})
                return
            self._json({"ok": True, "item": guide.availability(t)})
            return
        if path == "/api/recent":
            self._json({"ok": True, "items": store()["recent"]})
            return
        if path == "/media":
            target = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("p", [None])[0]
            if not target or not Path(target).is_file():
                self.send_error(404, "no file")
                return
            data = Path(target)
            size = data.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                start = int(a) if a else 0
                end = int(b) if b else size - 1
                end = min(end, size - 1)
            length = end - start + 1
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with data.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(chunk)
            return
        if path == "/api/catalog":
            self._json({"items": catalog()})
            return
        if path == "/api/search":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0]
            items = guide.search(q)
            for it in items:
                hit = free.find(it["title"])
                if hit:
                    it["free_id"] = hit["id"]
                    it["free_name"] = hit["name"]
            self._json({"ok": True, "query": q, "items": items})
            return
        if path == "/api/popular":
            self._json({"ok": True, "items": guide.trending(24)})
            return
        if path == "/api/home":
            self._json({"ok": True, "items": home_feed(), "services": store()["services"]})
            return
        if path == "/api/services":
            self._json({"ok": True, "services": store()["services"], "all": guide.provider_list()})
            return
        if path == "/api/providers":
            self._json({"ok": True, "items": guide.provider_list()})
            return
        if path == "/api/provider":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            short = (qs.get("p", [""])[0] or "").strip()
            self._json({"ok": bool(short), "id": short, "items": guide.by_provider(short, 24)})
            return
        if path == "/api/free":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = (qs.get("q", [""])[0] or "").strip()
            only = (qs.get("only", [""])[0] or "").strip()
            limit = int(qs.get("n", ["60"])[0] or 60)
            items = free.search(q, limit=limit, only=only)
            out = []
            for it in items:
                out.append({**it, "here": True})
            self._json({"ok": True, "items": out, "stats": free.stats()})
            return
        if path == "/api/apps":
            self._json({"ok": True, "apps": roku_apps()})
            return
        if path == "/api/state":
            cast = cast_device(wait=3)
            media = {"state": None, "title": None}
            online = False
            if cast is not None:
                try:
                    st = cast.media_controller.status
                    media = {"state": st.player_state, "title": st.title}
                    online = True
                except Exception:  # noqa: BLE001
                    pass
            self._json({"dongle": {"online": online, "media": media}, "tv": {"input": tv_input()}})
            return
        self.send_error(404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._body()
        if path == "/api/cast":
            ok, msg = cast_play(body.get("url", ""), body.get("ctype", "video/mp4"), body.get("title", ""))
            if ok:
                subprocess.run([str(ROKU), "launch", "tvinput.hdmi1"], capture_output=True, timeout=15)
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/control":
            ok, msg = cast_control(body.get("action", ""), float(body.get("value") or 0))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/roku/key":
            self._json({"ok": roku(f"/keypress/{body.get('key', 'Home')}")})
            return
        if path == "/api/roku/app":
            self._json({"ok": roku(f"/launch/{body.get('id', '')}")})
            return
        if path == "/api/services":
            want = [x for x in (body.get("services") or []) if isinstance(x, str)]
            data = store()
            data["services"] = want[:8]
            store_save(data)
            self._json({"ok": True, "services": data["services"], "items": home_feed()})
            return
        if path == "/api/fav":
            data = fav_toggle(body)
            self._json({"ok": True, "items": data["favs"]})
            return
        if path == "/api/favs/check":
            data = favs_check()
            self._json({"ok": True, "items": data["favs"]})
            return
        if path == "/api/recent":
            data = recent_add(body)
            self._json({"ok": True, "items": data["recent"]})
            return
        if path == "/api/free/play":
            item_id = (body.get("id") or "").strip()
            got = free.resolve(item_id) if item_id else None
            if not got:
                self._json({"ok": False, "error": "no encontré ese título en la videoteca"})
                return
            pl = proxied(got["url"])
            if free.is_slate(got["url"], pl):
                self._json({"ok": False, "error": "Pluto ya lo quitó (laja de reemplazo)"})
                return
            target = free.best_variant(pl)
            ok, msg = cast_play(target, "application/x-mpegURL", got["title"])
            if ok:
                subprocess.run([str(ROKU), "launch", chromecast_input()], capture_output=True, timeout=15)
                api_recent = {"title": got["title"], "type": "FREE", "poster": ""}
                try:
                    recent_add(api_recent)
                except Exception:  # noqa: BLE001
                    pass
            self._json({"ok": ok, "msg": msg, "title": got["title"]})
            return
        if path == "/api/castlink":
            link = (body.get("url") or "").strip()
            if not link:
                self._json({"ok": False, "error": "pega un enlace primero"})
                return
            ref = (body.get("referer") or "").strip()
            ua = (body.get("ua") or "").strip()
            title = (body.get("title") or "enlace").strip()[:90]
            info = probe(link, ref, ua)
            if not info.get("ok"):
                self._json({"ok": False, "error": "no pude abrir el enlace: " + (info.get("error") or "?")})
                return
            ctype = guess_type(link)
            ok, msg = cast_play(proxied(link, ref, ua), ctype, title)
            if ok:
                subprocess.run([str(ROKU), "launch", chromecast_input()], capture_output=True, timeout=15)
            self._json({"ok": ok, "msg": msg, "type": ctype, "probe": info})
            return
        if path == "/api/roku/search":
            q = urllib.parse.quote((body.get("q") or "").strip(), safe="")
            ok = roku(f"/search/browse?type=movie&q={q}&launch=true")
            time.sleep(0.4)
            ok = roku(f"/search/browse?type=tvshow&q={q}&launch=true") or ok
            self._json({"ok": ok, "q": body.get("q")})
            return
        if path == "/api/roku/input":
            self._json({"ok": roku(f"/launch/tvinput.hdmi{int(body.get('input', 1))}")})
            return
        if path == "/api/kodi/totv":
            file_path = body.get("path") or kodi_current_file()
            if not file_path:
                self._json({"ok": False, "error": "kodi no esta reproduciendo nada"})
                return
            if not Path(file_path).is_file():
                self._json({"ok": False, "error": f"no alcanzo {file_path}"})
                return
            host = self.headers.get("Host") or "127.0.0.1"
            ok, msg = cast_play(media_url(host, file_path), "video/mp4", Path(file_path).name)
            if ok:
                subprocess.run([str(ROKU), "launch", "tvinput.hdmi1"], capture_output=True, timeout=15)
            self._json({"ok": ok, "msg": msg, "url": media_url(host, file_path)})
            return
        if path == "/api/kodi":
            res = kodi(body.get("method", "JSONRPC.Ping"), body.get("params") or {})
            self._json({"ok": "error" not in res, "result": res.get("result")})
            return
        self.send_error(404)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8899)
    p.add_argument("--bind", default="0.0.0.0")
    a = p.parse_args(argv)
    ensure_proxy()
    srv = ThreadingHTTPServer((a.bind, a.port), Handler)
    srv.daemon_threads = True
    print(f"kubo-phone on http://{a.bind}:{a.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
