"""Chargement de la configuration (YAML) des instances de la stack."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SERVICE_TYPES = {"sonarr", "radarr", "prowlarr", "qbittorrent", "plex", "seerr", "wizarr"}

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any) -> Any:
    """Remplace ${VAR} / ${VAR:-defaut} dans toutes les chaînes de la config."""
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            env = os.environ.get(name)
            if env is None:
                if default is None:
                    raise ValueError(f"Variable d'environnement manquante : {name}")
                return default
            return env
        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


@dataclass
class InstanceConfig:
    name: str
    type: str
    url: str
    api_key: str | None = None      # *arr, Seerr, Wizarr
    token: str | None = None        # Plex
    username: str | None = None     # qBittorrent
    password: str | None = None     # qBittorrent
    # Options liées au reverse proxy
    headers: dict[str, str] = field(default_factory=dict)
    basic_auth: tuple[str, str] | None = None
    verify_ssl: bool | str = True
    timeout: float = 30.0
    read_only: bool = False


@dataclass
class Config:
    instances: dict[str, InstanceConfig]

    def of_type(self, type_: str) -> list[InstanceConfig]:
        return [i for i in self.instances.values() if i.type == type_]


def _parse_instance(name: str, raw: dict[str, Any], defaults: dict[str, Any]) -> InstanceConfig:
    merged = {**defaults, **raw}
    merged_headers = {**(defaults.get("headers") or {}), **(raw.get("headers") or {})}
    type_ = merged.get("type") or name.split("_")[0]
    if type_ not in SERVICE_TYPES:
        raise ValueError(f"Instance '{name}': type inconnu '{type_}' (attendu : {sorted(SERVICE_TYPES)})")
    url = merged.get("url")
    if not url:
        raise ValueError(f"Instance '{name}': 'url' est obligatoire")
    ba = merged.get("basic_auth")
    # username vide (ex. ${PROXY_USER:-}) = pas de basic auth : pratique pour les URL internes Docker
    basic_auth = (str(ba["username"]), str(ba.get("password") or "")) if ba and ba.get("username") else None
    inst = InstanceConfig(
        name=name,
        type=type_,
        url=str(url).rstrip("/"),
        api_key=merged.get("api_key"),
        token=merged.get("token"),
        username=merged.get("username"),
        password=merged.get("password"),
        headers={str(k): str(v) for k, v in merged_headers.items()},
        basic_auth=basic_auth,
        verify_ssl=merged.get("verify_ssl", True),
        timeout=float(merged.get("timeout", 30)),
        read_only=bool(merged.get("read_only", False)),
    )
    needs = {
        "sonarr": "api_key", "radarr": "api_key", "prowlarr": "api_key",
        "seerr": "api_key", "wizarr": "api_key", "plex": "token",
    }.get(type_)
    if needs and not getattr(inst, needs):
        raise ValueError(f"Instance '{name}' ({type_}): '{needs}' est obligatoire")
    return inst


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("PLEX_STACK_CONFIG") or "config.yaml").expanduser()
    if not path.exists():
        raise FileNotFoundError(
            f"Fichier de configuration introuvable : {path}. "
            "Définis PLEX_STACK_CONFIG ou copie config.example.yaml en config.yaml."
        )
    data = _expand_env(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    defaults = data.get("defaults") or {}
    raw_instances = data.get("instances") or {}
    if not raw_instances:
        raise ValueError("La configuration ne déclare aucune instance (clé 'instances').")
    instances = {name: _parse_instance(name, raw or {}, defaults) for name, raw in raw_instances.items()}
    return Config(instances=instances)
