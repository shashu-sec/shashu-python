"""Fail the build if the changelog is not inside BOTH built artifacts.

0.10.0's "If you built against the old behaviour" section is the reason that
release exists. It has to be readable from an installed package, not only from
GitHub, so a build that drops it is a failed build rather than a cosmetic slip.

The wheel and the sdist carry it at different paths, and that asymmetry is the
whole reason this check exists rather than a single glob:

  * wheel  -> ``shashu/CHANGELOG.md``      (package-data, installed path)
  * sdist  -> ``src/shashu/CHANGELOG.md``  (repo layout, via MANIFEST.in)

Run from the repo root after ``python -m build``. Exits 1 with the missing
paths named, so a CI log says what to fix rather than just "failed".
"""

from __future__ import annotations

import pathlib
import sys
import tarfile
import zipfile

WHEEL_PATH = "shashu/CHANGELOG.md"
SDIST_SUFFIX = "src/shashu/CHANGELOG.md"


def main() -> int:
    dist = pathlib.Path("dist")
    if not dist.is_dir():
        print("::error::dist/ does not exist — run `python -m build` first.")
        return 1

    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    if not wheels or not sdists:
        print(
            f"::error::expected one wheel and one sdist in dist/, found "
            f"{len(wheels)} wheel(s) and {len(sdists)} sdist(s)."
        )
        return 1

    missing: list[str] = []

    whl = wheels[-1]
    with zipfile.ZipFile(whl) as z:
        if WHEEL_PATH not in z.namelist():
            missing.append(f"{whl.name} is missing {WHEEL_PATH}")

    sd = sdists[-1]
    with tarfile.open(sd) as t:
        if not any(n.endswith(SDIST_SUFFIX) for n in t.getnames()):
            missing.append(f"{sd.name} is missing {SDIST_SUFFIX}")

    if missing:
        for line in missing:
            print(f"::error::{line}")
        print(
            "::error::The changelog must ship inside the package. Check "
            "[tool.setuptools.package-data] in pyproject.toml (wheel) and "
            "MANIFEST.in (sdist)."
        )
        return 1

    print(f"changelog present in {whl.name} and {sd.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
