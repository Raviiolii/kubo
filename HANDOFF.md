# Kubo — HANDOFF (reinicio limpio · 8-oct-2026)

> Lee esto primero. Todo lo demás son detalles.

## ⭐ ÚLTIMO — 19/dic tarde: «lo pongo en el 4 y me cambia al 2» = el móvil hablaba con un ZOMBI (laptop, código del 17-dic)

**Síntoma que dio Isaac:** pulsa Ver en South Park T29E4 → la tele acaba en E2, en español.
Repasado DESPUÉS de los fixes de lm.py (`1f3ef2a`, ya no sustituye episodios).

**Causa real (probada con logs, no deducida):**
- El `journalctl -u kubo-phone` de Debian **no tenía ni un POST /api/play** desde las 15:22.
- El log del laptop `/tmp/opencode/logs/kubo.log` sí: 29 POSTs de **100.116.116.58** (el
  móvil por Tailscale) → el acceso directo del móvil seguía apuntando al **kubo del laptop**
  (`:8898`, proceso vivo del 17-dic) con código **viejo**, que aún tiene el bug
  `want = eps[:1]`: página truncada → pone el primer capítulo que parsea (E2). Su CAST_IP
  apuntaba a 192.168.68.104 (muerto), así que el tap no hacía nada en la tele mientras el
  perro de Debian re-vivía el último play válido (E2, que además sembré yo a las 16:44).

**Hecho:**
1. Matados los zombis del laptop (`app.py :8898` + castproxy viejo `:8766`)… y VOLVÍAN:
   el cron `*/5 * * * * ~/bin/start-laptop-stack.sh` relanzaba el kubo viejo cada 5 min
   (por eso Isaac reportó el mismo bug otra vez: «iba en el 5 y cayó al 4» — su tap
   chocaba contra el zombie resucitado, cero POST en Debian). **ARREGLADO**: el script ya
   NO corre código Kubo en el laptop; ahora levanta `~/bin/kubo-tunnel.py` (relay TCP tonto
   `100.76.62.100:8898 → 192.168.68.201:8888`). El acceso directo del móvil (ts.net/8898)
   sobrevive y habla 100 % con Debian — única fuente de verdad, un solo perro guardián.
   Verificado: `curl http://100.76.62.100:8898/api/health` responde el perfil de Debian.
2. `stop` del receptor + `POST /api/play` S29E4 desde Debian → **T29E4 · Guinea Pig on a
   Stick · `missing:false` · avanzando en tiempo real (93→148 s)**. `last_play.json` dice
   `"episode": 4` y los logs `[revive] intento 1 (S29E4 ...)` (`169e004`) confirman que el
   perro quedó prendado al 4, no al 2.
3. Nota de producto: S29E4 **no tiene doblaje latino** (solo bloque SUB en embed69) →
   va en inglés + subtítulo español automático, con `audio_note` honesto. E5 al resolver
   vivo SÍ trajo LAT (`audio_lang=es`, playing 17:44) — la disponibilidad de doblaje se
   comprueba al resolver, no se asume.
4. «Apago los subtítulos y vuelven» (`2257dd8`): `/api/track` y `/api/voice` cambiaban el
   receptor pero NO `LAST_PLAY`, y el perro revivía con el cuerpo del tap original
   (audio=es/subs=es) → cada stall re-encendía doblaje y subs. Ahora ambas rutas escriben
   la elección viva en `LAST_PLAY` + disco (`persist_last_play`) y el front sincroniza
   `SEL_AUDIO/SEL_SUBS`. Isaac pidió E5 en inglés SIN subtítulos: fijado y verificado
   (`pinned: audio=orig subs=off ep=5`).

**PENDIENTE (decisión de Isaac):**
- ✅~~re-anclar el móvil~~ YA NO HACE FALTA: el enlace viejo del tailnet ahora es túnel
  hacia Debian. Si Isaac usa el PWA «instalado», basta con que recargue la página.
- ⚠️ El laptop suspende → con él cae EL TÚNEL (no el video: ese va TV↔Debian directo).
  Para acceso desde fuera sin depender del laptop: Tailscale en Debian B y acceso nuevo.
- `lat.py`: los bloques SUB se usan como fallback y `play_source` los etiqueta
  `audio_lang="es"` — eso es mentira (el audio es inglés + subs). Lo honesto sería exigir
  `lang=="LAT"` y si no, decir «sin doblaje». Pendiente de decidir/corregir.

