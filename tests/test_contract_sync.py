"""The vendored contract, its pinned digest, and the one thing CI can check.

`contracts/rag_context.v1.schema.json` is a copy of a file that lives in the
gateway repository. Two different questions can be asked about it:

1. **Is the copy UNMODIFIED?** Checkable here, and checked — by digest.
2. **Is the copy CURRENT?** Not checkable here. The gateway repo
   (`aisquad001/trustgate-ai`) is private, and fetching a file out of it from
   this repo's CI needs a cross-repo credential.

**There is no such credential, and this ticket did not invent one.** Measured
2026-09-05 against `aisquad001/trustgate-python`: `gh secret list` returns
nothing, `gh secret list --app dependabot` returns nothing, the only
environment is `pypi` and it holds no secrets either (publishing runs on PyPI
Trusted Publishing, which is deliberately tokenless — see the header of
`.github/workflows/pypi-publish.yml`), and `aisquad001` is a **User** account,
so organisation-level secrets are not merely absent but impossible.

A drift job written against a secret that does not exist would fail on every
PR until someone disabled it, or — worse — be written to pass when the fetch
fails, which is a check that reports green precisely when it cannot do its job.
So this file ships the honest half instead: every place the digest is written
down must agree with the bytes on disk, and refreshing the copy is a documented
manual step (`contracts/README.md`).

What that buys: a hand-edit of the schema fails the suite, and a refresh that
updates the file but forgets one of the two places the digest is recorded also
fails the suite. What it does not buy, and does not pretend to: knowing that
the gateway has not moved on.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA_PATH = _ROOT / "contracts" / "rag_context.v1.schema.json"
_README_PATH = _ROOT / "contracts" / "README.md"
_BUS_TEST_PATH = _ROOT / "tests" / "test_retrieval_bus.py"

_SHA256 = re.compile(r"\b[0-9a-f]{64}\b")


def _digest_of_the_vendored_file() -> str:
    return hashlib.sha256(_SCHEMA_PATH.read_bytes()).hexdigest()


def _digests_recorded_in(path: Path) -> list[str]:
    return _SHA256.findall(path.read_text(encoding="utf-8"))


def test_the_readme_pins_exactly_one_digest():
    """A second pinned digest in the README is a digest that can disagree."""
    recorded = _digests_recorded_in(_README_PATH)
    assert (
        len(recorded) == 1
    ), f"contracts/README.md records {len(recorded)} digests: {recorded}"


def test_the_readme_digest_matches_the_vendored_file():
    """The manual-sync step's only enforcement point.

    Refreshing the copy means replacing the file AND updating the digest in
    `contracts/README.md`. Doing the first without the second lands a schema
    nobody recorded the provenance of; this is what catches that.
    """
    (recorded,) = _digests_recorded_in(_README_PATH)
    assert recorded == _digest_of_the_vendored_file(), (
        "contracts/rag_context.v1.schema.json does not match the digest pinned "
        "in contracts/README.md. Either the file was hand-edited (put it back: "
        "it is a copy, not a source) or it was refreshed from the gateway "
        "without updating the digest."
    )


def test_the_suite_and_the_readme_pin_the_same_digest():
    """`test_vendored_schema_is_the_copy_we_took` hardcodes the digest too.

    Two copies of a fact drift in one of them. This is the only assertion that
    can notice, so a refresh that updates the README and the file but not the
    test — leaving the suite pinned to the OLD contract while the README claims
    the new one — fails here rather than shipping.
    """
    (in_readme,) = _digests_recorded_in(_README_PATH)
    in_suite = _digests_recorded_in(_BUS_TEST_PATH)
    assert in_readme in in_suite, (
        "the digest in contracts/README.md is not the one "
        "tests/test_retrieval_bus.py::test_vendored_schema_is_the_copy_we_took "
        f"asserts. README: {in_readme}. Suite: {in_suite}."
    )


def test_the_refresh_procedure_is_written_down():
    """A manual step that is not documented is a step that does not happen."""
    readme = _README_PATH.read_text(encoding="utf-8")
    assert (
        "aisquad001/trustgate-ai" in readme
    ), "the README does not name the source of truth"
    assert "To refresh it" in readme, "the README does not say how to refresh the copy"
