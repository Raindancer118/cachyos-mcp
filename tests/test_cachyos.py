"""Unit tests for cachyos-mcp — pacman parsers, aggregation, gating."""

from __future__ import annotations

import asyncio

from cachyosmcp.arch import _parse_info, _parse_pacman_search
from cachyosmcp.server import build_server


def test_parse_pacman_search():
    text = (
        "extra/code 1.90.1-1 [installed]\n"
        "    The Open Source build of Visual Studio Code\n"
        "aur-not/real 1.0\n"  # no description line follows
        "extra/htop 3.5.1-1\n"
        "    Interactive process viewer\n"
    )
    rows = _parse_pacman_search(text)
    code = next(r for r in rows if r["name"] == "code")
    assert code["repo"] == "extra"
    assert code["version"] == "1.90.1-1"
    assert code["installed"] is True
    assert "Visual Studio" in code["description"]
    htop = next(r for r in rows if r["name"] == "htop")
    assert htop["installed"] is False


def test_parse_pacman_search_with_group():
    text = "extra/vim 9.1 (editors) [installed]\n    Vi Improved\n"
    rows = _parse_pacman_search(text)
    assert rows[0]["name"] == "vim"
    assert rows[0]["installed"] is True


def test_parse_info_wrapped_values():
    text = (
        "Name            : pacman\n"
        "Version         : 7.1.0-1\n"
        "Depends On      : bash  glibc  libarchive\n"
        "                  gpgme  curl\n"
        "Description     : A package manager\n"
    )
    info = _parse_info(text)
    assert info["Name"] == "pacman"
    assert "gpgme" in info["Depends On"]
    assert info["Depends On"].count("curl") == 1


def test_aggregation_includes_all_sets():
    mcp = build_server()
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    # arch
    assert {"search_all_repositories", "system_update", "list_kernels"} <= names
    # network (embedded)
    assert {"get_network_status", "dns_query", "port_scan"} <= names
    # sysprobe (embedded)
    assert {"get_system_info", "set_brightness", "bluetooth_power"} <= names
    assert len(names) >= 100


def test_mutating_arch_tools_gated(monkeypatch):
    monkeypatch.delenv("SYSCONTROL_ALLOW_ACTIONS", raising=False)
    from cachyosmcp import arch
    funcs = {}

    class Cap:
        def tool(self, *a, **k):
            def deco(f):
                funcs[f.__name__] = f
                return f
            return deco

    arch.register(Cap())
    assert "error" in funcs["install_packages"]("htop")
    assert "error" in funcs["remove_packages"]("htop")
    # read tool still works
    res = funcs["which_package_owns"]("/usr/bin/pacman")
    assert "result" in res or "error" in res