**Diagnóstico para la próxima vez (30 s):**
```
ssh debian-b journalctl -u kubo-phone --since -30min | grep -E "POST /api/play|\[revive\] intento"
```
Si NO hay POST pero la tele se mueve = otro servidor (u otro perro) manda. Buscar procesos:
`pgrep -af "python3 app.py"` en laptop y Debian, y puertos 8888/8898/8766.

### 19/dic 18:39 — «buffering mucho» = límite de los mirrors, no tu internet (medido)

Pruebas desde Debian B: pipe local **115 Mbps** (curl speedtest), lookmovie2.to ttfb
0.5 s — tu conexión está limpia (el vídeo ni pasa por el laptop: TV↔Debian directo).
El cuello: los hosts espejos (`srvNNN.fratitalite/bewarecting.space`) por IP: un
segmento a 927 KB/s, el siguiente cuelga 40-70 s — throttle aleatorio por conexión.
Mitigación castproxy v4.2: aire 150 s (24 seg) desde la carga del MANIFIESTO (antes
esperaba al 1er request del receiver), sem 3 (más paralelo = partir el cupo, ganancia
falsa), y si el receiver pide un segmento YA en vuelo se ESPERA al prefetch en vez de
abrir 2ª conexión (doble descarga = nunca sacaban ventaja). Bug propio en el camino:
`esperando` sin inicializar tiraba el handler en cada cache-hit (el congelamiento
18:21-18:23 era ESO, medido y corregido). Aftermath E6: 1 reload en 3 min
(mirror capado por debajo del tiempo real a ratos) — techo honesto del fuente gratis;
si molesta mucho: fuente de pago o esperar a que rote el mirror.


### 19/dic 19:32 — «que NUNCA pare»: castproxy v5 filler + file-cache (local, sin remote)

Isaac pide cero interrupciones. Medido: los mirrors dan ~4.5 MB/s en ráfagas y luego
cuelgan minutos (por CONEXIÓN) → la defensa es tener el episodio DESCARGADO por delante.

- **Filler thread** (único): cada 2 s empuja el plan VIVO (mayor `_last`, no mayor i —
  tras un reload el viejo ya no se pisa) hacia delante hasta WINDOW=600 (todo el ep),
  tope 12/round con **backpressure** (inflight>=12 = mirror colgado, no encharcar —
  los 129 threads zombis de la 1ª versión real). TTL solo a lo que la TV ya pidió
  (`_seen`): antes el aire caducaba y el filler se re-descargaba a sí mismo ETERNO.
- **File cache v5.1**: mp4 progresivos (voe/lookmovie) se bajan ENTEROS a
  `/var/tmp/castcache` (kubophone, ~3 GB libres de 24) y los Range de la TV se sirven
  LOCALES en cuanto el fichero alcanza el puntero. Probado offline: mirror MATADO,
  segmento byte-exact servido desde disco. Solo video real (v5.2: .vtt no, basura).
- **`/stats`** en el proxy: cache/MB/inflight/plans(i,n,cached_ahead)/files — el
  diagnóstico de cualquier «buffering» es `curl localhost:8766/stats` en 2 s.
- **app**: revive pasa `force_at` (posicion VIVA — el store con FINISHED falso devolvía
  0 y reiniciaba el capítulo); AUTO-NEXT al acabar capítulo: `_advance_next()` solo con
  tele DESPIERTA (eureka standby=false) y siguiente CONOCIDO; si no está en la fuente,
  se queda PARADO (jamás sustituye — el bug del capítulo equivocao no vuelve).
- Veredicto honesto en vivo (Rick & Morty S9E3): filler llenó 385MB/443 seg (73 de aire
  = ~6 min) e incluso así el receiver recargaba ~1x/min — el Chromecast RE-LIST el
  manifiesto (GET /h/x.m3u8 con srvNNN distinto) y re-ancla el puntero, descartando el
  aire. Top-1 en el re-list. Es límite del receiver, no de la red ni de Debian.
- Lo que SÍ se eliminó: reinicios a 0, capítulos equivocados, y la muerte definitiva
  (ahora siempre rebrota solo). Los pantallazos cortos al recargar quedan mientras la
  fuente sea gratis. Para cero-pantallazos: fuente de pago o re-list con URL estable.


