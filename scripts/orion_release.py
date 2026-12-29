#!/usr/bin/env python3
"""Build, push and ask Orion to deploy. Run it on the development machine.

Orion never builds. Its receiver (mfaraji/infra, deployment/receiver.py) takes an app name, a full
Git revision and image digests over SSH, then pulls, migrates, restarts and health-checks.

This file is identical in horizon, apex, signals and workspace-mcp-gateway: change all four.
What differs is in release.toml (app name, tests, preparation) and docker-bake.hcl (images).
"""

import argparse
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY = "ghcr.io/mfaraji"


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


def at_tip_of_main(revision):
    git("fetch", "--quiet", "origin", "main")
    return revision == git("rev-parse", "origin/main")


def publish(settings, deploying):
    if git("status", "--porcelain"):
        raise ValueError(f"Commit or isolate outstanding changes in {REPO} before publishing")
    revision = git("rev-parse", "HEAD")
    if deploying and not at_tip_of_main(revision):
        raise ValueError(
            "Only the tip of origin/main can be deployed; `make publish` takes any commit"
        )
    for command in settings["tests"]:
        print(f"==> Test: {' '.join(command)}", flush=True)
        run(*command, cwd=REPO, env=dict(os.environ, PYTHONPATH="src"))
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain"):
        raise ValueError("Source changed during checks")
    env = dict(
        os.environ,
        REVISION=revision,
        BUILD_TIME=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        # `latest` only names the tip of main; any other commit gets its revision tag alone.
        LATEST=str(at_tip_of_main(revision)).lower(),
    )
    with tempfile.TemporaryDirectory() as temp:
        context = Path(temp) / "source"
        archive(REPO, revision, context)
        if "prepare" in settings:
            run(*settings["prepare"], str(context), cwd=REPO)
        metadata = Path(temp) / "bake-metadata.json"
        # --file is required: bake would otherwise merge docker-compose.yml into the build.
        command = ["docker", "buildx", "bake", "--file", "docker-bake.hcl", "--push"]
        command += ["--progress=plain", "--metadata-file", str(metadata)]
        run(*command, cwd=context, env=env)
        built = json.loads(metadata.read_text())
    images = {
        name: f"{REGISTRY}/{name}@{target['containerimage.digest']}"
        for name, target in built.items()
        if not name.startswith("buildx.")  # build warnings sit next to the targets
    }
    return {"revision": revision, "images": images}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("op", choices=("publish", "deploy", "check", "status", "rollback"))
    op = parser.parse_args().op
    settings = tomllib.loads((REPO / "release.toml").read_text())
    app = settings["app"]
    if op in ("check", "status", "rollback"):
        remote(op, app)
        return
    if on_orion():
        raise ValueError("Run builds on the separate development machine")
    if op == "deploy":
        remote("check", app)
    # Publish before touching the server, so a failed build changes nothing there.
    release = publish(settings, deploying=op == "deploy")
    print(json.dumps(release), flush=True)
    if op == "deploy":
        remote("deploy", app, release)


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
