from pathlib import Path

from mkdocs.plugins import event_priority
from mkdocs.structure.files import File


@event_priority(100)
def on_files(files, config):
    schemas = Path(config.config_file_path).parent / "ohlryn" / "schemas"
    for path in sorted(schemas.rglob("*.schema.json")):
        uri = (Path("schemas") / path.relative_to(schemas)).as_posix()
        files.append(File.generated(config, uri, abs_src_path=str(path)))
    return files
