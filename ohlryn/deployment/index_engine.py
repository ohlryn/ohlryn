from __future__ import annotations

import hashlib
import re
from email.parser import BytesParser
from importlib import metadata
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen
from zipfile import BadZipFile

from packaging.tags import Tag
from packaging.utils import InvalidWheelFilename, parse_wheel_filename

from ohlryn.project_init import SOURCE_COMMIT_FILE

from ._host import _wheel_files
from .builder import EngineWheel


def locked_index_engine(package: dict, output: Path) -> EngineWheel:
    version = package["version"]
    wheels = []
    for wheel in package.get("wheels", ()):
        url = wheel.get("url", "")
        filename = PurePosixPath(unquote(urlsplit(url).path)).name
        try:
            wheel_name, filename_version, _, tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            continue
        if (
            wheel_name == "ohlryn"
            and str(filename_version) == version
            and Tag("py3", "none", "any") in tags
        ):
            wheels.append((url, filename, wheel.get("hash", "")))
    if len(wheels) != 1:
        raise ValueError(f"uv.lock must pin one py3-none-any wheel for ohlryn=={version}")
    url, filename, digest = wheels[0]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"uv.lock has no wheel SHA-256 for ohlryn=={version}")
    if urlsplit(url).scheme not in {"https", "http", "file"}:
        raise ValueError(f"uv.lock has no supported wheel URL for ohlryn=={version}")
    with urlopen(url, timeout=60) as response:
        contents = response.read()
    sha256 = hashlib.sha256(contents).hexdigest()
    if digest != f"sha256:{sha256}":
        raise ValueError(f"ohlryn=={version} wheel SHA-256 differs from uv.lock")
    try:
        name, files = _wheel_files(contents)
    except BadZipFile as exc:
        raise ValueError("locked Ohlryn wheel is not a valid ZIP archive") from exc
    info = next(path for path in files if path.endswith(".dist-info/METADATA"))
    wheel_version = BytesParser().parsebytes(files[info])["Version"]
    commit = files.get(f"ohlryn/{SOURCE_COMMIT_FILE}", b"").strip()
    if name != "ohlryn" or wheel_version != version:
        raise ValueError(f"locked wheel metadata does not identify ohlryn=={version}")
    if not re.fullmatch(rb"[0-9a-f]{40}", commit):
        raise ValueError(f"locked ohlryn=={version} wheel has no verifiable source commit")
    _require_installed_wheel(version, files, str(PurePosixPath(info).with_name("RECORD")))
    output.mkdir()
    path = output / filename
    path.write_bytes(contents)
    return EngineWheel(path, commit.decode("ascii"), sha256)


def _require_installed_wheel(version: str, files: dict[str, bytes], record: str) -> None:
    dist = metadata.distribution("ohlryn")
    if dist.version != version:
        raise ValueError(f"installed Ohlryn {dist.version} differs from uv.lock ({version})")
    package = Path(str(dist.locate_file("ohlryn/__init__.py")))
    if package.resolve() != Path(__file__).resolve().parents[1] / "__init__.py":
        raise ValueError("running Ohlryn is outside the installed distribution")
    for name, contents in files.items():
        file = Path(str(dist.locate_file(name)))
        if name != record and (not file.is_file() or file.read_bytes() != contents):
            raise ValueError(f"installed Ohlryn differs from the locked wheel at {name}")
