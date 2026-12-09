"""Cross-platform tmux bootstrap: detect, install, else fall back to bare mode.

tmux buys detach/reattach (``ai ls``, ``ai attach``), sessions that survive a
dropped SSH connection, and remote access from another device. It is the default
session mode for exactly those reasons — but it is an *enhancement*, never a
launch precondition, so nothing here may abort a launch. The resolution order the
launcher implements on top of this module is:

1. ``[session] use_tmux`` in config.toml wins outright, on or off.
2. With no setting, tmux is the default rather than something to opt into.
3. A missing tmux is installed unattended where a package manager can do it.
4. Still missing: fall back to bare mode with a notice. Never fatal.

Step 4 is the reason this module exists. tmux is a C binary, so ``libtmux`` in
``[dependencies]`` supplies only the client library and pip/uv can never install
the binary itself; before this, a non-Windows host without tmux was told to
install it and exited 1, which made a missing enhancement block every launch.

On Windows no package manager installs a tmux unattended: psmux (a native
tmux-compatible multiplexer that answers to ``tmux``) and a tmux under WSL, MSYS2
or Cygwin are installed by hand. So there are deliberately no unattended
candidates for ``win32``; a Windows host with psmux on PATH, or named by
``[tmux] binary``, uses it, and one with neither runs in bare mode.
"""

import contextlib
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import launch_reporter, native_deps, tmux_binary
from .native_deps import Candidate, InstallResult, LoaderRepair, attempt_installs
from .tmux_ownership import classify_new_session_output

# Unattended install candidates per sys.platform, in attempt order. Rootless
# managers come first: an unprivileged host is the common case for the machines
# that need this most (a SageMaker space, a locked-down corporate box), and
# native_deps.needs_root skips the system managers there rather than hanging on
# a password prompt.
_INSTALLERS: dict[str, list[Candidate]] = {
    # No entry for "win32" on purpose: no package manager installs a tmux there
    # unattended (psmux and an MSYS2/WSL tmux are installed by hand), so an empty
    # candidate list produces the honest "no unattended installer" result and the
    # launcher degrades to bare.
    "darwin": [
        ("brew", ["brew", "install", "tmux"]),
        ("conda", ["conda", "install", "-y", "-c", "conda-forge", "tmux"]),
    ],
    "linux": [
        ("micromamba", ["micromamba", "install", "-y", "-c", "conda-forge", "tmux"]),
        ("conda", ["conda", "install", "-y", "-c", "conda-forge", "tmux"]),
        ("brew", ["brew", "install", "tmux"]),
        ("apt-get", ["apt-get", "install", "-y", "tmux"]),
        ("dnf", ["dnf", "install", "-y", "tmux"]),
        ("pacman", ["pacman", "-S", "--noconfirm", "tmux"]),
        ("zypper", ["zypper", "--non-interactive", "install", "tmux"]),
    ],
}

# Manual commands to print when nothing could run unattended. Unlike
# _INSTALLERS these may need sudo/elevation, because a human runs them.
_MANUAL_HINTS: dict[str, tuple[str, ...]] = {
    "win32": (
        "psmux: https://github.com/psmux/psmux # native; answers to tmux",
        "wsl --install                       # then run tmux inside WSL",
        "pacman -S tmux                      # inside MSYS2",
        "(or stay in bare mode: [session] use_tmux = false)",
    ),
    "darwin": ("brew install tmux",),
    "linux": (
        "sudo apt install tmux               # Debian/Ubuntu",
        "sudo dnf install tmux               # Fedora/RHEL",
        "sudo pacman -S tmux                 # Arch",
        "sudo zypper install tmux            # openSUSE",
        "conda install -c conda-forge tmux   # any Linux, no root",
    ),
}


def tmux_present() -> bool:
    """True when the multiplexer executable resolves: ``[tmux] binary``, else ``tmux`` on PATH.

    Presence only. A tmux that resolves but cannot run is a distinct state —
    see :func:`tmux_runs`. A configured binary that does not exist is absent, and
    PATH's tmux is never consulted in its place (:mod:`ai_cli.tmux_binary`).
    """
    return tmux_binary.which() is not None


