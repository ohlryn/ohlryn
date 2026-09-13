"""Run the private-by-default observation server."""

from __future__ import annotations

import argparse
import ipaddress
import os
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from ohlryn.server.app import create_app
from ohlryn.server.auth import validate_access_token


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve one isolated live bot runtime")
    parser.add_argument(
        "--runtime",
        action="append",
        required=True,
        metavar="ID=PATH",
        help="register this bot runtime directory under its public id",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--control-directory",
        type=Path,
        help="opt in to Basic operator commands using this separate inbox directory",
    )
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument(
        "--auth-token-env",
        metavar="NAME",
        help="read the monitor access token from this environment variable",
    )
    parser.add_argument(
        "--auth-username-env",
        metavar="NAME",
        help="Basic username environment variable (requires --auth-password-env)",
    )
    parser.add_argument(
        "--auth-password-env",
        metavar="NAME",
        help="Basic password environment variable (requires --auth-username-env)",
    )
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help=(
            "allow this exact HTTP(S) web_ui origin to read the bot endpoint; "
            "repeat for more than one origin"
        ),
    )
    return parser


def _is_loopback_host(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    if len(arguments.runtime) != 1:
        parser.error("exactly one --runtime ID=PATH must be registered per server process")
    runtime_id, separator, raw_path = arguments.runtime[0].partition("=")
    if not separator or not runtime_id or not raw_path:
        parser.error("--runtime must be ID=PATH")
    access_token = None
    if arguments.auth_token_env is not None:
        access_token = os.environ.get(arguments.auth_token_env)
        if not access_token:
            parser.error(
                f"--auth-token-env names an unset or empty environment variable: "
                f"{arguments.auth_token_env}"
            )
        try:
            validate_access_token(access_token)
        except ValueError as error:
            parser.error(str(error))
    basic_username = basic_password = None
    if (arguments.auth_username_env is None) != (arguments.auth_password_env is None):
        parser.error("--auth-username-env and --auth-password-env must be specified together")
    if arguments.auth_username_env is not None:
        basic_username = os.environ.get(arguments.auth_username_env)
        basic_password = os.environ.get(arguments.auth_password_env)
        if not basic_username or not basic_password:
            parser.error("Basic authentication environment variables must both be set and nonempty")
    if access_token is None and basic_username is None and not _is_loopback_host(arguments.host):
        parser.error(
            "non-loopback --host requires --auth-token-env or an explicit Basic credential pair"
        )
    try:
        app = create_app(
            runtime_id,
            Path(raw_path),
            poll_interval_seconds=arguments.poll_interval,
            access_token=access_token,
            basic_username=basic_username,
            basic_password=basic_password,
            allowed_origins=arguments.allow_origin,
            control_directory=arguments.control_directory,
        )
    except ValueError as error:
        parser.error(str(error))
    uvicorn.run(app, host=arguments.host, port=arguments.port)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a module entry point
    raise SystemExit(main())
