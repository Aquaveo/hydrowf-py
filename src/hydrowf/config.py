"""Which hydrowf instance to talk to: its OGC API, its registry, the runner behind them, and where its users log
in (the OIDC issuer, and the client id to log in as).

Each value comes from, in order: the argument, the environment (HYDROWF_OGC_URL, HYDROWF_REGISTRY_URL,
HYDROWF_RUNNER, HYDROWF_ISSUER, HYDROWF_CLIENT_ID), then a profile in the config file:

    # ~/.config/hydrowf/config.toml (or $XDG_CONFIG_HOME/hydrowf/, or the file HYDROWF_CONFIG names)
    [profiles.default]
    ogc_url = "https://example.org/ogc"
    registry_url = "https://example.org/registry"
    issuer = "https://example.org/realms/hydrowf"
    client_id = "hydrowf-py"

The profile is the one named by the argument, else HYDROWF_PROFILE, else "default". An OGC API instance runs
one runner, so a deployment with two (argo, hpc) is two profiles. The instance says which runner it runs (its
landing page), so `runner = "argo"` (or "hpc") is only needed for an older hydrowf-ogc that doesn't.
"""
from __future__ import annotations

import os
import tomllib
import typing
from dataclasses import dataclass
from pathlib import Path

from hydrowf_core.models.entries import Tool

RUNNERS: tuple[str, ...] = typing.get_args(typing.get_args(Tool.model_fields["runs_on"].annotation)[0])
FIELDS = ("ogc_url", "registry_url", "runner", "issuer", "client_id")
URLS = ("ogc_url", "registry_url", "issuer")


class ConfigError(ValueError):
    """The instance can't be worked out: a value is missing or wrong, or the config file is."""


@dataclass(frozen=True)
class Instance:
    ogc_url: str
    registry_url: str | None = None          # publishing, and running pipelines (their tools' runs_on)
    runner: str | None = None                # the OGC API says (OgcRunner.from_instance); an older one: name it
    issuer: str | None = None                # the OIDC issuer its tokens come from
    client_id: str | None = None             # the client to log in as


def config_path(env: typing.Mapping[str, str] = os.environ) -> Path:
    if env.get("HYDROWF_CONFIG"):
        return Path(env["HYDROWF_CONFIG"])
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "hydrowf" / "config.toml"


def instance(profile: str | None = None, *, ogc_url: str | None = None, registry_url: str | None = None,
             runner: str | None = None, issuer: str | None = None, client_id: str | None = None,
             path: Path | str | None = None,
             env: typing.Mapping[str, str] = os.environ) -> Instance:
    """The instance from the arguments, the environment and the profile, in that order, field by field."""
    path = Path(path) if path else config_path(env)
    named = profile or env.get("HYDROWF_PROFILE")
    saved = read_profile(path, named or "default", required=bool(named))
    given = {"ogc_url": ogc_url, "registry_url": registry_url, "runner": runner, "issuer": issuer,
             "client_id": client_id}
    values = {k: given[k] or env.get(f"HYDROWF_{k.upper()}") or saved.get(k) for k in FIELDS}
    if not values["ogc_url"]:
        raise ConfigError(f"no OGC API URL: pass ogc_url, set HYDROWF_OGC_URL, or add ogc_url to a profile in {path}")
    for key in URLS:
        if values[key] and not values[key].startswith(("https://", "http://")):
            raise ConfigError(f"{key} {values[key]!r} is not an http(s) URL")
    if values["runner"] and values["runner"] not in RUNNERS:
        raise ConfigError(f"runner {values['runner']!r} is not one of {', '.join(RUNNERS)}")
    urls = {key: values[key].rstrip("/") if values[key] else None for key in URLS}
    return Instance(**urls, runner=values["runner"] or None, client_id=values["client_id"] or None)


def read_profile(path: Path, name: str, required: bool) -> dict:
    """One profile's values; {} when the file or the "default" profile isn't there and none was asked for."""
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        if required:
            raise ConfigError(f"profile {name!r}: there is no config file {path}") from None
        return {}
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as err:
        raise ConfigError(f"{path} can't be read: {err}") from None
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ConfigError(f"{path}: profiles is not a table")
    if name not in profiles:
        if required:
            raise ConfigError(f"no profile {name!r} in {path} (it has: {', '.join(profiles) or 'none'})")
        return {}
    values = profiles[name]
    if not isinstance(values, dict):
        raise ConfigError(f"{path}: profiles.{name} is not a table")
    unknown = set(values) - set(FIELDS)
    if unknown:
        raise ConfigError(f"{path}: profiles.{name} has unknown keys {', '.join(sorted(unknown))} "
                          f"(known: {', '.join(FIELDS)})")
    wrong = [k for k, v in values.items() if not isinstance(v, str)]
    if wrong:
        raise ConfigError(f"{path}: profiles.{name}: {', '.join(wrong)} must be text")
    return values
