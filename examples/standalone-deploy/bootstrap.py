"""Stdlib-only Q0 host experiment. The operator checks these bytes before exec."""

import json
import os
import subprocess
import sys
from pathlib import Path

payload = Path(sys.argv[1])
manifest = Path(sys.argv[2])
output = Path(sys.argv[3])
capsule = json.loads(manifest.read_bytes())
uv_version = capsule["dependencies"]["uv_version"]
environment = {
    "PATH": os.environ["PATH"],
    "HOME": str(output),
    "UV_NO_CONFIG": "1",
    "UV_PYTHON_DOWNLOADS": "never",
    "UV_CACHE_DIR": str(output / "uv-cache"),
}


def run(*args, **kwargs):
    return subprocess.check_output(
        [str(arg) for arg in args], env=environment, text=True, **kwargs
    ).strip()


# Provision only the fixture's tooling. No preinstalled Ohlryn or operator site-packages.
run(
    sys.executable, "-I", "-m", "pip", "install", "--disable-pip-version-check", f"uv=={uv_version}"
)
if run("uv", "--version").split()[1] != uv_version:
    raise ValueError("uv version differs from capsule")
observed = json.loads(run(sys.executable, "-I", payload / "bootstrap/target.py"))
if observed != capsule["dependencies"]["target"]:
    raise ValueError("host target drift")
venv = output / "venv"
run("uv", "venv", "--python", sys.executable, venv)
python = venv / "bin/python"
run(
    "uv",
    "pip",
    "sync",
    "--python",
    python,
    "--require-hashes",
    "--only-binary",
    ":all:",
    payload / capsule["dependencies"]["export"]["path"],
)
run(
    "uv",
    "pip",
    "install",
    "--python",
    python,
    "--no-deps",
    payload / capsule["engine"]["wheel"]["path"],
)
run("uv", "pip", "check", "--python", python)
launcher = output / "launcher"
# All paths below are fixed inside the disposable container, not operator input.
launcher.write_text(
    "#!/bin/sh\nexec /output/venv/bin/python -I -B "
    "/input/payload/bootstrap/verify_install.py "
    "/input/capsule.json /input/payload /output/launcher\n"
)
launcher.chmod(0o755)
result = run(launcher)
(output / "evidence.json").write_text(result + "\n")
print(result)
