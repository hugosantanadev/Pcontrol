"""Configuração persistente (config.json): senha, sessões, favoritos."""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger("pcontrol")

SESSION_DAYS = 90
PBKDF2_ITERATIONS = 200_000

DEFAULTS = {
    "port": 8765,
    "discovery_port": 8766,
    # Aceita conexões da rede local (Wi-Fi de casa) além do Tailscale.
    "allow_lan": True,
    # Nomes extras (além de IPs, nome do PC e *.ts.net) pelos quais o PControl pode ser aberto.
    "allowed_hosts": [],
    # Impede o PC de entrar em suspensão enquanto o servidor estiver rodando.
    "keep_awake": True,
    "password": None,
    "sessions": {},
    "favorites": [],
}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ConfigError(Exception):
    pass


def _read(path: Path) -> dict:
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("não é um objeto JSON")
    return data


class Config:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.backup = self.path.with_name(self.path.name + ".bak")
        self._lock = threading.Lock()
        self.data = json.loads(json.dumps(DEFAULTS))
        self.data.update(self._load())
        if not isinstance(self.data.get("sessions"), dict):
            self.data["sessions"] = {}
        self._prune_sessions()

    def _load(self) -> dict:
        """Lê o config.json; se ele estiver estragado (o PC desligou no meio de uma gravação),
        usa a cópia da gravação anterior em vez de perder a senha e os favoritos."""
        error = None
        if self.path.exists():
            try:
                return _read(self.path)
            except (OSError, ValueError) as exc:
                error = exc
        if self.backup.exists():
            try:
                data = _read(self.backup)
            except (OSError, ValueError):
                pass
            else:
                if error is not None:
                    log.warning("%s estava estragado (%s); usando a cópia %s", self.path.name, error, self.backup.name)
                    try:
                        os.replace(self.path, self.path.with_name(self.path.name + ".estragado"))
                    except OSError:
                        pass
                return data
        if error is not None:
            raise ConfigError(
                f"{self.path} está estragado ({error}) e não há cópia boa. "
                f"Apague ou conserte o arquivo e defina a senha de novo (configurar.bat)."
            )
        return {}

    def _prune_sessions(self):
        now = time.time()
        sessions = self.data["sessions"]
        expired = [k for k, s in sessions.items()
                   if not isinstance(s, dict) or now - s.get("created", 0) > SESSION_DAYS * 86400]
        if expired:
            for key in expired:
                del sessions[key]
            self.save()

    def save(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self.data, indent=2, ensure_ascii=False))
                fh.flush()
                # O app pode desligar o PC logo depois de gravar: sem fsync o arquivo pode ficar vazio.
                os.fsync(fh.fileno())
            if self.path.exists():
                # A versão anterior vira a cópia de segurança. Se faltar luz entre as duas trocas,
                # o _load() acha a cópia.
                os.replace(self.path, self.backup)
            os.replace(tmp, self.path)

    def get(self, key):
        return self.data.get(key, DEFAULTS.get(key))

    def set(self, key, value):
        self.data[key] = value
        self.save()

    # --- senha -----------------------------------------------------------

    @property
    def has_password(self) -> bool:
        return bool(self.data.get("password"))

    def set_password(self, password: str):
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
        self.data["password"] = {"salt": salt.hex(), "hash": digest.hex(), "iter": PBKDF2_ITERATIONS}
        # Trocar a senha desconecta todos os aparelhos.
        self.data["sessions"] = {}
        self.save()

    def check_password(self, password: str) -> bool:
        stored = self.data.get("password")
        if not stored:
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(stored["salt"]), stored["iter"]
        )
        return hmac.compare_digest(digest.hex(), stored["hash"])

    # --- sessões ---------------------------------------------------------

    def new_session(self, agent: str) -> str:
        token = secrets.token_urlsafe(32)
        self.data["sessions"][_token_hash(token)] = {"created": time.time(), "agent": agent[:160]}
        self.save()
        return token

    def check_session(self, token: str | None) -> bool:
        if not token:
            return False
        key = _token_hash(token)
        session = self.data["sessions"].get(key)
        if not session:
            return False
        if time.time() - session["created"] > SESSION_DAYS * 86400:
            del self.data["sessions"][key]
            self.save()
            return False
        return True

    def drop_session(self, token: str | None):
        if token and self.data["sessions"].pop(_token_hash(token), None):
            self.save()
