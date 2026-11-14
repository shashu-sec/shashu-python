"""Gateway address resolution and the SDK kill switch.

One place, because three modules need the same two decisions and a second copy
of either is a copy that drifts:

* **There is no default gateway address.** SHASHU is self-hosted; the
  operator's gateway is on their network under their name. An SDK that fell
  back to a vendor hostname would send a misconfigured process's prompts to a
  host nobody in that organisation chose. Resolution is therefore
  ``base_url`` argument -> environment -> :class:`ShashuConfigError`.
* **``TRUSTGATE_DISABLE=1`` turns the SDK off** without a code change, so a
  platform team can stop the instrumentation of a deployed service from its
  environment. It is checked at every entry point that patches a third-party
  client or sends telemetry.
"""

from __future__ import annotations

import os
import warnings

from shashu.exceptions import ShashuConfigError

#: Environment variable holding the gateway address for every provider.
#: ``SHASHU_*`` wins; ``TRUSTGATE_*`` is read once as a fallback and warned.
BASE_URL_ENV = "SHASHU_BASE_URL"
BASE_URL_ENV_LEGACY = "TRUSTGATE_BASE_URL"
#: Provider-specific overrides, each falling back to :data:`BASE_URL_ENV`.
ANTHROPIC_BASE_URL_ENV = "SHASHU_ANTHROPIC_BASE_URL"
ANTHROPIC_BASE_URL_ENV_LEGACY = "TRUSTGATE_ANTHROPIC_BASE_URL"
GEMINI_BASE_URL_ENV = "SHASHU_GEMINI_BASE_URL"
GEMINI_BASE_URL_ENV_LEGACY = "TRUSTGATE_GEMINI_BASE_URL"
API_KEY_ENV = "SHASHU_API_KEY"
API_KEY_ENV_LEGACY = "TRUSTGATE_API_KEY"

#: Set to one of :data:`_TRUTHY` to make every entry point a no-op.
DISABLE_ENV = "SHASHU_DISABLE"
DISABLE_ENV_LEGACY = "TRUSTGATE_DISABLE"

_FALLBACK_WARNED: set[str] = set()

# Documented as "=1"; the rest are accepted because platform tooling emits them
# and a kill switch that silently ignores "true" is worse than a lenient one.
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _warn_legacy_once(legacy: str, current: str) -> None:
    if legacy in _FALLBACK_WARNED:
        return
    _FALLBACK_WARNED.add(legacy)
    warnings.warn(
        f"{legacy} is deprecated; set {current} instead. "
        "The TRUSTGATE_* name still works for this release.",
        DeprecationWarning,
        stacklevel=3,
    )


def env_get(current: str, legacy: str) -> str | None:
    """``SHASHU_*`` first, then ``TRUSTGATE_*`` (warn once on the fallback)."""
    value = (os.environ.get(current) or "").strip()
    if value:
        return value
    legacy_value = (os.environ.get(legacy) or "").strip()
    if legacy_value:
        _warn_legacy_once(legacy, current)
        return legacy_value
    return None


def env_api_key() -> str | None:
    return env_get(API_KEY_ENV, API_KEY_ENV_LEGACY)


def is_disabled() -> bool:
    """True when the operator has switched the SDK off via the environment."""
    value = env_get(DISABLE_ENV, DISABLE_ENV_LEGACY)
    return (value or "").strip().lower() in _TRUTHY


def _first_configured(base_url: str | None, env_vars: tuple[str, ...]) -> str | None:
    """First non-blank value from the argument, then each env var in order.

    Each ``SHASHU_*`` name is paired with its ``TRUSTGATE_*`` fallback so a
    process that has not renamed its environment still resolves.
    """
    if base_url and str(base_url).strip():
        return str(base_url).strip().rstrip("/")
    pairs = {
        BASE_URL_ENV: BASE_URL_ENV_LEGACY,
        ANTHROPIC_BASE_URL_ENV: ANTHROPIC_BASE_URL_ENV_LEGACY,
        GEMINI_BASE_URL_ENV: GEMINI_BASE_URL_ENV_LEGACY,
        DISABLE_ENV: DISABLE_ENV_LEGACY,
        API_KEY_ENV: API_KEY_ENV_LEGACY,
    }
    for name in env_vars:
        current = name
        legacy = pairs.get(
            name,
            name.replace("SHASHU_", "TRUSTGATE_", 1)
            if name.startswith("SHASHU_")
            else "",
        )
        if name.startswith("TRUSTGATE_"):
            # Callers that still pass the legacy name: try SHASHU_ equivalent first.
            current = name.replace("TRUSTGATE_", "SHASHU_", 1)
            legacy = name
            value = env_get(current, legacy)
        elif legacy and legacy != current:
            value = env_get(current, legacy)
        else:
            raw = (os.environ.get(name) or "").strip()
            value = raw or None
        if value:
            return value.rstrip("/")
    return None


def optional_base_url(
    base_url: str | None,
    *,
    env_vars: tuple[str, ...] = (BASE_URL_ENV, BASE_URL_ENV_LEGACY),
) -> str | None:
    """Resolve an address, or None when the caller may proceed without one."""
    return _first_configured(base_url, env_vars)


def require_base_url(
    base_url: str | None,
    *,
    entry_point: str,
    env_vars: tuple[str, ...] = (BASE_URL_ENV, BASE_URL_ENV_LEGACY),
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
