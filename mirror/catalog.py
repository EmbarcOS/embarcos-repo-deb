"""Read and advance the generated catalog using an exact Git ref lease."""

import json
import subprocess

from .contract import Invalid, read_json

REF = "refs/heads/catalog"


def git(*args, data=None, timeout=90):
    process = subprocess.run(["git", *args], input=data, capture_output=True, text=True,
                             timeout=timeout, check=False)
    if process.returncode:
        raise Invalid(f"git {args[0]} failed: {process.stderr.strip()[:700]}")
    return process.stdout.strip()


def head():
    remote = git("ls-remote", "--refs", "origin", REF)
    if not remote:
        return None
    expected, ref = remote.split("\t")
    if ref != REF:
        raise Invalid("Unexpected catalog ref")
    return expected


def load():
    expected = head()
    if expected is None:
        return None, {"schema": 1, "registry_revision": None, "entries": [], "owners": {}}
    git("fetch", "--no-tags", "origin", REF)
    if git("rev-parse", "FETCH_HEAD") != expected:
        raise Invalid("Catalog changed during fetch; retry synchronization")
    raw = read_json(git("show", f"{expected}:catalog.json"))
    if raw.get("schema") != 1 or not isinstance(raw.get("entries"), list) or not isinstance(raw.get("owners"), dict):
        raise Invalid("Unsupported or incomplete catalog")
    return expected, raw


def save(expected, state):
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    blob = git("hash-object", "-w", "--stdin", data=payload)
    tree = git("mktree", data=f"100644 blob {blob}\tcatalog.json\n")
    parents = ["-p", expected] if expected else []
    commit = git("-c", "user.name=EmbarcOS package mirror",
                 "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit-tree", tree, *parents, "-m", "Publish Debian package catalog")
    git("push", f"--force-with-lease={REF}:{expected or ''}", "origin", f"{commit}:{REF}")
    return commit