def tmux_runs(timeout: int = 10) -> bool:
    """True when ``tmux -V`` actually executes.

    Presence on PATH is not the same as working. A hand-placed or half-installed
    build can resolve and then die on a missing shared library (measured on a
    SageMaker space: ``tmux`` on PATH, ``tmux -V`` exiting 127 for want of
    ``libevent_core-2.1.so.7`` after the container filesystem was rebuilt under
    it), which is why ``ai doctor`` reported ``OK tmux`` for a tmux that could
    not start a single session.

    This is THE predicate every tmux decision hangs on. Anything asking
    :func:`tmux_present` instead is asking whether a file exists, which the
    launcher already learned is a different question.
    """
    if not tmux_present():
        return False
    return _tmux_probe("-V", timeout=timeout) is not None


def repair_tmux_loader_path(timeout: int = 15) -> LoaderRepair:
    """Try to make a present-but-unrunnable tmux run, installing nothing.

    Delegates to the generic loader repair, which searches the directories
    around tmux's own install prefix for whatever shared library the loader
    said it could not find. On the machine this was written for, the library was
    sitting in a persistent directory one level below the same prefix the whole
    time — nothing needed installing, only pointing at.

    ``tmux -V`` creates no server, no session and no window, so running it twice
    (once to fail, once to prove the repair) mutates nothing.
    """
    return native_deps.repair_loader_path(tmux_binary.argv("-V"), timeout=timeout)


def install_tmux(timeout: int = 300) -> InstallResult:
    """Attempt one unattended tmux install, returning the outcome.

    Never raises. Verification re-probes by EXECUTING tmux rather than trusting
    the manager's exit status or the binary's mere presence: some managers exit 0
    having only staged an install, and a manager that lands a tmux which cannot
    load its own libraries has not given us a working tmux either.
    """
    return attempt_installs(_INSTALLERS.get(sys.platform, []), verify=tmux_runs, timeout=timeout)


def remediation(result: InstallResult | None = None) -> str:
    """Build the notice shown when tmux is unusable and bare mode takes over.

    Loud but not alarming: bare mode is a working session, so this states what
    was lost, the exact command for *this* OS, and how to make bare permanent —
    the last line matters, because an operator who has chosen bare should not
    keep being told.
    """
    lines = ["tmux is not usable here — launching in bare mode instead."]
    if result is not None and result.detail:
        lines.append(f"  Auto-install did not succeed: {result.detail}")
    lines += [
        "",
        "  Bare mode runs the engine directly. What it costs you:",
        "    - detach/reattach (ai ls, ai attach)",
        "    - a session that survives a dropped SSH connection",
        "    - reaching the session from another device",
        "",
        "  Install tmux with one of:",
    ]
    lines += [f"      {hint}" for hint in _MANUAL_HINTS.get(sys.platform, ("install tmux from your package manager",))]
    lines += [
        "",
        "  Then open a new shell so PATH picks it up.",
        "",
        "  If tmux is installed but cannot load a shared library, the library may",
        "  simply be somewhere the loader was not told to look. Name that directory",
        f"  once and every launch will use it:  export {native_deps.LIBRARY_PATH_OVERRIDE}=/path/to/lib",
        "",
        "  Or make bare mode permanent on this machine and silence this notice:",
        "      [session] use_tmux = false   in ~/.config/ai-cli-utils/config.toml",
    ]
    return "\n".join(lines)


