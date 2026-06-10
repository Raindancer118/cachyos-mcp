"""Arch/CachyOS-specific tools: pacman + AUR package intelligence, pacman log,
mirrors, kernels, cache, and (gated) updates/installs.

Reuses netmcp.common for run/have/gating so there is no duplicated plumbing —
cachyos-mcp depends on network-mcp anyway.

Privilege model: pacman needs root. If passwordless sudo is available the gated
write tools execute directly; otherwise they return the exact command for the
user to run (e.g. via Claude Code's '!' prefix). Package *removal* is never
auto-executed — it only ever returns the command, per the user's safety rules.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from netmcp.common import clamp, have, require_actions, run

AUR_RPC = "https://aur.archlinux.org/rpc/v5"
PACMAN_LOG = "/var/log/pacman.log"
PKG_CACHE = "/var/cache/pacman/pkg"


# --------------------------------------------------------------------------
# privilege helper
# --------------------------------------------------------------------------

def _passwordless_sudo() -> bool:
    return run(["sudo", "-n", "true"], timeout=5).get("rc") == 0


def _gui_askpass() -> str | None:
    """Path to a GUI password prompt (askpass), if a graphical session exists.

    Lets the gated write tools elevate via ``sudo -A``: the user gets a desktop
    popup for their password instead of having to run the command by hand.
    Honours an explicit ``SUDO_ASKPASS`` first, then probes common helpers.
    """
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return None
    candidates = [
        os.environ.get("SUDO_ASKPASS"),
        "ksshaskpass",                    # KDE / Plasma
        "lxqt-openssh-askpass",           # LXQt
        "/usr/lib/seahorse/ssh-askpass",  # GNOME
        "x11-ssh-askpass",
        "ssh-askpass",
    ]
    for cand in candidates:
        if not cand:
            continue
        path = shutil.which(cand) or (cand if os.path.exists(cand) else None)
        if path:
            return path
    return None


def _privileged(cmd: list[str], *, timeout: float = 600.0,
                execute: bool = True) -> dict[str, Any]:
    """Run a root command, elevating via the best available method.

    Order: passwordless sudo → ``sudo -A`` with a GUI askpass popup → return
    the command for manual run. Package *removal* (execute=False) is never run.
    """
    gate = require_actions()
    if gate:
        return gate
    shown = "sudo " + " ".join(cmd)
    if not execute:
        return {"executed": False, "command": shown,
                "hint": "removal is never auto-run; execute it yourself if intended"}
    if _passwordless_sudo():
        res = run(["sudo", "-n", *cmd], timeout=timeout)
        return {"executed": True, "command": shown, "method": "passwordless",
                "rc": res.get("rc"),
                "output": (res["stdout"] or res.get("stderr"))[-4000:]}
    askpass = _gui_askpass()
    if askpass:
        res = run(["sudo", "-A", *cmd], timeout=timeout,
                  env={"SUDO_ASKPASS": askpass})
        rc = res.get("rc")
        result = {"executed": True, "command": shown, "method": "askpass",
                  "rc": rc, "output": (res["stdout"] or res.get("stderr"))[-4000:]}
        if rc != 0:
            result["hint"] = ("non-zero exit — password cancelled/wrong or the "
                              "command itself failed; check rc/output.")
        return result
    return {"executed": False, "command": shown,
            "hint": "passwordless sudo not configured and no GUI askpass found. "
                    "Run this command yourself (in Claude Code: prefix with "
                    "'!'), or add a NOPASSWD sudoers rule for pacman."}


def _paru_run(cmd: list[str], *, timeout: float = 1800.0) -> dict[str, Any]:
    """Run a paru command, elevating its internal sudo via a GUI askpass popup.

    paru builds as the user and only shells out to ``sudo`` for the pacman
    step; ``--sudoflags -A`` + SUDO_ASKPASS routes that through the desktop
    prompt. Falls back to returning the command if no graphical session.
    """
    if _passwordless_sudo():
        res = run(cmd, timeout=timeout)
        return {"executed": True, "command": " ".join(cmd),
                "method": "passwordless", "rc": res.get("rc"),
                "output": (res["stdout"] or res.get("stderr"))[-4000:]}
    askpass = _gui_askpass()
    if askpass:
        full = [cmd[0], "--sudoflags", "-A", *cmd[1:]]
        res = run(full, timeout=timeout, env={"SUDO_ASKPASS": askpass})
        rc = res.get("rc")
        result = {"executed": True, "command": " ".join(full),
                  "method": "askpass", "rc": rc,
                  "output": (res["stdout"] or res.get("stderr"))[-4000:]}
        if rc != 0:
            result["hint"] = ("non-zero exit — password cancelled/wrong or the "
                              "build/install failed; check rc/output.")
        return result
    return {"executed": False, "command": " ".join(cmd),
            "hint": "run this yourself; paru will prompt for sudo"}


# --------------------------------------------------------------------------
# AUR via RPC (httpx comes from network-mcp's deps)
# --------------------------------------------------------------------------

def _aur_get(path: str, params: dict | None = None) -> Any:
    import httpx
    try:
        with httpx.Client(timeout=12.0,
                          headers={"User-Agent": "cachyos-mcp/0.1"}) as c:
            r = c.get(f"{AUR_RPC}/{path}", params=params)
            return r.json()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"AUR RPC: {type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------
# pacman parsing
# --------------------------------------------------------------------------

_SS_HEADER = re.compile(r"^(\S+)/(\S+)\s+(\S+)(?:\s+\((.*?)\))?(\s+\[.*\])?$")


def _parse_pacman_search(text: str) -> list[dict[str, Any]]:
    """Parse ``pacman -Ss`` / ``-Qs`` output into structured rows."""
    rows: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0].isspace():
            if cur is not None:
                cur["description"] = line.strip()
            continue
        m = _SS_HEADER.match(line)
        if m:
            cur = {"repo": m.group(1), "name": m.group(2),
                   "version": m.group(3),
                   "installed": bool(m.group(5) and "installed" in m.group(5))}
            rows.append(cur)
    return rows


def _parse_info(text: str) -> dict[str, str]:
    """Parse ``pacman -Si/-Qi`` key/value blocks (handles wrapped values)."""
    info: dict[str, str] = {}
    key = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith(" ") and key:
            info[key] += " " + line.strip()
        elif ":" in line:
            k, _, v = line.partition(":")
            key = k.strip()
            info[key] = v.strip()
    return info


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(mcp) -> None:  # noqa: C901
    """Attach Arch/CachyOS tools to the FastMCP server."""

    # ----- repo search ----------------------------------------------------

    @mcp.tool()
    def search_system_repos(query: str, limit: int = 25) -> dict[str, Any]:
        """Search official pacman repos. Returns name/repo/version/installed.

        Token-efficient: one description line per hit, no walls of text.
        """
        res = run(["pacman", "-Ss", query], timeout=20)
        if res.get("rc") not in (0, 1):
            return {"error": res.get("stderr")}
        rows = _parse_pacman_search(res["stdout"])
        return {"query": query, "results": rows[:clamp(int(limit), 1, 100)],
                "count": len(rows)}

    @mcp.tool()
    def search_aur(query: str, limit: int = 25,
                   by: str = "name-desc") -> dict[str, Any]:
        """Search the AUR via RPC. Returns votes/popularity/maintainer/outdated.

        Args:
            query: search term.
            by: 'name', 'name-desc' (default), 'maintainer', etc.
        """
        data = _aur_get(f"search/{query}", {"by": by})
        if isinstance(data, dict) and data.get("error"):
            return data
        results = sorted(data.get("results", []),
                        key=lambda r: r.get("NumVotes", 0), reverse=True)
        slim = [{"name": r.get("Name"), "version": r.get("Version"),
                 "description": r.get("Description"),
                 "votes": r.get("NumVotes"),
                 "popularity": round(r.get("Popularity", 0), 2),
                 "maintainer": r.get("Maintainer"),
                 "out_of_date": bool(r.get("OutOfDate"))}
                for r in results[:clamp(int(limit), 1, 100)]]
        return {"query": query, "results": slim, "count": len(results)}

    @mcp.tool()
    def search_all_repositories(query: str, limit: int = 20) -> dict[str, Any]:
        """Search official repos AND the AUR in one call; unified, sorted result.

        Lets the model weigh repo vs AUR (open-source vs -bin, votes, installed)
        without separate round-trips. The single most token-efficient way to
        answer "is package X available and which variant should I use?".
        """
        repo_rows = _parse_pacman_search(
            run(["pacman", "-Ss", query], timeout=20)["stdout"])
        combined: list[dict[str, Any]] = [
            {"name": r["name"], "source": r["repo"], "version": r["version"],
             "installed": r["installed"],
             "description": r.get("description", "")}
            for r in repo_rows]
        aur = _aur_get(f"search/{query}", {"by": "name-desc"})
        if isinstance(aur, dict) and not aur.get("error"):
            for r in aur.get("results", []):
                combined.append({
                    "name": r.get("Name"), "source": "aur",
                    "version": r.get("Version"), "installed": False,
                    "description": r.get("Description"),
                    "aur_votes": r.get("NumVotes"),
                    "popularity": round(r.get("Popularity", 0), 2),
                    "out_of_date": bool(r.get("OutOfDate"))})
        # exact-name matches first, then repo over aur, then votes
        combined.sort(key=lambda r: (
            r["name"] != query,
            r["source"] == "aur",
            -(r.get("aur_votes") or 0)))
        return {"query": query, "results": combined[:clamp(int(limit), 1, 100)],
                "repo_count": len(repo_rows),
                "total": len(combined)}

    # ----- package info ---------------------------------------------------

    @mcp.tool()
    def get_package_info(name: str) -> dict[str, Any]:
        """Detailed info for a package (repo via -Si, else installed via -Qi)."""
        res = run(["pacman", "-Si", name], timeout=15)
        source = "repo"
        if res.get("rc") != 0 or not res["stdout"].strip():
            res = run(["pacman", "-Qi", name], timeout=15)
            source = "installed"
        if res.get("rc") != 0 or not res["stdout"].strip():
            aur = _aur_get("info", {"arg[]": name})
            if isinstance(aur, dict) and aur.get("results"):
                r = aur["results"][0]
                return {"source": "aur", "name": r.get("Name"),
                        "version": r.get("Version"),
                        "description": r.get("Description"),
                        "depends": r.get("Depends", []),
                        "makedepends": r.get("MakeDepends", []),
                        "votes": r.get("NumVotes"),
                        "maintainer": r.get("Maintainer"),
                        "url": r.get("URL")}
            return {"error": f"package not found: {name}"}
        info = _parse_info(res["stdout"])
        keep = ("Name", "Version", "Description", "Architecture", "URL",
                "Licenses", "Groups", "Provides", "Depends On",
                "Optional Deps", "Required By", "Conflicts With", "Replaces",
                "Installed Size", "Download Size", "Packager", "Build Date",
                "Install Date", "Repository", "Validated By")
        return {"source": source,
                "info": {k: info[k] for k in keep if k in info}}

    @mcp.tool()
    def get_package_dependencies(name: str, reverse: bool = False,
                                 depth: int = 1) -> dict[str, Any]:
        """Dependency tree of a package (``pactree``). reverse=True for who-needs-it.

        Args:
            name: package.
            reverse: show packages that depend on it instead.
            depth: tree depth (1–5).
        """
        if not have("pactree"):
            info = get_package_info(name).get("info", {})
            return {"name": name, "depends_on": info.get("Depends On", ""),
                    "optional": info.get("Optional Deps", "")}
        cmd = ["pactree", "-d", str(clamp(int(depth), 1, 5))]
        if reverse:
            cmd.append("-r")
        cmd.append(name)
        res = run(cmd, timeout=15)
        if not res.ok:
            return {"error": res.get("stderr")}
        deps = [l.strip() for l in res["stdout"].splitlines() if l.strip()]
        return {"name": name, "reverse": reverse, "tree": deps[:200]}

    @mcp.tool()
    def get_aur_info(name: str) -> dict[str, Any]:
        """Full AUR metadata for one package (deps, votes, popularity, flags)."""
        data = _aur_get("info", {"arg[]": name})
        if isinstance(data, dict) and data.get("error"):
            return data
        if not data.get("results"):
            return {"error": f"not in AUR: {name}"}
        r = data["results"][0]
        return {k: r.get(k) for k in
                ("Name", "Version", "Description", "URL", "NumVotes",
                 "Popularity", "Maintainer", "OutOfDate", "FirstSubmitted",
                 "LastModified", "Depends", "MakeDepends", "OptDepends",
                 "Conflicts", "Provides", "License", "Keywords")}

    @mcp.tool()
    def query_installed_packages(query: str = "", limit: int = 40) -> dict[str, Any]:
        """List installed packages, optionally filtered by name/description."""
        cmd = ["pacman", "-Qs", query] if query else ["pacman", "-Q"]
        res = run(cmd, timeout=15)
        if not query:
            pkgs = [{"name": l.split()[0], "version": l.split()[1]}
                    for l in res["stdout"].splitlines() if l.strip()]
            return {"count": len(pkgs),
                    "packages": pkgs[:clamp(int(limit), 1, 500)]}
        rows = _parse_pacman_search(res["stdout"])
        return {"query": query, "count": len(rows),
                "packages": rows[:clamp(int(limit), 1, 200)]}

    @mcp.tool()
    def which_package_owns(path: str) -> dict[str, Any]:
        """Which installed package owns a file (``pacman -Qo``)."""
        res = run(["pacman", "-Qo", path], timeout=10)
        return ({"result": res["stdout"].strip()} if res.ok
                else {"error": res.get("stderr", "").strip()})

    @mcp.tool()
    def list_package_files(name: str, limit: int = 60,
                           grep_pattern: str = "") -> dict[str, Any]:
        """Files installed by a package (``pacman -Ql``), bounded/filterable."""
        res = run(["pacman", "-Ql", name], timeout=15)
        if not res.ok:
            return {"error": res.get("stderr", "").strip()}
        files = [l.split(" ", 1)[1] for l in res["stdout"].splitlines()
                 if " " in l]
        if grep_pattern:
            files = [f for f in files if grep_pattern in f]
        return {"name": name, "total": len(files),
                "files": files[:clamp(int(limit), 1, 500)]}

    @mcp.tool()
    def list_orphans() -> dict[str, Any]:
        """Orphaned packages (installed as deps, no longer required)."""
        res = run(["pacman", "-Qtdq"], timeout=10)
        pkgs = [l.strip() for l in res["stdout"].splitlines() if l.strip()]
        return {"orphans": pkgs, "count": len(pkgs),
                "removal_command": ("sudo pacman -Rns " + " ".join(pkgs))
                if pkgs else None}

    @mcp.tool()
    def list_explicit_packages(limit: int = 100,
                               native_only: bool = False) -> dict[str, Any]:
        """Explicitly installed packages (``pacman -Qe/-Qet``). The 'what I chose'."""
        cmd = ["pacman", "-Qet"] if native_only else ["pacman", "-Qe"]
        res = run(cmd, timeout=10)
        pkgs = [{"name": l.split()[0], "version": l.split()[1]}
                for l in res["stdout"].splitlines() if l.strip()]
        return {"count": len(pkgs),
                "packages": pkgs[:clamp(int(limit), 1, 1000)]}

    # ----- updates --------------------------------------------------------

    @mcp.tool()
    def check_updates(include_aur: bool = True) -> dict[str, Any]:
        """Pending updates from repos (``checkupdates``) and AUR (``paru -Qua``).

        Read-only and safe — checkupdates uses a temporary sync db, no root.
        """
        out: dict[str, Any] = {}
        if have("checkupdates"):
            res = run(["checkupdates"], timeout=60)
            # checkupdates exits 2 when there are no updates
            repo = [l for l in res["stdout"].splitlines() if l.strip()]
            out["repo"] = {"count": len(repo), "updates": repo[:200]}
        else:
            out["repo"] = {"error": "checkupdates not installed "
                                    "(pacman-contrib)"}
        if include_aur and have("paru"):
            res = run(["paru", "-Qua"], timeout=60)
            aur = [l for l in res["stdout"].splitlines() if l.strip()]
            out["aur"] = {"count": len(aur), "updates": aur[:200]}
        return out

    @mcp.tool()
    def system_update(aur: bool = False, refresh: bool = True) -> dict[str, Any]:
        """[ACTION] Upgrade the system (pacman -Syu, or paru -Syu with AUR).

        Runs via passwordless sudo if available, else returns the exact command.
        """
        if aur and have("paru"):
            # paru runs as the user and elevates internally; don't sudo-wrap.
            gate = require_actions()
            if gate:
                return gate
            return _paru_run(["paru", "-Syu", "--noconfirm"], timeout=1800)
        flags = "-Syu" if refresh else "-Su"
        return _privileged(["pacman", flags, "--noconfirm"], timeout=1800)

    @mcp.tool()
    def install_packages(names: str) -> dict[str, Any]:
        """[ACTION] Install one or more repo packages (space-separated)."""
        pkgs = names.split()
        if not pkgs:
            return {"error": "no package names given"}
        return _privileged(["pacman", "-S", "--needed", "--noconfirm", *pkgs])

    @mcp.tool()
    def install_aur_package(name: str) -> dict[str, Any]:
        """[ACTION] Install an AUR package via paru (builds in user space)."""
        gate = require_actions()
        if gate:
            return gate
        if not have("paru"):
            return {"error": "paru not installed"}
        return _paru_run(["paru", "-S", "--needed", "--noconfirm", name],
                         timeout=1800)

    @mcp.tool()
    def remove_packages(names: str, recursive: bool = True) -> dict[str, Any]:
        """[ACTION] Build a package-removal command — never auto-executed.

        Per safety policy this only ever returns the exact command for you to
        review and run. recursive=True adds -ns (remove unneeded deps+config).
        """
        pkgs = names.split()
        if not pkgs:
            return {"error": "no package names given"}
        flag = "-Rns" if recursive else "-R"
        return _privileged(["pacman", flag, *pkgs], execute=False)

    # ----- pacman log / mirrors / kernels / cache -------------------------

    @mcp.tool()
    def get_pacman_log(lines: int = 40, action: str = "",
                       grep_pattern: str = "") -> dict[str, Any]:
        """Recent pacman.log entries, optionally filtered by action/regex.

        Args:
            lines: tail size (1–300).
            action: 'installed', 'upgraded', 'removed', 'reinstalled' (or empty).
            grep_pattern: additional regex.
        """
        try:
            text = Path(PACMAN_LOG).read_text(errors="replace")
        except OSError as exc:
            return {"error": str(exc)}
        rows = text.splitlines()
        if action:
            rows = [l for l in rows if f"] {action} " in l]
        if grep_pattern:
            rx = re.compile(grep_pattern, re.IGNORECASE)
            rows = [l for l in rows if rx.search(l)]
        return {"entries": rows[-clamp(int(lines), 1, 300):], "total": len(rows)}

    @mcp.tool()
    def get_mirrorlist() -> dict[str, Any]:
        """Active pacman mirrors (uncommented Server lines from mirrorlist)."""
        out: dict[str, Any] = {}
        for label, path in (("arch", "/etc/pacman.d/mirrorlist"),
                            ("cachyos", "/etc/pacman.d/cachyos-mirrorlist")):
            try:
                servers = [l.split("=", 1)[1].strip()
                           for l in Path(path).read_text().splitlines()
                           if l.strip().startswith("Server")]
                out[label] = servers[:10]
            except OSError:
                continue
        return out or {"note": "no mirrorlist found"}

    @mcp.tool()
    def list_kernels() -> dict[str, Any]:
        """Installed kernel packages and the currently running kernel."""
        res = run(["pacman", "-Q"], timeout=10)
        krx = re.compile(r"^(linux(-[a-z0-9]+)*?)(-headers)?$")
        kernels = []
        for line in res["stdout"].splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            name, ver = parts
            m = krx.match(name)
            if m and (name.startswith("linux")) and "firmware" not in name \
                    and "api" not in name and "tools" not in name:
                kernels.append({"package": name, "version": ver,
                                "headers": bool(m.group(3))})
        running = os.uname().release
        return {"running_kernel": running, "installed": kernels}

    @mcp.tool()
    def get_package_cache_info() -> dict[str, Any]:
        """Size & file count of the pacman package cache (cleanup candidate)."""
        try:
            total = 0
            count = 0
            with os.scandir(PKG_CACHE) as it:
                for e in it:
                    if e.is_file():
                        count += 1
                        total += e.stat().st_size
            return {"path": PKG_CACHE, "files": count,
                    "size_mb": round(total / 1e6, 1),
                    "clean_command": "sudo paccache -rk2  # keep 2 newest"}
        except OSError as exc:
            return {"error": str(exc)}

    @mcp.tool()
    def clean_package_cache(keep: int = 2) -> dict[str, Any]:
        """[ACTION] Clean old cached packages with paccache, keeping N newest."""
        if not have("paccache"):
            return {"error": "paccache not installed (pacman-contrib)"}
        return _privileged(["paccache", "-rk" + str(clamp(int(keep), 0, 10))])
