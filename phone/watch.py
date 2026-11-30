"""Historial y progreso de reproducción de Kubo.

Es deliberadamente independiente del Chromecast: así se puede probar sin tocar la tele.
Cada capítulo tiene su propio progreso; "Seguir viendo" muestra lo último de cada serie.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any


def _clean(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def content_key(item: dict, episode: bool = True) -> str:
    kind = "show" if str(item.get("kind") or "").lower() == "show" else "movie"
    identity = _clean(item.get("imdb")) or "title-" + (_clean(item.get("en") or item.get("title")) or "kubo")
    key = f"{kind}:{identity}"
    if kind == "show" and episode:
        key += f":s{max(1, int(item.get('season') or 1))}e{max(1, int(item.get('episode') or 1))}"
    return key


def resume_seconds(item: dict | None) -> int:
    """Unos segundos atrás ayudan a retomar el hilo; nunca reanuda algo terminado."""
    if not item or item.get("completed") or item.get("dismissed"):
        return 0
    return max(0, int(float(item.get("position") or 0)) - 8)


class WatchStore:
    FIELDS = (
        "imdb", "en", "title", "kind", "poster", "year", "season", "episode",
        "ep_title", "audio", "subs", "playing_audio",
    )

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def _read(self) -> list[dict]:
        try:
            raw = json.loads(self.path.read_text())
            items = raw.get("items", []) if isinstance(raw, dict) else []
            return [x for x in items if isinstance(x, dict) and x.get("id")]
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "items": items[:500]}, ensure_ascii=False, indent=1))
        tmp.replace(self.path)

    def get(self, watch_id: str) -> dict | None:
        with self.lock:
            return next((dict(x) for x in self._read() if x.get("id") == watch_id), None)

    def begin(self, item: dict, position: float = 0) -> dict:
        """Registra un PLAY exitoso. Un inicio explícito desde cero sí reinicia el avance."""
        watch_id = content_key(item)
        now = int(time.time())
        with self.lock:
            items = self._read()
            old = next((x for x in items if x.get("id") == watch_id), {})
            entry = {k: item.get(k) for k in self.FIELDS if item.get(k) not in (None, "")}
            entry.update(old)
            entry.update({k: item.get(k) for k in self.FIELDS if item.get(k) not in (None, "")})
            watched = bool(old.get("watched"))
            entry.update({
                "id": watch_id,
                "series_id": content_key(item, episode=False),
                "position": max(0, float(position or 0)),
                "duration": float(old.get("duration") or 0),
                "completed": watched,
                "watched": watched,
                "dismissed": False,
                "updated_at": now,
                "started_at": int(old.get("started_at") or now),
            })
            items = [x for x in items if x.get("id") != watch_id]
            items.insert(0, entry)
            self._write(items)
            return dict(entry)

    def progress(
        self, watch_id: str, position: float, duration: float = 0,
        state: str = "PLAYING", audio: str = "", subs: str = "",
    ) -> dict | None:
        position = max(0, float(position or 0))
        duration = max(0, float(duration or 0))
        state = str(state or "").upper()
        with self.lock:
            items = self._read()
            entry = next((x for x in items if x.get("id") == watch_id), None)
            if entry is None:
                return None
            if state == "FINISHED":
                completed = True
                watched = bool(entry.get("watched"))
                position = duration or max(position, float(entry.get("position") or 0))
            else:
                watched = bool(entry.get("watched"))
                completed = watched or bool(duration and position / duration >= 0.96)
            entry.update({
                "position": min(position, duration) if duration else position,
                "duration": duration or float(entry.get("duration") or 0),
                "completed": completed,
                "watched": watched,
                "state": state,
                "updated_at": int(time.time()),
            })
            if audio:
                entry["audio"] = audio
            if subs:
                entry["subs"] = subs
            self._write(items)
            return dict(entry)

    def mark(self, watch_id: str, watched: bool) -> dict | None:
        with self.lock:
            items = self._read()
            entry = next((x for x in items if x.get("id") == watch_id), None)
            if entry is None:
                return None
            duration = float(entry.get("duration") or 0)
            position = float(entry.get("position") or 0)
            if watched:
                entry["position"] = duration or position
                entry["completed"] = True
            else:
                if entry.get("completed") or (duration and position / duration >= 0.96):
                    entry["position"] = 0
                entry["completed"] = False
            entry.update({
                "watched": bool(watched),
                "dismissed": False,
                "state": "FINISHED" if watched else entry.get("state"),
                "updated_at": int(time.time()),
            })
            self._write(items)
            return dict(entry)

    def dismiss(self, watch_id: str) -> bool:
        with self.lock:
            items = self._read()
            entry = next((x for x in items if x.get("id") == watch_id), None)
            if entry is None:
                return False
            entry["dismissed"] = True
            self._write(items)
            return True

    def clear(self) -> None:
        with self.lock:
            self._write([])

    @staticmethod
    def decorate(item: dict) -> dict:
        out = dict(item)
        position = float(out.get("position") or 0)
        duration = float(out.get("duration") or 0)
        out["percent"] = min(100, round(position / duration * 100)) if duration else 0
        out["remaining"] = max(0, round(duration - position)) if duration else 0
        out["resume_at"] = resume_seconds(out)
        out["watched"] = bool(out.get("watched") or out.get("completed"))
        return out

    def lists(self) -> dict:
        with self.lock:
            history = [self.decorate(x) for x in self._read()]
        history.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
        continuing_by_series: dict[str, dict] = {}
        for item in history:
            series_id = item.get("series_id") or item["id"]
            if series_id in continuing_by_series:
                continue
            if not item.get("completed") and not item.get("dismissed") and float(item.get("position") or 0) >= 15:
                continuing_by_series[series_id] = item
        continuing = sorted(
            continuing_by_series.values(),
            key=lambda x: int(x.get("updated_at") or 0),
            reverse=True,
        )
        return {"continue": continuing[:20], "history": history[:100]}