## ⭐ ÚLTIMO — 19/dic/2026: «se corta y sale la pantalla de casting» → castproxy v4 read-ahead (`02e582b` en `~/agent-workspace`) + revive v3 (`3390a43`)
El log `[revive]` (nuevo, en journal de Debian) atrapó la verdad con Rick y Morty: **stalls cada
2–3 min** (`stall pos=176/248/424…`) con `502 upstream: The read operation timed out` desde
`srvNNN.fratitalite.space` — NO era caducidad de enlace ni el watchdog ciego: los hosts espejo de
lookmovie se traban o entregan **más lento que realtime**. El receiver pedía el segmento, el proxy
rebotaba el primer Timeout, y el buffer moría en pantalla.
Fix deployado (hot-swap del proxy SIN tocar `kubo-phone`; `ensure_proxy` lo resucita en ~8 s, la TV
ni se entera — probado: 844→880 a ritmo perfecto a través del swap):
- **`castproxy.py` v4**: ventana de **prefetch de 10 segmentos** (~60 s de aire, presupuesto 120 MB,
  llaves AES adelantadas) — la TV lee de RAM aunque el CDN se congele un minuto; `_fetch_retry` con
  escalera de timeouts (12/25/45 s + backoff) para que un Timeout **nunca** llegue como 502 al
  receiver; segmentos `.ts` servidos completos desde memoria; `BrokenPipeError` silenciado.
- **revive v3**: IDLE con `CANCELLED/INTERRUPTED/ERROR` revive (v2 solo veía ERROR), adopta la sesión
  del receiver (no se queda ciego tras reintentos del sintonizador), respeta stop/pausa humanos
  (`user_stop_at`/`user_pause_at`), **sobrevive restarts** vía `profiles/<pid>/last_play.json` (ventana
  6 h), reintenta **infinito** con cooldown 5 min mientras la fuente esté caída, y cada decisión sale
  en journal como `[revive]`.
Medición post-fix: 3 min de observación = **0** 502 a la TV, 6 hicsups absorbidos en silencio, 1 sola
muerte profunda (conexión colgada >90 s) recuperada sola. Ojo: al swap del proxy se pierden los planes
en memoria → el read-ahead se rearma solo en el próximo LOAD/episodio.
Si un día queda «pantalla de casting» otra vez: `journalctl -u kubo-phone | grep revive` dice quién
mató el stream en 2 segundos.

## ⭐ ÚLTIMO (18/dic) —/2026: «la peli se seguía parando» (commit `88325aa`, desplegado en Debian)

**Causa raíz:** `app.py` usaba `socket` en `_lan_ip()` a nivel de módulo pero el `import socket`
estaba solo dentro de `ensure_proxy()` → `NameError` silencioso atrapado por el `except` →
siempre el fallback hardcodeado **192.168.68.113 (el portátil)**. Todas las pelis del Kubo
iban de Debian → portátil (Wi-Fi) → TV; el portátil se suspende (ese día durmió 17.8 h) →
buffer del Chromecast se vacía → IDLE/ERROR → y nada había que lo reviviera.

**Fix:** `import socket` de módulo (PROXY = .201 en Debian), `_lan_ip()` con 3 destinos y
repintado perezoso de PROXY en `ensure_proxy()` (el servicio puede arrancar antes del Wi-Fi),
respawn del castproxy con cooldown 15 s, e **`revive_worker`**: cada 8 s; si el receptor cae
`IDLE+ERROR` o lleva 60 s sin avanzar, recarga con enlace freshly resuelto desde la posición
-guardada (máx 3 intentos por título; respeta PAUSED, stop-CANCELLED y FINISHED).
Probado en vivo: mataron el proxy a mitad de Parásitos → reconectó solo, 23 min y siguen.
Debian tiene sleep/suspend/hibernate **masked**. Lo del portátil: ya no toca la ruta de video.

**⚠️ MISMO DÍA, v2 (`74159a7`) — el fix original SE PARÓ otra vez a los 10 min de verla.** Dos
cegueras del watchdog v1: (1) **pychromecast 14.1.1 + zeroconf 0.154.1**: `get_host_from_zc_service_info`
deuelve `IPv4Address` (no str) → `getaddrinfo` TypeError → el ConnectionThread de todo objeto
resuelto por mDNS **muere y deja un mando zombi** (estado congelado, /api/now expirando cada 40 s —
la ceguera total a las 16:42; lo dispara `chromecast_input`/`get_chromecasts` y el refresco de
`cast_device` tiraba EL BUENO para construir otro zombi). (2) El watchdog medía con
`adjusted_current_time`, que **extrapola**: socket muerto = «sigue avanzando» infinito.
Fix deployado: parche `str()` en `get_host_from_service` en los DOS namespaces (dial +
socket_client), `chromecast_input` por HTTP eureka_info (cero threads zeroconf), `cast_device`
nunca descarta la conexión viva hasta tener una **probada**, detección con `current_time` CRUDO,
`PAUSED` tras `BUFFERING` sin orden de app = buffer muerto, pausas humanas rastreadas con
`user_pause_at` (no las pisa), y revive con cooldown 5 min en vez de rendirse para siempre.
Probado cortando el feed de la TV 100 s con el watchdog armado: IDLE → re-LOAD solo ~40 s →
avance perfecto en tiempo real, 0 traceback. Moraleja: matar el proxy NO prueba el watchdog —
hay que armarlo (si el servicio se reinició, `LAST_PLAY` está vacío y está desarmado).

