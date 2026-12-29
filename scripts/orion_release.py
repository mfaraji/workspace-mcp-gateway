#!/usr/bin/env python3
"""Build, push and ask Orion to deploy. Run it on the development machine.

Orion never builds. Its receiver (mfaraji/infra, deployment/receiver.py) takes an app name, a full
Git revision and image digests over SSH, then pulls, migrates, restarts and health-checks.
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
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY = "ghcr.io/mfaraji"

# This repo
DEFAULT = "gateway"
APPS = {
    "gateway": {
        "packages": {"workspace-mcp-gateway": (".", "Dockerfile")},
        "tests": [("uv", "run", "ruff", "check", "src", "tests"), ("uv", "run", "pytest", "-q")],
    }
}


def build_args(package, revision, timestamp):
    return {}


def prepare(context):
    pass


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


def publish(app):
    settings = APPS[app]
    source = settings.get("source")
    scope = ("--", source) if source else ()
    if git("status", "--porcelain", *scope):
        raise ValueError(f"Commit or isolate outstanding changes in {REPO} before publishing")
    revision = git("rev-parse", "HEAD")
    if settings.get("at_origin_main"):
        git("fetch", "--quiet", "origin", "main")
        if revision != git("rev-parse", "origin/main"):
            raise ValueError(f"{app} must be at origin/main")
    # Resolved first, so a missing setting stops the release before any test or push.
    timestamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    arguments = {name: build_args(name, revision, timestamp) for name in settings["packages"]}
    for command in settings["tests"]:
        print(f"==> Test: {' '.join(command)}", flush=True)
        run(*command, cwd=REPO, env=dict(os.environ, PYTHONPATH="src"))
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain", *scope):
        raise ValueError("Source changed during checks")
    images = {}
    with tempfile.TemporaryDirectory() as temp:
        checkout = Path(temp) / "source"
        archive(REPO, revision, checkout, *((source,) if source else ()))
        context = checkout / (source or "")
        prepare(context)
        for package, (directory, dockerfile) in settings["packages"].items():
            metadata = Path(temp) / f"{package}.metadata"
            command = ["docker", "buildx", "build", "--platform", "linux/amd64"]
            command += ["--file", str(context / directory / dockerfile)]
            command += ["--label", f"org.opencontainers.image.revision={revision}"]
            command += ["--tag", f"{REGISTRY}/{package}:{revision}"]
            command += ["--metadata-file", str(metadata), "--push", "--progress=plain"]
            for label in settings.get("labels", ()):
                command += ["--label", label]
            for key, value in arguments[package].items():
                command += ["--build-arg", f"{key}={value}"]
                # The server compares the web app's public values with its own configuration.
                if key.startswith("NEXT_PUBLIC_"):
                    command += ["--label", f"{key}={value}"]
            print(f"==> Build and push {package}", flush=True)
            run(*command, str(context / directory))
            digest = json.loads(metadata.read_text())["containerimage.digest"]
            images[package] = f"{REGISTRY}/{package}@{digest}"
            print(f"Published {images[package]}", flush=True)
    return {"revision": revision, "images": images}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("op", choices=("publish", "deploy", "check", "status", "rollback"))
    parser.add_argument("app", nargs="?", default=DEFAULT, choices=APPS)
    args = parser.parse_args()
    if args.op in ("check", "status", "rollback"):
        remote(args.op, args.app)
        return
    if on_orion():
        raise ValueError("Run builds on the separate development machine")
    if args.op == "deploy":
        remote("check", args.app)
    # Publish everything before touching the server, so a failed build changes nothing there.
    names = (args.app, *APPS[args.app].get("also_publish", ()))
    releases = {name: publish(name) for name in names}
    print(json.dumps(releases), flush=True)
    if args.op == "deploy":
        remote("deploy", args.app, releases[args.app])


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