def ensure_tmux(auto_install: bool = True, quiet: bool = False) -> InstallResult:
    """Make tmux usable if it is not, and report whether it now is.

    Which route runs depends on WHY tmux is unusable, and the two are not
    interchangeable:

    * **Does tmux run?** Not "is it on PATH" — that conflation is the whole
      bug, and it is what let a tmux missing a shared library report
      itself healthy through an entire launch.
    * **Absent: attempt one unattended install.** Unchanged; a package manager is
      the only thing that can produce a tmux that is not there.
    * **Present but unrunnable: repair the loader path, and nothing more.** Costs
      one extra ``tmux -V``, installs nothing, mutates nothing outside this
      process's environment, and is what actually fixes the measured failure.

    **A present-but-broken tmux is deliberately NOT sent to a package manager**
    (decided while fixing tmux lost on every restart). A manager cannot be verified to have
    fixed the tmux that will actually run: the broken binary keeps its place on
    PATH, so a freshly installed one elsewhere leaves ``tmux_runs()`` False and
    the launch has paid the manager's full timeout — up to five minutes, on every
    launch, forever — to change nothing. It is also a machine mutation nobody
    asked for, installing a second tmux over one the operator placed by hand. The
    honest answer for that case is the loud remediation below, which names the
    missing library and the directory override that fixes it.

    ``installed=True`` also covers "was already there". Prints the remediation
    notice on failure but never raises and never exits: the caller is mid-launch
    and must be free to continue in bare mode, which is what a False result
    tells it to do.
    """
    # A configured multiplexer that does not exist is refused by name before anything
    # else: installing or repairing PATH's tmux cannot produce the binary the setting
    # names, and running PATH's tmux in its place is exactly what the setting forbids.
    refusal = tmux_binary.resolve().refusal
    if refusal:
        if not quiet:
            launch_reporter.active().warning("tmux", refusal)
        return InstallResult(False, detail=refusal, unusable=True)

    if tmux_runs():
        return InstallResult(True, tool="already-present")

    if tmux_present():
        # Repair runs even under ``auto_install=False``. That flag declines to
        # touch the machine's packages; a loader path installs nothing, so it is
        # not what was refused.
        repair = repair_tmux_loader_path()
        if repair.repaired:
            # Composed from the structured fields rather than passing
            # ``repair.detail`` through, so what a caller reports cannot go blank
            # on a repair that happened to leave its free-text field empty.
            summary = f"{', '.join(repair.missing)} resolved from {', '.join(repair.added_dirs)} via {repair.variable}"
            if not quiet:
                launch_reporter.active().phase("tmux").outcome(f"repaired: {summary}")
            return InstallResult(True, tool="loader-path", detail=summary)

        if not repair.missing:
            # tmux did not answer a version query, and also reported no loader
            # problem. That is NOT evidence it cannot host a session -- an
            # unexpected `-V` output shape produces exactly this state -- so the
            # caller is told "could not confirm", not "unusable", and no
            # remediation is printed for a fault nobody has established.
            return InstallResult(False, detail=repair.detail or "tmux did not report a version")

        failure = InstallResult(False, detail=repair.detail, unusable=True)
        if not quiet:
            launch_reporter.active().warning("tmux", remediation(failure))
        return failure

    result = install_tmux() if auto_install else InstallResult(False, detail="auto-install not attempted")
    if result.installed:
        if not quiet:
            launch_reporter.active().phase("tmux").outcome(f"installed via {result.tool}")
        return result

    if not quiet:
        launch_reporter.active().warning("tmux", remediation(result))
    # Absent from PATH and not installed: positively established, unlike the
    # ambiguous case above.
    return InstallResult(False, tool=result.tool, detail=result.detail, unusable=True)


