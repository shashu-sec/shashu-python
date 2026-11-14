"""The other arm: the collectors on a machine with no LangChain, no LlamaIndex.

`tests/test_collectors.py` proves the collectors work when the frameworks are
present. That is only half the contract. The half proved here is that a
customer who installs `trustgate` and nothing else can still

    import shashu
    from shashu.middleware import langchain, llamaindex
    langchain.install()

without an ImportError and without a traceback — `install()` returns False and
the process carries on.

This has to run in a SUBPROCESS. Both frameworks are installed in this repo's
test environment (they must be, or the conformance apps would be skipped
rather than run), so the absent arm cannot be produced by `pytest.importorskip`
or by monkeypatching `sys.modules` in-process — `shashu.middleware.langchain`
may already be imported, and its module-level `try: import langchain_core`
already resolved. A child process with a `sys.meta_path` blocker installed
before anything else is the only way to observe the real absent state.

Without this file the `except ImportError` arms of both collectors are
unexecuted code that ships to every customer who does not use the frameworks.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "src"

_BLOCKER = """
import sys

BLOCKED = ("langchain_core", "langchain", "llama_index")


class _Blocker:
    def find_module(self, name, path=None):
        return None

    def find_spec(self, name, path=None, target=None):
        root = name.split(".")[0]
        if root in BLOCKED:
            raise ImportError("blocked for the absent-dependency test: " + name)
        return None


sys.meta_path.insert(0, _Blocker())
for name in list(sys.modules):
    if name.split(".")[0] in BLOCKED:
        del sys.modules[name]
"""


def _run_without_frameworks(body: str) -> dict:
    """Run `body` in a child process where the frameworks cannot be imported."""
    script = _BLOCKER + textwrap.dedent(body)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(_SRC.parent),
        env={**_child_env()},
    )
    assert completed.returncode == 0, (
        f"child process failed\n--- stdout ---\n{completed.stdout}\n"
        f"--- stderr ---\n{completed.stderr}"
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _child_env() -> dict:
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = str(_SRC)
    env.pop("TRUSTGATE_DISABLE", None)
    return env


def test_the_blocker_actually_blocks():
    """If the blocker silently let the imports through, every test below would
    pass while proving nothing about the absent case."""
    result = _run_without_frameworks(
        """
        import json
        out = {}
        for name in ("langchain_core", "llama_index.core"):
            try:
                __import__(name)
                out[name] = "IMPORTED"
            except ImportError:
                out[name] = "blocked"
        print(json.dumps(out))
        """
    )
    assert result == {"langchain_core": "blocked", "llama_index.core": "blocked"}


def test_langchain_module_imports_and_install_noops_without_langchain():
    result = _run_without_frameworks(
        """
        import json
        from shashu.middleware import langchain as m

        print(json.dumps({
            "available": m.LANGCHAIN_AVAILABLE,
            "install": m.install(corpus="c"),
            "is_installed": m.is_installed(),
            "handler_constructible": m.ShashuLangChainCallback(corpus="c").corpus,
            "helper": m.lc_documents_to_rag_context(
                [{"page_content": "x"}], corpus="c"
            )["corpus"],
        }))
        """
    )
    assert result["available"] is False
    assert result["install"] is False, (
        "install() claimed to be live with no langchain-core"
    )
    assert result["is_installed"] is False
    assert result["handler_constructible"] == "c"
    assert result["helper"] == "c"


def test_llamaindex_module_imports_and_install_noops_without_llamaindex():
    result = _run_without_frameworks(
        """
        import json
        from shashu.middleware import llamaindex as m

        print(json.dumps({
            "available": m.LLAMAINDEX_AVAILABLE,
            "install": m.install(corpus="c"),
            "is_installed": m.is_installed(),
            "uninstall_raises": False,
            "handler_constructible": m.ShashuLlamaIndexCallback(corpus="c").corpus,
        }))
        """
    )
    assert result["available"] is False
    assert result["install"] is False, (
        "install() claimed to be live with no llama-index-core"
    )
    assert result["is_installed"] is False
    assert result["handler_constructible"] == "c"


def test_uninstall_is_safe_when_the_frameworks_are_absent():
    """uninstall() on a never-installed collector must not raise."""
    result = _run_without_frameworks(
        """
        import json
        from shashu.middleware import langchain as lc, llamaindex as li

        lc.uninstall()
        li.uninstall()
        print(json.dumps({"ok": True}))
        """
    )
    assert result == {"ok": True}


def test_the_sdk_still_declares_and_sends_without_either_framework():
    """The ambient path from ticket 5 must not depend on a collector import."""
    result = _run_without_frameworks(
        """
        import json, httpx
        from tests.mock_gateway import start_mock_gateway
        from shashu import declare_retrieval
        from shashu.patch import _ShashuTransport
        from shashu.middleware import langchain as lc, llamaindex as li

        lc.install(); li.install()
        gateway = start_mock_gateway()
        try:
            declare_retrieval(["NO-FRAMEWORK-CANARY body"], corpus="c")
            with httpx.Client(
                base_url=gateway.url, transport=_ShashuTransport()
            ) as client:
                client.post(
                    "/v1/chat/completions",
                    json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                )
            print(json.dumps({"rag_context": gateway.only.rag_context}))
        finally:
            gateway.shutdown()
        """
    )
    docs = result["rag_context"]["docs"]
    assert any("NO-FRAMEWORK-CANARY" in doc["preview"] for doc in docs)


@pytest.mark.parametrize("module", ["langchain", "llamaindex"])
def test_the_absent_arm_is_the_one_being_exercised(module):
    """Name the arm explicitly, so a future refactor that makes the modules
    hard-require their framework fails here rather than in a customer's
    install."""
    result = _run_without_frameworks(
        f"""
        import json
        from shashu.middleware import {module} as m
        flag = "LANGCHAIN_AVAILABLE" if "{module}" == "langchain" else "LLAMAINDEX_AVAILABLE"
        print(json.dumps({{"flag": getattr(m, flag)}}))
        """
    )
    assert result["flag"] is False
