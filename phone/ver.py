#!/usr/bin/env python3
"""ver - "kubo ver interestelar": busca, resuelve y lo manda a la tele.

Atajo de escritorio para la misma cadena que usa el botón ▶ de la app:
JustWatch (título, imdb) -> lookmovie (slug, hash) -> movie-access (m3u8) ->
castlink (proxy + Chromecast + subtítulos en español si hay).

    python3 ver.py "interestelar"
    python3 ver.py "breaking bad" 1 2        (serie, T1E2)
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import guide  # noqa: E402
import lm  # noqa: E402

CASTLINK = str(Path.home() / "agent-workspace/bin/castlink.py")


def main(argv: list[str]) -> int:
    words = [a for a in argv if not a.isdigit()]
    nums = [int(a) for a in argv if a.isdigit()]
    q = " ".join(words).strip()
    if not q:
        print('uso: kubo ver "título" [temporada episodio]')
        return 2
    hits = guide.search(q, 5)
    if not hits:
        print("no encontré ese título")
        return 1
    for h in hits[:3]:
        print(f"  {h['title']} ({h.get('year')}) {h['type']}")
    best = hits[0]
    kind = "show" if best["type"] == "SHOW" else "movie"
    season, episode = (nums + [1, 1])[:2] if kind == "show" else (1, 1)
    label = f"{best['title']}" + (f" T{season}E{episode}" if kind == "show" else "")
    print(f"-> {label} …", flush=True)
    try:
        res = lm.play(best.get("imdb") or "", best.get("en") or best["title"], kind, season, episode)
    except Exception as exc:  # noqa: BLE001
        print(f"no está en la videoteca: {exc}")
        return 1
    cmd = [sys.executable, CASTLINK, res["url"], "--referer", res["referer"], "--title", label]
    es = next((s["url"] for s in res["subs"] if s["es"]), "")
    if es:
        cmd += ["--subtitles", es, "--subtitles-lang", "es-MX"]
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
