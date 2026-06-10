"""Entry point for cachyos-mcp — the all-in-one aggregator server."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from . import register

INSTRUCTIONS = """\
Arch/CachyOS deep system control: pacman + AUR package intelligence, system
updates, plus the complete network-mcp and sysprobe-mcp tool sets.

Package work: prefer search_all_repositories (repos + AUR in one call) to avoid
hallucinated package names; then get_package_info / get_aur_info /
get_package_dependencies before installing. check_updates is read-only.

Updates/installs (system_update, install_packages, install_aur_package) need
SYSCONTROL_ALLOW_ACTIONS=1; they elevate via passwordless sudo if available,
else via a GUI askpass popup (sudo -A, e.g. ksshaskpass) on a graphical
session, else return the exact command to run. Package removal only ever
returns a command.

Also available here: all network tools (get_network_status, dns_query,
port_scan, ...) and all sysprobe tools (sensors, journalctl, brightness,
bluetooth, power profile, app launch, KDE control, ...). See those servers'
instructions for the gating of their mutating tools.
"""


def build_server() -> FastMCP:
    mcp = FastMCP("cachyos-mcp", instructions=INSTRUCTIONS)
    register(mcp)
    return mcp


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
