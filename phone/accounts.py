"""Perfiles locales de Kubo, con historial y sesiones independientes."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

COLORS = ("#7a63ff", "#168aad", "#c05a3d", "#347a52", "#a34f85", "#8a6a28")
SESSION_SECONDS = 30 * 86400


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ProfileStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "profiles.json"
        self.directory = self.root / "profiles"
        self.lock = threading.RLock()
        self._ensure()

    def _read(self) -> dict:
        try:
            data = json_load(self.path)
        except (OSError, ValueError, TypeError):
            data = {}
        data.setdefault("version", 2)
        data.setdefault("secret", secrets.token_hex(32))
        data.setdefault("profiles", [])
        data.setdefault("sessions", {})
        return data

    def _write(self, data: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        import json

        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(self.path)

    def _ensure(self) -> None:
        with self.lock:
            if self.path.exists():
                data = self._read()
                if not data["profiles"]:
                    data["profiles"] = [self._new_profile("Principal", "")]
                    self._write(data)
                    return
                changed = False
                for index, profile in enumerate(data["profiles"]):
                    profile.pop("pin", None)
                    if "controller" not in profile:
                        profile["controller"] = index == 0
                        changed = True
                    profile.setdefault("pin_hash", "")
                    profile.setdefault("pin_salt", "")
                if changed:
                    self._write(data)
                return
            profile = self._new_profile("Principal", "")
            target = self.directory / profile["id"]
            target.mkdir(parents=True, exist_ok=True)
            for name in ("state.json", "watch.json"):
                source = self.root / name
                if source.is_file() and not (target / name).exists():
                    shutil.copy2(source, target / name)
            self._write({
                "version": 2,
                "secret": secrets.token_hex(32),
                "profiles": [profile],
                "sessions": {},
            })

    @staticmethod
    def _new_profile(name: str, color: str = "") -> dict:
        return {
            "id": "p-" + secrets.token_hex(6),
            "name": name,
            "color": color or COLORS[0],
            "created_at": int(time.time()),
            "controller": False,
            "pin_hash": "",
            "pin_salt": "",
        }

    @staticmethod
    def public(profile: dict | None) -> dict | None:
        if not profile:
            return None
        return {
            "id": profile["id"],
            "name": profile.get("name") or "Perfil",
            "color": profile.get("color") or COLORS[0],
            "created_at": int(profile.get("created_at") or 0),
            "controller": bool(profile.get("controller")),
        }

    def can_control(self, profile_id: str) -> bool:
        with self.lock:
            profile = self.get(profile_id)
            return bool(profile and profile.get("controller"))

    def has_pin(self, profile_id: str) -> bool:
        with self.lock:
            profile = self.get(profile_id)
            return bool(profile and profile.get("pin_hash"))

    def verify_pin(self, profile_id: str, pin: str) -> bool:
        with self.lock:
            profile = self.get(profile_id)
            if not profile or not profile.get("pin_hash") or not pin:
                return False
            salt = profile.get("pin_salt") or ""
            digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 120_000).hex()
            return hmac.compare_digest(digest, profile["pin_hash"])

    def set_pin(self, profile_id: str, pin: str) -> bool:
        pin = " ".join(str(pin or "").split())
        if len(pin) < 4 or len(pin) > 16:
            return False
        with self.lock:
            data = self._read()
            profile = next((p for p in data["profiles"] if p.get("id") == profile_id), None)
            if not profile or not profile.get("controller"):
                return False
            salt = secrets.token_hex(16)
            profile["pin_salt"] = salt
            profile["pin_hash"] = hashlib.pbkdf2_hmac(
                "sha256", pin.encode(), salt.encode(), 120_000).hex()
            self._write(data)
            return True

    def revoke_sessions(self) -> None:
        with self.lock:
            data = self._read()
            data["sessions"] = {}
            data["secret"] = secrets.token_hex(32)
            self._write(data)

    def secret(self) -> str:
        with self.lock:
            return self._read()["secret"]

    def default_id(self) -> str:
        with self.lock:
            return self._read()["profiles"][0]["id"]

    def get(self, profile_id: str) -> dict | None:
        with self.lock:
            data = self._read()
            return next((p for p in data["profiles"] if p.get("id") == profile_id), None)

    def list(self) -> list[dict]:
        with self.lock:
            return [self.public(p) for p in self._read()["profiles"]]

    def state_path(self, profile_id: str, name: str) -> Path:
        if name not in ("state.json", "watch.json", "last_play.json"):
            raise ValueError("unknown profile state")
        return self.directory / profile_id / name

    def _issue(self, data: dict, profile_id: str) -> str:
        now = time.time()
        data["sessions"] = {
            key: value for key, value in data["sessions"].items()
            if float(value.get("expires_at") or 0) > now
        }
        token = secrets.token_urlsafe(32)
        data["sessions"][_digest(token)] = {
            "profile_id": profile_id,
            "expires_at": now + SESSION_SECONDS,
        }
        if len(data["sessions"]) > 100:
            oldest = sorted(data["sessions"], key=lambda k: data["sessions"][k]["expires_at"])
            for key in oldest[:-100]:
                data["sessions"].pop(key, None)
        return token

    def renew(self, profile_id: str) -> str | None:
        with self.lock:
            data = self._read()
            if not any(p.get("id") == profile_id for p in data["profiles"]):
                return None
            token = self._issue(data, profile_id)
            self._write(data)
            return token

    def current(self, token: str) -> dict | None:
        if not token:
            return None
        with self.lock:
            data = self._read()
            session = data["sessions"].get(_digest(token))
            if not session or float(session.get("expires_at") or 0) <= time.time():
                if session:
                    data["sessions"].pop(_digest(token), None)
                    self._write(data)
                return None
            profile = next((p for p in data["profiles"] if p["id"] == session["profile_id"]), None)
            return self.public(profile)

    def login(self, profile_id: str) -> tuple[str | None, dict]:
        with self.lock:
            data = self._read()
            profile = next((p for p in data["profiles"] if p.get("id") == profile_id), None)
            if not profile:
                return None, {"ok": False, "error": "Ese perfil ya no existe"}
            token = self._issue(data, profile_id)
            self._write(data)
            return token, {"ok": True, "profile": self.public(profile)}

    def create(self, name: str, color: str = "") -> tuple[dict | None, dict]:
        name = " ".join(str(name or "").split())[:24]
        if not name:
            return None, {"ok": False, "error": "Ponle un nombre al perfil"}
        with self.lock:
            data = self._read()
            if len(data["profiles"]) >= 8:
                return None, {"ok": False, "error": "Kubo permite hasta 8 perfiles"}
            profile = self._new_profile(name, color)
            data["profiles"].append(profile)
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / profile["id"]).mkdir(exist_ok=True)
            self._write(data)
            return self.public(profile), {"ok": True, "profile": self.public(profile)}

    def update(self, profile_id: str, name: str = "", color: str = "") -> tuple[dict | None, dict]:
        name = " ".join(str(name or "").split())[:24]
        with self.lock:
            data = self._read()
            profile = next((p for p in data["profiles"] if p.get("id") == profile_id), None)
            if not profile:
                return None, {"ok": False, "error": "Ese perfil ya no existe"}
            if name:
                profile["name"] = name
            if color in COLORS:
                profile["color"] = color
            data["sessions"] = {
                key: value for key, value in data["sessions"].items()
                if value.get("profile_id") != profile_id
            }
            self._write(data)
            return self.public(profile), {"ok": True, "profile": self.public(profile)}

    def logout(self, token: str) -> None:
        if not token:
            return
        with self.lock:
            data = self._read()
            data["sessions"].pop(_digest(token), None)
            self._write(data)


def json_load(path: Path) -> Any:
    import json

    return json.loads(path.read_text())
