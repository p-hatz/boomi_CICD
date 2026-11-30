#!/usr/bin/env python3
"""
Works out which release definitions this workflow run should handle and writes a job matrix.

  - Manual run: the definition named in the DEFINITION environment variable.
  - Push to main: the InterfaceDefs/*.mf.Test and *.mf.Prod files added, modified or renamed by the commit
    (plain git diff, so no third-party action is involved; needs checkout with fetch-depth 2).

The GitHub environment comes from the file suffix. Test files are listed before Prod files, and the jobs run one at a time.
Outputs (to $GITHUB_OUTPUT):  matrix={"include":[{"file":...,"environment":...}]}   any=true|false
"""
import json
import os
import re
import subprocess
import sys

PATTERN = re.compile(r"^InterfaceDefs/[^/]+\.mf\.(Test|Prod)$")
ORDER = {"Test": 0, "Prod": 1}

def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)

def changed_files():
    base = git("rev-parse", "-q", "--verify", "HEAD^1").stdout.strip() or git("hash-object", "-t", "tree", "/dev/null").stdout.strip()
    out = git("diff", "--name-only", "-z", "--diff-filter=AMR", base, "HEAD", "--", "InterfaceDefs")
    if out.returncode != 0:
        sys.exit(f"git diff failed: {out.stderr.strip()}")
    return [f for f in out.stdout.split("\0") if f]

def main():
    explicit = os.environ.get("DEFINITION", "").strip()
    if explicit:
        if not PATTERN.match(explicit):
            sys.exit(f"'{explicit}' is not a release definition: expected InterfaceDefs/<name>.mf.Test or InterfaceDefs/<name>.mf.Prod")
        if not os.path.isfile(explicit):
            sys.exit(f"'{explicit}' does not exist in this checkout")
        files = [explicit]
    else:
        files = [f for f in changed_files() if PATTERN.match(f)]
    include = sorted(({"file": f, "environment": PATTERN.match(f).group(1)} for f in files),
                     key=lambda d: (ORDER[d["environment"]], d["file"]))
    matrix = json.dumps({"include": include}, separators=(",", ":"))
    print(f"{len(include)} release definition(s): " + (", ".join(d["file"] for d in include) or "none"))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={matrix}\nany={'true' if include else 'false'}\n")
    else:
        print(matrix)


if __name__ == "__main__":
    main()
