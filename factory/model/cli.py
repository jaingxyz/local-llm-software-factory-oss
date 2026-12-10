"""CLI for model endpoint registry (plan v3 step S1).

Commands:
    python -m factory.model.cli env
    python -m factory.model.cli json
    python -m factory.model.cli check-hermes <hermes config.yaml>
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import urllib.parse
import yaml

from factory.model.registry import Endpoint, resolve


def normalize_url(url: str | None) -> str:
    if not url:
        return ""
    url = url.strip().rstrip("/")
    p = urllib.parse.urlparse(url)
    hostname = p.hostname or ""
    if hostname in ("localhost", "127.0.0.1"):
        port = f":{p.port}" if p.port else ""
        netloc = f"127.0.0.1{port}"
    else:
        netloc = p.netloc
    return urllib.parse.urlunparse((p.scheme, netloc, p.path.rstrip("/"), p.params, p.query, p.fragment))


_ENV_IDENT_CHARS = {
    ord(c): c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
}


def _clean_env_identifier(raw: str) -> str:
    return "".join(_ENV_IDENT_CHARS[ord(c)] for c in raw if ord(c) in _ENV_IDENT_CHARS)


def env_vars(ep: Endpoint) -> dict[str, str]:
    """Environment variables exported by ``env`` for endpoint *ep* (ordered)."""
    env = {
        "MODEL_ENDPOINT_NAME": ep.name,
        "MODEL_BASE_URL": ep.base_url,
        "MODEL_NAME": ep.model,
    }
    # To prevent broken state if eval'd when flag is off, emit MODEL_ENDPOINT only when resolved to a registry entry
    if ep.name != "DIRECT":
        env["MODEL_ENDPOINT"] = ep.name
    if ep.api_key_env:
        clean_ident = _clean_env_identifier(ep.api_key_env)
        if clean_ident:
            env["MODEL_API_KEY_ENV"] = clean_ident
    env["MODEL_LOCAL"] = "true" if ep.local else "false"
    env["MODEL_CONTEXT_LIMIT"] = str(ep.context_limit)
    return env


def cmd_env(args: list[str]) -> int:
    try:
        ep = resolve()
    except Exception as e:
        sys.stderr.write(f"Error resolving model endpoint: {e}\n")
        return 2

    export_prefix = "export " if "--export" in args else ""
    print("\n".join(f"{export_prefix}{k}={v}" for k, v in env_vars(ep).items()))
    return 0


def cmd_json(args: list[str]) -> int:
    try:
        ep = resolve()
    except Exception as e:
        sys.stderr.write(f"Error resolving model endpoint: {e}\n")
        return 2
    print(json.dumps(dataclasses.asdict(ep), indent=2))
    return 0


def cmd_check_hermes(args: list[str]) -> int:
    if not args:
        sys.stderr.write("Error: check-hermes requires path to Hermes config.yaml\n")
        return 2

    config_path = args[0]
    if not os.path.exists(config_path):
        sys.stderr.write(f"Error: Hermes config not found: {config_path}\n")
        return 2

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as e:
        sys.stderr.write(f"Error reading Hermes config: {e}\n")
        return 2

    if not isinstance(data, dict):
        sys.stderr.write("Error: invalid Hermes config format\n")
        return 2

    model_section = data.get("model")
    if not isinstance(model_section, dict):
        sys.stderr.write("Error: Hermes config missing or invalid 'model' section\n")
        return 2

    hermes_base_url = model_section.get("base_url")
    if not hermes_base_url:
        sys.stderr.write("Error: Hermes config missing model.base_url\n")
        return 2

    try:
        ep = resolve()
    except Exception as e:
        sys.stderr.write(f"Error resolving model endpoint: {e}\n")
        return 2

    norm_hermes = normalize_url(hermes_base_url)
    norm_ep = normalize_url(ep.base_url)

    if norm_hermes != norm_ep:
        sys.stderr.write(
            f"DRIFT: Hermes model.base_url ({hermes_base_url!r} -> {norm_hermes}) "
            f"differs from resolved endpoint ({ep.base_url!r} -> {norm_ep})\n"
        )
        return 2

    print(f"OK: Hermes model.base_url matches resolved endpoint ({ep.name} -> {ep.base_url})")
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        sys.stderr.write("Usage: python -m factory.model.cli env|json|check-hermes <hermes config.yaml>\n")
        return 1

    subcmd = argv[0]
    subargs = argv[1:]

    if subcmd == "env":
        return cmd_env(subargs)
    elif subcmd == "json":
        return cmd_json(subargs)
    elif subcmd == "check-hermes":
        return cmd_check_hermes(subargs)
    else:
        sys.stderr.write(f"Unknown subcommand: {subcmd!r}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
