#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
step() { echo "== $* =="; }

step "ruff check"
python -m ruff check .

step "ruff format --check"
python -m ruff format --check .

step "mypy src/shashu"
python -m mypy src/shashu

step "pytest"
python -m pytest tests/ -q

step "build + twine check"
rm -rf dist
python -m build
python -m twine check dist/*

step "package contents"
python - <<'PY'
import sys, tarfile, zipfile
from pathlib import Path
hits = []
for p in Path("dist").glob("*.tar.gz"):
    with tarfile.open(p) as t:
        for m in t.getmembers():
            n = m.name.replace("\\", "/")
            if "/_internal/" in n or "IDENTITY-" in n:
                hits.append(n)
for p in Path("dist").glob("*.whl"):
    with zipfile.ZipFile(p) as z:
        for n in z.namelist():
            if "/_internal/" in n or "IDENTITY-" in n:
                hits.append(n)
if hits:
    print("FORBIDDEN")
    print("\n".join(hits))
    sys.exit(1)
print("package contents ok")
PY

step "pip-audit (runtime deps only)"
tmp="$(mktemp)"
printf 'httpx>=0.24.0\nopenai>=1.0.0\n' > "$tmp"
python -m pip_audit -r "$tmp"
rm -f "$tmp"

step "gitleaks"
command -v gitleaks >/dev/null || { echo "gitleaks missing"; exit 1; }
gitleaks detect --no-git --source "$ROOT" --redact

echo "ALL CHECKS PASSED"
