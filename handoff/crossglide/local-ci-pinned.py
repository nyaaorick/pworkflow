"""Run the file-based Crossglide merge checks within a single time budget."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib
from xml.etree import ElementTree


def check(base, expected_head):
    started = time.monotonic()

    def run(*args):
        remaining = 9.0 - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError("The local CI budget expired")
        result = subprocess.run(args, capture_output=True, timeout=remaining, stdin=subprocess.DEVNULL)
        if result.returncode:
            output = (result.stdout + result.stderr).decode(errors="replace").strip()
            raise ValueError(output or f"{args[0]} failed with exit {result.returncode}")
        return result.stdout

    root = Path(os.fsdecode(run("git", "rev-parse", "--show-toplevel").strip()))
    os.chdir(root)
    head = run("git", "rev-parse", "HEAD").decode().strip()
    if expected_head and head != expected_head:
        raise ValueError(f"Expected PR head {expected_head}, found {head}")
    if run("git", "status", "--porcelain", "--untracked-files=no").strip():
        raise ValueError("The worktree has tracked changes")
    base_sha = run("git", "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").decode().strip()
    comparison = f"{base_sha}...{head}"
    run("git", "diff", "--check", comparison, "--")
    changed = run("git", "diff", "--name-only", "-z", "--diff-filter=ACMR", comparison, "--")
    files = [Path(os.fsdecode(name)) for name in changed.split(b"\0") if name]
    regular = [path for path in files if path.is_file() and not path.is_symlink()]

    for path in regular:
        if path.suffix == ".toml":
            with path.open("rb") as source:
                tomllib.load(source)
        elif path.suffix == ".py":
            compile(path.read_bytes(), str(path), "exec")
        elif path.suffix in {".wxs", ".xml", ".plist"}:
            ElementTree.parse(path)

    rust = [str(path) for path in regular if path.suffix == ".rs"]
    if rust:
        run("rustfmt", "--edition", "2024", "--check", *rust)

    workflows = [str(path) for path in regular if path.parent == Path(".github/workflows")]
    if workflows:
        run("ruby", "-ryaml", "-e", "ARGV.each { |path| YAML.parse_file(path) }", *workflows)

    if any(path.name in {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml"}
           or path in (Path(".cargo/config.toml"), Path(".cargo/config")) for path in files):
        compiler = run("rustc", "-vV").decode()
        target = next(line.removeprefix("host: ") for line in compiler.splitlines() if line.startswith("host: "))
        run("cargo", "metadata", "--locked", "--offline", "--format-version", "1", "--filter-platform", target)

    scope_inputs = {Path(".github/ci-scope.py"), Path(".github/test_ci_scope.py")}
    if scope_inputs.intersection(files):
        run(sys.executable, ".github/test_ci_scope.py")

    elapsed = time.monotonic() - started
    if elapsed > 10:
        raise TimeoutError("The local CI budget expired")
    print(f"Local CI passed on {head[:12]} for {len(files)} changed files in {elapsed:.2f}s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Compare the commit with this branch or commit")
    args = parser.parse_args()
    request_dir = os.environ.get("PWF_REVIEW_DIR")
    try:
        request = json.loads((Path(request_dir) / "request.json").read_text()) if request_dir else {}
        check(args.base or request.get("BASE_SHA") or "origin/main", request.get("HEAD_SHA"))
    except (OSError, SyntaxError, ValueError, ElementTree.ParseError, StopIteration, subprocess.SubprocessError) as error:
        print(f"Local CI failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
