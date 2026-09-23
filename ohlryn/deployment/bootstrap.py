"""Transport-neutral standalone bootstrap packaging and process environment."""

import io
import os
import zipfile
from pathlib import Path


def uv_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "PYTHON", "PIP_")) and key != "VIRTUAL_ENV"
    }
    return environment | {
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_DEFAULT_INDEX": "https://pypi.org/simple",
    }


def bootstrap_bytes() -> bytes:
    contents = {
        "__main__.py": b"from bootstrap._host import main\nmain()\n",
        "bootstrap/__init__.py": b"",
    }
    for name in ("integrity.py", "target.py", "_host.py", "_inspect.py"):
        contents["bootstrap/" + name] = Path(__file__).with_name(name).read_bytes()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(contents.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    return stream.getvalue()