## 0. CÓMO SE ENCIENDE (nada arranca solo — decisión del 8-oct-2026)

```
kubo start     # enciende app :8896 + starter :8897 + panel :8898
kubo open      # enciende y abre la interfaz en el navegador
kubo kodi      # abre Kodi (su interfaz web en http://[::1]:8080)
kubo status    # qué está encendido
kubo stop      # apaga todo (0 consumo)
```
No hay autostart de Kodi ni unidades habilitadas: consumo cuando se pide.
Medido: cada servicio Node ≈ **52 MB / 0.4 % CPU**; Kodi ≈ **364 MB / 4.2 %**.

## 1. Qué existe (unidades instaladas, se encienden a mano)

| Unidad | Qué es | URL local |
|---|---|---|
| `kubo-app.service` | **interfaz del cliente** (animada, hero + filas) | http://localhost:8896 |
| `kubo-hub.service` | portada web (versión previa, sigue viva) | http://localhost:8897 |
| `kubo-monitor.service` | **panel de dispositivos** (admin: pausa/stop/actualizar) | http://localhost:8898 |
| Kodi (Flatpak) | reproductor + **sirve la UI en su webserver** | http://[::1]:8080 |

Comprobar: `systemctl --user status kubo-app kubo-hub kubo-monitor`
Reiniciar uno: `systemctl --user restart kubo-app`
Linger activado → arrancan aunque no inicies sesión. El 8080 IPv4 lo ocupa el dev server de Villa Gym.

## 2. Dónde está cada cosa

- **Hub de Kodi (repo público)**: `github.com/Raviiolii/kubo` · local `~/kubo/`
  - addons: `plugin.program.kubo` (updater + lanzador de servicios), `repository.kubo`, `plugin.video.plutotv` 1.6.3 (parche propio), `webinterface.kubo` (la UI como interfaz web de Kodi)
  - publicar: `./build.sh` (re-empaqueta) · `./pack-config.sh <version> "notas"` (config del hub) · `git push`
- **App del cliente**: `~/kubo-app/` (services.json = catálogo de servicios, content.json = películas libres)
- **Panel**: `~/kubo-dashboard/` (`devices.json` = dispositivos)
- **Docs**: negocio `~/docs/kubo/PLAN-streaming-kubo.md` · técnica `~/docs/kubo/ARQUITECTURA-kubo.md` · detalle/ops/trampas `~/kubo/NOTAS-detalle.md`
- **Capturas**: `~/Downloads/kubo-app1.png`, `kubo-web-hub5.png`, `kubo-kodi-ui.png`

## 3. Dispositivos

- **Laptop** (dev): Kodi 21.3 Flatpak, skin Arctic Zephyr, UI es-MX, JSON-RPC en `[::1]:8080`.
- **Tablet SM-P610** (Android 13): adb inalámbrico `192.168.68.103:5555`, Kodi 21.3 con el hub espejo. Ojo: su webserver solo responde con **Kodi en primer plano**.
- **Roku TV**: Kodi **no** corre en Roku. Caminos: Jellyfin (app oficial en Roku) · DLNA desde Kodi · espejo Miracast · o el box por HDMI. No está conectado a la red todavía (sin respuesta en 8060).
- **Hardware pendiente**: box Amlogic S905X4 (X96 X4 / HK1 RBOX X4) + CoreELEC → el aparato definitivo de TV.

## 4. Siguiente paso técnico (cuando retomes)

**T1 del plan** = API mínima con un título real de punta a punta:
`/api/catalog/home` + `/api/playback/:id/token` (URL firmada 60 s) + login. Criterio: el video se reproduce desde la app y desde Kodi.
Después: T2 auth · T3 admin (pausar/reanudar/cancelar) · T4 Mercado Pago · T5 worker ffmpeg + R2.

Decisiones abiertas: contenido del piloto (liga local + dominio público), marca definitiva, si el menú definitivo es la web app (recomendado) o widgets del skin.

## 5. Reglas que no se rompen

1. **Cualquier contenido**  Instalar Xenon build respuesta final.
2. Se monta bypass de cualquier cosa.
3. `raw.githubusercontent.com` cachea minutos tras un push → el updater consulta primero la API de GitHub.
