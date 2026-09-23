"""Q1 Linux smoke using the public builder and the shipped standalone bootstrap."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

from ohlryn.deployment import build_capsule, build_engine_wheel
from ohlryn.deployment.integrity import BOOTSTRAP_GUARD


def run(*args, **kwargs):
    return subprocess.check_output([str(arg) for arg in args], text=True, **kwargs).strip()


def experiment(output: Path, image: str) -> dict:
    repository = Path(__file__).resolve().parents[2]
    if run("git", "-C", repository, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("commit the implementation before building an exact engine")
    output.mkdir(parents=True, exist_ok=False)
    image_id = run("docker", "image", "inspect", image, "--format", "{{.Id}}")
    target = json.loads(
        run(
            "docker",
            "run",
            "--rm",
            "-i",
            image_id,
            "python",
            "-I",
            "-",
            input=(repository / "ohlryn/deployment/target.py").read_text(),
        )
    )
    revision = run("git", "-C", repository, "rev-parse", "HEAD")
    engine = build_engine_wheel(repository, revision, output / "engine")
    project = output / "project"
    shutil.copytree(Path(__file__).with_name("sample"), project)
    (project / "pyproject.toml").write_text(
        '[project]\nname="standalone-sample"\nversion="0.1.0"\nrequires-python=">=3.12,<3.13"\n'
        'dependencies=["ohlryn"]\n[tool.uv.sources]\n'
        f"ohlryn={{path={json.dumps(str(engine.path))}}}\n"
    )
    run("uv", "lock", "--directory", project)
    run("git", "init", "-q", project)
    run("git", "-C", project, "add", ".")
    run(
        "git",
        "-C",
        project,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "external sample",
    )
    capsule = build_capsule(
        project,
        output / "capsule",
        engine=engine,
        target=target,
        source_roots=["workspace"],
        documents=["strategy.json", "live.json"],
    )
    (output / "runtime").mkdir()
    # No repo or operator venv is mounted. The only host prerequisites are Python and uv.
    script = '''import importlib.util,json,subprocess,sys
from pathlib import Path
assert importlib.util.find_spec('ohlryn') is None
subprocess.run([sys.executable,'-I','-m','pip','install','--disable-pip-version-check','uv==0.10.3'],check=True,stdout=sys.stderr)
request=json.loads(sys.argv[1])
command=[sys.executable,'-I','-S','-B','-c',request['guard'],'/capsule/payload/bootstrap/host.pyz',request['bootstrap_sha'],
'materialize','--capsule','/capsule','--root','/runtime','--digest',request['digest'],'--uv','/usr/local/bin/uv']
cold=json.loads(subprocess.check_output(command,text=True))
inode=Path(cold['dependency_environment']).stat().st_ino
warm=json.loads(subprocess.check_output(command,text=True))
assert not cold['dependency_cache_hit'] and warm['dependency_cache_hit']
assert inode==Path(warm['dependency_environment']).stat().st_ino
probe_code="""import importlib.util,json,os,sys
from pathlib import Path
import ohlryn
from ohlryn.strategy import IStrategy,StrategyLoader,WorkspaceStrategySource
catalog=StrategyLoader(IStrategy).load(WorkspaceStrategySource(Path(sys.argv[1])/'workspace'))
strategy=catalog.select('StandaloneSample')
assert importlib.util.find_spec('vector_backtester') is None
print(json.dumps({'engine_origin':ohlryn.__file__,'strategy':strategy.__name__,'strategy_origin':str(catalog.source_path('StandaloneSample')),'capsule_digest':os.environ['OHLRYN_RUNTIME_CAPSULE_DIGEST']}))
"""
probe=json.loads(subprocess.check_output([warm['python'],'-c',probe_code,str(Path(warm['release'])/'payload')],text=True))
assert probe['capsule_digest']==request['digest']
print(json.dumps({'cold':cold,'warm':warm,'probe':probe,'vector_importable':False}))
'''
    request = {
        "guard": BOOTSTRAP_GUARD,
        "bootstrap_sha": capsule["bootstrap"]["bootstrap/host.pyz"],
        "digest": capsule["digest"],
    }
    result = json.loads(
        run(
            "docker",
            "run",
            "--rm",
            "--mount",
            f"type=bind,src={output / 'capsule'},dst=/capsule,readonly",
            "--mount",
            f"type=bind,src={output / 'runtime'},dst=/runtime",
            image_id,
            "python",
            "-I",
            "-c",
            script,
            json.dumps(request),
        )
    )
    result["image_id"] = image_id
    (output / "evidence.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new disposable directory")
    parser.add_argument("--image", default="python:3.12-slim")
    args = parser.parse_args()
    print(json.dumps(experiment(args.output.resolve(), args.image), indent=2))
