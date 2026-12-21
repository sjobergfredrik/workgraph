"""Lint tracked files. Compare source findings with the first parent of the CI merge."""

import json
import os
import re
import subprocess as sp
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

JS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}


def git(*args):
    return sp.check_output(["git", *args])


def tracked(ref):
    for entry in git("ls-tree", "-rz", ref).split(b"\0"):
        if not entry.startswith(b"100"):
            continue  # never follow links or submodules
        meta, name = entry.split(b"\t", 1)
        yield Path(os.fsdecode(name)), meta.split()[2].decode()


def source(path):
    if path.suffix in {".py", ".pyi"}:
        return "py"
    if path.suffix in JS and not {"dist", "vendor", "node_modules"}.intersection(path.parts):
        if not path.name.endswith((".min.js", ".d.ts")):
            return "js"
    return None


def shellcheck():
    scripts = []
    for path, _ in tracked("HEAD"):
        if path.suffix not in {"", ".sh", ".bash"}:
            continue
        with path.open("rb") as file:
            header = file.readline(256)
        if re.match(rb"^#!.*\b(?:bash|sh)\b", header):
            scripts.append(str(path))
    if scripts:
        sp.run(["shellcheck", "--severity=warning", "--", *scripts], check=True)
    print(f"ShellCheck: {len(scripts)} scripts")


def report(root, args, files):
    result = sp.run([*args, "--", *files], cwd=root, stdout=sp.PIPE)
    if result.returncode not in (0, 1):
        result.check_returncode()
    data = json.loads(result.stdout)
    items = data["diagnostics"] if isinstance(data, dict) else data
    if not items:
        result.check_returncode()
    return items


def findings(root, version):
    files = {"py": [], "js": []}
    for path in sorted(root.rglob("*")):
        kind = source(path)
        if kind and path.is_file():
            files[kind].append(str(path.relative_to(root)))
    if files["py"]:
        args = [
            "ruff", "check", "--no-cache", "--isolated", "--output-format=json",
            "--select=E,F,I,UP", "--line-length=100", "--target-version", version,
        ]
        for item in report(root, args, files["py"]):
            path = Path(item["filename"]).relative_to(root)
            yield path, item["location"]["row"], item["code"], item["message"]
    if files["js"]:
        args = [
            "oxlint", "--format=json", "--no-ignore", "-A", "all",
            "-D", "no-dupe-keys", "-D", "no-unreachable", "-D", "no-dupe-else-if",
            "-D", "no-fallthrough", "-D", "no-constant-condition", "-D", "no-unused-vars",
        ]
        for item in report(root, args, files["js"]):
            line = item["labels"][0]["span"]["line"]
            yield Path(item["filename"]), line, item.get("code") or "syntax", item["message"]


def scan(ref, version):
    # Read regular source blobs only. No imports, project plugins or build scripts.
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        with sp.Popen(["git", "cat-file", "--batch"], stdin=sp.PIPE, stdout=sp.PIPE) as blobs:
            for path, oid in tracked(ref):
                if not source(path):
                    continue
                blobs.stdin.write(oid.encode() + b"\n")
                blobs.stdin.flush()
                size = int(blobs.stdout.readline().split()[2])
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(blobs.stdout.read(size))
                if blobs.stdout.read(1) != b"\n":
                    raise RuntimeError("Incomplete Git blob")
        if blobs.returncode:
            raise RuntimeError("Could not read Git objects")
        cache = {}
        for path, line, code, message in findings(root, version):
            if path not in cache:
                cache[path] = (root / path).read_bytes().split(b"\n")
            lines = cache[path]
            snippet = lines[line - 1].strip() if 0 < line <= len(lines) else b""
            yield (str(path), code, message, snippet), line


def main(base, version, revision="HEAD"):
    shellcheck()
    previous = Counter(key for key, _ in scan(base, version))
    old_count = sum(previous.values())
    total = added = 0
    for key, line in scan(revision, version):
        total += 1
        path, code, message, _ = key
        if previous[key] and not code.startswith(("E9", "F63", "F7", "F82", "invalid-", "syntax")):
            previous[key] -= 1
            continue
        added += 1
        print(f"Lint {path!r}:{line}: {code} {message!r}")
    print(f"Source findings: {old_count} -> {total}, blocking: {added}")
    return int(added > 0)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
