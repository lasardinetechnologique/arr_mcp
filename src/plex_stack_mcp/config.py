"""Loading of the stack instances' configuration (YAML)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SERVICE_TYPES = {"sonarr", "radarr", "prowlarr", "qbittorrent", "plex", "seerr", "wizarr",
                 "tautulli", "scrutiny", "docker"}

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any) -> Any:
    """Replace ${VAR} / ${VAR:-default} in all config strings."""
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            env = os.environ.get(name)
            if env is None:
                if default is None:
                    raise ValueError(f"Missing environment variable: {name}")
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
    token: str | None = None        # Plex; without it, sign in with the plex_login tool
    username: str | None = None     # qBittorrent
    password: str | None = None     # qBittorrent
    project: str | None = None      # Docker: the only Compose project the tools can see
    # Reverse proxy options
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
    # type inferred from the name's prefix: sonarr_anime / sonarr-anime -> sonarr
    type_ = merged.get("type") or re.split(r"[_-]", name)[0].lower()
    if type_ not in SERVICE_TYPES:
        raise ValueError(f"Instance '{name}': unknown type '{type_}', set its type "
                         f"(one of: {', '.join(sorted(SERVICE_TYPES))})")
    url = merged.get("url")
    if not url:
        raise ValueError(f"Instance '{name}': 'url' is required")
    ba = merged.get("basic_auth")
    # empty username (e.g. ${PROXY_USER:-}) = no basic auth: handy for internal Docker URLs
    basic_auth = (str(ba["username"]), str(ba.get("password") or "")) if ba and ba.get("username") else None
    inst = InstanceConfig(
        name=name,
        type=type_,
        url=str(url).rstrip("/"),
        api_key=merged.get("api_key"),
        token=merged.get("token"),
        username=merged.get("username"),
        password=merged.get("password"),
        project=merged.get("project"),
        headers={str(k): str(v) for k, v in merged_headers.items()},
        basic_auth=basic_auth,
        verify_ssl=merged.get("verify_ssl", True),
        timeout=float(merged.get("timeout", 30)),
        read_only=bool(merged.get("read_only", False)),
    )
    needs = {
        "sonarr": "api_key", "radarr": "api_key", "prowlarr": "api_key",
        "seerr": "api_key", "wizarr": "api_key",
        "tautulli": "api_key", "docker": "project",
    }.get(type_)
    if needs and not getattr(inst, needs):
        raise ValueError(f"Instance '{name}' ({type_}): '{needs}' is required")
    return inst


INSTANCES_ENV = "PLEX_STACK_INSTANCES"
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def env_prefix(name: str) -> str:
    """Environment variable prefix of an instance: sonarr-anime -> SONARR_ANIME."""
    return re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _env(var: str) -> str | None:
    """Value of VAR, or the content of the file named by VAR_FILE (Docker secrets). Empty = unset."""
    value = os.environ.get(var)
    if not value and os.environ.get(f"{var}_FILE"):
        value = Path(os.environ[f"{var}_FILE"]).read_text(encoding="utf-8").strip()
    return value or None


def _env_bool(var: str) -> bool | None:
    value = _env(var)
    if value is None:
        return None
    if value.lower() in _TRUE | _FALSE:
        return value.lower() in _TRUE
    raise ValueError(f"{var}: expected true or false, got '{value}'")


def _config_from_env(spec: str) -> Config:
    """Build the configuration from environment variables only.

    PLEX_STACK_INSTANCES lists the instance names, comma-separated, each optionally followed by
    `:type` (e.g. `sonarr,sonarr_anime,films:radarr`). For each name, with PREFIX = env_prefix(name):
    PREFIX_URL, PREFIX_TYPE, PREFIX_API_KEY, PREFIX_TOKEN, PREFIX_USERNAME, PREFIX_PASSWORD,
    PREFIX_READ_ONLY, PREFIX_VERIFY_SSL, PREFIX_TIMEOUT, PREFIX_BASIC_AUTH_USER, PREFIX_BASIC_AUTH_PASSWORD.
    PROXY_USER / PROXY_PASSWORD set the default basic auth for every instance.
    """
    defaults: dict[str, Any] = {}
    if _env("PROXY_USER"):
        defaults["basic_auth"] = {"username": _env("PROXY_USER"), "password": _env("PROXY_PASSWORD") or ""}
    # validate the whole list first, so naming mistakes are reported before missing variables
    entries: list[tuple[str, str]] = []
    prefixes: dict[str, str] = {}
    for entry in (e.strip() for e in spec.split(",")):
        if not entry:
            continue
        name, _, inline_type = (part.strip() for part in entry.partition(":"))
        if not _NAME_RE.match(name):
            raise ValueError(f"{INSTANCES_ENV}: invalid instance name '{name}' "
                             "(letters, digits, '_' and '-', starting with a letter)")
        if name in (n for n, _ in entries):
            raise ValueError(f"{INSTANCES_ENV}: instance '{name}' is listed twice")
        p = env_prefix(name)
        if p in prefixes:
            raise ValueError(f"{INSTANCES_ENV}: '{name}' and '{prefixes[p]}' share the variable prefix {p}_")
        prefixes[p] = name
        entries.append((name, inline_type))
    instances: dict[str, InstanceConfig] = {}
    for name, inline_type in entries:
        p = env_prefix(name)
        raw: dict[str, Any] = {
            "type": inline_type or _env(f"{p}_TYPE"),
            "url": _env(f"{p}_URL"),
            "api_key": _env(f"{p}_API_KEY"),
            "token": _env(f"{p}_TOKEN"),
            "username": _env(f"{p}_USERNAME"),
            "password": _env(f"{p}_PASSWORD"),
            "project": _env(f"{p}_PROJECT"),
        }
        if not raw["url"]:
            raise ValueError(f"Instance '{name}': set {p}_URL")
        if (ro := _env_bool(f"{p}_READ_ONLY")) is not None:
            raw["read_only"] = ro
        if (vs := _env(f"{p}_VERIFY_SSL")) is not None:
            raw["verify_ssl"] = vs.lower() in _TRUE if vs.lower() in _TRUE | _FALSE else vs  # bool or CA path
        if (to := _env(f"{p}_TIMEOUT")) is not None:
            raw["timeout"] = to
        if _env(f"{p}_BASIC_AUTH_USER"):
            raw["basic_auth"] = {"username": _env(f"{p}_BASIC_AUTH_USER"),
                                 "password": _env(f"{p}_BASIC_AUTH_PASSWORD") or ""}
        elif _env_bool(f"{p}_BASIC_AUTH") is False:
            raw["basic_auth"] = None  # opt out of the PROXY_USER default (e.g. internal URL)
        try:
            instances[name] = _parse_instance(name, {k: v for k, v in raw.items() if v is not None or k == "basic_auth"},
                                              defaults)
        except ValueError as e:
            # point at the variable to set rather than the YAML key
            msg = str(e)
            for key in ("api_key", "project"):
                msg = msg.replace(f"'{key}' is required", f"set {p}_{key.upper()}")
            msg = msg.replace("set its type", f"set {p}_TYPE or write '{name}:<type>' in {INSTANCES_ENV}")
            raise ValueError(msg) from None
    if not instances:
        raise ValueError(f"{INSTANCES_ENV} is set but lists no instance.")
    return Config(instances=instances)


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Explicit `path` -> that YAML file. Otherwise PLEX_STACK_INSTANCES -> environment variables only.
    Otherwise $PLEX_STACK_CONFIG, or ./config.yaml."""
    if path is None and (spec := os.environ.get(INSTANCES_ENV)):
        return _config_from_env(spec)
    path = Path(path or os.environ.get("PLEX_STACK_CONFIG") or "config.yaml").expanduser()
    if not path.exists():
        raise FileNotFoundError(
            f"Configuration file not found: {path}. Copy config.example.yaml to config.yaml "
            f"(or set PLEX_STACK_CONFIG), or declare the instances with {INSTANCES_ENV}."
        )
    data = _expand_env(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    defaults = data.get("defaults") or {}
    raw_instances = data.get("instances") or {}
    if not raw_instances:
        raise ValueError("The configuration declares no instances ('instances' key).")
    instances = {name: _parse_instance(name, raw or {}, defaults) for name, raw in raw_instances.items()}
    return Config(instances=instances)
