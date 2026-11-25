"""The vendored contract pages are the gateway's pages, byte for byte.

`contracts/rag_context.v1.schema.json` has been pinned since it was vendored
(`tests/test_retrieval_bus.py`). The two markdown contracts beside it were not,
and both rotted:

  * `sdk-surface.v1.md` still named the retrieval holder
    `Shashu.retrievalScope` / `Shashu.RetrievalScope` -- the name PR #840
    renamed to `Retrieval`. Stale in the direction of the OLD name, which is how
    a rename gets silently undone by the next SDK that copies from it.
  * `decision-envelope.v1.md` said `CODES` was nineteen values. It is
    thirty-eight, and that page is now generated in the gateway repo from
    `app.contract.envelope.CODES`.

Both were refreshed on 2026-09-18, from the gateway page after its reason-code
families and the block-helper rule landed, and are pinned here from that day
forward.

**What this half can and cannot prove.** Nothing here can reach the gateway
repository -- there is no cross-repo credential -- so this cannot prove the copy
is CURRENT. It proves it is UNMODIFIED, which is the half that is checkable
here. The other half runs in the gateway repo: `contracts/VENDORED-DIGESTS.md`
records these same digests and `scripts/ci/check_vendored_contracts.py`, a step
of the REQUIRED `static fences` job, fails there when a contract changes and
these copies are not refreshed in the same change.

Digests are taken over LF-normalised bytes so a CRLF checkout cannot change
them; `.gitattributes` marks `contracts/**` as `-text` for the same reason, and
this normalisation means the pin holds even if that ever lapses.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"

# Recorded in the gateway repo at contracts/VENDORED-DIGESTS.md. Refreshing a
# copy means changing the number here AND the row there, in the same change.
PINNED = {
    "sdk-surface.v1.md": "3984c1c3527f515e01a89b1635d3c4f4d42439c74c742c4871de9e555fb9051b",
    "decision-envelope.v1.md": "b47bfc39bb02515e68d1b693661b6e7605b921bc7cbe2fae940bcac2f5ff65f6",
    "rag_context.v1.schema.json": "25894f3aedbfe96e7e1cdd12ab56d1a316eed8b8fb4dcad603ed4c0d67574fee",
    "memory_context.v1.schema.json": "155a01d2263421eeb4376ba54b98ce9e12d660df86ccfc2fb5f54619189ee40e",
}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


@pytest.mark.parametrize("name", sorted(PINNED))
def test_vendored_contract_is_unmodified(name: str) -> None:
    path = CONTRACTS / name
    assert (
        path.is_file()
    ), f"{name} is missing from contracts/ -- the copy is gone, not merely stale"
    assert _digest(path) == PINNED[name], (
        f"{name} is not the copy that was vendored.\n"
        "If you refreshed it from the gateway, update the digest here AND the row in\n"
        "the gateway's contracts/VENDORED-DIGESTS.md in the same change."
    )


def test_the_surface_page_names_the_current_retrieval_holder() -> None:
    """The specific rot this pin was added for.

    A digest catches any edit; this names the one that was actually there, so a
    future reader knows what the fence is for rather than only that it exists.
    """
    text = (CONTRACTS / "sdk-surface.v1.md").read_text(encoding="utf-8")
    assert "Retrieval.retrievalScope" in text
    assert "Retrieval.RetrievalScope" in text
    assert "TrustGate.retrievalScope" not in text
    assert "TrustGate.RetrievalScope" not in text


def test_the_sdk_holds_no_copy_of_the_code_list() -> None:
    """The contract forbids a client holding or branching on `code`.

    Block-ness is carried by `decision`, and `decision` alone is what a client
    reads -- which is why a stale vendored code list changed no behaviour. This
    asserts the property the refresh must not have disturbed.
    """
    import inspect

    from shashu import is_shashu_block

    source = inspect.getsource(is_shashu_block)
    assert "decision" in source
    # A predicate written over the code vocabulary is wrong the day the next
    # code ships. None of these may appear in it.
    for code in ("prompt_injection", "jailbreak", "dlp", "egress_denied", "CODES"):
        assert code not in source, f"is_shashu_block branches on {code!r}"
