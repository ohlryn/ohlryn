#!/usr/bin/env python3
"""Build the Ohlryn console storage state (bot connections) for playwright-cli `state-load`.

Reads every bot in the deploy manifest, resolves its server through `ssh -G`, takes the console
login (WEB_USERNAME / WEB_PASSWORD) from the bot's environment file, and writes a Playwright
storageState whose localStorage holds the console's `bot-connections` entry for the console origin.

The deploy manifest comes from `--manifest` or `OHLRYN_DEPLOY_MANIFEST`; there is no default.
The default origin writes the default state file; any other origin needs its own `--out`, because
the default file belongs to the default origin and would otherwise be overwritten.

Secrets are never printed: the output lists bot names, URLs and the HTTP status of an authenticated
GET only. The state file is written 0600 inside a 0700 directory. Standard library only, so the
script runs outside the project environment (for example through a link in ~/.local/bin).
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

MANIFEST_ENV = "OHLRYN_DEPLOY_MANIFEST"
DEFAULT_OUT = Path.home() / ".config/playwright-state/ohlryn-console.json"
CONSOLE_ORIGIN = "http://localhost:5173"


def ssh_hostname(alias):
    out = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, check=True).stdout
    return next(line.split()[1] for line in out.splitlines() if line.startswith("hostname "))


def read_env(path):
    # systemd EnvironmentFile: KEY=VALUE, optional surrounding quotes, no export/expansion.
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def check(url, username, password):
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    req = urllib.request.Request(
        f"{url}/api/v1/snapshot", headers={"Authorization": f"Basic {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError as exc:
        return type(exc).__name__


def write_private(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--manifest",
        type=Path,
        default=os.environ.get(MANIFEST_ENV) and Path(os.environ[MANIFEST_ENV]),
        help=f"deploy manifest (deploy.toml); defaults to ${MANIFEST_ENV}",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help=f"state file to write; defaults to {DEFAULT_OUT} for the default origin",
    )
    ap.add_argument(
        "--origin",
        default=CONSOLE_ORIGIN,
        help=f"console origin the state is stored for (default {CONSOLE_ORIGIN}); "
        "must be in the monitor allow_origin list. Any other origin requires --out",
    )
    args = ap.parse_args(argv)
    if args.manifest is None:
        ap.error(f"--manifest is required (or set {MANIFEST_ENV})")
    if args.out is None:
        if args.origin != CONSOLE_ORIGIN:
            ap.error(
                f"--out is required with --origin {args.origin}: the default state file "
                f"belongs to {CONSOLE_ORIGIN}"
            )
        args.out = DEFAULT_OUT
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)

    try:
        manifest = tomllib.loads(args.manifest.read_text())
    except OSError as exc:
        raise SystemExit(f"cannot read manifest {args.manifest}: {exc.strerror}") from None
    hosts = {name: ssh_hostname(server["host"]) for name, server in manifest["servers"].items()}
    connections, failed = [], []
    for name, bot in manifest["bots"].items():
        try:
            env = read_env(bot["environment_file"])
        except OSError:
            env = {}
        username, password = env.get("WEB_USERNAME"), env.get("WEB_PASSWORD")
        url = f"http://{hosts[bot['server']]}:{bot['monitor_port']}"
        status = check(url, username, password) if username and password else "no-credentials"
        print(f"{name:16} {bot['server']:12} {url:28} {status}")
        if status != 200:
            failed.append(name)
            continue
        connections.append(
            {
                "id": f"ohlryn-{name}",
                "name": name,
                "url": url,
                "username": username,
                "password": password,
            }
        )

    if failed:
        raise SystemExit(
            f"not written: {len(failed)} bot(s) failed the authenticated check: {', '.join(failed)}"
        )
    # zustand persist envelope used by the console's `bot-connections` store.
    value = json.dumps({"state": {"connections": connections}, "version": 0})
    state = {
        "cookies": [],
        "origins": [
            {"origin": args.origin, "localStorage": [{"name": "bot-connections", "value": value}]}
        ],
    }
    write_private(args.out, json.dumps(state))
    mode = oct(args.out.stat().st_mode & 0o777)
    print(f"wrote {len(connections)} connections -> {args.out} (mode {mode})")


if __name__ == "__main__":
    main()
