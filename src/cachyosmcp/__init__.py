"""cachyos-mcp: Arch/CachyOS package intelligence, bundled with the full
network-mcp and sysprobe-mcp tool sets for one-stop deep system control.

The two generic servers remain independently deployable; this aggregator simply
imports their register() entry points alongside its own Arch-specific tools.
"""

from __future__ import annotations

from . import arch

__all__ = ["register"]


def register(mcp) -> None:
    """Register Arch tools + (if installed) network and sysprobe tool sets."""
    arch.register(mcp)
    # Embed the generic servers. They are path-dependencies, so normally
    # present; guard the import so cachyos still works if used in isolation.
    try:
        import netmcp
        netmcp.register(mcp)
    except Exception:  # noqa: BLE001
        pass
    try:
        import sysprobe
        sysprobe.register(mcp)
    except Exception:  # noqa: BLE001
        pass
