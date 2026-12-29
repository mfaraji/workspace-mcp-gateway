#!/usr/bin/env python3
"""Build, push and ask Orion to deploy. Run it on the development machine.

Orion never builds. Its receiver (mfaraji/infra, deployment/receiver.py) takes an app name, a full
Git revision and image digests over SSH, then pulls, migrates, restarts and health-checks.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY = "ghcr.io/mfaraji"

# The images are declared in docker-bake.hcl; these names are what Orion expects.
APP = "gateway"
PACKAGES = ("workspace-mcp-gateway",)
TESTS = (("uv", "run", "ruff", "check", "src", "tests"), ("uv", "run", "pytest", "-q"))


def run(*args, cwd=None, capture=False, env=None, data=None):
    return subprocess.run(
        args,
        cwd=cwd,
        check=True,
        text=True,
        env=env,
        input=data,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def git(*args, repo=REPO):
    return run("git", *args, cwd=repo, capture=True).strip()


def on_orion():
    return (
        socket.gethostname().split(".")[0] == "orion"
        or (Path.home() / ".local/lib/orion-deploy").exists()
    )


def remote(op, app, release=None):
    if on_orion() and op in ("check", "status"):
        receiver = Path.home() / ".local/lib/orion-deploy/receiver.py"
        env = dict(os.environ, SSH_ORIGINAL_COMMAND=f"{op} {app}")
        run("/usr/bin/python3", "-I", str(receiver), env=env)
        return
    host = os.environ.get("ORION_SSH_HOST", "orion-prod")
    if not host or host.startswith("-"):
        raise ValueError("Invalid SSH destination")
    ssh = ("ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes")
    run(*ssh, host, f"{op} {app}", data=json.dumps(release) if release else "")


def archive(repo, commit, directory, *paths):
    # Git archives exclude ignored secrets, local build artifacts and worktrees.
    with tempfile.TemporaryFile() as stream:
        subprocess.run(["git", "archive", commit, *paths], cwd=repo, stdout=stream, check=True)
        stream.seek(0)
        with tarfile.open(fileobj=stream) as src:
            src.extractall(directory, filter="data")


def publish():
    if git("status", "--porcelain"):
        raise ValueError(f"Commit or isolate outstanding changes in {REPO} before publishing")
    revision = git("rev-parse", "HEAD")
    for command in TESTS:
        print(f"==> Test: {' '.join(command)}", flush=True)
        run(*command, cwd=REPO, env=dict(os.environ, PYTHONPATH="src"))
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain"):
        raise ValueError("Source changed during checks")
    with tempfile.TemporaryDirectory() as temp:
        archive(REPO, revision, temp)
        metadata = Path(temp) / "bake-metadata.json"
        # --file is required: bake would otherwise merge docker-compose.yml into the build.
        command = ["docker", "buildx", "bake", "--file", "docker-bake.hcl", "--push"]
        command += ["--progress=plain", "--metadata-file", str(metadata)]
        run(*command, cwd=temp, env=dict(os.environ, REVISION=revision))
        built = json.loads(metadata.read_text())
    images = {p: f"{REGISTRY}/{p}@{built[p]['containerimage.digest']}" for p in PACKAGES}
    return {"revision": revision, "images": images}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("op", choices=("publish", "deploy", "check", "status", "rollback"))
    op = parser.parse_args().op
    if op in ("check", "status", "rollback"):
        remote(op, APP)
        return
    if on_orion():
        raise ValueError("Run builds on the separate development machine")
    if op == "deploy":
        remote("check", APP)
    # Publish before touching the server, so a failed build changes nothing there.
    release = publish()
    print(json.dumps(release), flush=True)
    if op == "deploy":
        remote("deploy", APP, release)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(
            "Interrupted. A job already started on the server keeps running; check `make status`.",
            file=sys.stderr,
        )
        sys.exit(130)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"Deployment stopped: {exc}", file=sys.stderr)
        sys.exit(1)
