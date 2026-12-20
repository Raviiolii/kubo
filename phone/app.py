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
import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from accounts import COLORS, ProfileStore
from watch import WatchStore, content_key, resume_seconds

HOME = Path.home()
ROOT = Path(os.environ.get("KUBO_ROOT", str(Path(__file__).resolve().parent.parent)))
BIN = Path(os.environ.get("KUBO_BIN", str(HOME / "agent-workspace/bin")))
CACHE = Path(os.environ.get("KUBO_CACHE", str(HOME / "agent-workspace/out/castctl")))
ROKU = BIN / ("roku.py" if os.name == "nt" else "roku")
ROKU_CMD = [sys.executable, str(ROKU)] if os.name == "nt" else [str(ROKU)]
ROKU_IP = os.environ.get("KUBO_ROKU_IP", "192.168.68.101")
CAST_IP = ""  # la IP real la resuelve castfind; un seed fijo ya mordió (era la cámara, no el dongle)
CAST_FIND = BIN / "castfind.py"
KODI = "http://[::1]:8080/jsonrpc"
CATALOG = Path(os.environ.get("KUBO_CATALOG", str(HOME / "kubo/roku/app/data/catalog.json")))
PLUTO_CACHE = CACHE / "pluto_es.json"

def _lan_ip() -> str:
    """IP LAN de ESTA máquina. El fallback era 192.168.68.113 (el portátil, que
    se suspende): si ya no se puede resolver, 127.0.0.1 y ensure_proxy() repinta
    la IP apenas vuelva la red — el video jamás debe depender del portátil."""
    for target in (("1.1.1.1", 80), ("8.8.8.8", 53), ("192.168.68.6", 53)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect(target)
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            continue
    return "127.0.0.1"

PROXY = os.environ.get("KUBO_PROXY", f"http://{_lan_ip()}:8766")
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
CAST_AT = 0.0
LAST_PLAY: dict = {}   # qué se puso al final, para cambiar voz/subs sin volver a la hoja
PLAY_LOCK = threading.Lock()
CAPTURE_LOCK = threading.Lock()
PROFILE_LOCAL = threading.local()
WATCHES: dict[str, WatchStore] = {}
WATCHES_LOCK = threading.Lock()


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
PROFILE_ROOT = Path(os.environ.get("KUBO_PROFILE_ROOT", str(HERE)))
PROFILES = ProfileStore(PROFILE_ROOT)
PUBLIC_ACCESS = os.environ.get("KUBO_PUBLIC_ACCESS", "").lower() in ("1", "true", "yes", "on")
INSTALL_URL = os.environ.get("KUBO_INSTALL_URL", "https://sealy-laptop.tail593279.ts.net/static/kubo.apk")
MAX_BODY_BYTES = 65536
MAX_PLAYLIST_BYTES = 2 * 1024 * 1024
PHONE_MEDIA_TTL = 8 * 3600
MEDIA_SECRET = os.environ.get("KUBO_MEDIA_SECRET") or PROFILES.secret()
URI_ATTR = re.compile(r'URI="([^"]+)"')
CONTROL_PATHS = {
    "/api/play", "/api/next", "/api/control", "/api/voice", "/api/track",
    "/api/cast", "/api/castlink", "/api/free/play", "/api/kodi",
    "/api/kodi/totv", "/api/roku/key", "/api/roku/app",
    "/api/roku/search", "/api/roku/input",
}

PUBLIC_BLOCKED = {
    "/media", "/api/probe", "/api/cast", "/api/castlink", "/api/free/play",
    "/api/play", "/api/next", "/api/control", "/api/voice", "/api/track",
    "/api/kodi", "/api/kodi/totv", "/api/apps", "/api/now", "/api/state",
    "/api/roku/key", "/api/roku/app", "/api/roku/search", "/api/roku/input",
}


def active_profile_id() -> str:
    return getattr(PROFILE_LOCAL, "profile_id", "") or PROFILES.default_id()


def watch_store(profile_id: str = "") -> WatchStore:
    profile_id = profile_id or active_profile_id()
    with WATCHES_LOCK:
        if profile_id not in WATCHES:
            override = os.environ.get("KUBO_WATCH_STATE", "")
            path = Path(override) if override and profile_id == PROFILES.default_id() else PROFILES.state_path(profile_id, "watch.json")
            WATCHES[profile_id] = WatchStore(path)
        return WATCHES[profile_id]

MANIFEST = {
    "id": "/",
    "name": "Kubo — cine en tu teléfono y tele",
    "short_name": "Kubo",
    "description": "Películas y series en español, con historial y reanudación en tu teléfono o tele.",
    "lang": "es-MX",
    "dir": "ltr",
    "start_url": "/?source=pwa",
    "scope": "/",
    "display": "standalone",
    "display_override": ["standalone", "minimal-ui"],
    "orientation": "portrait",
    "prefer_related_applications": False,
    "launch_handler": {"client_mode": ["navigate-existing", "navigate"]},
    "categories": ["entertainment", "movies", "tv"],
    "background_color": "#07080d",
    "theme_color": "#07080d",
    "shortcuts": [
        {"name": "Seguir viendo", "url": "/?view=home&section=continue", "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]},
        {"name": "Mi historial", "url": "/?view=history", "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]},
    ],
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

SW = """
const CACHE='kubo-v6';
const SHELL=['/','/manifest.webmanifest','/hls.min.js','/icon-192.png','/icon-512.png'];
self.addEventListener('install',e=>{e.waitUntil(caches.open(CACHE).then(c=>c.addAll(SHELL)).then(()=>self.skipWaiting()))});
self.addEventListener('activate',e=>{e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim()))});
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.startsWith('/api/')||u.pathname==='/media'||u.pathname.startsWith('/phone/media/'))return;
  e.respondWith(fetch(e.request).then(r=>{
    if(r.ok){const c=r.clone();e.waitUntil(caches.open(CACHE).then(x=>x.put(e.request,c)))}
    return r;
  }).catch(async()=>{
    const cached=await caches.match(e.request);
    if(cached)return cached;
    if(e.request.mode==='navigate')return caches.match('/');
    return new Response('Sin conexión',{status:503,headers:{'Content-Type':'text/plain; charset=utf-8'}});
  }));
});
"""


def store() -> dict:
    """Estado pequeño y persistente: mi lista + lo último que abriste."""
    path = PROFILES.state_path(active_profile_id(), "state.json")
    with STATE_LOCK:
        try:
            data = json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            data = {}
    data.setdefault("favs", [])
    data.setdefault("recent", [])
    data.setdefault("services", ["nfx", "mxx", "dnp", "prv"])
    return data


def store_save(data: dict) -> None:
    path = PROFILES.state_path(active_profile_id(), "state.json")
    with STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(path)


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
import lm  # noqa: E402  (resolvedor lookmovie: imdb -> HLS que se reproduce)
import lat  # noqa: E402  (voz latina desde embed69: mismo imdb -> HLS doblado)
import ani  # noqa: E402  (doblaje en inglés desde AniHQ: título -> MP4/HLS doblado)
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


def _patch_pychromecast_hosts() -> None:
    """zeroconf ≥0.13x devuelve IPv4Address en vez de str y pychromecast 14.1 se lo
    pasa tal cual a getaddrinfo → TypeError que MATA el ConnectionThread: el dongle
    queda 'conectado' con estado congelado y los /api/now expiran (parón del
    18/dic). Normalizar a str arregla todos los caminos mDNS."""
    try:
        import pychromecast.dial as pcd
        if getattr(pcd, "_kubo_host_str_patch", False):
            return
        _orig = pcd.get_host_from_zc_service_info

        def _safe(service_info):
            host, port = _orig(service_info)
            return (str(host) if host is not None else None, port)

        pcd.get_host_from_zc_service_info = _safe

        # socket_client hizo `from .dial import get_host_from_service` al importar:
        # hay que re-vincular TAMBIÉN ahí, o el reconnect interno sigue viendo la
        # versión sin normalizar (el parpazo zombie que sobrevivió al primer fix).
        _ogfs = pcd.get_host_from_service

        def _safe_gfs(service, zconf):
            host, port, info = _ogfs(service, zconf)
            return (str(host) if host is not None else None, port, info)

        pcd.get_host_from_service = _safe_gfs
        try:
            import pychromecast.socket_client as scm
            scm.get_host_from_service = _safe_gfs
        except Exception:  # noqa: BLE001
            pass
        pcd._kubo_host_str_patch = True
    except Exception:  # noqa: BLE001 - sin pychromecast (otras máquinas) sigue vivo
        pass


_patch_pychromecast_hosts()


def cast_drop() -> None:
    """Suelta la conexión con el dongle (cada reconexión deja una sesión abierta)."""
    global CAST
    with LOCK:
        cast, CAST = CAST, None
    if cast is not None:
        try:
            cast.disconnect(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def cast_device(wait: float = 12.0, max_age: float = 900.0):
    """Conexión con el Chromecast. La vieja JAMÁS se descarta hasta que la nueva
    esté probada en pie: un refresco fallido (castfind flojo, dongle dormido) no
    puede dejar al pipe sin mando, que era otra forma de morir."""
    global CAST, CAST_AT
    with LOCK:
        cur = CAST
        if cur is not None and (time.time() - CAST_AT) < max_age:
            try:
                _ = cur.status
                return cur
            except Exception:  # noqa: BLE001
                pass  # cache podrida: se reconstruye abajo
        from uuid import UUID
        from pychromecast import Chromecast
        from pychromecast.models import CastInfo, HostServiceInfo

        ip = cast_ip()
        new = None
        if ip:
            try:
                info = CastInfo(
                    {HostServiceInfo(ip, 8009)},
                    UUID("646f5fa7-caae-55ce-7a4e-8f6c79755774"),
                    "Chromecast",
                    "Chromecast",
                    ip,
                    8009,
                    "cast",
                    None,
                )
                cand = Chromecast(cast_info=info, tries=1, retry_wait=1, timeout=3)
                cand.wait(timeout=wait)
                new = cand
            except Exception:  # noqa: BLE001
                new = None
        if new is None:
            # sin conexión nueva: conservar la vieja si todavía responde
            if cur is not None:
                try:
                    _ = cur.status
                    return cur
                except Exception:  # noqa: BLE001
                    pass
            CAST, CAST_AT = None, 0.0
            if cur is not None:
                try:
                    cur.disconnect(timeout=3)
                except Exception:  # noqa: BLE001
                    pass
            return None
        if cur is not None:
            try:
                cur.disconnect(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        CAST, CAST_AT = new, time.time()
        return new


def fresh_status(cast, wait: float = 1.4):
    """Al conectar de cero el estado viene vacío: hay que pedirlo."""
    mc = cast.media_controller
    try:
        if mc.status.media_session_id is None:
            mc.update_status()
            end = time.time() + wait
            while time.time() < end and mc.status.media_session_id is None:
                time.sleep(0.15)
    except Exception:  # noqa: BLE001
        pass
    return mc.status


def sub_track(track_id: int, lang: str, name: str, url: str) -> dict:
    """Una pista de subtítulos para el LOAD del Default Media Receiver."""
    return {
        "trackId": track_id,
        "trackContentId": url,
        "language": lang,
        "name": name,
        "subtype": "SUBTITLES",
        "type": "TEXT",
        "trackContentType": "text/vtt",
    }


def _track_type(blob: dict) -> str:
    return ((blob or {}).get("type") or "").upper()


def track_list(status) -> list[tuple]:
    """pychromecast expone las pistas como dict {id: {…}} o como lista [{trackId:…}]."""
    raw = status.subtitle_tracks or []
    pairs = (
        list(raw.items())
        if isinstance(raw, dict)
        else [((t or {}).get("trackId"), t or {}) for t in raw]
    )
    out = []
    for k, v in pairs:
        try:
            out.append((int(k), v or {}))
        except (TypeError, ValueError):
            continue
    return out


def edit_tracks(mc, active: list[int], timeout: float = 8.0) -> tuple[bool, str]:
    """EDIT_TRACKS_INFO con mediaSessionId (si no, el receiver lo ignora)."""
    done = threading.Event()
    res: dict = {"ok": False, "data": None}

    def cb(ok: bool, data: dict | None) -> None:
        res["ok"], res["data"] = ok, data
        done.set()

    msg: dict = {"type": "EDIT_TRACKS_INFO", "activeTrackIds": list(active)}
    sid = mc.status.media_session_id
    if sid is not None:
        msg["mediaSessionId"] = sid
    try:
        mc.send_message(msg, inc_session_id=True, callback_function=cb)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:90]
    done.wait(timeout)
    data = res["data"] or {}
    if not res["ok"] or data.get("type") in ("INVALID_REQUEST", "LOAD_FAILED"):
        return False, str(data.get("reason") or data.get("type") or "el receptor no aceptó el cambio")[:90]
    return True, "ok"


def tracks_of(status, kind: str) -> list[dict]:
    """Pistas TEXT o AUDIO del media actual, con la de español primero."""
    out = []
    for tid, t in track_list(status):
        if _track_type(t) != kind:
            continue
        try:
            tid_i = int(tid)
        except (TypeError, ValueError):
            continue
        lang = ((t or {}).get("language") or "").lower()
        name = (t or {}).get("name") or (t or {}).get("language") or f"pista {tid_i}"
        if kind == "TEXT" and (lang.startswith("es") or "espa" in name.lower()):
            name = "Español"
        elif kind == "TEXT" and lang.startswith("en"):
            name = "Inglés"
        out.append({"id": tid_i, "name": name, "lang": lang})
    out.sort(key=lambda x: (not x["lang"].startswith("es"), x["id"]))
    return out


def current_tracks(status) -> list[int]:
    out = []
    for x in status.current_subtitle_tracks or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def auto_es_audio(cast) -> None:
    """Si la copia trae pista de audio en español, la deja puesta sola."""
    try:
        mc = cast.media_controller
        st = mc.status
        tracks = dict(track_list(st))
        cur = current_tracks(st)
        pick = None
        for tid, t in tracks.items():
            if _track_type(t) != "AUDIO":
                continue
            lang = ((t or {}).get("language") or "").lower()
            name = ((t or {}).get("name") or "").lower()
            if lang.startswith("es") or any(
                w in name for w in ("español", "espanol", "latino", "spanish")
            ):
                pick = int(tid)
                break
        if pick is None:
            return
        keep = [x for x in cur if _track_type(tracks.get(x)) != "AUDIO"]
        new = keep + [pick]
        if new != cur:
            edit_tracks(mc, new)
    except Exception:  # noqa: BLE001
        pass


def cast_play(
    url: str,
    ctype: str,
    title: str,
    subs: str | None = None,
    tracks: list[dict] | None = None,
    active: list[int] | None = None,
    metadata: dict | None = None,
    stream_type: str = "BUFFERED",
    start_at: float = 0,
) -> tuple[bool, str]:
    """LOAD con pistas propias y, si se pide, reanudación en `start_at` segundos."""
    cast = cast_device()
    if cast is None:
        return False, "chromecast offline"
    media = {
        "contentId": url,
        "streamType": stream_type,
        "contentType": ctype,
        "metadata": metadata or {"metadataType": 0, "title": title},
    }
    tr = tracks
    if tr is None and subs:
        tr = [sub_track(1, "es-MX", "Español", subs)]
        if active is None:
            active = [1]
    if tr:
        media["tracks"] = tr
        media["textTrackStyle"] = {
            "backgroundColor": "#00000000",
            "edgeType": "OUTLINE",
            "edgeColor": "#000000FF",
            "fontScale": 1.0,
        }
    msg = {
        "type": "LOAD",
        "media": media,
        "autoplay": True,
        "currentTime": max(0, float(start_at or 0)),
        "customData": {},
        "activeTrackIds": active or [],
    }
    mc = cast.media_controller
    got: dict = {}

    def on_resp(ok: bool, data) -> None:
        got["ok"] = ok
        got["data"] = data if isinstance(data, dict) else {}

    try:
        mc.send_message(msg, inc_session_id=True, callback_function=on_resp)
    except Exception as exc:  # noqa: BLE001
        cast_drop()
        return False, str(exc)[:90]
    # esperar la respuesta del receptor (llega en 1–2 s) y luego el arranque real
    for _ in range(40):
        if got:
            break
        time.sleep(0.25)
    data = got.get("data") or {}
    if data.get("type") in ("LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST"):
        return False, str(data.get("type") or "load failed")[:90]
    deadline = time.time() + 30
    while time.time() < deadline:
        time.sleep(1.5)
        try:
            mc.update_status()
        except Exception:  # noqa: BLE001
            pass
        st = mc.status
        if st.player_state in ("PLAYING", "BUFFERING") and (st.duration or 0) > 0:
            auto_es_audio(cast)
            return True, st.player_state
        if st.player_state == "IDLE" and st.idle_reason in ("ERROR", "CANCELLED"):
            return False, f"el receptor no pudo ({st.idle_reason.lower()})"
    st = mc.status
    return (st.player_state in ("PLAYING", "BUFFERING")), (st.player_state or "loading")


def cast_track(kind: str, track_id: int) -> tuple[bool, str]:
    """Prende/apaga una pista (text=subtítulos, audio=voz) sin recargar el video."""
    cast = cast_device()
    if cast is None:
        return False, "chromecast offline"
    mc = cast.media_controller
    st = fresh_status(cast)
    if st.media_session_id is None:
        return False, "nada reproduciéndose"
    tracks = dict(track_list(st))
    want = "TEXT" if kind == "text" else "AUDIO"
    cur = current_tracks(st)
    new = [x for x in cur if _track_type(tracks.get(x)) != want]
    if track_id:
        new.append(int(track_id))
    ok, msg = edit_tracks(mc, new)
    if not ok:
        return False, msg
    time.sleep(1.0)
    try:
        mc.update_status()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.8)
    return True, "ok"


def now_state() -> dict:
    """Lo que la tele está haciendo ahora: tiempo, pistas, volumen."""
    cast = cast_device(wait=4)
    if cast is None:
        return {"ok": True, "online": False, "state": None}
    st = fresh_status(cast, wait=1.0)
    try:
        capture_watch(status=st)
    except Exception:  # noqa: BLE001 - el control no debe fallar por el historial
        pass
    cur = current_tracks(st)
    text = tracks_of(st, "TEXT")
    audio = tracks_of(st, "AUDIO")
    vol = None
    try:
        vol = cast.status.volume_level
    except Exception:  # noqa: BLE001
        pass
    with PLAY_LOCK:
        last = dict(LAST_PLAY)
    position = float(st.adjusted_current_time or st.current_time or 0)
    duration = float(st.duration or 0)
    owned = bool(last.get("profile_id")) and last.get("profile_id") == active_profile_id()
    nxt = last.get("next_episode") if owned else None
    return {
        "ok": True,
        "online": True,
        "state": st.player_state,
        "title": st.title or "",
        "time": position,
        "duration": duration,
        "seekable": bool(st.supports_seek),
        "text": text,
        "audio": audio,
        "curText": [t["id"] for t in text if t["id"] in cur],
        "curAudio": [t["id"] for t in audio if t["id"] in cur],
        "voice": last.get("playing_audio") or "",
        "voice_src": last.get("audio_src") or "",
        "can_voice": bool(last.get("imdb") or last.get("en")),
        "vol": None if vol is None else round(vol * 100),
        "watch": {
            "owned": owned,
            "kind": last.get("kind") or "",
            "season": int(last.get("season") or 1),
            "episode": int(last.get("episode") or 1),
            "ep_title": last.get("ep_title") or "",
            "next": nxt,
            "near_end": bool(nxt and duration and 0 <= duration - position <= 90),
            "remaining": max(0, round(duration - position)) if duration else 0,
        },
    }


def capture_watch(force: bool = False, status=None) -> dict | None:
    """Guarda el avance del título activo como máximo una vez cada 8 segundos.

    El hilo de fondo sigue guardando aunque se cierre la página del teléfono.
    `session_id` evita que una respuesta vieja ensucie el título que acaba de empezar.
    """
    if not CAPTURE_LOCK.acquire(blocking=False):
        return None
    try:
        with PLAY_LOCK:
            last = dict(LAST_PLAY)
        watch_id = last.get("id")
        if not watch_id:
            return None
        history = watch_store(str(last.get("profile_id") or ""))
        now = time.time()
        if not force and now - float(last.get("captured_at") or 0) < 8:
            return None
        with PLAY_LOCK:
            if LAST_PLAY.get("id") == watch_id:
                LAST_PLAY["captured_at"] = now
        if status is None:
            cast = cast_device(wait=2)
            if cast is None:
                return None
            status = fresh_status(cast, wait=0.25)
        expected = last.get("session_id")
        actual = getattr(status, "media_session_id", None)
        if expected and actual and int(expected) != int(actual):
            # el receptor re-armanó su sesión (retry del receiver, play desde otro
            # sitio): NO cegar la captura — adoptar la sesión viva como canónica.
            with PLAY_LOCK:
                if LAST_PLAY.get("id") == watch_id:
                    LAST_PLAY["session_id"] = int(actual)
            print(f"[revive] sesión adoptada {expected}->{actual} (captura)",
                  flush=True)
        state = str(status.player_state or "").upper()
        position = float(status.adjusted_current_time or status.current_time or 0)
        duration = float(status.duration or 0)
        if state == "IDLE":
            if str(status.idle_reason or "").upper() == "FINISHED":
                with PLAY_LOCK:
                    if LAST_PLAY.get("id") == watch_id:
                        # terminó solo: el perro no debe revivir esto desde cero
                        LAST_PLAY["user_stop_at"] = time.time()
                        nxt = dict(LAST_PLAY.get("next_episode") or {})
                        autoplay = LAST_PLAY.get("kind") == "show" and bool(nxt)
                persist_last_play()
                result = history.progress(watch_id, position, duration, "FINISHED")
                if autoplay:
                    # «que nunca pare»: capítulo siguiente SOLO si la tele está
                    # despierta (no encender teles apagadas ni pelear con el user)
                    threading.Thread(target=_advance_next, name="kubo-autonext",
                                     daemon=True).start()
                return result
            return None
        if state not in ("PLAYING", "PAUSED", "BUFFERING") or position < 0:
            return None
        saved = history.progress(
            watch_id, position, duration, state,
            str(last.get("playing_audio") or last.get("audio") or ""),
            str(last.get("subs") or ""),
        )
        fkey_now, dur_now = "", 0.0
        if saved:
            with PLAY_LOCK:
                if LAST_PLAY.get("id") == watch_id:
                    LAST_PLAY["position"] = saved.get("position") or 0
                    LAST_PLAY["duration"] = saved.get("duration") or 0
                    # posición VIVA en el dict en memoria (history puede ir a su
                    # ritmo): es la que guía el read-ahead del proxy
                    LAST_PLAY["posf"] = int(position or 0)
                    fkey_now = str(LAST_PLAY.get("fkey") or "")
                    dur_now = float(saved.get("duration") or duration or 0)
            if fkey_now and dur_now > 0:
                # el proxy tiene el playlist congelado (10 s/seg): el playhead
                # real va POR DETRÁS del índice que la TV pide (buffer interno);
                # solo así el filler rellena de verdad hacia delante
                proxy_seek(fkey_now, int(position // 10), int(dur_now // 10) + 1)
        return saved
    except Exception:  # noqa: BLE001 - una desconexión no tumba el servidor
        return None
    finally:
        CAPTURE_LOCK.release()


def watch_worker() -> None:
    while True:
        time.sleep(5)
        capture_watch()


REVIVE_LIMIT = 3      # intentos seguidos fallidos antes de enfriar
REVIVE_COOLDOWN = 300  # enfriado: reintenta cada 5 min — un título jamás muere del todo
_PROXY_SPAWN_AT = 0.0  # enfriamiento: revive_worker llama a ensure_proxy cada 8 s


def _tv_awake() -> bool:
    """El dongle responde eureka con standby=False solo ve una pantalla encendida."""
    ip = cast_ip()
    if not ip:
        return False
    try:
        with urllib.request.urlopen(
                f"http://{ip}:8008/setup/eureka_info?options=detail", timeout=4) as r:
            d = json.loads(r.read(16384).decode("utf-8", "replace"))
        return not bool(d.get("standby", True))
    except Exception:  # noqa: BLE001
        return False


def proxy_seek(key: str, index: int, total: int) -> None:
    """Dile al proxy dónde está el playhead REAL (la TV pide segmentos 3-4x más
    rápido de lo que los reproduce; sin esto el _filler rellena desde el último
    índice pedido y se queda atrás)."""
    try:
        req = urllib.request.Request(
            f"{PROXY}/v/{key}/seek?i={index}&n={total}", method="POST")
        urllib.request.urlopen(req, timeout=1.5).read(2)
    except Exception:  # noqa: BLE001
        pass


def _advance_next() -> None:
    """Acabó un capítulo: encadenar el siguiente sin pedir permiso (pedido de
    Isaac 19-dic: «que nunca pare»). Nunca fuerza: si el siguiente no está en la
    fuente o la tele está apagada, se queda tranquilo (mejor parado que cambiar de
    capítulo a traición — el bug que nos trajo aquí)."""
    for _ in range(15):  # hasta 3 min: deja que el FINISHED se escriba, la
        time.sleep(12)   # sesión muera y el Wi-Fi del dongle se asiente
        with PLAY_LOCK:
            last = dict(LAST_PLAY)
        if (last.get("user_stop_at") or 0) <= (last.get("started_at") or 0):
            return  # alguien dio stop/play nuevo: esto ya no vale
        if last.get("session_id"):
            return  # hay sesión viva otra vez (revive u otro play): no atropellar
        if _tv_awake():
            break
    else:
        print("[next] tele apagada: no encadeno", flush=True)
        return
    nxt = last.get("next_episode") or {}
    if not nxt.get("season"):
        nxt = following_episode(last) or {}
    if not nxt.get("season"):
        print("[next] no encuentro el capítulo siguiente: se queda parado", flush=True)
        return
    body = {k: last.get(k) for k in
            ("imdb", "en", "title", "kind", "poster", "year", "audio", "subs")}
    body.update({"season": int(nxt["season"]), "episode": int(nxt["episode"]),
                 "resume": False, "next_episode": None})
    res = start_play(body)
    print(f"[next] S{nxt['season']}E{nxt['episode']}: {res.get('ok')} "
          f"{res.get('msg') or res.get('error') or ''}", flush=True)


def revive_worker() -> None:
    """Perro guardián del receptor: si el video muere a mitad (buffer vacío, token
    caído, Wi-Fi cortada, socket del dongle a medio morir) lo reanuda SOLO desde la
    última posición con un enlace recién resuelto.

    Lo que respeta: stop (IDLE/CANCELLED), FINISHED y una pausa hecha desde la app
    (user_pause_at). Lo que NO se fía: `adjusted_current_time` EXTRAPOLA y muestra
    avance con el socket muerto — aquí manda `current_time` crudo, que solo avanza
    si el receptor de verdad reporta. Ante cualquier fallo de lectura se tira la
    conexión con cast_drop() para reencontrar al dongle vivo en el ciclo siguiente."""
    cur_id = ""
    tries = 0
    last_try_at = 0.0
    stall_pos, stall_at = 0.0, 0.0
    prev_state = ""
    stuck = 0
    read_fail = 0
    while True:
        time.sleep(8)
        try:
            ensure_proxy()
            with PLAY_LOCK:
                last = dict(LAST_PLAY)
            watch_id = str(last.get("id") or "")
            if not watch_id:
                cur_id, tries = "", 0
                stall_pos, stall_at, last_try_at = 0.0, 0.0, 0.0
                continue
            if watch_id != cur_id:  # título nuevo: ficha limpia
                cur_id, tries = watch_id, 0
                stall_pos, stall_at, last_try_at = 0.0, 0.0, 0.0
                stuck = 0
            if time.time() - float(last.get("started_at") or 0) < 45:
                continue  # todavía lo está cargando el receptor
            if tries >= REVIVE_LIMIT and time.time() - last_try_at < REVIVE_COOLDOWN:
                continue
            broken = False
            try:
                cast = cast_device(wait=2)
                if cast is None:
                    cast_drop()
                    continue
                st = fresh_status(cast, wait=0.6)
                sid = getattr(st, "media_session_id", None)
                expected = last.get("session_id")
                if sid and expected and int(sid) != int(expected):
                    # sesión nueva en la tele (retry del receiver / play manual):
                    # adoptar, no desarmar el perro (ceguera v2 que dejó al user solo)
                    with PLAY_LOCK:
                        if LAST_PLAY.get("id") == watch_id:
                            LAST_PLAY["session_id"] = int(sid)
                    print(f"[revive] sesión adoptada {expected}->{sid}", flush=True)
                state = str(st.player_state or "").upper()
                reason = str(st.idle_reason or "").upper()
                pos = float(st.current_time or 0)  # CRUDO: no extrapola
                dur = float(st.duration or 0)
                read_fail = 0
            except Exception as exc:  # noqa: BLE001 - mando podrido: tirar y reconectar
                read_fail += 1
                cast_drop()
                prev_state = ""
                if read_fail < 4:
                    continue
                # 4 lecturas seguidas caídas: el mando está muerto, hay que
                # re-LOAD sí o sí (antes esto era silencio eterno — ceguera v2)
                print(f"[revive] {read_fail} lecturas caídas ({type(exc).__name__}) — forzado", flush=True)
                state, reason, pos, dur = "READFAIL", "", 0.0, 0.0
                broken = True
            user_pause = time.time() - float(last.get("user_pause_at") or 0) < 120
            user_stop = float(last.get("user_stop_at") or 0) > float(last.get("started_at") or 0)
            if user_stop:
                continue  # el user paró de verdad: quieto hasta el próximo play
            if state == "PAUSED":
                if user_pause:
                    stall_pos, stall_at = 0.0, 0.0
                    prev_state = state
                    continue
                # PAUSED tras BUFFERING sin orden de la app = se murió el buffer
                broken = prev_state == "BUFFERING"
            elif state == "IDLE":
                # cualquier IDLE que no sea FINISHED = sesión muerta (v2 solo veía
                # ERROR; los CANCELLED/INTERRUPTED del receiver mataban la peli sin
                # que el perro se enterara — el «me saca y la pongo a mano» real)
                broken = reason != "FINISHED"
            elif state != "READFAIL":
                broken = False
            # receptor colgado sin duración (UNKNOWN, o BUFFERING con dur=0):
            # invisible al control de stalls — si dura 5 ticks, sesión podrida
            if state in ("UNKNOWN", "BUFFERING") and dur <= 0 and reason != "FINISHED":
                stuck += 1
                if stuck >= 5:
                    broken = True
            else:
                stuck = 0
            if state in ("PLAYING", "BUFFERING") and dur > 0:
                if pos > stall_pos + 2 or pos < stall_pos - 3:
                    # avanzó (o seek/vuelta atrás deliberado): reloj a cero
                    stall_pos, stall_at, tries = pos, time.time(), 0
                elif not stall_at:
                    stall_pos, stall_at = pos, time.time()
                elif time.time() - stall_at > 60:
                    broken = True  # 60 s sin avanzar: buffer o mando muertos
            if state in ("PLAYING", "BUFFERING", "IDLE", "PAUSED", "UNKNOWN", "READFAIL"):
                if state != prev_state:
                    print(f"[revive] estado {prev_state or '?'}->{state} "
                          f"pos={pos:.0f}/{dur:.0f} reason={reason or '-'}", flush=True)
            if state != "READFAIL":
                prev_state = state
            if not broken:
                continue
            tries += 1
            last_try_at = time.time()
            cast_drop()  # mando podrido: LOAD nuevo con socket nuevo
            PROFILE_LOCAL.profile_id = str(last.get("profile_id") or "")
            body = {k: last.get(k) for k in
                    ("imdb", "en", "title", "kind", "season", "episode",
                     "audio", "subs", "poster", "year")}
            body["resume"] = True
            if pos > 60:
                body["force_at"] = int(pos)  # el store puede mentir (completed/0)
            body["next_episode"] = None
            res = start_play(body)
            print(f"[revive] intento {tries} (S{body.get('season')}E{body.get('episode')} "
                  f"{'stall' if state in ('PLAYING','BUFFERING') else 'idle-error'}"
                  f" pos={pos:.0f}): {res.get('ok')} {res.get('msg') or res.get('error') or ''}",
                  flush=True)
            if res.get("ok"):
                tries = 0
                stall_pos, stall_at = 0.0, 0.0
                prev_state = ""
        except Exception:  # noqa: BLE001 - este hilo jamás se cae
            stall_pos, stall_at = 0.0, 0.0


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


def _looks_hls(url: str) -> bool:
    """Playlists disfrazadas: vidhide/embed69 sirven master.txt (path con urlset)."""
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith(".m3u8") or "urlset" in path or path.rsplit("/", 1)[-1].startswith("master.")


def guess_type(url: str) -> str:
    if _looks_hls(url):
        return "application/x-mpegURL"
    path = urllib.parse.urlparse(url).path.lower()
    for ext, ctype in GUESS_TYPE.items():
        if path.endswith(ext):
            return ctype
    return "video/mp4"


def proxied(url: str, referer: str = "", ua: str = "", fkey: str = "") -> str:
    """Mete cualquier enlace por el proxy: HLS reescrito, AES descifrado, CORS.
    fkey => playlist CONGELADO (v5.3): mismo k = mismo m3u8 siempre, el receiver
    no re-ancla el buffer al re-listar (era la causa nº1 de micro-cortes)."""
    if url.startswith(PROXY):
        return url
    q = "u=" + urllib.parse.quote(url, safe="")
    if referer:
        q += "&r=" + urllib.parse.quote(referer, safe="")
    if ua:
        q += "&ua=" + urllib.parse.quote(ua, safe="")
    if _looks_hls(url):
        if fkey:
            return f"{PROXY}/v/{fkey}/x.m3u8?{q}"
        return f"{PROXY}/h/x.m3u8?{q}"
    ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
    ext = ext if ext.isalnum() and len(ext) <= 4 else "bin"
    return f"{PROXY}/p/x.{ext}?{q}"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def phone_media_url(proxy_url: str) -> str:
    payload = _b64url(json.dumps({"u": proxy_url, "e": int(time.time()) + PHONE_MEDIA_TTL}, separators=(",", ":")).encode())
    signature = hmac.new(MEDIA_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"/phone/media/{payload}.{signature}"


def phone_media_target(token: str) -> str | None:
    payload, separator, signature = token.partition(".")
    expected = hmac.new(MEDIA_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not separator or not hmac.compare_digest(expected, signature):
        return None
    try:
        data = json.loads(_b64url_decode(payload))
        if not isinstance(data, dict):
            return None
        target = urllib.parse.urlsplit(str(data.get("u") or ""))
        proxy = urllib.parse.urlsplit(PROXY)
        if int(data.get("e") or 0) < int(time.time()):
            return None
        if target.scheme != proxy.scheme or target.netloc != proxy.netloc:
            return None
        return target.geturl()
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _phone_playlist_link(link: str, base_url: str, referer: str, ua: str) -> str:
    absolute = urllib.parse.urljoin(base_url, link)
    parsed = urllib.parse.urlsplit(absolute)
    proxy = urllib.parse.urlsplit(PROXY)
    if parsed.scheme == proxy.scheme and parsed.netloc == proxy.netloc:
        target = absolute
    else:
        target = proxied(absolute, referer, ua)
    return phone_media_url(target)


def rewrite_phone_playlist(text: str, proxy_url: str) -> str:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(proxy_url).query)
    base_url = query.get("u", [proxy_url])[0]
    referer = query.get("r", [""])[0]
    ua = query.get("ua", [""])[0]
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(URI_ATTR.sub(
                lambda match: 'URI="' + _phone_playlist_link(match.group(1), base_url, referer, ua) + '"',
                line,
            ))
        else:
            out.append(_phone_playlist_link(line, base_url, referer, ua))
    return "\n".join(out) + "\n"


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


# Voz original de títulos concretos cuando no es inglés (se muestra tal cual).
ORIGINAL_AUDIO = {"tt4508902": "ja"}

# Temporadas donde lookmovie trae el audio en japonés, no doblaje en inglés
# (verificado dic/2026 transcribiendo segmentos con whisper): One Punch Man
# T1 y T3 van en japonés; su T2 sí es doblaje en inglés. Cuando Kubo detecta
# este caso avisa en vez de vender el stream como «Inglés».
LM_NOT_ENGLISH = {"tt4508902": {1, 3}}


def _finite_number(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def play_source(imdb: str, en: str, kind: str, season: int, episode: int,
                audio: str = "es") -> dict:
    """Resuelve el video. audio='es' intenta doblaje latino; si no hay, inglés + subs.

    lookmovie aporta los subtítulos de español (y sirve de respaldo); embed69 aporta
    la voz latina. Se piden los dos a la vez para no pagar dos veces la espera.
    """
    from concurrent.futures import ThreadPoolExecutor

    want_es = (audio or "es").lower().startswith("es")
    want_en = (audio or "").lower().startswith("en")
    s_arg = season if kind == "show" else 0
    e_arg = episode if kind == "show" else 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_lm = pool.submit(lm.play, imdb, en, kind, season, episode)
        f_lat = pool.submit(lat.resolve, imdb, s_arg, e_arg) if want_es else None
        f_en = pool.submit(ani.resolve_en, en, season, episode) if want_en and kind == "show" else None
        res = f_lm.result()
        voice = f_lat.result() if f_lat else {"ok": False, "error": "pediste el audio original"}
        en_voice = f_en.result() if f_en else {"ok": False}
    res = dict(res)
    if want_es and voice.get("ok"):
        res["play_url"] = voice["url"]
        res["referer"] = voice.get("referer") or ""
        res["audio_lang"] = "es"
        res["audio_src"] = voice.get("server") or "embed69"
    elif want_en and en_voice.get("ok"):
        res["play_url"] = en_voice["url"]
        res["referer"] = en_voice.get("referer") or ""
        res["audio_lang"] = "en"
        res["audio_src"] = en_voice.get("server") or "anihq"
    else:
        res["play_url"] = res["url"]
        res["audio_lang"] = ORIGINAL_AUDIO.get(imdb, "en")
        res["audio_src"] = "lookmovie"
        res["audio_note"] = "" if not want_es else (voice.get("error") or "sin doblaje latino")
        if kind == "show" and imdb in LM_NOT_ENGLISH:
            if season in LM_NOT_ENGLISH[imdb]:
                res["audio_lang"] = "ja"
                res["warn"] = (f"lookmovie trae la T{season} de este título en japonés "
                                "y el doblaje en inglés no respondió: va en japonés con subtítulos.")
            else:
                res["audio_lang"] = "en"
    return res


SEASONS_MEMO: dict[str, tuple[float, list[dict]]] = {}
SEASONS_LOCK = threading.Lock()


def seasons_for(imdb: str, title: str) -> list[dict]:
    key = imdb or title.lower()
    with SEASONS_LOCK:
        hit = SEASONS_MEMO.get(key)
        if hit and hit[0] > time.time() - 6 * 3600:
            return hit[1]
    seasons = lm.seasons(imdb, title)
    with SEASONS_LOCK:
        SEASONS_MEMO[key] = (time.time(), seasons)
    return seasons


def following_episode(ctx: dict) -> dict | None:
    if ctx.get("kind") != "show":
        return None
    try:
        seasons = seasons_for(str(ctx.get("imdb") or ""), str(ctx.get("en") or ctx.get("title") or ""))
    except Exception:  # noqa: BLE001
        return None
    season, episode = int(ctx.get("season") or 1), int(ctx.get("episode") or 1)
    for row in seasons:
        if int(row.get("season") or 0) != season:
            continue
        episodes = [int(x) for x in row.get("episodes") or []]
        if episode in episodes:
            pos = episodes.index(episode)
            if pos + 1 < len(episodes):
                return {"season": season, "episode": episodes[pos + 1]}
        else:
            mayores = [x for x in episodes if x > episode]
            if mayores:
                return {"season": season, "episode": min(mayores)}
            # no está en esta temporada: NO saltar al E1 — probar la siguiente
            continue
    later = [int(row.get("season") or 0) for row in seasons if int(row.get("season") or 0) > season]
    if later:
        next_season = min(later)
        row = next(x for x in seasons if int(x.get("season") or 0) == next_season)
        if row.get("episodes"):
            return {"season": next_season, "episode": int(row["episodes"][0])}
    return None


def queue_next_episode(ctx: dict) -> None:
    def resolve() -> None:
        nxt = following_episode(ctx)
        with PLAY_LOCK:
            if LAST_PLAY.get("id") == ctx.get("id"):
                LAST_PLAY["next_episode"] = nxt
                LAST_PLAY["next_checked_at"] = time.time()

    threading.Thread(target=resolve, name="kubo-next-episode", daemon=True).start()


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
    # (probe HTTP directo: get_chromecasts crea threads zeroconf que, con este
    # pychromecast+zeroconf, mueren en getaddrinfo y dejan mando zombi).
    ip = cast_ip()
    if not ip:
        return ports[0]
    try:
        with urllib.request.urlopen(
                f"http://{ip}:8008/setup/eureka_info", timeout=2.5) as r:
            json.loads(r.read(8192))  # responde = dongle vivo en el HDMI1
        return "tvinput.hdmi1"
    except Exception:  # noqa: BLE001
        pass
    return ports[0]


def cast_control(action: str, value: float) -> tuple[bool, str]:
    """El STOP/pause se anota SIEMPRE (aunque el mando esté podrido): si no, el
    perro revive un capítulo que el user acaba de apagar (bucle deBUFFER 19-dic)."""
    if action == "pause":
        with PLAY_LOCK:
            LAST_PLAY["user_pause_at"] = time.time()
        persist_last_play()
    elif action == "stop":
        with PLAY_LOCK:
            LAST_PLAY["user_stop_at"] = time.time()
        persist_last_play()
    cast = cast_device()
    if cast is None:
        return action in ("stop", "pause"), "chromecast offline (marcado)"
    mc = cast.media_controller
    if action == "play":
        mc.play()
    elif action == "pause":
        try:
            mc.pause()
        except Exception:  # noqa: BLE001
            pass
    elif action == "stop":
        try:
            mc.stop()
        except Exception:  # noqa: BLE001
            pass
    elif action == "toggle":
        if mc.status.player_state == "PLAYING":
            mc.pause()
            with PLAY_LOCK:
                LAST_PLAY["user_pause_at"] = time.time()
        else:
            mc.play()
    elif action in ("seek", "seekto"):
        mc.seek(max(0.0, value))
    elif action in ("seekrel", "fw", "back"):
        delta = value if action == "seekrel" else (value or 10) * (1 if action == "fw" else -1)
        base = mc.status.adjusted_current_time or mc.status.current_time or 0
        mc.seek(max(0.0, base + delta))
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
    """The dongle needs the HLS proxy for Pluto (it rejects AES-128 playlists).
    Levanta el proxy local y, si el servicio arrancó sin red, repinta la IP:
    revive_worker lo llama en bucle, así que se auto-sanó en ~8 s."""
    global PROXY
    if os.environ.get("KUBO_EXTERNAL_PROXY") == "1":
        return
    if not os.environ.get("KUBO_PROXY"):
        lan = _lan_ip()
        if lan != "127.0.0.1" and urllib.parse.urlparse(PROXY).hostname != lan:
            PROXY = f"http://{lan}:8766"
    proxy = urllib.parse.urlparse(PROXY)
    host, port = proxy.hostname or "127.0.0.1", proxy.port or 8766
    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex((host, port)) == 0:
            return
    kwargs = {"stdout": subprocess.DEVNULL, "stderr": None}
    global _PROXY_SPAWN_AT
    if time.time() - _PROXY_SPAWN_AT < 15:
        return
    _PROXY_SPAWN_AT = time.time()
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [sys.executable, str(BIN / "castproxy.py"), "--port", str(port)],
        **kwargs,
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
<meta name="theme-color" content="#07080d">
<meta name="mobile-web-app-capable" content="yes">
<meta name="application-name" content="Kubo">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon-192.png" sizes="192x192">
<link rel="apple-touch-icon" href="/icon-192.png">
<meta name="apple-mobile-web-app-title" content="Kubo">
<title>Kubo</title>
<style>
:root{--bg:#07080d;--card:#12151f;--line:#1f2433;--txt:#f4f6fb;--muted:#8b93a7;--acc:#7a63ff;--ok:#0f8a4a}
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
.card{position:relative;background:var(--card);border:1px solid var(--line);border-radius:11px;overflow:hidden;padding:0;text-align:left;color:inherit;font:inherit}
.card.st-done .t{color:#5ad19a}
.card.st-going .t{color:#e8a94c}
.badge{position:absolute;top:6px;right:6px;width:22px;height:22px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:13px;font-style:normal;font-weight:800;color:#fff;box-shadow:0 1px 6px #0009;z-index:2}
.badge.done{background:#1f9d63}
.badge.going{background:#d0872a}
.card img{width:100%;aspect-ratio:2/3;object-fit:cover;background:#0d1018;display:block}
.card .t{font-size:12px;line-height:1.25;padding:6px 7px 8px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:40px}
.card .play{position:absolute;top:6px;right:6px;background:#0f8a4a;border:1px solid #ffffff22;color:#fff;border-radius:8px;font-size:11px;padding:3px 6px;font-weight:700}
input.q{width:100%;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:12px 14px;font-size:16px;outline:none}
input.q:focus{border-color:var(--acc)}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:9px}
button.b{background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:12px 14px;font-size:14px;flex:1;min-width:88px}
button.b:active{background:#1a2032}
button.pri{background:var(--acc);border-color:var(--acc);font-weight:700}
.mini{margin-left:auto;background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;font-size:12px;padding:3px 8px;line-height:1.4}
.pick{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 14px}
.pick button{border:1px solid var(--line);background:var(--card);color:var(--muted);border-radius:11px;padding:10px 13px;font-size:14px;font-weight:600}
.pick button.on{background:var(--acc);border-color:var(--acc);color:#fff}
button.big{font-size:16px;padding:15px 14px}
.hint{color:var(--muted);font-size:13px;padding:8px 0}

/* catálogo de una plataforma */
#cat{position:fixed;inset:0;background:var(--bg);z-index:55;display:none;overflow-y:auto;padding:0 16px 90px}
#cat.on{display:block}
#cat .top{position:sticky;top:0;z-index:5;background:var(--bg);padding:12px 0 10px;border-bottom:1px solid var(--line);margin:0 -16px 12px;padding-left:16px;padding-right:16px}
#cat .top .l1{display:flex;align-items:center;gap:10px}
#cat .back{background:none;border:0;color:var(--txt);font-size:22px;padding:0 4px;line-height:1}
#cat .name{font-size:17px;font-weight:700}
#cat .count{margin-left:auto;font-size:12px;color:var(--muted)}
#cat input.q{margin-top:10px;padding:10px 12px;font-size:15px}
#more{height:40px}

#sheet{position:fixed;inset:0;background:#07080df7;backdrop-filter:blur(10px);z-index:60;display:none;overflow-y:auto;padding:18px 16px 90px}
#sheet.on{display:block}
#sheet .x{position:absolute;right:14px;top:12px;background:none;border:0;color:var(--txt);font-size:24px}
#sheet .hero{display:flex;gap:14px;padding-right:28px}
#sheet .hero img{width:96px;height:144px;border-radius:10px;object-fit:cover;background:#0d1018;flex:none}
#sheet h3{margin:0 0 4px;font-size:18px;line-height:1.2}
#sheet .meta2{color:var(--muted);font-size:13px}
#sheet .ov{color:#c3c9d8;font-size:14px;line-height:1.5;margin:14px 0}
.where{display:inline-block;border:1px solid var(--line);background:#161b28;border-radius:999px;padding:6px 11px;font-size:12px;margin:2px 6px 2px 0;color:var(--txt)}
.where.free{border-color:var(--ok);background:#0c2a1b;color:#8ff0bd;font-weight:600}
.ep{display:flex;gap:10px;margin-top:10px;align-items:center;font-size:13px;color:var(--muted)}
.ep input{width:64px;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:10px;padding:9px;font-size:15px;text-align:center}
/* control remoto */
#tv{position:fixed;inset:0;background:var(--bg);z-index:65;display:none;overflow-y:auto;padding:0 16px 40px}
#tv.on{display:block}
#tv .top{display:flex;align-items:center;gap:10px;position:sticky;top:0;background:var(--bg);padding:12px 0;border-bottom:1px solid var(--line);margin:0 -16px 0;padding-left:16px;padding-right:16px;z-index:5}
#tv .name{font-size:16px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#tv .nowtitle{font-size:20px;font-weight:700;margin:18px 0 2px;line-height:1.25}
#tv .nowsub{color:var(--muted);font-size:13px;min-height:18px}
.times{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;margin-top:-4px}
.tvrow{display:flex;gap:10px;margin:20px 0 4px;align-items:stretch;justify-content:center}
.rbtn{flex:1;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:14px;padding:14px 8px;font-size:20px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px}
.rbtn small{font-size:10px;color:var(--muted);font-weight:600;letter-spacing:.3px}
.rbtn.big{flex:1.25;background:var(--acc);border-color:var(--acc);font-size:28px;padding:8px}
.rbtn:active{filter:brightness(1.3)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:2px 0 8px}
.chips button{border:1px solid var(--line);background:var(--card);color:var(--muted);border-radius:11px;padding:10px 14px;font-size:14px;font-weight:600;min-width:56px;min-height:44px}
.chips button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.chips button b{font-size:11px;opacity:.7;margin-left:4px}
#seasons{flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;padding-bottom:4px}
#seasons button{flex:0 0 auto}
.epgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(52px,1fr));gap:8px;margin:6px 0 2px}
.epgrid button{background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:10px;padding:14px 0;font-size:15px;font-weight:700;min-height:48px}
.epgrid button.on{background:var(--acc);border-color:var(--acc);color:#fff;box-shadow:0 0 0 2px #7c5cff55}
.epgrid button.watched{background:#1a6b45;border-color:#2a9a66;color:#fff}
.epgrid button.progress{background:#8a5a12;border-color:#d08a2a;color:#fff}
.epcell{position:relative;min-width:0}
.eplab{color:var(--muted);font-size:13px;margin:10px 0 4px}
nav{position:fixed;bottom:0;left:0;right:0;background:#07080df2;border-top:1px solid var(--line);display:flex;padding:6px 4px calc(6px + env(safe-area-inset-bottom));z-index:30}
nav a{flex:1;text-align:center;font-size:10px;color:var(--muted);padding:6px 0;border-radius:9px;letter-spacing:.3px}
nav a.on{color:var(--txt);background:#131826}
nav a span{display:block;font-size:19px;line-height:1.25}
#toast{position:fixed;left:50%;bottom:86px;transform:translateX(-50%) translateY(16px);background:#1a2032;border:1px solid var(--line);padding:10px 16px;border-radius:12px;font-size:13px;opacity:0;transition:.22s;pointer-events:none;z-index:110;max-width:86%;text-align:center}
#toast.on{opacity:1;transform:translateX(-50%)}
input[type=range]{width:100%;accent-color:var(--acc)}

.chips.prefs{flex-wrap:wrap;align-items:center;margin:2px 0 10px}
.chips.prefs .plab{font-size:12px;opacity:.65;margin:0 4px 0 0}
.chips.prefs .plab+.plab{margin-left:10px}

/* instalar y retomar: mismos materiales del catálogo, sin otra jerarquía */
.install-btn{margin-left:auto;display:inline-flex;align-items:center;gap:6px;border:1px solid #333b52;background:#151927;color:var(--txt);border-radius:10px;padding:7px 10px;font:600 12px/1 inherit;min-height:34px}
.install-btn svg{width:15px;height:15px}
.install-btn.ready{border-color:#7560da;background:#211b3c}
[hidden]{display:none!important}
.continue-wrap{margin:14px -16px 4px}
.section-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:0 16px}
.section-head h2{margin:0 0 8px}
.section-head .text-btn{margin:0 0 8px}
.text-btn{border:0;background:none;color:#b9aaff;font:600 12px/1.4 inherit;padding:8px 0;min-height:34px}
.continue-list{display:flex;gap:12px;overflow-x:auto;padding:2px 16px 12px;scroll-snap-type:x proximity;scrollbar-width:none}
.continue-list::-webkit-scrollbar{display:none}
.continue-card{position:relative;flex:0 0 min(76vw,286px);aspect-ratio:16/10;border:1px solid #2a3041;border-radius:15px;overflow:hidden;background:#111622;color:#fff;text-align:left;padding:0;scroll-snap-align:start;isolation:isolate;box-shadow:0 8px 24px #0005}
.continue-card>img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:center 24%;z-index:-2}
.continue-card:after{content:"";position:absolute;inset:0;background:linear-gradient(180deg,#07080d05 15%,#07080d30 38%,#07080df5 100%);z-index:-1}
.continue-open{position:absolute;inset:0;width:100%;border:0;background:transparent;border-radius:15px}
.continue-info{position:absolute;left:14px;right:14px;bottom:13px;padding-right:40px;pointer-events:none}
.continue-title{font-size:16px;font-weight:750;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.continue-meta{font-size:12px;color:#d4d8e4;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.continue-remaining{font-size:11px;color:#b9c0d1;margin-top:3px}
.continue-play{position:absolute;right:14px;bottom:22px;width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:#f4f6fb;color:#10121a;box-shadow:0 3px 12px #0008;font-size:15px;padding-left:3px;pointer-events:none}
.progress-track{position:absolute;left:0;right:0;bottom:0;height:4px;background:#ffffff30}
.progress-track>i{display:block;height:100%;background:#9a82ff;border-radius:0 3px 3px 0}
.dismiss{position:absolute;right:8px;top:8px;width:34px;height:34px;border-radius:50%;border:1px solid #ffffff24;background:#090b12b8;color:#fff;font-size:19px;line-height:1;backdrop-filter:blur(8px)}
.continue-empty{margin:0 16px 8px;padding:15px;border:1px solid var(--line);border-radius:13px;background:linear-gradient(135deg,#151726,#10141d)}
.continue-empty b{display:block;font-size:14px;margin-bottom:3px}
.continue-empty span{font-size:12px;color:var(--muted)}
.history-list{display:grid;gap:10px;margin-top:12px}
.history-item{display:grid;grid-template-columns:58px minmax(0,1fr) auto;gap:12px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:13px;padding:10px;min-width:0}
.history-item>img{width:58px;height:82px;object-fit:cover;border-radius:8px;background:#0d1018}
.history-copy{min-width:0}
.history-copy h3{font-size:14px;line-height:1.25;margin:0 0 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.history-copy .meta2{font-size:11px;color:var(--muted)}
.history-copy .small-progress{height:3px;background:#2b3040;border-radius:4px;margin-top:9px;overflow:hidden}
.history-copy .small-progress i{display:block;height:100%;background:#9a82ff}
.history-open{width:42px;height:42px;border:1px solid #393256;border-radius:50%;background:#251e42;color:#fff;font-size:15px;padding-left:5px}
.history-actions{display:flex;flex-direction:column;gap:7px;align-items:center}
.watch-btn{width:34px;height:34px;border-radius:50%;border:1px solid #343c50;background:#151927;color:#929bb1;font-size:15px;padding:0}
.watch-btn.on{background:#123c29;border-color:#20734b;color:#8ff0bd}
.history-status{font-size:11px;color:#b9c0d1;margin-top:4px}
.history-filters{display:flex;gap:8px;margin:4px 0 2px}
.history-filters button{border:1px solid var(--line);background:var(--card);color:var(--muted);border-radius:999px;padding:8px 13px;font-size:12px;font-weight:600}
.history-filters button.on{background:#251e42;border-color:#5e4ba5;color:#d9d0ff}
.empty-state{border:1px dashed #2b3141;border-radius:15px;padding:28px 20px;text-align:center;margin-top:14px;color:var(--muted)}
.empty-state b{display:block;color:var(--txt);font-size:16px;margin-bottom:6px}
.danger{color:#e9a5a5}
dialog#installHelp{color:var(--txt);background:#11141e;border:1px solid #2b3141;border-radius:20px 20px 0 0;padding:24px 20px calc(24px + env(safe-area-inset-bottom));width:100%;max-width:none;margin:auto 0 0;box-shadow:0 -18px 60px #0008}
dialog#installHelp::backdrop{background:#03040ac9;backdrop-filter:blur(4px)}
.install-hero{display:flex;gap:14px;align-items:center;margin-bottom:18px}
.install-hero img{width:54px;height:54px;border-radius:14px}
.install-hero h3{margin:0;font-size:20px}
.install-hero p{margin:3px 0 0;color:var(--muted);font-size:13px}
.install-steps{padding:0;margin:0;list-style:none;counter-reset:steps}
.install-steps li{position:relative;padding:0 0 15px 35px;font-size:14px;color:#d3d7e3;counter-increment:steps}
.install-steps li:before{content:counter(steps);position:absolute;left:0;top:-2px;width:24px;height:24px;border-radius:8px;background:#252039;color:#c5b8ff;display:grid;place-items:center;font-size:12px;font-weight:700}
.secure-link{display:block;background:#090c13;border:1px solid #2b3141;border-radius:10px;padding:10px 12px;color:#b9aaff;font-size:12px;overflow-wrap:anywhere;text-decoration:none;margin:4px 0 12px}
button:focus-visible,a:focus-visible{outline:2px solid #b9aaff;outline-offset:3px}
button:disabled{opacity:.55}
.avatar-btn{width:34px;height:34px;flex:none;border:1px solid #ffffff24;border-radius:50%;background:#251e42;color:#fff;font-weight:800;font-size:13px;padding:0;display:grid;place-items:center}
.profile-gate{position:fixed;inset:0;z-index:100;background:radial-gradient(circle at 50% 0%,#211938 0,#07080d 58%);display:none;overflow-y:auto;padding:calc(28px + env(safe-area-inset-top)) 20px calc(28px + env(safe-area-inset-bottom))}
.profile-gate.on{display:block}
.profile-panel{width:100%;max-width:430px;margin:0 auto}
.profile-brand{display:flex;align-items:center;gap:10px;margin-bottom:28px}
.profile-brand .logo{width:38px;height:38px;border-radius:12px;font-size:19px}
.profile-brand h2{font-size:20px;color:var(--txt);margin:0;letter-spacing:0;text-transform:none}
.profile-close{float:right;background:none;border:0;color:var(--muted);font-size:25px;line-height:1;padding:2px 4px}
.profile-gate h3{font-size:25px;line-height:1.15;margin:0 0 8px;letter-spacing:-.6px}
.profile-gate .lead{color:var(--muted);font-size:14px;margin:0 0 22px}
.profile-cards{display:grid;gap:11px;margin:20px 0}
.profile-card{display:flex;align-items:center;gap:14px;width:100%;border:1px solid #2b3141;background:linear-gradient(135deg,#171b28,#10131d);color:var(--txt);border-radius:16px;padding:14px;text-align:left;min-height:72px}
.profile-card:active{border-color:#7560da}
.profile-dot{width:44px;height:44px;flex:none;border-radius:50%;display:grid;place-items:center;font-size:18px;font-weight:800;color:#fff}
.profile-card b{display:block;font-size:16px}
.profile-card small{display:block;color:var(--muted);font-size:12px;margin-top:3px}
.profile-card .arrow{margin-left:auto;color:#8d96ab;font-size:20px}
.profile-form label{display:block;color:#c6ccda;font-size:12px;font-weight:600;margin:14px 0 6px}
.profile-form input{width:100%;background:#11141e;border:1px solid #30384b;color:var(--txt);border-radius:13px;padding:14px;font-size:16px;outline:none}
.profile-form input:focus{border-color:#8c76ef}
.profile-form .row{margin-top:18px}
.profile-colors{display:flex;gap:10px;margin-top:9px}
.profile-colors button{width:34px;height:34px;border-radius:50%;border:3px solid transparent;padding:0}
.profile-colors button.on{border-color:#fff;box-shadow:0 0 0 2px #07080d}
.profile-note{color:var(--muted);font-size:12px;line-height:1.5;margin-top:14px}
.profile-error{color:#ffb4b4;font-size:13px;min-height:18px;margin-top:10px}
#phonePlayer{position:fixed;inset:0;z-index:90;background:#000;display:none}
#phonePlayer.on{display:flex;flex-direction:column}
#phonePlayer video{width:100%;height:100%;object-fit:contain;background:#000}
.player-top{position:absolute;left:0;right:0;top:0;z-index:2;display:flex;align-items:center;gap:10px;padding:calc(10px + env(safe-area-inset-top)) 12px 30px;background:linear-gradient(#000c,#0000);color:#fff}
.player-top button{border:1px solid #ffffff30;background:#0007;color:#fff;border-radius:10px;padding:9px 12px;font:600 13px/1 inherit;backdrop-filter:blur(8px)}
.player-title{min-width:0;flex:1;font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#phoneNext{background:var(--acc);border-color:var(--acc)}
.next-card{display:flex;align-items:center;gap:12px;border:1px solid #393256;background:linear-gradient(135deg,#211b3c,#141827);border-radius:15px;padding:13px;margin:16px 0 4px}
.next-card.near{border-color:#8a70ed;box-shadow:0 0 24px #7a63ff22}
.next-card b{display:block;font-size:14px}
.next-card small{display:block;color:var(--muted);font-size:11px;margin-top:3px}
.next-card button{margin-left:auto;flex:none;background:var(--acc);border:0;color:#fff;border-radius:10px;padding:10px 12px;font-weight:700;font-size:12px}
.next-dismiss{background:none!important;color:var(--muted)!important;font-size:11px!important;padding:6px!important}
@media(max-width:420px){#nowmini{display:none}.brand h1{margin-right:auto}.install-btn{margin-left:0}.avatar-btn{margin-left:0}}
@media(min-width:700px){.continue-card{flex-basis:310px}.history-list{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}
</style></head><body>

<header>
  <div class="brand"><div class="logo">K</div><h1>Kubo</h1><div id="nowmini">—</div>
    <button class="avatar-btn" id="profileBtn" onclick="openProfiles()" aria-label="Cambiar de perfil">K</button>
    <button class="install-btn" id="installBtn" onclick="installKubo()" aria-label="Instalar Kubo en el teléfono">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 3v12m-4-4 4 4 4-4M5 17v3h14v-3"/></svg>Instalar
    </button>
  </div>
</header>

<section id="s-inicio" class="on">
  <div class="continue-wrap" id="continueWrap">
    <div class="section-head"><h2>Seguir viendo</h2><button class="text-btn" onclick="openHistory()">Ver historial ›</button></div>
    <div id="continueList" class="continue-list" hidden></div>
    <div id="continueEmpty" class="continue-empty"><b>Tu próxima película o capítulo, justo donde lo dejaste.</b><span>Kubo guardará tu avance automáticamente en este perfil.</span></div>
  </div>
  <h2 style="display:flex;align-items:center">Tus plataformas
    <button class="mini" onclick="elegir()" title="elegir cuáles uso">⚙</button></h2>
  <div class="svc" id="svc"></div>
  <h2>Explora <span id="gcount" class="meta2" style="font-size:12px;font-weight:400"></span></h2>
  <div class="svc" id="gchips"></div>
  <div id="feed" class="grid"></div>
  <div id="feedmore" style="height:24px"></div>
</section>

<section id="s-historial">
  <div class="section-head" style="padding:0"><h2>Mi historial</h2><button class="text-btn danger" id="clearHistory" onclick="clearHistory()" hidden>Borrar historial</button></div>
  <p class="hint" style="padding:0">Tu avance se guarda en este dispositivo, capítulo por capítulo.</p>
  <div class="history-filters" id="historyFilters">
    <button class="on" data-filter="all" onclick="setHistoryFilter('all')">Todo</button>
    <button data-filter="watching" onclick="setHistoryFilter('watching')">En curso</button>
    <button data-filter="watched" onclick="setHistoryFilter('watched')">Vistas</button>
  </div>
  <div id="historyList" class="history-list"></div>
</section>

<section id="s-buscar">
  <h2>Buscar en todo</h2>
  <input id="q" class="q" type="search" enterkeyhint="search" placeholder="película o serie…"
    onkeydown="if(event.key==='Enter'){this.blur();buscar()}">
  <div class="row"><button class="b pri" onclick="buscar()">Buscar</button></div>
  <div id="res" class="grid" style="margin-top:12px"></div>
</section>

<section id="s-tele" data-tv-only>
  <h2>En la tele</h2>
  <div id="playing" class="hint">nada reproduciéndose</div>
  <div class="row">
    <button class="b pri big" onclick="abrirTV()">🎛 Control remoto</button>
  </div>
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

<div id="cat">
  <div class="top">
    <div class="l1">
      <button class="back" onclick="cerrarCat()">‹</button>
      <div class="name" id="catName">—</div>
      <div class="count" id="catCount"></div>
    </div>
    <input id="catQ" class="q" type="search" placeholder="buscar dentro…"
      onkeydown="if(event.key==='Enter'){this.blur();buscarCat()}">
  </div>
  <div id="catGrid" class="grid"></div>
  <div id="more"></div>
</div>

<div id="sheet"></div>

<div id="tv">
  <div class="top"><button class="back" onclick="cerrarTV()">‹</button>
    <div class="name">Control remoto</div></div>
  <div class="nowtitle" id="tvTitle">—</div>
  <div class="nowsub" id="tvSub"></div>
  <input id="tvSeek" type="range" min="0" max="1000" value="0" oninput="tvDrag(this)" onchange="tvSeek(this)">
  <div class="times"><span id="tvT">0:00</span><span id="tvD">0:00</span></div>
  <div id="nextCard" class="next-card" hidden>
    <div><b id="nextLabel">Siguiente capítulo</b><small id="nextHint">Cuando quieras, sin volver a buscar.</small></div>
    <button id="nextBtn" onclick="playNextEpisode()">Siguiente</button>
    <button class="next-dismiss" onclick="dismissNext()">Ahora no</button>
  </div>
  <div class="tvrow">
    <button class="rbtn" onclick="seekRel(-10)">⏪<small>10 SEG</small></button>
    <button class="rbtn big" id="tvPlay" onclick="tvToggle()">⏸</button>
    <button class="rbtn" onclick="seekRel(10)">⏩<small>10 SEG</small></button>
  </div>
  <h2>Voz</h2>
  <div class="chips" id="tvVoice"></div>
  <h2>Subtítulos</h2>
  <div class="chips" id="tvSubs"></div>
  <h2>Pista de audio</h2>
  <div class="chips" id="tvAudio"></div>
  <h2>Volumen</h2>
  <input id="tvVol" type="range" min="0" max="100" value="100" onchange="setVol(this.value/100)">
</div>

<nav>
  <a class="on" data-s="inicio" onclick="tab(this)"><span>🏠</span>Inicio</a>
  <a data-s="buscar" onclick="tab(this)"><span>🔎</span>Buscar</a>
  <a data-s="historial" onclick="tab(this)"><span><svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/></svg></span>Historial</a>
  <a data-s="tele" onclick="tab(this)"><span>📺</span>Tele</a>
</nav>
<dialog id="installHelp" aria-labelledby="installTitle">
  <div class="install-hero"><img src="/icon-192.png" alt=""><div><h3 id="installTitle">Kubo en tu teléfono</h3><p>Ábrelo como una app, sin tienda ni anuncios.</p></div></div>
  <div id="installHelpBody"></div>
  <div class="row"><button class="b" onclick="$('#installHelp').close()">Cerrar</button><button class="b pri" id="installPrimary" onclick="copyInstallLink()">Copiar enlace</button></div>
</dialog>
<div id="phonePlayer" role="dialog" aria-modal="true" aria-label="Reproductor de Kubo">
  <video id="phoneVideo" controls playsinline preload="metadata"></video>
  <div class="player-top"><button onclick="closePhonePlayer()" aria-label="Cerrar reproductor">‹</button><div class="player-title" id="phoneTitle">Kubo</div><button id="phoneNext" onclick="playPhoneNext()" hidden>Siguiente</button></div>
</div>
<div id="profileGate" class="profile-gate" role="dialog" aria-modal="true" aria-labelledby="profileTitle"></div>
<div id="toast"></div>

<script src="/hls.min.js" defer></script>
<script>
const $=s=>document.querySelector(s);
const esc=s=>(s==null?'':String(s)).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function toast(m,ms){const t=$('#toast');t.textContent=m;t.classList.add('on');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('on'),ms||2600)}
async function api(p,body){try{const r=await fetch(p,{method:body?'POST':'GET',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});const data=await r.json().catch(()=>({ok:false,error:'Respuesta inválida del servidor'}));if(r.status===401&&data.needs_profile){location.reload();return data}return data}catch(e){return{ok:false,error:'Sin conexión con Kubo'}}}
function tab(a){$('#cat').className='';document.querySelectorAll('nav a').forEach(x=>x.classList.remove('on'));a.classList.add('on');
  document.querySelectorAll('section').forEach(s=>s.classList.remove('on'));$('#s-'+a.dataset.s).classList.add('on');window.scrollTo(0,0);if(a.dataset.s==='historial')loadHistory()}

let SERVICES=[], PICKED=[], FEED=[], RESULTS=[];
let SEL_AUDIO='orig', SEL_SUBS='es';
// Títulos cuya voz original no es inglés: se etiqueta con su idioma real.
const ORIGINAL_LANG={'tt4508902':'Japonés'};
function originalLabel(it){const l=ORIGINAL_LANG[(it&&it.imdb)||'']||'';return l?`Original (${l})`:'Original'}
let CAT={svc:'',name:'',items:[],total:0,off:0,q:'',busy:false};
let WATCH_ITEMS=[], CONTINUE_ITEMS=[], DETAIL=null, WATCH_BUSY=false;
let CURRENT_PROFILE=null, PROFILE_LIST=[], PROFILE_COLORS=[], HISTORY_FILTER='all', PROFILE_BUSY=false;
let PUBLIC_ACCESS=false;

function profileInitial(name){return (name||'K').trim().charAt(0).toUpperCase()}
function profileShell(content,canClose=true){return `<div class="profile-panel">
  <div class="profile-brand"><div class="logo">K</div><h2>Kubo</h2>${canClose?'<button class="profile-close" onclick="closeProfiles()" aria-label="Cerrar">×</button>':''}</div>
  ${content}</div>`}
function renderProfiles(){
  const gate=$('#profileGate');gate.classList.add('on');
  const cards=PROFILE_LIST.map(p=>`<button class="profile-card" onclick="chooseProfile('${esc(p.id)}')">
    <span class="profile-dot" style="background:${esc(p.color)}">${esc(profileInitial(p.name))}</span>
    <span><b>${esc(p.name)}</b><small>${p.controller?'Controlador de la tele':'Sólo mirar · historial propio'}${CURRENT_PROFILE&&p.id===CURRENT_PROFILE.id?' · perfil actual':''}</small></span><span class="arrow">›</span></button>`).join('');
  gate.innerHTML=profileShell(`<h3 id="profileTitle">¿Quién está viendo?</h3>
    <p class="lead">Elige un perfil. Cada uno tiene su historial, sus favoritos y su lugar.</p>
    <div class="profile-cards">${cards}</div>
    <button class="b pri big" onclick="renderCreateProfile()">＋ Agregar perfil</button>
    ${CURRENT_PROFILE?`<div class="row"><button class="b" onclick="renderManageProfile()">Administrar mi perfil</button><button class="b" onclick="logoutProfile()">Salir</button></div>`:'<p class="profile-note">No hacen falta correos ni contraseñas. Puedes cambiar de perfil cuando quieras.</p>'}`,!!CURRENT_PROFILE);
}
function openProfiles(){renderProfiles()}
function closeProfiles(){if(CURRENT_PROFILE)$('#profileGate').classList.remove('on')}
async function selectProfile(id){
  if(PROFILE_BUSY)return;PROFILE_BUSY=true;
  let r=await api('/api/profiles',{action:'select',id});
  if(r.needs_pin){
    const pin=window.prompt('PIN de este controlador');
    if(pin!==null)r=await api('/api/profiles',{action:'select',id,pin});
  }
  PROFILE_BUSY=false;
  if(r.ok)await loadProfile();else if(r.error)toast(r.error);
}
async function setControlPin(){
  const pin=window.prompt('Nuevo PIN de control (4 a 16 caracteres)');
  if(pin===null)return;
  const r=await api('/api/profiles',{action:'pin',pin});
  toast(r.ok?'PIN de control guardado':(r.error||'No pude guardar el PIN'));
}
function chooseProfile(id){selectProfile(id)}
let NEW_COLOR=PROFILE_COLORS[0]||'#7a63ff';
function renderCreateProfile(){
  NEW_COLOR=PROFILE_COLORS[0]||'#7a63ff';
  $('#profileGate').innerHTML=profileShell(`<h3 id="profileTitle">Un perfil para ti</h3>
    <p class="lead">Tu historial y tu avance quedan separados de los demás.</p>
    <div class="profile-form"><label for="newName">Nombre</label><input id="newName" maxlength="24" placeholder="Ej. Isa, Ana, Niños" autocomplete="off">
      <label>Color</label><div class="profile-colors">${PROFILE_COLORS.map(c=>`<button data-color="${esc(c)}" style="background:${esc(c)}" onclick="pickNewColor('${esc(c)}')" aria-label="Elegir color"></button>`).join('')}</div>
      <div class="profile-error" id="profileError"></div>
      <button class="b pri big" onclick="createProfile()">Crear y entrar</button>
      <button class="b" onclick="renderProfiles()">Volver</button>
    </div>`,!!CURRENT_PROFILE);
}
function pickNewColor(c){NEW_COLOR=c;document.querySelectorAll('.profile-colors button').forEach(b=>b.classList.toggle('on',b.dataset.color===c))}
async function createProfile(){
  if(PROFILE_BUSY)return;PROFILE_BUSY=true;
  const r=await api('/api/profiles',{action:'create',name:$('#newName')?.value||'',color:NEW_COLOR});PROFILE_BUSY=false;
  if(r.ok)await loadProfile();else if($('#profileError'))$('#profileError').textContent=r.error||'No pude crear el perfil';
}
function renderManageProfile(){
  const p=CURRENT_PROFILE;if(!p)return;EDIT_COLOR=p.color;
  $('#profileGate').innerHTML=profileShell(`<h3 id="profileTitle">Mi perfil</h3>
    <p class="lead">Cambia tu nombre o color cuando quieras.</p>
    <div class="profile-form"><label for="editName">Nombre</label><input id="editName" maxlength="24" value="${esc(p.name)}">
      <label>Color</label><div class="profile-colors">${PROFILE_COLORS.map(c=>`<button data-color="${esc(c)}" style="background:${esc(c)}" onclick="pickEditColor('${esc(c)}')" aria-label="Elegir color"></button>`).join('')}</div>
      <div class="profile-error" id="profileError"></div>
      <button class="b pri big" onclick="saveProfile()">Guardar</button><button class="b" onclick="renderProfiles()">Volver</button>
    </div>`,true);
  document.querySelector(`.profile-colors [data-color="${p.color}"]`)?.classList.add('on');
}
let EDIT_COLOR='';
function pickEditColor(c){EDIT_COLOR=c;document.querySelectorAll('.profile-colors button').forEach(b=>b.classList.toggle('on',b.dataset.color===c))}
async function saveProfile(){
  if(PROFILE_BUSY)return;PROFILE_BUSY=true;
  const r=await api('/api/profiles',{action:'update',name:$('#editName')?.value||'',color:EDIT_COLOR});PROFILE_BUSY=false;
  if(r.ok)await loadProfile();else if($('#profileError'))$('#profileError').textContent=r.error||'No pude guardar';
}
async function logoutProfile(){const r=await api('/api/profiles',{action:'logout'});if(r.ok)location.reload();else toast(r.error||'No pude salir del perfil')}
function applyProfile(r,reload=true){
  PUBLIC_ACCESS=!!r.public_access;
  CURRENT_PROFILE=r.profile||null;PROFILE_LIST=r.profiles||[];PROFILE_COLORS=r.colors||[];
  if(r.install_url)INSTALL_URL=r.install_url;
  const p=CURRENT_PROFILE;
  $('#profileBtn').textContent=p?profileInitial(p.name):'K';
  if(p)$('#profileBtn').style.background=p.color;
  document.querySelector('nav a[data-s="tele"]').hidden=PUBLIC_ACCESS;
  document.querySelectorAll('[data-tv-only]').forEach(el=>el.hidden=PUBLIC_ACCESS);
  updateInstallButton();
  if(!p){renderProfiles();return}
  $('#profileGate').classList.remove('on');
  if(reload){WATCH_ITEMS=[];CONTINUE_ITEMS=[];PLAYABLE={};loadHome();loadHistory();if(!PUBLIC_ACCESS)refresh()}
}
async function loadProfile(){const r=await api('/api/profile');applyProfile(r,true)}

function watchKind(it){return it.kind||(it.type==='SHOW'?'show':'movie')}
function sameTitle(a,b){return (a.imdb&&b.imdb&&a.imdb===b.imdb)||((a.en||a.title)=== (b.en||b.title))}
function savedFor(it,s,e){
  const kind=watchKind(it);
  return WATCH_ITEMS.find(x=>watchKind(x)===kind&&sameTitle(x,it)&&(kind==='movie'||(+x.season===+s&&+x.episode===+e)));
}
function remainingLabel(seconds){
  const mins=Math.max(1,Math.ceil((+seconds||0)/60));
  if(mins<60)return `Quedan ${mins} min`;
  const h=Math.floor(mins/60),m=mins%60;
  return `Queda ${h} h${m?` ${m} min`:''}`;
}
function continueCard(it){
  const episode=watchKind(it)==='show'?`T${it.season} E${it.episode}${it.ep_title?` · ${it.ep_title}`:''}`:(it.year||'Película');
  return `<article class="continue-card">
    ${it.poster?`<img src="${esc(it.poster)}" alt="" loading="lazy">`:''}
    <button class="continue-open" data-watch="${esc(it.id)}" onclick="openWatch('${esc(it.id)}')" aria-label="Abrir ${esc(it.title)}"></button>
    <button class="dismiss" onclick="dismissWatch('${esc(it.id)}')" aria-label="Quitar ${esc(it.title)} de Seguir viendo">×</button>
    <div class="continue-info"><div class="continue-title">${esc(it.title)}</div><div class="continue-meta">${esc(episode)}</div><div class="continue-remaining">${remainingLabel(it.remaining)}</div></div>
    <span class="continue-play" aria-hidden="true">▶</span>
    <div class="progress-track" role="progressbar" aria-label="${it.percent}% visto" aria-valuenow="${it.percent}" aria-valuemin="0" aria-valuemax="100"><i style="width:${it.percent}%"></i></div>
  </article>`;
}
function historyDate(ts){
  const d=new Date((+ts||0)*1000),today=new Date();
  if(d.toDateString()===today.toDateString())return 'Hoy';
  return new Intl.DateTimeFormat('es-MX',{day:'numeric',month:'short'}).format(d).replace('.','');
}
function historyCard(it){
  const episode=watchKind(it)==='show'?`T${it.season} E${it.episode}${it.ep_title?` · ${it.ep_title}`:''}`:(it.year||'Película');
  const status=it.completed?'Vista':it.position>=15?remainingLabel(it.remaining):'Sin empezar';
  return `<article class="history-item">
    ${it.poster?`<img src="${esc(it.poster)}" alt="" loading="lazy">`:'<img alt="">'}
    <div class="history-copy"><h3>${esc(it.title)}</h3><div class="meta2">${esc(episode)}</div><div class="history-status">${status} · ${historyDate(it.updated_at)}</div><div class="small-progress"><i style="width:${it.percent}%"></i></div></div>
    <div class="history-actions"><button class="history-open" onclick="resumeWatch('${esc(it.id)}')" aria-label="${it.completed?'Ver otra vez':'Continuar'} ${esc(it.title)}">▶</button>
      <button class="watch-btn ${it.completed?'on':''}" onclick="toggleWatched('${esc(it.id)}',${!it.completed})" aria-label="${it.completed?'Marcar como no vista':'Marcar como vista'} ${esc(it.title)}">✓</button></div>
  </article>`;
}
function visibleHistory(){
  if(HISTORY_FILTER==='watched')return WATCH_ITEMS.filter(x=>x.completed);
  if(HISTORY_FILTER==='watching')return WATCH_ITEMS.filter(x=>!x.completed&&x.position>=15);
  return WATCH_ITEMS;
}
function setHistoryFilter(value){HISTORY_FILTER=value;document.querySelectorAll('#historyFilters button').forEach(b=>b.classList.toggle('on',b.dataset.filter===value));paintHistory({continue:CONTINUE_ITEMS,history:WATCH_ITEMS})}
function paintHistory(r){
  CONTINUE_ITEMS=r.continue||[];WATCH_ITEMS=r.history||[];
  $('#continueList').innerHTML=CONTINUE_ITEMS.map(continueCard).join('');
  $('#continueList').hidden=!CONTINUE_ITEMS.length;
  $('#continueEmpty').hidden=!!CONTINUE_ITEMS.length;
  const shown=visibleHistory();
  $('#historyList').innerHTML=shown.length?shown.map(historyCard).join(''):'<div class="empty-state"><b>'+(WATCH_ITEMS.length?'Nada en este filtro':'Aún no hay nada por aquí')+'</b>'+(WATCH_ITEMS.length?'Prueba con otra pestaña.':'Pon una película o serie y tu avance aparecerá automáticamente.')+'</div>';
  $('#clearHistory').hidden=!WATCH_ITEMS.length;
  repaintCards();
  if(DETAIL&&$('#playbtn')&&!$('#playbtn').disabled)paintPlayBtn();
  if(DETAIL&&EPDATA.length)pickSeason(SEL.s,true);
}
async function toggleWatched(id,watched){
  const r=await api('/api/history',{action:'watched',id,watched});
  if(r.ok){paintHistory(r);toast(watched?'Marcada como vista':'Marcada como pendiente')}else toast(r.error||'No pude cambiarlo');
}
async function markEpisode(it,s,e,watched){
  const saved=savedFor(it,s,e);
  const body=saved?{action:'watched',id:saved.id,watched}:{action:'watched',watched,imdb:it.imdb||'',en:it.en||it.title,title:it.title,kind:watchKind(it),season:s,episode:e,poster:it.poster||'',year:it.year||''};
  const r=await api('/api/history',body);
  if(r.ok){paintHistory(r);paintPlayBtn();if(DETAIL&&EPDATA.length)pickSeason(SEL.s,true);toast(watched?`T${s}E${e} marcada como vista`:`T${s}E${e} marcada como pendiente`)}else toast(r.error||'No pude cambiarlo');
}
async function loadHistory(){
  const r=await api('/api/history');
  if(r.ok)paintHistory(r);
  return r;
}
function openHistory(){tab(document.querySelector('nav a[data-s="historial"]'))}
let PHONE_PLAYER=null,phoneHls=null,phoneSaveAt=0;
function phoneBody(it,season,episode,restart=false,next=null){
  return {imdb:it.imdb||'',en:it.en||it.title,title:it.title,kind:watchKind(it),season:+season||1,episode:+episode||1,audio:it.audio||SEL_AUDIO,subs:it.subs||SEL_SUBS,poster:it.poster||'',year:it.year||'',resume:!restart,next_episode:next};
}
async function startPhonePlayback(body){
  if(WATCH_BUSY)return null;WATCH_BUSY=true;
  document.querySelectorAll('[data-watch],.history-open,#playbtn').forEach(b=>b.disabled=true);
  toast(body.resume?'retomando donde lo dejaste…':'buscando en la videoteca…');
  let r;
  try{r=await api('/api/phone/play',body)}
  finally{WATCH_BUSY=false;document.querySelectorAll('[data-watch],.history-open,#playbtn').forEach(b=>b.disabled=false)}
  if(!r?.ok){toast(r?.error||'No pude abrirlo. Inténtalo otra vez.');return null}
  openPhonePlayer(r,body);
  if(r.audio_note)setTimeout(()=>toast('sin doblaje latino: va en inglés con subtítulos'),1200);
  if(r.warn)setTimeout(()=>toast('⚠️ '+r.warn,7000),1700);
  return r;
}
function openPhonePlayer(r,body){
  const video=$('#phoneVideo');
  if(phoneHls){phoneHls.destroy();phoneHls=null}
  PHONE_PLAYER=null;video.pause();video.removeAttribute('src');video.load();
  video.querySelectorAll('track').forEach(t=>t.remove());
  PHONE_PLAYER={result:r,body,watch_id:r.watch_id,next:r.next_episode||null,resumed:false};
  phoneSaveAt=0;
  $('#phoneTitle').textContent=r.title||'Kubo';
  $('#phoneNext').hidden=true;
  const wantSubs=((body.subs||SEL_SUBS||'es').toLowerCase().startsWith('en'))?'en':'es';
  for(const track of r.subtitles||[]){
    const el=document.createElement('track');el.kind='subtitles';el.src=track.src;el.srclang=track.language;el.label=track.label;
    el.default=(track.language||'').toLowerCase().startsWith(wantSubs);
    video.appendChild(el);
  }
  $('#phonePlayer').classList.add('on');document.body.style.overflow='hidden';
  const nativeHls=r.hls&&video.canPlayType('application/vnd.apple.mpegurl');
  if(r.hls&&!nativeHls&&window.Hls&&Hls.isSupported()){
    phoneHls=new Hls({enableWorker:true,backBufferLength:90,maxBufferLength:30,maxMaxBufferLength:60});
    phoneHls.loadSource(r.url);phoneHls.attachMedia(video);
    phoneHls.on(Hls.Events.ERROR,(_,data)=>{if(data.fatal)toast('no pude reproducir este video: '+(data.error?.message||'error de red'))});
  }else video.src=r.url;
  video.load();
}
function resumePhoneVideo(){
  const video=$('#phoneVideo'),player=PHONE_PLAYER;
  if(!player||player.resumed)return;
  const start=+(player.result.start_at||0);
  if(start>0&&Number.isFinite(video.duration)&&start<video.duration)video.currentTime=start;
  const wantSubs=((player.body?.subs||SEL_SUBS||'es').toLowerCase().startsWith('en'))?'en':'es';
  for(const track of video.textTracks||[])track.mode=(player.result.subs_on&&(track.language||'').toLowerCase().startsWith(wantSubs))?'showing':'disabled';
  player.resumed=true;
  video.play().catch(()=>toast('toca ▶ para reproducir'));
}
function phoneNextVisible(force=false){
  if(!PHONE_PLAYER?.next){$('#phoneNext').hidden=true;return}
  const video=$('#phoneVideo'),next=PHONE_PLAYER.next;
  const nearWindow=Math.min(30,(video.duration||0)*0.1);
  const near=force||(Number.isFinite(video.duration)&&video.duration-video.currentTime<=nearWindow);
  $('#phoneNext').hidden=!near;
  $('#phoneNext').textContent=`Siguiente · T${next.season}E${next.episode}`;
}
function phoneProgressTick(){
  if(!PHONE_PLAYER)return;
  phoneNextVisible();
  const now=Date.now();if(now-phoneSaveAt<5000)return;
  phoneSaveAt=now;savePhoneProgress('PLAYING');
}
async function savePhoneProgress(state='PAUSED'){
  const player=PHONE_PLAYER;if(!player?.watch_id)return;
  const video=$('#phoneVideo'),position=video.currentTime||0,duration=video.duration||0;
  if(state!=='FINISHED'&&position<1)return;
  const r=await api('/api/phone/progress',{watch_id:player.watch_id,position,duration,state});
  if(r.ok)paintHistory(r);
}
async function closePhonePlayer(){
  const saving=savePhoneProgress('PAUSED');
  const video=$('#phoneVideo');PHONE_PLAYER=null;video.pause();
  if(phoneHls){phoneHls.destroy();phoneHls=null}
  video.removeAttribute('src');video.load();
  $('#phonePlayer').classList.remove('on');document.body.style.overflow='';
  await saving;loadHistory();
}
async function playPhoneNext(){
  if(!PHONE_PLAYER?.next)return;
  const next=PHONE_PLAYER.next,following=nextEpisodeFor?nextEpisodeFor(next.season,next.episode):null;
  const body={...PHONE_PLAYER.body,season:next.season,episode:next.episode,resume:true,next_episode:following};
  await savePhoneProgress('PAUSED');
  const r=await startPhonePlayback(body);if(r)toast(r.title||'Siguiente capítulo');
}
function beaconPhoneProgress(){
  if(!PHONE_PLAYER?.watch_id)return;
  const video=$('#phoneVideo');if(video.currentTime<1)return;
  const body=JSON.stringify({watch_id:PHONE_PLAYER.watch_id,position:video.currentTime,duration:video.duration||0,state:'PAUSED'});
  navigator.sendBeacon('/api/phone/progress',new Blob([body],{type:'application/json'}));
}
const phoneVideo=$('#phoneVideo');
phoneVideo.addEventListener('loadedmetadata',resumePhoneVideo);
phoneVideo.addEventListener('timeupdate',phoneProgressTick);
phoneVideo.addEventListener('pause',()=>{if(PHONE_PLAYER&&!phoneVideo.ended)savePhoneProgress('PAUSED')});
phoneVideo.addEventListener('ended',async()=>{phoneNextVisible(true);await savePhoneProgress('FINISHED')});
phoneVideo.addEventListener('error',()=>{if(PHONE_PLAYER)toast('no pude reproducir este video. Revisa tu conexión.')});
window.addEventListener('pagehide',beaconPhoneProgress);
async function resumeWatch(id,restart=false){
  const it=WATCH_ITEMS.find(x=>x.id===id)||CONTINUE_ITEMS.find(x=>x.id===id);
  if(!it){toast('Ese título ya no está en tu historial');return}
  const season=+it.season||1,episode=+it.episode||1;
  await startPhonePlayback(phoneBody(it,season,episode,restart));
}
function openWatch(id){
  const it=WATCH_ITEMS.find(x=>x.id===id)||CONTINUE_ITEMS.find(x=>x.id===id);
  if(!it){toast('Ese título ya no está en tu historial');return}
  if(it.audio)SEL_AUDIO=it.audio;
  if(it.subs)SEL_SUBS=it.subs;
  abrir(it,'watch',0);
}
async function dismissWatch(id){
  const r=await api('/api/history',{action:'dismiss',id});
  if(r.ok){paintHistory(r);toast('Quitado de Seguir viendo')}
  else toast('No pude quitarlo. Inténtalo otra vez.');
}
let clearArmed=false,clearTimer;
async function clearHistory(){
  const b=$('#clearHistory');
  if(!clearArmed){clearArmed=true;b.textContent='Toca otra vez para borrar';clearTimeout(clearTimer);clearTimer=setTimeout(()=>{clearArmed=false;b.textContent='Borrar historial'},4000);return}
  clearArmed=false;clearTimeout(clearTimer);b.disabled=true;
  const r=await api('/api/history',{action:'clear'});b.disabled=false;b.textContent='Borrar historial';
  if(r.ok){paintHistory(r);toast('Historial borrado')}else toast('No pude borrar el historial');
}

function card(it,which,i){
  const st=statusFor(it);
  return `<button class="card${st?' st-'+st:''}" data-k="${which}:${i}" onclick="detalle('${which}',${i})">
    ${it.poster?`<img loading="lazy" src="${esc(it.poster)}" alt="">`:'<img alt="">'}
    ${st?`<i class="badge ${st}" aria-hidden="true">${st==='done'?'✓':'▸'}</i>`:''}
    <div class="t">${esc(it.title)}</div></button>`;
}
function statusFor(it){
  // verde = vista / naranja = en progreso, para SERIES y PELÍCULAS en toda la app
  const kind=watchKind(it);
  const m=WATCH_ITEMS.find(x=>watchKind(x)===kind&&sameTitle(x,it));
  if(!m)return '';
  if(m.completed)return 'done';
  return ((+m.position>=15)||(+m.resume_at>0))?'going':'';
}
function repaintCards(){
  const feed=$('#feed');
  if(feed){if(GEN.k){if(GEN.items.length)paint(GEN.items,feed,'gen')}else if(FEED.length)paint(FEED,feed,'fem')}
  const res=$('#res');if(res&&RESULTS.length)paint(RESULTS,res,'res');
  const cat=$('#catGrid');if(cat&&CAT.items.length)paint(CAT.items,cat,'cat');
}
function paint(list,el,which){
  el.innerHTML=list.map((it,i)=>card(it,which,i)).join('')||'<p class="hint">nada</p>';
}

// ---------------------------------------------------------------- inicio --
const GENRES=[["🔥 Tendencias",""],["🎬 Películas","peliculas"],["📺 Series","series"],["🎥 Documentales","documentales"],["🎭 Drama","drama"],["😂 Comedia","comedia"],["👻 Terror","terror"],["🚀 Sci-Fi","scifi"],["💥 Acción","accion"],["✨ Animación","animacion"],["❤️ Romance","romance"],["🧒 Infantil","infantil"],["🎵 Música","musica"],["🏛️ Historia","historia"],["🐉 Fantasía","fantasia"]];
let GEN={k:"",items:[],total:0,off:0,busy:false};
function paintGChips(){
  $('#gchips').innerHTML=GENRES.map(([n,k])=>`<button class="${GEN.k===k?'on':''}" onclick="setGenre('${k}')">${n}</button>`).join('');
}
async function setGenre(k){
  GEN.k=k;GEN.busy=false;paintGChips();
  const g=$('#gcount');if(g)g.textContent='';
  if(!k){GEN.items=[];GEN.off=0;GEN.total=0;$('#feed').innerHTML='<p class="hint">cargando…</p>';loadHome();return}
  GEN.items=[];GEN.off=0;GEN.total=0;
  $('#feed').innerHTML='<p class="hint">cargando…</p>';
  await loadFeed(false);
}
async function loadFeed(more){
  if(!GEN.k||GEN.busy)return;
  if(more&&GEN.total&&GEN.off>=GEN.total)return;
  GEN.busy=true;
  const r=await api(`/api/genre?k=${GEN.k}&o=${GEN.off}&n=42`);
  GEN.busy=false;
  if(!r.ok||!(r.items||[]).length){
    if(!more)$('#feed').innerHTML=`<p class="hint">${esc(r.error||'sin resultados')} <button class="b" onclick="setGenre(GEN.k)">↻ Reintentar</button></p>`;
    if(more)GEN.total=GEN.off; // no reintentar el mismo borde
    return;
  }
  const items=r.items||[];
  GEN.items=more?GEN.items.concat(items):items;
  GEN.off=GEN.items.length;GEN.total=r.total||0;
  const gc=$('#gcount');if(gc)gc.textContent=GEN.total?`${GEN.off} de ${GEN.total}`:'';
  if(!more)paint(GEN.items,$('#feed'),'gen');
  else $('#feed').insertAdjacentHTML('beforeend',items.map((it,i)=>card(it,'gen',GEN.items.length-items.length+i)).join(''));
  marcar(GEN.items);
}
new IntersectionObserver(e=>{if(e[0].isIntersecting&&GEN.k&&$('#s-inicio').classList.contains('on'))loadFeed(true)}).observe($('#feedmore'));
async function loadHome(){
  const r=await api('/api/services');
  SERVICES=r.all||[];PICKED=r.services||[];
  paintServices();paintGChips();
  const h=await api('/api/home');
  FEED=h.items||[];
  if(!GEN.k)paint(FEED,$('#feed'),'fem');
  marcar(FEED);
}
function paintServices(){
  $('#svc').innerHTML=SERVICES.map(s=>`<button class="${PICKED.includes(s.id)?'on':''}" onclick="abrirSvc('${s.id}','${esc(s.name)}')">${esc(s.name)}</button>`).join('');
}

function elegir(){
  const sh=$('#sheet');sh.className='on';
  sh.innerHTML=`<button class="x" onclick="cerrar()">×</button>
    <h3>¿Qué plataformas usas?</h3>
    <div class="meta2">Marca las que tienes: con eso armo Tendencias.</div>
    <div class="pick" id="pick">${SERVICES.map(s=>`<button class="${PICKED.includes(s.id)?'on':''}" onclick="pickSvc('${s.id}')">${esc(s.name)}</button>`).join('')}</div>
    <div class="row"><button class="b pri" onclick="cerrar()">Listo</button></div>`;
}
async function pickSvc(id){
  PICKED=PICKED.includes(id)?PICKED.filter(x=>x!==id):PICKED.concat([id]);
  document.querySelectorAll('#pick button').forEach(b=>{});
  elegir();
  const r=await api('/api/services',{services:PICKED});
  paintServices();
  FEED=r.items||[];
  if(!GEN.k)paint(FEED,$('#feed'),'fem');
  marcar(FEED);
}

// --------------------------------------------------------------- catálogo --
function abrirSvc(id,name){
  CAT={svc:id,name:name,items:[],total:0,off:0,q:'',busy:false};
  $('#catName').textContent=name;
  $('#catCount').textContent='';
  $('#catQ').value='';
  $('#catGrid').innerHTML='<p class="hint">cargando catálogo…</p>';
  $('#cat').className='on';
  $('#cat').scrollTop=0;
  loadCat(false);
}
function cerrarCat(){$('#cat').className=''}
function buscarCat(){CAT.q=$('#catQ').value.trim();CAT.items=[];CAT.off=0;CAT.total=0;
  $('#catGrid').innerHTML='<p class="hint">buscando…</p>';loadCat(false)}

async function loadCat(more){
  if(CAT.busy||!CAT.svc)return;
  if(more&&CAT.off>=CAT.total&&CAT.total)return;
  CAT.busy=true;
  const r=await api(`/api/browse?p=${encodeURIComponent(CAT.svc)}&o=${CAT.off}&n=42&q=${encodeURIComponent(CAT.q)}`);
  CAT.busy=false;
  const items=r.items||[];
  CAT.total=r.total||0;
  CAT.items=more?CAT.items.concat(items):items;
  CAT.off=CAT.items.length;
  $('#catCount').textContent=CAT.total?`${CAT.items.length} de ${CAT.total}`:'';
  if(!more)paint(items,$('#catGrid'),'cat');
  else $('#catGrid').insertAdjacentHTML('beforeend',items.map((it,i)=>card(it,'cat',CAT.items.length-items.length+i)).join(''));
  if(!CAT.items.length&&!more)$('#catGrid').innerHTML='<p class="hint">esta plataforma no tiene nada para ti</p>';
  marcar(CAT.items);
}
new IntersectionObserver(e=>{if(e[0].isIntersecting&&CAT.svc&&$('#cat').className==='on')loadCat(true)}).observe($('#more'));

// ¿está en la videoteca? (badge ▶)
let PLAYABLE={};
function key(it){return it.imdb||it.en||it.title}
async function marcar(list){
  const pend=list.filter(it=>!(key(it) in PLAYABLE));
  if(!pend.length){repintar();return}
  for(let i=0;i<pend.length;i+=26){
    const chunk=pend.slice(i,i+26);
    const r=await api('/api/avail',{items:chunk.map(it=>({imdb:it.imdb||'',en:it.en||it.title,kind:it.type==='SHOW'?'show':'movie'}))});
    Object.assign(PLAYABLE,r.have||{});
    repintar();
  }
}
function repintar(){
  document.querySelectorAll('.card[data-k]').forEach(c=>{
    const [w,i]=c.dataset.k.split(':');
    const it=(w==='gen'?GEN.items:w==='cat'?CAT.items:w==='fem'?FEED:RESULTS)[+i];
    if(!it)return;
    const v=PLAYABLE[key(it)];
    if(v===undefined)return;
    it.playable=v===true;
    const has=c.querySelector('.play');
    if(v===true&&!has)c.insertAdjacentHTML('afterbegin','<div class="play">▶</div>');
    if(v===false&&has)has.remove();
  });
}

// ---------------------------------------------------------------- detalle --
let SEL={s:1,e:1}, EPDATA=[];
function abrir(it,which,i){
  const sh=$('#sheet');sh.className='on';
  const isShow=watchKind(it)==='show';
  DETAIL={it,which,i};
  const where=(it.offers||[]).slice(0,3).map(o=>`<span class="where${o.type==='FREE'||o.type==='ADS'?' free':''}">${esc(o.provider)}</span>`).join('');
  const last=isShow?WATCH_ITEMS.find(x=>watchKind(x)==='show'&&sameTitle(x,it)&&!x.completed&&!x.dismissed):null;
  SEL={s:+it.season||(last?+last.season:0)||1,e:+it.episode||(last?+last.episode:0)||1};EPDATA=[];
  sh.innerHTML=`<button class="x" onclick="cerrar()">×</button>
    <div class="hero">${it.poster?`<img src="${esc(it.poster)}" alt="">`:''}
      <div><h3>${esc(it.title)}</h3>
      <div class="meta2">${it.year||''} · ${isShow?'serie':'película'}</div>
      <div style="margin-top:10px">${where}</div></div></div>
    <p class="ov" id="ov">${esc(it.overview||'')}</p>
    ${isShow?'<div id="epbox"></div>':''}
    <div class="row">
      <div class="chips prefs">
        <span class="plab">Voz</span>
        <button data-a="es" class="${SEL_AUDIO==='es'?'on':''}" onclick="setPref('audio','es')">Español</button>
        <button data-a="en" class="${SEL_AUDIO==='en'?'on':''}" onclick="setPref('audio','en')">Inglés</button>
        <button data-a="orig" class="${SEL_AUDIO==='orig'?'on':''}" onclick="setPref('audio','orig')">${originalLabel(it)}</button>
        <span class="plab">Subtítulos</span>
        <button data-s="es" class="${SEL_SUBS==='es'?'on':''}" onclick="setPref('subs','es')">Español</button>
        <button data-s="en" class="${SEL_SUBS==='en'?'on':''}" onclick="setPref('subs','en')">Inglés</button>
        <button data-s="off" class="${SEL_SUBS==='off'?'on':''}" onclick="setPref('subs','off')">Apagados</button>
      </div>
      <button class="b pri big" id="playbtn" data-show="${isShow?1:0}" onclick="jugar('${which}',${i})">${it.playable===false?'▶ Buscar de todos modos':'▶ Ver en este teléfono'}</button>
      <button class="b big" data-tv-only ${PUBLIC_ACCESS?'hidden':''} onclick="jugarTV('${which}',${i})">📺 Enviar a Chromecast</button>
    </div>
    <div class="row">
      <button class="b" onclick="fav(this,'${esc(it.title)}','${esc(it.poster||'')}','${it.year||''}','${it.type||''}')">☆ Mi lista</button>
      <button class="b" id="restartbtn" onclick="jugar('${which}',${i},true)" hidden>Empezar de nuevo</button>
      <button class="b" id="watchedbtn" onclick="toggleDetailWatched()" hidden>Marcar como vista</button>
    </div>
    <div class="hint" id="audnote"></div>`;
  if(isShow)cargarEps(it);
  else $('#audnote').textContent='Audio original · subtítulos en español (o apágalos desde 🎛)';
  paintPlayBtn();
  if(!it.overview){
    api('/api/title?t='+encodeURIComponent(it.title)).then(r=>{
      if(r.item&&r.item.overview){$('#ov').textContent=r.item.overview;it.overview=r.item.overview}
    });
  }
}
async function cargarEps(it,fresh){
  const box=$('#epbox');if(!box)return;
  box.innerHTML='<div class="hint">leyendo temporadas y capítulos…</div>';
  const r=await api('/api/episodes?imdb='+encodeURIComponent(it.imdb||'')+'&en='+encodeURIComponent(it.en||it.title)+(fresh?'&fresh=1':''));
  if(!r.ok||!(r.seasons||[]).length){
    box.innerHTML=`<button class="b" style="margin:4px 0 10px" onclick="cargarEps(DETAIL&&DETAIL.it,true)">↻ Reintentar temporadas (${esc(r.error||'sin respuesta')})</button>
      <div class="ep">o escríbelas a mano: Temporada <input id="se" type="number" min="1" value="${SEL.s}" oninput="pickManual()"> · Capítulo <input id="ep" type="number" min="1" value="${SEL.e}" oninput="pickManual()"></div>`;
    paintPlayBtn();return;
  }
  EPDATA=r.seasons;
  const tot=EPDATA.reduce((a,x)=>a+x.count,0);
  box.innerHTML=`<div class="eplab">${EPDATA.length} temporada${EPDATA.length>1?'s':''} · ${tot} capítulo${tot>1?'s':''}</div>
    <div class="chips" id="seasons">${EPDATA.map(x=>`<button data-s="${x.season}" onclick="pickSeason(${x.season})">T${x.season}<b>${x.count}</b></button>`).join('')}</div>
    <div class="eplab" id="eplab2"></div>
    <div class="epgrid" id="epgrid"></div>`;
  pickSeason(EPDATA.some(x=>x.season===SEL.s)?SEL.s:EPDATA[0].season,true);
}
function pickSeason(s,keep=false){
  const x=EPDATA.find(y=>y.season===s);if(!x)return;
  SEL={s:s,e:keep&&x.episodes.includes(SEL.e)?SEL.e:x.episodes[0]};
  document.querySelectorAll('#seasons button').forEach(b=>b.classList.toggle('on',+b.dataset.s===s));
  $('#eplab2').textContent='Capítulos de la temporada '+s;
  $('#epgrid').innerHTML=x.episodes.map(e=>{const saved=savedFor(DETAIL.it,s,e);const watched=!!saved?.completed;const prog=!watched&&((+saved?.position>=15)||(+saved?.resume_at>0));const cls=[e===SEL.e?'on':'',watched?'watched':(prog?'progress':'')].filter(Boolean).join(' ');const label=watched?`E${e} visto`:prog?`E${e} en progreso`:`Episodio ${e}`;return `<div class="epcell"><button data-e="${e}" class="${cls}" onclick="pickEp(${e})" aria-label="${label}">${e}</button></div>`}).join('');
  paintPlayBtn();
}
function nextEpisodeFor(s,e){
  for(const row of EPDATA){if(+row.season!==+s)continue;const eps=row.episodes.map(Number),pos=eps.indexOf(+e);if(pos>=0&&pos+1<eps.length)return {season:+s,episode:eps[pos+1]};break}
  const later=EPDATA.filter(x=>+x.season>+s).sort((a,b)=>+a.season-+b.season)[0];
  return later?{season:+later.season,episode:+later.episodes[0]}:null;
}
function pickManual(){SEL.s=+($('#se')?.value||1);SEL.e=+($('#ep')?.value||1);paintPlayBtn()}
function pickEp(e){
  SEL.e=e;
  document.querySelectorAll('#epgrid button').forEach(b=>b.classList.toggle('on',+b.dataset.e===e));
  paintPlayBtn();
}
function paintPlayBtn(){
  const b=$('#playbtn');if(!b||!DETAIL)return;
  const saved=savedFor(DETAIL.it,SEL.s,SEL.e),resumable=saved&&saved.resume_at>0;
  const ep=b.dataset.show==='1'?` T${SEL.s}E${SEL.e}`:'';
  b.textContent=DETAIL.it.playable===false?'▶ Buscar de todos modos':resumable?`▶ Continuar${ep}`:`▶ Ver ahora${ep}`;
  const restart=$('#restartbtn');if(restart)restart.hidden=!(saved&&saved.position>=15);
  const watched=$('#watchedbtn');
  if(watched){watched.hidden=b.dataset.show==='1';watched.classList.toggle('on',!!saved?.completed);watched.textContent=saved?.completed?'✓ Vista · desmarcar':'Marcar como vista'}
}
async function toggleDetailWatched(){
  if(!DETAIL)return;const it=DETAIL.it;const isShow=it.type==='SHOW';const s=isShow?SEL.s:1;const e=isShow?SEL.e:1;const saved=savedFor(it,s,e);
  await markEpisode(it,s,e,!saved?.completed);
}
function detalle(which,i){
  const it=(which==='gen'?GEN.items:which==='cat'?CAT.items:which==='fem'?FEED:RESULTS)[i];
  if(it)abrir(it,which,i);
}
function cerrar(){$('#sheet').className='';DETAIL=null}
function setPref(kind,val){
  if(kind==='audio')SEL_AUDIO=val; else SEL_SUBS=val;
  document.querySelectorAll('#sheet .prefs button').forEach(b=>{
    if(kind==='audio'&&b.dataset.a)b.classList.toggle('on',b.dataset.a===val);
    if(kind==='subs'&&b.dataset.s)b.classList.toggle('on',b.dataset.s===val);
  });
  if(kind==='subs'&&SEL_SUBS==='es'&&SEL_AUDIO==='es')toast('con voz en español no hacen falta los subtítulos');
}

function detailItem(which,i){return which==='watch'?DETAIL?.it:(which==='gen'?GEN.items:which==='cat'?CAT.items:which==='fem'?FEED:RESULTS)[i]||null}
async function jugar(which,i,restart=false){
  const it=detailItem(which,i);
  if(!it)return;
  const kind=watchKind(it);
  let season=1,episode=1;
  if(kind==='show'){
    if(EPDATA.length){season=SEL.s;episode=SEL.e}
    else{season=+((($('#se')||{}).value)||1);episode=+((($('#ep')||{}).value)||1)}
  }
  const next=kind==='show'?nextEpisodeFor(season,episode):null;
  const body=phoneBody(it,season,episode,restart,next);body.audio=SEL_AUDIO;body.subs=SEL_SUBS;
  const r=await startPhonePlayback(body);
  if(!r)return;
  it.playable=true;cerrar();loadHistory();toast('▶ '+r.title);
  if(kind==='show'&&r.missing)toast('ojo: T'+season+'E'+episode+' no está, puse el primero que hay');
}
async function jugarTV(which,i,restart=false){
  const it=detailItem(which,i);
  if(!it)return;
  const btn=$('#playbtn');
  const kind=watchKind(it);
  let season=1, episode=1;
  if(kind==='show'){
    if(EPDATA.length){season=SEL.s;episode=SEL.e}
    else{season=+((($('#se')||{}).value)||1);episode=+((($('#ep')||{}).value)||1)}
  }
  const saved=savedFor(it,season,episode);
  btn.disabled=true;if($('#restartbtn'))$('#restartbtn').disabled=true;btn.textContent='buscando…';
  toast(!restart&&saved&&saved.resume_at?'retomando donde lo dejaste…':'buscando en la videoteca…');
  const r=await api('/api/play',{imdb:it.imdb||'',en:it.en||it.title,title:it.title,kind,season,episode,audio:SEL_AUDIO,subs:SEL_SUBS,poster:it.poster||'',year:it.year||'',resume:!restart,next_episode:kind==='show'?nextEpisodeFor(season,episode):null});
  btn.disabled=false;if($('#restartbtn'))$('#restartbtn').disabled=false;
  if(r.ok){
    it.playable=true;
    paintPlayBtn();
    const ep=r.ep_title?` · ${r.ep_title}`:'';
    toast((r.resumed?'▶ continuando: ':'▶ en la tele: ')+it.title+(kind==='show'?` T${r.season||season}E${r.episode||episode}`:'')+ep);
    if(kind==='show'&&r.missing)toast('ojo: T'+season+'E'+episode+' no está, puse el primero que hay');
    if(r.audio_note)setTimeout(()=>toast('sin doblaje latino en este título: va en inglés con subtítulos'),1200);
    if(r.warn)setTimeout(()=>toast('⚠️ '+r.warn,7000),1700);
    loadHistory();cerrar();refresh();setTimeout(abrirTV,600);
  }else{
    it.playable=false;
    btn.textContent='▶ Buscar de todos modos';
    toast('No se pudo enviar a la tele: '+(r.error||r.msg||'sin respuesta')+'. Prueba "Ver en este teléfono".');
  }
}

async function buscar(){
  const q=$('#q').value.trim();
  if(q.length<2){$('#res').innerHTML='<p class="hint">escribe al menos dos letras</p>';return}
  $('#res').innerHTML='<p class="hint">buscando…</p>';
  const r=await api('/api/search?q='+encodeURIComponent(q));
  RESULTS=r.items||[];
  paint(RESULTS,$('#res'),'res');
  marcar(RESULTS);
}
async function fav(btn,title,poster,year,type){
  const r=await api('/api/fav',{title,poster,year,type});
  btn.textContent=(r.items||[]).some(f=>f.title===title)?'★ En mi lista':'☆ Mi lista';
}
async function ctl(action,value){const r=await api('/api/control',{action,value:value||0});toast(r.ok?'ok':(r.error||''));refresh()}
async function pegar(){try{const t=await navigator.clipboard.readText();if(t)$('#link').value=t.trim()}catch(e){toast('sin permiso del portapapeles')}}
async function castear(){
  const u=$('#link').value.trim();if(!u){toast('pega un enlace');return}
  toast('mandando…');
  const r=await api('/api/castlink',{url:u,title:u.split('/').pop().slice(0,60)});
  toast(r.ok?'▶ reproduciendo':'falló: '+(r.error||r.msg||''));refresh();
}
// ------------------------------------------------------- control remoto --
let NOWN={},TVT=null,DRAG=false,NEXT_KEY='',NEXT_BUSY=false,NEXT_DISMISSED=false;
function fmt(s){s=Math.max(0,Math.round(s||0));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;
  return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0')}
async function abrirTV(){$('#tv').className='on';await pintaTV();if(TVT)clearInterval(TVT);TVT=setInterval(pintaTV,2500)}
function cerrarTV(){$('#tv').className='';if(TVT)clearInterval(TVT);TVT=null}
async function pintaTV(){
  const r=await api('/api/now');NOWN=r||{};
  if(!r.online){$('#tvTitle').textContent='la tele no responde';$('#tvSub').textContent='';return}
  $('#tvTitle').textContent=r.title||'nada reproduciéndose';
  const aEs=(r.curAudio||[]).map(id=>(r.audio||[]).find(a=>a.id===id)).some(a=>a&&(a.lang||'').startsWith('es'));
  const st=r.state||'';
  const vozLbl=({es:'voz español latino',en:'voz original (inglés)'})[r.voice]||'';
  $('#tvSub').textContent=st?[st,r.paused?'pausado':'',vozLbl].filter(Boolean).join(' · '):'';
  $('#tvPlay').textContent=(st==='PLAYING')?'⏸':'▶';
  const d=r.duration||0;
  $('#tvD').textContent=fmt(d);
  if(!DRAG){$('#tvSeek').value=d?Math.round((r.time||0)/d*1000):0;$('#tvT').textContent=fmt(r.time)}
  if(r.vol!=null)$('#tvVol').value=r.vol;
  const watch=r.watch||{},next=watch.next;
  const nextKey=next?`${watch.season}:${watch.episode}:${next.season}:${next.episode}`:'';
  if(nextKey!==NEXT_KEY){NEXT_KEY=nextKey;NEXT_DISMISSED=false}
  const card=$('#nextCard');card.hidden=!next||NEXT_DISMISSED;
  if(next){card.classList.toggle('near',!!watch.near_end);$('#nextLabel').textContent=`Siguiente · T${next.season}E${next.episode}`;$('#nextHint').textContent=watch.near_end?`Faltan ${fmt(watch.remaining)}. Tu progreso se guarda solo.`:'Cuando quieras, sin volver a buscar.'}
  const curT=r.curText||[];
  $('#tvSubs').innerHTML=(r.text||[]).map(t=>`<button class="${curT.includes(t.id)?'on':''}" onclick="setTrack('text',${t.id})">${esc(t.name)}</button>`).join('')
    +`<button class="${curT.length?'':'on'}" onclick="setTrack('text',0)">Apagados</button>`;
  if(r.can_voice){
    $('#tvVoice').innerHTML=[['es','Español'],['orig','Original']]
      .map(([k,l])=>`<button class="${(r.voice||'en')===(k==='es'?'es':'en')?'on':''}" onclick="setVoice('${k}')">${l}</button>`).join('');
  } else { $('#tvVoice').innerHTML='<span class="hint">pon algo para elegir la voz</span>'; }
  const curA=r.curAudio||[];
  $('#tvAudio').innerHTML=(r.audio||[]).length
    ? (r.audio||[]).map(t=>`<button class="${curA.includes(t.id)?'on':''}" onclick="setTrack('audio',${t.id})">${esc(t.name)}</button>`).join('')
    +`<button class="${curA.length?'':'on'}" onclick="setTrack('audio',0)">Original</button>`
    : '<span class="hint">esta copia trae una sola pista de audio</span>';
}
async function setVoice(lang){
  toast('buscando la voz…');
  const r=await api('/api/voice',{lang});
  if(r.ok)SEL_AUDIO=(r.audio_lang==='es'?'es':'orig');
  toast(r.ok?(r.audio_lang==='es'?'voz en español':'voz original'):(r.error||r.msg||'no hay doblaje para este título'));
  setTimeout(pintaTV,1200);
}
async function setTrack(kind,id){
  const r=await api('/api/track',{kind,id});
  if(r.ok&&kind==='text'){const t=((r.now||{}).text||[]).find(x=>x.id===id);SEL_SUBS=id?((t&&(t.lang||'').toLowerCase().startsWith('en'))?'en':'es'):'off';}
  toast(r.ok?(kind==='text'?(id?'subtítulos puestos':'subtítulos apagados'):'audio cambiado'):(r.msg||r.error||'no jaló'));
  setTimeout(pintaTV,700);
}
async function seekRel(d){const r=await api('/api/control',{action:'seekrel',value:d});if(!r.ok)toast(r.error||'');else toast(d>0?'+10 s':'−10 s');setTimeout(pintaTV,900)}
async function tvToggle(){const r=await api('/api/control',{action:'toggle',value:0});if(!r.ok)toast(r.error||'');setTimeout(pintaTV,700)}
function tvDrag(el){DRAG=true;const d=NOWN.duration||0;$('#tvT').textContent=fmt(d?el.value/1000*d:0)}
function tvSeek(el){DRAG=false;const d=NOWN.duration||0;if(!d){pintaTV();return}
  api('/api/control',{action:'seekto',value:el.value/1000*d}).then(()=>setTimeout(pintaTV,1200))}
function setVol(v){api('/api/control',{action:'vol',value:v})}
function dismissNext(){NEXT_DISMISSED=true;$('#nextCard').hidden=true}
async function playNextEpisode(){
  if(NEXT_BUSY)return;NEXT_BUSY=true;$('#nextBtn').disabled=true;$('#nextBtn').textContent='Abriendo…';
  const r=await api('/api/next',{});NEXT_BUSY=false;$('#nextBtn').disabled=false;$('#nextBtn').textContent='Siguiente';
  if(!r.ok){toast(r.error||'No pude abrir el siguiente');return}
  NEXT_KEY='';NEXT_DISMISSED=false;toast(`▶ ${r.title||'Siguiente capítulo'}`);await loadHistory();setTimeout(pintaTV,900);
}
async function refresh(){
  if(PUBLIC_ACCESS){$('#nowmini').textContent='en tu teléfono';return}
  const s=await api('/api/state');
  const m=(s.dongle&&s.dongle.media)||{};
  const txt=m.title?(m.title+' · '+(m.state||'')):(s.dongle&&s.dongle.online?'tele conectada':'tele apagada');
  $('#nowmini').textContent=txt;
  $('#playing').textContent=m.title?(m.title+' — '+(m.state||'')):(s.dongle&&s.dongle.online?'nada reproduciéndose':'la tele no responde');
}
// ------------------------------------------------------- instalar como app --
let INSTALL_URL='',deferredInstall=null;
const isStandalone=()=>window.matchMedia('(display-mode: standalone)').matches||navigator.standalone===true;
function updateInstallButton(){const b=$('#installBtn');if(!b)return;b.hidden=isStandalone();b.classList.toggle('ready',window.isSecureContext);b.title=window.isSecureContext?'Instalar Kubo como app':'Abrir la dirección segura de Kubo'}
function showInstallHelp(){const d=$('#installHelp');if(d.showModal)d.showModal();else d.setAttribute('open','')}
async function installKubo(){
  if(isStandalone()){toast('Kubo ya está instalado');return}
  if(deferredInstall){
    const promptEvent=deferredInstall;deferredInstall=null;
    await promptEvent.prompt();const choice=await promptEvent.userChoice;
    if(choice.outcome==='accepted')toast('Instalando Kubo…');else deferredInstall=promptEvent;
    return;
  }
  const iphone=/iPhone|iPad|iPod/.test(navigator.userAgent);
  const android=/Android/.test(navigator.userAgent);
  let body='';
  if(!window.isSecureContext){
    body=`<p>Chrome necesita HTTPS para instalar la app. Abre la dirección segura de Kubo; no hace falta Tailscale ni abrir puertos.</p><a class="secure-link" href="${esc(INSTALL_URL)}" target="_blank" rel="noopener">${esc(INSTALL_URL)}</a><ol class="install-steps"><li>Abre ese enlace en Chrome.</li><li>Toca <b>⋮ → Instalar app</b> o <b>Agregar a pantalla principal</b>.</li><li>Confirma <b>Instalar</b>.</li></ol><p class="hint">Usa siempre la misma dirección para entrar, reproducir e instalar.</p>`;
  }else if(iphone){
    body='<p>Kubo abrirá sin la barra del navegador y tendrá su propio icono.</p><ol class="install-steps"><li>Abre Kubo en Safari.</li><li>Toca <b>Compartir</b>.</li><li>Elige <b>Agregar a pantalla de inicio</b> y confirma.</li></ol>';
  }else{
    body=`<p>Kubo abrirá como una app propia, sin la barra del navegador.</p><ol class="install-steps"><li>Abre el menú <b>⋮</b> de Chrome.</li><li>Toca <b>Instalar app</b> o <b>Agregar a pantalla principal</b>.</li><li>Confirma <b>Instalar</b>. Kubo aparecerá junto a tus demás apps.</li></ol>${android?'':'<p class="hint">En una computadora también puedes usar el icono de instalar en la barra de direcciones.</p>'}`;
  }
  $('#installHelpBody').innerHTML=body;
  $('#installPrimary').hidden=window.isSecureContext;
  showInstallHelp();
}
async function copyInstallLink(){
  const url=window.isSecureContext?location.origin:INSTALL_URL;
  try{await navigator.clipboard.writeText(url);toast('Enlace copiado')}
  catch(e){const t=document.createElement('textarea');t.value=url;document.body.appendChild(t);t.select();document.execCommand('copy');t.remove();toast('Enlace copiado')}
}
window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredInstall=e;updateInstallButton()});
window.addEventListener('appinstalled',()=>{deferredInstall=null;updateInstallButton();if($('#installHelp').open)$('#installHelp').close();toast('Kubo quedó instalado')});
updateInstallButton();
if('serviceWorker' in navigator&&window.isSecureContext)window.addEventListener('load',()=>navigator.serviceWorker.register('/sw.js').catch(()=>{}));
document.addEventListener('visibilitychange',()=>{if(document.hidden&&PHONE_PLAYER)savePhoneProgress('PAUSED');else if(!document.hidden&&CURRENT_PROFILE)loadHistory()});
window.addEventListener('online',()=>{if(CURRENT_PROFILE){loadHistory();if(!PUBLIC_ACCESS)refresh();toast('Kubo volvió a conectarse')}});
window.addEventListener('offline',()=>toast('Sin conexión: la app abre, pero necesitas internet para reproducir'));

loadProfile();setInterval(()=>{if(CURRENT_PROFILE&&!PUBLIC_ACCESS)refresh()},8000);
setInterval(()=>{if(CURRENT_PROFILE&&!document.hidden&&!$('#tv').classList.contains('on'))loadHistory()},15000);
const initialView=new URLSearchParams(location.search);
if(initialView.get('view')==='history')openHistory();
if(initialView.get('section')==='continue')setTimeout(()=>$('#continueWrap').scrollIntoView({block:'start'}),150);
</script></body></html>
"""

def kodi_current_file() -> str | None:
    res = kodi("Player.GetItem", {"playerid": 0, "properties": ["file"]})
    item = (res.get("result") or {}).get("item") or {}
    return item.get("file")


def media_url(host: str, path: str) -> str:
    return f"http://{host}/media?p={urllib.parse.quote(path, safe='')}"


def persist_last_play() -> None:
    """LAST_PLAY a disco: el perro sobrevive restarts Y las choices vivos
    de voz/subtítulos se conservan aunque el servicio caiga."""
    try:
        with PLAY_LOCK:
            pid = str(LAST_PLAY.get("profile_id") or active_profile_id())
            snap = dict(LAST_PLAY)
        lp = PROFILES.state_path(pid, "last_play.json")
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps(snap, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def start_play(body: dict) -> dict:
    imdb = (body.get("imdb") or "").strip()
    en = (body.get("en") or body.get("title") or "").strip()
    kind = "show" if (body.get("kind") or "").lower() in ("show", "series", "tvshow") else "movie"
    try:
        season = max(1, int(body.get("season") or 1))
        episode = max(1, int(body.get("episode") or 1))
    except (TypeError, ValueError):
        season, episode = 1, 1
    name = (body.get("title") or en or "Kubo").strip()
    profile_id = active_profile_id()
    history = watch_store(profile_id)
    watch_ctx = {
        "imdb": imdb, "en": en, "title": name, "kind": kind,
        "poster": body.get("poster") or "", "year": body.get("year") or "",
        "season": season, "episode": episode,
        "audio": body.get("audio") or "es", "subs": body.get("subs") or "es",
    }
    saved = history.get(content_key(watch_ctx)) if body.get("resume") else None
    start_at = resume_seconds(saved)
    # revive del perro: SIEMPRE desde donde estaba la tele, no desde el historial
    # (un FINISHED falso en el store devolvía 0 → el capítulo reiniciaba solo)
    force = _finite_number(body.get("force_at"), 0.0)
    if force > start_at:
        start_at = int(force)
    try:
        res = play_source(imdb, en, kind, season, episode, body.get("audio") or "es")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:120]}
    fkey = re.sub(r"[^A-Za-z0-9_-]", "",
                  f"{imdb}-{season if kind == 'show' else 0}"
                  f"{'E' + str(res.get('real_episode') or episode) if kind == 'show' else ''}")[:24]
    purl = proxied(res["play_url"], res.get("referer") or "", fkey=fkey)
    ctype = guess_type(res["play_url"])
    # Playlists sin extensión (lookmovie) llegan como video/mp4 si se adivina por
    # el nombre: el receptor las rechaza en silencio. Se pregunta al proxy.
    if probe(res["play_url"], res.get("referer") or "").get("playlist"):
        ctype = "application/x-mpegURL"
        if not _looks_hls(res["play_url"]):
            q = "u=" + urllib.parse.quote(res["play_url"], safe="")
            if res.get("referer"):
                q += "&r=" + urllib.parse.quote(res["referer"], safe="")
            purl = f"{PROXY}/v/{fkey}/x.m3u8?{q}"
    real_ep = res.get("real_episode") or episode
    ep_title = res.get("ep_title") or ""
    tracks: list[dict] = []
    for x in res["subs"]:
        lang = (x["lang"] or "").lower()
        if x["es"]:
            pair = ("es-MX", "Español")
        elif lang.startswith("english") or lang.startswith("en"):
            pair = ("en-US", "Inglés")
        else:
            continue
        if any(t["language"] == pair[0] for t in tracks):
            continue
        tracks.append(sub_track(len(tracks) + 1, pair[0], pair[1], proxied(x["url"])))
        if len(tracks) >= 2:
            break
    md: dict = {"metadataType": 2 if kind == "show" else 1, "title": name}
    if kind == "show":
        md.update({"seriesTitle": name, "season": int(season), "episode": int(real_ep)})
        if ep_title:
            md["subtitle"] = ep_title
    subs_want = (body.get("subs") or "es").lower()
    want_lang = "en-US" if subs_want.startswith("en") else "es-MX"
    active = next((t for t in tracks if t["language"] == want_lang), tracks[0] if tracks else None)
    start_active = [active["trackId"]] if (active and not subs_want.startswith("off")) else []
    ok, msg = cast_play(
        purl,
        ctype,
        name,
        tracks=tracks,
        active=start_active,
        metadata=md,
        start_at=start_at,
    )
    if not ok:
        return {"ok": False, "error": msg}
    label = name + (f" T{season}E{real_ep}" if kind == "show" else "")
    watch_ctx.update({
        "episode": real_ep, "ep_title": ep_title, "subs": subs_want,
        "playing_audio": res.get("audio_lang") or "en",
    })
    session_id = None
    try:
        session_id = cast_device(wait=1).media_controller.status.media_session_id
    except Exception:  # noqa: BLE001
        pass
    next_hint = body.get("next_episode") or {}
    try:
        next_hint = {
            "season": max(1, int(next_hint.get("season") or 0)),
            "episode": max(1, int(next_hint.get("episode") or 0)),
        } if next_hint.get("season") and next_hint.get("episode") else None
    except (TypeError, ValueError, AttributeError):
        next_hint = None
    if res.get("missing") or int(real_ep) != episode:
        next_hint = None
    watch_id = content_key(watch_ctx)
    with PLAY_LOCK:
        LAST_PLAY.update(
            {
                **watch_ctx,
                "id": watch_id,
                "profile_id": profile_id,
                "session_id": session_id,
                "position": start_at,
                "captured_at": 0,
                "posf": start_at,   # última posición VISTA por el watch worker
                "started_at": time.time(),
                "user_stop_at": 0,   # play nuevo = borrón y cuenta nueva
                "user_pause_at": 0,
                "playing_audio": res.get("audio_lang") or "en",
                "audio_src": res.get("audio_src") or "",
                "fkey": fkey,
                "next_episode": next_hint if kind == "show" else None,
                "next_checked_at": time.time() if next_hint else 0,
            }
        )
    try:  # perro guardián sobrevive a restarts del servicio (en profiles/,
        # que el servicio sí puede escribir)
        persist_last_play()
    except Exception:  # noqa: BLE001
        pass
    history.begin(watch_ctx, start_at)
    if kind == "show" and not next_hint:
        queue_next_episode({**watch_ctx, "id": watch_id})
    return {
        "ok": True,
        "msg": msg,
        "resumed": bool(start_at),
        "start_at": start_at,
        "url": purl,
        "title": label,
        "season": season if kind == "show" else None,
        "episode": real_ep if kind == "show" else None,
        "ep_title": ep_title,
        "missing": bool(res.get("missing")),
        "audio_lang": res.get("audio_lang"),
        "audio_src": res.get("audio_src"),
        "audio_note": res.get("audio_note") or "",
        "warn": res.get("warn") or "",
        "subs": [t["name"] for t in tracks],
        "subs_on": bool(start_active),
    }


def start_phone_play(body: dict) -> dict:
    imdb = str(body.get("imdb") or "").strip()
    en = str(body.get("en") or body.get("title") or "").strip()
    kind = "show" if str(body.get("kind") or "").lower() in ("show", "series", "tvshow") else "movie"
    try:
        season = max(1, int(body.get("season") or 1))
        episode = max(1, int(body.get("episode") or 1))
    except (TypeError, ValueError):
        season, episode = 1, 1
    name = str(body.get("title") or en or "Kubo").strip()
    if not imdb and not en:
        return {"ok": False, "error": "falta el título"}
    history = watch_store()
    watch_ctx = {
        "imdb": imdb, "en": en, "title": name, "kind": kind,
        "poster": str(body.get("poster") or ""), "year": str(body.get("year") or ""),
        "season": season, "episode": episode,
        "audio": str(body.get("audio") or "es"), "subs": str(body.get("subs") or "es"),
    }
    saved = history.get(content_key(watch_ctx)) if body.get("resume") else None
    start_at = resume_seconds(saved)
    force = _finite_number(body.get("force_at"), 0.0)
    if force > start_at:
        start_at = int(force)
    try:
        res = play_source(imdb, en, kind, season, episode, watch_ctx["audio"])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:120]}
    play_url = str(res.get("play_url") or "")
    if not play_url:
        return {"ok": False, "error": "no encontré un video reproducible"}
    real_ep = int(res.get("real_episode") or episode)
    ep_title = str(res.get("ep_title") or "")
    watch_ctx.update({
        "episode": real_ep, "ep_title": ep_title,
        "playing_audio": res.get("audio_lang") or "en",
    })
    watch_id = content_key(watch_ctx)
    history.begin(watch_ctx, start_at)
    subtitles = []
    for item in res.get("subs") or []:
        if not item.get("url"):
            continue
        lang = str(item.get("lang") or "").lower()
        if item.get("es"):
            label, language = "Español", "es-MX"
        elif lang.startswith("english") or lang.startswith("en"):
            label, language = "Inglés", "en-US"
        else:
            continue
        if any(track["language"] == language for track in subtitles):
            continue
        subtitles.append({
            "label": label,
            "language": language,
            "src": phone_media_url(proxied(str(item.get("url") or ""))),
        })
        if len(subtitles) >= 2:
            break
    next_hint = body.get("next_episode") or {}
    try:
        next_hint = {
            "season": max(1, int(next_hint.get("season") or 0)),
            "episode": max(1, int(next_hint.get("episode") or 0)),
        } if next_hint.get("season") and next_hint.get("episode") else None
    except (TypeError, ValueError, AttributeError):
        next_hint = None
    if res.get("missing") or real_ep != episode:
        next_hint = None
    if kind == "show" and not next_hint:
        next_hint = following_episode(watch_ctx)
    fkey = re.sub(r"[^A-Za-z0-9_-]", "",
                  f"{imdb}-{season if kind == 'show' else 0}"
                  f"{'E' + str(real_ep) if kind == 'show' else ''}")[:24]
    return {
        "ok": True,
        "url": phone_media_url(proxied(play_url, str(res.get("referer") or ""),
                                       fkey=fkey)),
        "hls": "m3u8" in urllib.parse.urlsplit(play_url).path.lower(),
        "start_at": start_at,
        "resumed": bool(start_at),
        "watch_id": watch_id,
        "title": name + (f" T{season}E{real_ep}" if kind == "show" else ""),
        "season": season if kind == "show" else None,
        "episode": real_ep if kind == "show" else None,
        "ep_title": ep_title,
        "missing": bool(res.get("missing")),
        "audio_lang": res.get("audio_lang"),
        "audio_src": res.get("audio_src"),
        "audio_note": res.get("audio_note") or "",
        "warn": res.get("warn") or "",
        "subtitles": subtitles,
        "subs_on": not str(watch_ctx["subs"]).lower().startswith("off"),
        "next_episode": next_hint,
    }


def phone_progress(body: dict) -> dict:
    watch_id = str(body.get("watch_id") or "")
    entry = watch_store().get(watch_id) if watch_id else None
    if not entry:
        return {"ok": False, "error": "esa reproducción ya no está en tu perfil"}
    duration = min(86400.0, max(0.0, _finite_number(body.get("duration"))))
    position = min(86400.0, max(0.0, _finite_number(body.get("position"))))
    if duration:
        position = min(position, duration)
    state = str(body.get("state") or "PAUSED").upper()
    if state not in ("PLAYING", "PAUSED", "FINISHED"):
        state = "PAUSED"
    saved = watch_store().progress(
        watch_id, position, duration, state,
        str(entry.get("playing_audio") or entry.get("audio") or ""),
        str(entry.get("subs") or ""),
    )
    return {"ok": saved is not None, **watch_store().lists()}


def start_next_episode() -> dict:
    with PLAY_LOCK:
        last = dict(LAST_PLAY)
    if not last.get("id"):
        return {"ok": False, "error": "todavía no has puesto nada"}
    if last.get("profile_id") != active_profile_id():
        return {"ok": False, "error": "esta reproducción pertenece a otro perfil"}
    nxt = last.get("next_episode") or following_episode(last)
    if not nxt:
        return {"ok": False, "error": "no encontré otro capítulo después de este"}
    old_id = str(last.get("id"))
    old_profile = str(last.get("profile_id") or "")
    result = start_play({
        "imdb": last.get("imdb") or "",
        "en": last.get("en") or last.get("title") or "",
        "title": last.get("title") or "Kubo",
        "kind": last.get("kind") or "show",
        "season": nxt["season"],
        "episode": nxt["episode"],
        "audio": last.get("audio") or "es",
        "subs": last.get("subs") or "es",
        "poster": last.get("poster") or "",
        "year": last.get("year") or "",
        "resume": True,
    })
    if result.get("ok"):
        watch_store(old_profile).mark(old_id, True)
    return result


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; "
            "connect-src 'self'; media-src 'self' blob:; worker-src 'self' blob:; frame-src 'self'; "
            "base-uri 'self'; form-action 'self'",
        )

    def _json(self, obj, code: int = 200, ctype: str = "application/json"):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for value in getattr(self, "session_cookies", []):
            self.send_header("Set-Cookie", value)
        self.session_cookies = []
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _content_length(self) -> int | None:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._json({"ok": False, "error": "cuerpo no soportado"}, 400)
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            self.close_connection = True
            self._json({"ok": False, "error": "cuerpo inválido"}, 400)
            return None
        raw = (lengths[0] if lengths else "0").strip()
        if not raw.isdigit():
            self.close_connection = True
            self._json({"ok": False, "error": "cuerpo inválido"}, 400)
            return None
        length = int(raw)
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._json({"ok": False, "error": "cuerpo demasiado grande"}, 413)
            return None
        return length

    def _body(self, length: int) -> dict | None:
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def _session(self) -> dict | None:
        self.session_cookies = []
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001
            cookie = SimpleCookie()
        profile_morsel = cookie.get("kubo_profile")
        self.session_token = profile_morsel.value if profile_morsel else ""
        profile = PROFILES.current(self.session_token)
        PROFILE_LOCAL.profile_id = profile["id"] if profile else ""
        self.profile = profile
        return profile

    def is_local_client(self) -> bool:
        """Control only from LAN, loopback or Tailscale - never from the internet."""
        try:
            address = ipaddress.ip_address(self.client_address[0])
        except (AttributeError, IndexError, ValueError):
            return False
        tailnet = ipaddress.ip_network("100.64.0.0/10")
        return address.is_loopback or address.is_private or address.is_link_local or address in tailnet

    def is_secure_context(self) -> bool:
        try:
            trusted_proxy = ipaddress.ip_address(self.client_address[0]).is_loopback
        except (AttributeError, IndexError, ValueError):
            trusted_proxy = False
        return trusted_proxy and (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def client_ip(self) -> str:
        if self.is_secure_context():
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
            try:
                return str(ipaddress.ip_address(forwarded))
            except ValueError:
                pass
        return self.client_address[0] if self.client_address else ""

    def _set_cookie(self, name: str, token: str, max_age: int) -> None:
        cookie = SimpleCookie()
        cookie[name] = token
        morsel = cookie[name]
        morsel["Path"] = "/"
        morsel["HttpOnly"] = True
        morsel["SameSite"] = "Lax"
        morsel["Max-Age"] = str(max_age) if token else 0
        if self.is_secure_context():
            morsel["Secure"] = True
        self.session_cookies.append(morsel.OutputString())

    def _set_session(self, token: str = "") -> None:
        self._set_cookie("kubo_profile", token, 30 * 86400)

    def _phone_media(self, token: str, body: bool = True) -> None:
        target = phone_media_target(token)
        if not target:
            self._json({"ok": False, "error": "enlace de reproducción inválido o vencido"}, 403)
            return
        headers = {"User-Agent": "Kubo-Phone/1", "Accept": "*/*", "Accept-Encoding": "identity"}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            upstream = urllib.request.urlopen(urllib.request.Request(target, headers=headers), timeout=30)
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": "no pude abrir el video: " + str(exc)[:100]}, 502)
            return
        with upstream:
            ctype = upstream.headers.get("Content-Type") or "application/octet-stream"
            parsed = urllib.parse.urlsplit(target)
            is_playlist = parsed.path.startswith("/h/") or "mpegurl" in ctype.lower()
            if is_playlist and body:
                blob = upstream.read(MAX_PLAYLIST_BYTES + 1)
                if len(blob) > MAX_PLAYLIST_BYTES:
                    self._json({"ok": False, "error": "lista de reproducción demasiado grande"}, 502)
                    return
                if (upstream.headers.get("Content-Encoding") or "").lower() == "gzip":
                    import gzip

                    blob = gzip.decompress(blob)
                text = blob.decode("utf-8", "replace")
                if text.lstrip().startswith("#EXTM3U"):
                    text = rewrite_phone_playlist(text, target)
                payload = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self._security_headers()
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            self.send_response(upstream.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            for name in ("Content-Length", "Content-Range", "Accept-Ranges"):
                value = upstream.headers.get(name)
                if value:
                    self.send_header(name, value)
            self._security_headers()
            self.end_headers()
            if not body:
                return
            try:
                while True:
                    chunk = upstream.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def do_HEAD(self):
        path = urllib.parse.urlparse(self.path).path
        self._session()
        if path.startswith("/phone/media/"):
            self._phone_media(path.removeprefix("/phone/media/"), body=False)
            return
        self.send_error(404)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        self._session()
        if path.startswith("/phone/media/"):
            self._phone_media(path.removeprefix("/phone/media/"))
            return
        if path in ("/", "/index.html"):
            payload = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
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
            self._security_headers()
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
            self._security_headers()
            self.end_headers()
            try:
                self.wfile.write(blob)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return
        if path == "/hls.min.js":
            f = HERE / "hls.min.js"
            if not f.is_file():
                self.send_error(404, "sin reproductor HLS")
                return
            blob = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self._security_headers()
            self.end_headers()
            try:
                self.wfile.write(blob)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return
        if path == "/api/profile":
            self._json({
                "ok": True,
                "profile": self.profile,
                "profiles": PROFILES.list(),
                "colors": list(COLORS),
                "public_access": PUBLIC_ACCESS,
                "install_url": INSTALL_URL,
                "secure": self.is_secure_context(),
            })
            return
        if PUBLIC_ACCESS and path in PUBLIC_BLOCKED:
            self._json({"ok": False, "error": "esa función sólo está disponible en la red local"}, 403)
            return
        if path.startswith("/api/") and not self.profile:
            self._json({"ok": False, "error": "elige un perfil para continuar", "needs_profile": True}, 401)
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
        if path == "/api/browse":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            prov = (qs.get("p", [""])[0] or "").strip()
            try:
                off = max(0, int(qs.get("o", ["0"])[0] or 0))
                n = max(1, min(60, int(qs.get("n", ["42"])[0] or 42)))
            except ValueError:
                off, n = 0, 42
            q = (qs.get("q", [""])[0] or "").strip()
            res = guide.browse(prov, off, n, q)
            self._json({"ok": True, **res})
            return
        if path == "/api/genre":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key = (qs.get("k", [""])[0] or "").strip()
            try:
                off = max(0, int(qs.get("o", ["0"])[0] or 0))
                n = max(1, min(60, int(qs.get("n", ["42"])[0] or 42)))
            except ValueError:
                off, n = 0, 42
            res = guide.browse_genre(key, off, n)
            self._json({"ok": not res.get("error"), **res})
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
        if path == "/api/history":
            self._json({"ok": True, **watch_store().lists()})
            return
        if path == "/api/now":
            self._json(now_state())
            return
        if path == "/api/episodes":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            imdb = (q.get("imdb") or [""])[0].strip()
            en = (q.get("en") or [""])[0].strip()
            fresh = (q.get("fresh") or [""])[0] == "1"
            try:
                seasons = lm.seasons(imdb, en, fresh=fresh)
                self._json({"ok": True, "seasons": seasons})
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)[:120]})
            return
        if path == "/api/state":
            now = now_state()
            media = {"state": now.get("state"), "title": now.get("title")}
            self._json(
                {
                    "dongle": {"online": bool(now.get("online")), "media": media},
                    "tv": {"input": tv_input()},
                }
            )
            return
        self.send_error(404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        length = self._content_length()
        if length is None:
            return
        body = self._body(length)
        if body is None:
            self.close_connection = True
            self._json({"ok": False, "error": "cuerpo inválido"}, 400)
            return
        self._session()
        if path == "/api/profiles":
            action = str(body.get("action") or "")
            if action == "logout":
                PROFILES.logout(self.session_token)
                PROFILE_LOCAL.profile_id = ""
                self._set_session()
                self._json({"ok": True})
                return
            if action == "select":
                profile_id = str(body.get("id") or "")
                if PROFILES.has_pin(profile_id) and not PROFILES.verify_pin(
                        profile_id, str(body.get("pin") or "")):
                    self._json({"ok": False, "needs_pin": True,
                                "error": "este controlador tiene PIN"})
                    return
                token, result = PROFILES.login(profile_id)
                if token:
                    PROFILE_LOCAL.profile_id = result["profile"]["id"]
                    self._set_session(token)
                self._json(result)
                return
            if action == "create":
                profile, result = PROFILES.create(
                    str(body.get("name") or ""), str(body.get("color") or "")
                )
                if profile:
                    token, _ = PROFILES.login(profile["id"])
                    PROFILE_LOCAL.profile_id = profile["id"]
                    self._set_session(token or "")
                self._json(result)
                return
            if action == "pin":
                if not self.profile:
                    self._json({"ok": False, "error": "elige un perfil primero"}, 401)
                    return
                if not self.profile.get("controller"):
                    self._json({"ok": False, "error": "este perfil no puede controlar"}, 403)
                    return
                ok = PROFILES.set_pin(self.profile["id"], str(body.get("pin") or ""))
                self._json({"ok": ok, "error": "" if ok else "el PIN debe tener entre 4 y 16 caracteres"})
                return
            if action == "update":
                if not self.profile:
                    self._json({"ok": False, "error": "elige un perfil primero"}, 401)
                    return
                profile_id = self.profile["id"]
                profile, result = PROFILES.update(
                    profile_id,
                    str(body.get("name") or ""),
                    str(body.get("color") or ""),
                )
                if profile:
                    token = PROFILES.renew(profile_id)
                    PROFILE_LOCAL.profile_id = profile_id
                    self._set_session(token or "")
                self._json(result)
                return
            self._json({"ok": False, "error": "acción desconocida"})
            return
        if PUBLIC_ACCESS and path in PUBLIC_BLOCKED:
            self._json({"ok": False, "error": "esa función sólo está disponible en la red local"}, 403)
            return
        if path.startswith("/api/") and not self.profile:
            self._json({"ok": False, "error": "elige un perfil para continuar", "needs_profile": True}, 401)
            return
        if path in CONTROL_PATHS and not self.profile.get("controller"):
            self._json({"ok": False, "error": "este perfil sólo puede mirar; elige un controlador"}, 403)
            return
        if path in CONTROL_PATHS and not self.is_local_client():
            self._json({"ok": False, "error": "el control sólo está disponible en la red local"}, 403)
            return
        if path == "/api/history":
            action = str(body.get("action") or "")
            history = watch_store()
            if action == "dismiss":
                ok = history.dismiss(str(body.get("id") or ""))
                self._json({"ok": ok, **history.lists()})
            elif action == "clear":
                history.clear()
                self._json({"ok": True, "continue": [], "history": []})
            elif action == "watched":
                watch_id = str(body.get("id") or "")
                watched = bool(body.get("watched"))
                if not watch_id:
                    title = str(body.get("title") or body.get("en") or "").strip()
                    if not title:
                        self._json({"ok": False, "error": "falta el título"})
                        return
                    kind = "show" if body.get("kind") == "show" else "movie"
                    ctx = {
                        "imdb": body.get("imdb") or "", "en": body.get("en") or title,
                        "title": title, "kind": kind, "poster": body.get("poster") or "",
                        "year": body.get("year") or "", "season": int(body.get("season") or 1),
                        "episode": int(body.get("episode") or 1), "audio": body.get("audio") or "es",
                        "subs": body.get("subs") or "es",
                    }
                    watch_id = content_key(ctx)
                    if not history.get(watch_id):
                        history.begin(ctx)
                entry = history.mark(watch_id, watched)
                self._json({"ok": entry is not None, **history.lists()})
            else:
                self._json({"ok": False, "error": "acción desconocida"})
            return
        if path == "/api/cast":
            ok, msg = cast_play(body.get("url", ""), body.get("ctype", "video/mp4"), body.get("title", ""))
            if ok:
                subprocess.run(ROKU_CMD + ["launch", "tvinput.hdmi1"], capture_output=True, timeout=15)
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/control":
            ok, msg = cast_control(body.get("action", ""), float(body.get("value") or 0))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/voice":
            want = "es" if (body.get("lang") or "").lower().startswith("es") else "orig"
            with PLAY_LOCK:
                last = dict(LAST_PLAY)
            if not last.get("imdb") and not last.get("en"):
                self._json({"ok": False, "error": "todavía no has puesto nada"})
                return
            if last.get("profile_id") != active_profile_id():
                self._json({"ok": False, "error": "esta reproducción pertenece a otro perfil"})
                return
            progress = capture_watch(force=True)
            if progress is None:
                progress = watch_store(str(last.get("profile_id") or "")).get(str(last.get("id") or ""))
            voice_at = float((progress or {}).get("position") or last.get("position") or 0)
            try:
                res = play_source(
                    last.get("imdb", ""), last.get("en", ""), last.get("kind", "movie"),
                    int(last.get("season") or 1), int(last.get("episode") or 1), want,
                )
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)[:120]})
                return
            got_es = res.get("audio_lang") == "es"
            if want == "es" and not got_es:
                self._json({"ok": False, "error": res.get("audio_note") or "sin doblaje latino"})
                return
            purl = proxied(res["play_url"], res.get("referer") or "")
            name = last.get("title") or res.get("title") or "Kubo"
            sub_url = res["subs"][0]["url"] if res.get("subs") else ""
            tracks = [sub_track(1, "es-MX", "Español", proxied(sub_url))] if sub_url else []
            on = bool(tracks) and not str(last.get("subs", "es")).lower().startswith("off")
            md: dict = {"metadataType": 2 if last.get("kind") == "show" else 1, "title": name}
            if last.get("kind") == "show":
                md.update({"seriesTitle": name, "season": int(last.get("season") or 1),
                           "episode": int(res.get("real_episode") or last.get("episode") or 1)})
                if res.get("ep_title"):
                    md["subtitle"] = res["ep_title"]
            ok, msg = cast_play(purl, guess_type(res["play_url"]), name, tracks=tracks,
                                active=[1] if on else [], metadata=md, start_at=voice_at)
            if ok:
                session_id = None
                try:
                    session_id = cast_device(wait=1).media_controller.status.media_session_id
                except Exception:  # noqa: BLE001
                    pass
                with PLAY_LOCK:
                    LAST_PLAY["playing_audio"] = res.get("audio_lang") or "en"
                    LAST_PLAY["audio_src"] = res.get("audio_src") or ""
                    LAST_PLAY["audio"] = "es" if want == "es" else "orig"  # el revive
                    # del perro debe respetar la voz elegida, no la del tap original
                    LAST_PLAY["session_id"] = session_id
                    LAST_PLAY["position"] = voice_at
                    LAST_PLAY["captured_at"] = 0
                persist_last_play()
            self._json({"ok": ok, "msg": msg, "audio_lang": res.get("audio_lang"),
                        "src": res.get("audio_src"), "note": res.get("audio_note") or ""})
            return
        if path == "/api/track":
            kind = "audio" if (body.get("kind") or "").lower() == "audio" else "text"
            try:
                tid = int(body.get("id") or 0)
            except (TypeError, ValueError):
                tid = 0
            ok, msg = cast_track(kind, tid)
            ns = now_state() if ok else None
            if ok and kind == "text":
                # apagar/subtítulos al vuelo: grabarlo en LAST_PLAY o el próximo
                # revive del perro los vuelve a encender (el «los apagué y volvieron»)
                lang = next((x.get("lang", "") for x in (ns or {}).get("text") or []
                             if x.get("id") == tid), "") if tid else ""
                with PLAY_LOCK:
                    LAST_PLAY["subs"] = "off" if not tid else (
                        "en" if str(lang).startswith("en") else "es")
                persist_last_play()
            self._json({"ok": ok, "msg": msg, "now": ns})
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
        if path == "/api/phone/play":
            self._json(start_phone_play(body))
            return
        if path == "/api/phone/progress":
            self._json(phone_progress(body))
            return
        if path == "/api/play":
            self._json(start_play(body))
            return
        if path == "/api/next":
            self._json(start_next_episode())
            return
        if path == "/api/avail":
            items = (body.get("items") or [])[:30]
            have: dict[str, bool] = {}

            def one(it: dict) -> None:
                k = (it.get("imdb") or it.get("en") or "").strip()
                if not k:
                    return
                try:
                    have[k] = lm.check(
                        (it.get("imdb") or "").strip(),
                        (it.get("en") or "").strip(),
                        it.get("kind") or "movie",
                    )
                except Exception:  # noqa: BLE001
                    have[k] = False

            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(one, items))
            self._json({"ok": True, "have": have})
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
                subprocess.run(ROKU_CMD + ["launch", chromecast_input()], capture_output=True, timeout=15)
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
                subprocess.run(ROKU_CMD + ["launch", chromecast_input()], capture_output=True, timeout=15)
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
                subprocess.run(ROKU_CMD + ["launch", "tvinput.hdmi1"], capture_output=True, timeout=15)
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
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((a.bind, a.port), Handler)
    srv.daemon_threads = True
    try:  # si el servicio se reinició a mitad de algo, el perro retoma (<=6 h)
        cands = sorted(PROFILES.directory.glob("*/last_play.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for cand in cands[:1]:
            saved = json.loads(cand.read_text())
            if time.time() - float(saved.get("started_at") or 0) < 6 * 3600:
                with PLAY_LOCK:
                    LAST_PLAY.update(saved)
                break
    except Exception:  # noqa: BLE001
        pass
    threading.Thread(target=watch_worker, name="kubo-watch-progress", daemon=True).start()
    threading.Thread(target=revive_worker, name="kubo-revive", daemon=True).start()
    print(f"kubo-phone on http://{a.bind}:{a.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