@dataclass(frozen=True)
class TmuxReport:
    """What a launch actually established about tmux on this machine.

    ``client_version`` and ``server_version`` are deliberately separate fields
    rather than one "tmux version". They are two different processes: a running
    server keeps its own version until every session on it exits, so they
    disagree for the whole duration of an upgrade — and any consumer that parses
    tmux's output is answered by the SERVER. Collapsing them into one number is
    how a mixed install reads as a working one.
    """

    present: bool
    path: str | None = None
    client_version: str | None = None
    server_version: str | None = None
    # False when the caller asked for no version query at all, which is a
    # different state from "asked and got no answer": a bare launch must reach no
    # tmux process whatsoever, so it cannot report a version and must not imply
    # the binary is broken by printing that it has none.
    versions_probed: bool = True
    # Which multiplexer answers to ``tmux``: "tmux", or "psmux" for the native
    # Windows multiplexer that installs itself under that name. Read from ``-V``.
    kind: str = "tmux"
    # Set when ``[tmux] binary`` names an executable that does not exist: the message
    # that refuses it by name. ``present`` is False then, and PATH's tmux was not probed.
    refusal: str | None = None
    server_socket: str | None = None
    server_error: str | None = None

    @property
    def runs(self) -> bool:
        """Present AND able to report its own version. Not the same as present."""
        return self.client_version is not None

    @property
    def server_unreachable(self) -> bool:
        """True when a known client could not query a live server socket."""
        return (
            self.client_version is not None
            and self.server_version is None
            and (self.server_socket is not None or self.server_error is not None)
        )

    @property
    def formats_unexpanded(self) -> bool:
        """True when the running server echoes formats back instead of expanding them.

        Such a build answers ``display-message -p '#{version}'`` with the literal
        ``#version`` — braces stripped, nothing substituted. A real version string
        never contains ``#``, so the marker is unambiguous.
        """
        return _looks_unexpanded(self.server_version)

    @property
    def versions_disagree(self) -> bool:
        """True only when both are known and differ.

        No running server is the normal state of a fresh machine, so an unknown
        server version is not a mismatch — claiming one would make the common
        case look broken.

        A server that does not expand formats is likewise NOT a mismatch, and this
        guard is load-bearing: its ``server_version`` is the literal ``#version``,
        which differs from every real client version, so without the guard the
        launcher refuses with "client is 3.7c but the running server is #version"
        and sends the operator to restart the server. Measured: a freshly started
        server on such a build answers ``#version`` too, so restarting cannot help.
        The broken-format condition has its own detection and its own remedy.
        """
        if self.formats_unexpanded:
            return False
        return (
            self.client_version is not None
            and self.server_version is not None
            and _comparable(self.client_version) != _comparable(self.server_version)
        )

    @property
    def client_is_newer(self) -> bool:
        """True when both versions parse and the client is strictly newer than the running server."""
        if not self.versions_disagree:
            return False
        client_key = parse_version_key(self.client_version)
        server_key = parse_version_key(self.server_version)
        return client_key is not None and server_key is not None and client_key > server_key

    @property
    def upgrade_socket(self) -> str | None:
        """Version-keyed fallback socket when a newer POSIX client faces an older default server."""
        if os.name != "posix" or not self.client_is_newer or not self.client_version:
            return None
        return tmux_binary.upgrade_socket_name(self.client_version)


def _looks_unexpanded(value: str | None) -> bool:
    """True when ``value`` is a format tmux echoed back instead of expanding.

    One predicate, used by both the report and the capability probe, so the
    preflight and the ownership check can never disagree about what counts as
    "expanded".
    """
    return value is not None and "#" in value


