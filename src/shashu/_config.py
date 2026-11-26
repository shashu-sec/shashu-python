"""Gateway address resolution and the SDK kill switch.

One place, because three modules need the same two decisions and a second copy
of either is a copy that drifts:

* **There is no default gateway address.** SHASHU is self-hosted; the
  operator's gateway is on their network under their name. An SDK that fell
  back to a vendor hostname would send a misconfigured process's prompts to a
  host nobody in that organisation chose. Resolution is therefore
  ``base_url`` argument -> environment -> :class:`ShashuConfigError`.
* **``SHASHU_DISABLE=1`` turns the SDK off** without a code change, so a
  platform team can stop the instrumentation of a deployed service from its
  environment. It is checked at every entry point that patches a third-party
  client or sends telemetry.

From 1.1.0 the SDK reads only ``SHASHU_*`` names. The old environment-variable names are no longer read.
"""

from __future__ import annotations

import os

from shashu.exceptions import ShashuConfigError

#: Environment variable holding the gateway address for every provider.
BASE_URL_ENV = "SHASHU_BASE_URL"
#: Provider-specific overrides, each falling back to :data:`BASE_URL_ENV`.
ANTHROPIC_BASE_URL_ENV = "SHASHU_ANTHROPIC_BASE_URL"
GEMINI_BASE_URL_ENV = "SHASHU_GEMINI_BASE_URL"
API_KEY_ENV = "SHASHU_API_KEY"

#: Set to one of :data:`_TRUTHY` to make every entry point a no-op.
DISABLE_ENV = "SHASHU_DISABLE"

# Documented as "=1"; the rest are accepted because platform tooling emits them
# and a kill switch that silently ignores "true" is worse than a lenient one.
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def env_get(name: str, _unused: str | None = None) -> str | None:
    """Read one ``SHASHU_*`` environment variable. Legacy names are ignored."""
    value = (os.environ.get(name) or "").strip()
    return value or None


def env_api_key() -> str | None:
    return env_get(API_KEY_ENV)


def is_disabled() -> bool:
    """True when the operator has switched the SDK off via the environment."""
    value = env_get(DISABLE_ENV)
    return (value or "").strip().lower() in _TRUTHY


def _first_configured(base_url: str | None, env_vars: tuple[str, ...]) -> str | None:
    """First non-blank value from the argument, then each env var in order."""
    if base_url and str(base_url).strip():
        return str(base_url).strip().rstrip("/")
    for name in env_vars:
        raw = (os.environ.get(name) or "").strip()
        if raw:
            return raw.rstrip("/")
    return None


def optional_base_url(
    base_url: str | None,
    *,
    env_vars: tuple[str, ...] = (BASE_URL_ENV,),
) -> str | None:
    """Resolve an address, or None when the caller may proceed without one."""
    return _first_configured(base_url, env_vars)


def require_base_url(
    base_url: str | None,
    *,
    entry_point: str,
    env_vars: tuple[str, ...] = (BASE_URL_ENV,),
    argument: str = "base_url",
) -> str:
    """Resolve the gateway address, or raise naming how to supply one.

    Args:
        base_url: the explicit argument, which always wins.
        entry_point: the function to name in the error, e.g. ``"patch_all()"``.
        env_vars: environment variables to read, in precedence order.
        argument: the keyword argument to name in the error.

    Raises:
        ShashuConfigError: when nothing resolves. The message names the
            environment variable and the argument, and never a hostname —
            there is no address to suggest.
    """
    resolved = _first_configured(base_url, env_vars)
    if resolved:
        return resolved

    if len(env_vars) == 1:
        env_hint = f"set the {env_vars[0]} environment variable"
    else:
        env_hint = "set one of the " + " or ".join(env_vars) + " environment variables"
    raise ShashuConfigError(
        f"SHASHU gateway address is not configured, so {entry_point} has "
        f"nothing to route to. Pass {argument}=... to {entry_point}, or "
        f"{env_hint}. SHASHU is self-hosted: the SDK has no default address "
        f"and will not guess one."
    )