def formats_expand_probe(timeout: int = 20, *, runner: "Callable[..., object] | None" = None) -> bool | None:
    """Whether this tmux expands formats, decided with a throwaway session.

    ``True``/``False``, or ``None`` when it could not be determined.

    Needed because format expansion can only be asked of a SERVER, and the normal
    state before a launch is that no server is running yet. Establishing it here
    means a build that cannot expand formats degrades to bare BEFORE a worktree or
    a session exists — the same ordering the version refusal already relies on,
    and the difference between a clean fallback and a failed launch that leaves a
    worktree, a registry entry and a session behind.

    Two implementation details are load-bearing:

    * stdout goes to a FILE, never a pipe. ``new-session -d`` daemonizes a server
      that INHERITS the caller's stdout, so a captured pipe is never closed by the
      surviving daemon and the call blocks indefinitely — measured running past
      600s with a 30s timeout wrapped around it, because the timeout kills the
      direct child while the command substitution keeps waiting on the inherited
      descriptor. Writing to a file removes the shared pipe entirely.
    * the session name carries a random suffix, which is the only reason killing
      it by name without the generation fence is safe: no other process can hold
      that name, so there is no replacement to destroy.

    ``runner`` is injectable for the same reason ``tmux_command`` is elsewhere in
    this package: a test can supply a double without patching the global
    ``subprocess.run``, which would otherwise clobber the suite's own
    real-process guard.
    """
    run = runner if runner is not None else subprocess.run
    name = f"ai-cli-format-probe-{secrets.token_hex(6)}"
    raw: str | None = None
    try:
        with tempfile.TemporaryDirectory() as scratch:
            out_path = Path(scratch) / "new-session.out"
            with out_path.open("w", encoding="utf-8") as handle:
                run(
                    tmux_binary.argv("new-session", "-d", "-s", name, "-P", "-F", "#{session_id}"),
                    stdout=handle,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
            raw = out_path.read_text(encoding="utf-8", errors="replace").strip()
    except (OSError, subprocess.SubprocessError):
        raw = None
    finally:
        # Unconditional: `new-session` can create the session and still fail to
        # answer, so a probe that errored may still have left one behind.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            run(
                tmux_binary.argv("kill-session", "-t", name),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
    if not raw:
        return None
    # Reuse the launcher's own classifier rather than re-deriving the rule here.
    status, _ = classify_new_session_output(raw)
    if status == "ok":
        return True
    if status == "format-not-expanded":
        return False
    return None


def formats_expand(
    timeout: int = 10,
    *,
    allow_probe: bool = False,
    runner: "Callable[..., object] | None" = None,
) -> bool | None:
    """Whether this tmux expands formats. ``None`` when undetermined.

    Asks a RUNNING server, which costs one read-only query and creates nothing.

    ``allow_probe`` is OFF by default, and deliberately so: the throwaway-session
    fallback CREATES a tmux session, and a launch preflight must not do that. It
    added a session-creating call to every launch, which the suite's mocked tmux
    boundary correctly rejected — the guard exists precisely to stop a test
    reaching a real tmux. A diagnostic may opt in; the launch path may not.

    ``None`` means undetermined, and callers must treat it as "do not degrade":
    guessing that formats are broken would trade detach/reattach away on no
    evidence, which is a worse bug than the one this detection exists to catch.
    """
    server = _tmux_probe("display-message", "-p", "#{version}", timeout=timeout)
    if server is not None:
        return not _looks_unexpanded(server)
    if not allow_probe:
        return None
    return formats_expand_probe(timeout=max(timeout, 20), runner=runner)


_NO_SERVER_ERROR_MARKERS = (
    "no server running",
    "no current client",
    "connection refused",
    "no such file or directory",
    "can't find",
)
_INCOMPATIBLE_SERVER_ERROR_MARKERS = (
    "server exited unexpectedly",
    "protocol version mismatch",
)


def _is_no_server_error(stderr: str | None) -> bool:
    if not stderr:
        return False
    lowered = stderr.lower()
    return any(marker in lowered for marker in _NO_SERVER_ERROR_MARKERS)


def _is_incompatible_server_error(stderr: str | None) -> bool:
    if not stderr:
        return False
    lowered = stderr.lower()
    return any(marker in lowered for marker in _INCOMPATIBLE_SERVER_ERROR_MARKERS)


def _default_server_socket() -> str | None:
    """Return the default POSIX tmux server socket path when a socket exists on disk, else None."""
    if os.name != "posix" or not hasattr(os, "getuid"):
        return None
    tmux_env = os.environ.get("TMUX", "").strip()
    if tmux_env:
        candidate = Path(tmux_env.split(",", 1)[0])
    else:
        tmpdir = os.environ.get("TMUX_TMPDIR") or "/tmp"
        candidate = Path(tmpdir) / f"tmux-{os.getuid()}" / "default"
    try:
        return str(candidate) if candidate.is_socket() else None
    except OSError:
        return None


def _probe_command(argv: list[str], timeout: int) -> tuple[str | None, str | None]:
    """Run one bounded probe, returning ``(stripped stdout, stripped stderr)``."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        return None, err or None
    value = (proc.stdout or "").strip()
    return value or None, None


def _tmux_probe_with_error(*args: str, timeout: int) -> tuple[str | None, str | None]:
    try:
        argv = tmux_binary.argv(*args)
    except tmux_binary.TmuxBinaryMissing:
        return None, None
    return _probe_command(argv, timeout)


def _tmux_probe(*args: str, timeout: int) -> str | None:
    """One bounded tmux probe through the resolved executable. None for a missing configured binary."""
    try:
        argv = tmux_binary.argv(*args)
    except tmux_binary.TmuxBinaryMissing:
        return None
    return _probe_output(argv, timeout)


def _probe_output(argv: list[str], timeout: int) -> str | None:
    """Run one bounded probe, returning stripped stdout or None. Never raises."""
    stdout, _ = _probe_command(argv, timeout)
    return stdout


_DEFAULT_PROBE_OUTPUT = _probe_output


_VERSION_TOKEN = re.compile(r"^(?:next-)?\d+\.\d+(?:\.\d+)?[a-z]?(?:-rc\d*)?$")
_PARSED_VERSION = re.compile(r"^(next-)?(\d+)\.(\d+)(?:\.(\d+))?([a-z])?(?:-rc(\d*))?$")


def parse_version_key(version: str | None) -> tuple[int, int, int, int, int, str] | None:
    """Parse a tmux version string into a sortable key, or None when unparseable."""
    if not version or _looks_unexpanded(version):
        return None
    match = _PARSED_VERSION.fullmatch(version.strip())
    if not match:
        return None
    next_prefix, major, minor, patch, letter, rc = match.groups()
    if next_prefix:
        stage, rc_num = -2, 0
    elif rc is not None:
        stage, rc_num = -1, int(rc) if rc else 0
    else:
        stage, rc_num = 0, 0
    return (int(major), int(minor), int(patch or 0), stage, rc_num, letter or "")


def parse_client_version(printed: str) -> str | None:
    """The version token of ``tmux -V`` output, or the raw text when it carries none.

    ``tmux -V`` prints "tmux 3.7c", but a packaged build may append text after the version
    (a port name, a build date). The first token shaped like a version is the version; the
    last token is not, which is how a trailing ``2026-10-13)`` was once reported as one.
    """
    # The first line only: psmux prints a second, human-facing line
    # ("psmux 3.4.0 (<commit> <date>)") that is not part of tmux's -V contract.
    text = printed.strip().splitlines()[0].strip() if printed.strip() else ""
    for token in text.split():
        if _VERSION_TOKEN.match(token.strip("(),;")):
            return token.strip("(),;")
    return text.removeprefix("tmux ").strip() or None


def parse_kind(printed: str) -> str:
    """``"psmux"`` when ``tmux -V`` output carries psmux's provenance line, else ``"tmux"``.

    psmux keeps tmux's first line ("tmux <version>") for tools that parse it and adds
    a second line starting "psmux ", so the second line is the only marker.
    """
    return "psmux" if any(line.strip().startswith("psmux ") for line in printed.splitlines()) else "tmux"


def _comparable(version: str) -> str:
    """``version`` with a trailing ``.0`` dropped, so a server's 3.4.0 matches a client's 3.4."""
    return version[:-2] if version.endswith(".0") and version.count(".") >= 2 else version


def probe(timeout: int = 10, *, query_versions: bool = True) -> TmuxReport:
    """Detect tmux without changing anything. A diagnostic must never block a launch.

    Every failure mode collapses to a missing field rather than an exception: a
    binary on PATH that dies on a missing shared library, a hung invocation, no
    running server. Each is a real state this fleet has hit.

    ``query_versions=False`` reports presence alone and spawns nothing. A bare
    launch must not invoke tmux at all — not even to ask its version — because
    bare mode is precisely the mode that has decided tmux is not involved.
    """
    # Presence through this module's own predicate, not a second `shutil.which`
    # call: one source for "is there a tmux" means the launcher and the report can
    # never disagree, and a caller that has already decided tmux is absent is not
    # made to spawn a probe anyway. A bare launch on a machine that happens to
    # have tmux must still reach no tmux process at all.
    if not tmux_present():
        return TmuxReport(present=False, versions_probed=query_versions, refusal=tmux_binary.resolve().refusal)
    path = tmux_binary.which()
    if not query_versions:
        return TmuxReport(present=True, path=path, versions_probed=False)

    printed = _tmux_probe("-V", timeout=timeout)
    client = parse_client_version(printed) if printed is not None else None
    kind = parse_kind(printed) if printed is not None else "tmux"

    if _probe_output is _DEFAULT_PROBE_OUTPUT:
        server, raw_server_err = _tmux_probe_with_error("display-message", "-p", "#{version}", timeout=timeout)
    else:
        server = _tmux_probe("display-message", "-p", "#{version}", timeout=timeout)
        raw_server_err = None

    server_socket: str | None = None
    server_error: str | None = None
    if client is not None and server is None and not _is_no_server_error(raw_server_err):
        server_socket = _default_server_socket()
        if raw_server_err and (server_socket is not None or _is_incompatible_server_error(raw_server_err)):
            server_error = raw_server_err

    return TmuxReport(
        present=True,
        path=path,
        client_version=client,
        server_version=server,
        kind=kind,
        server_socket=server_socket,
        server_error=server_error,
    )


def report_lines(
    *,
    report: TmuxReport,
    bare: bool,
    reason: str,
    auto_installed: str | None = None,
) -> list[tuple[str, str]]:
    """The launch-time tmux block, as ``(phase, outcome)`` pairs for the launch reporter.

    Answers the operator's actual questions in order: is this session inside
    tmux, which tmux, and did anything get installed on my machine just now. A
    ``"Warning"`` phase is the one line the reporter must show even under --quiet.
    """
    lines: list[tuple[str, str]] = []
    if auto_installed:
        lines.append(("tmux", f"auto-installed via {auto_installed}"))

    if not report.present and report.refusal:
        lines.append(("Warning", report.refusal))
        lines.append(("mode", f"launching bare, the configured multiplexer was not found ({reason})"))
        return lines
    if not report.present:
        lines.append(("mode", f"launching bare, tmux not found on PATH ({reason})"))
        return lines

    if not report.versions_probed:
        # Presence only. Saying "version unavailable" here would report a broken
        # binary when nothing was ever asked.
        lines.append(("tmux", f"found at {report.path} (version not queried)"))
        lines.append(("mode", f"launching bare, not under tmux ({reason})"))
        return lines

    detail = report.client_version or "version unavailable (binary does not run)"
    if report.kind != "tmux":
        detail = f"{report.kind} {detail}"
    lines.append(("tmux", f"{detail} at {report.path}"))

    if report.server_version and not report.formats_unexpanded:
        lines.append(("tmux", f"running server reports {report.server_version}"))
    if report.formats_unexpanded:
        # Naming the observation rather than printing `#version` as if it were a
        # version: the literal IS the finding, and reporting it as a version is
        # what made this look like a mismatch.
        lines.append(
            (
                "tmux",
                "running server does not expand format strings "
                f"(it answered {report.server_version!r} for its own version)",
            )
        )
    if report.versions_disagree:
        lines.append(
            (
                "Warning",
                f"{report.kind} client {report.client_version} ({report.path}) but the running "
                f"server is {report.server_version}. The server answers every "
                f"format query, so it decides compatibility; relaunch every session "
                f"to converge.",
            )
        )
    if report.server_unreachable:
        location = f" at {report.server_socket}" if report.server_socket else ""
        detail_err = f" ({report.server_error})" if report.server_error else ""
        lines.append(
            (
                "Warning",
                f"{report.kind} client {report.client_version} ({report.path}) could not reach the "
                f"running server{location}{detail_err}. Another tmux build is likely hosting the "
                f"server; point PATH or [tmux] binary at the matching tmux executable.",
            )
        )

    if bare:
        lines.append(("mode", f"launching bare, not under tmux ({reason})"))
    else:
        lines.append(("mode", f"launching inside tmux ({reason})"))
    return lines


def config_opts_out(config: dict | None = None) -> bool:
    """True when ``[session] use_tmux = false`` opts this machine out of tmux.

    The config setting is checked before any probe or install, so a machine that
    has said "bare here" is never made to wait on a package manager.
    """
    return (config or {}).get("session", {}).get("use_tmux", True) is False
