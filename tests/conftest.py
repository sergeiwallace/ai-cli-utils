import ast
import contextlib
import functools
import http.server
import io
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import types
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import _pytest.pathlib
import _pytest.tmpdir
import psutil
import pytest
from process_ownership import ReapOutcome, reap_verified_processes, watch_tmux_directory

SUITE_TEMPROOT_NAME = "aipt"
_STATE_SUBDIRECTORIES = {
    "HOME": "home",
    "USERPROFILE": "home",
    "XDG_STATE_HOME": "state",
    "XDG_CONFIG_HOME": "config",
    "XDG_DATA_HOME": "data",
    "XDG_CACHE_HOME": "cache",
    "CLAUDE_CONFIG_DIR": "home/.claude",
    "LOCALAPPDATA": "localappdata",
    "APPDATA": "appdata",
}
_ISOLATION_ERROR = "Cannot isolate pytest user state. Start pytest with a temporary HOME and XDG_STATE_HOME."
_CREDENTIAL_NAME = re.compile(
    r"(^|_)(TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|DSN|COOKIE|KEY)($|_)"
    r"|DATABASE_URL|^DOPPLER_|^AWS_",
    re.IGNORECASE,
)


def _credential_environment_names(environ) -> list[str]:
    """Name the variables whose value is a credential, so none reaches a test process.

    Git reads ``GIT_CONFIG_COUNT`` with its numbered ``GIT_CONFIG_KEY_<n>`` and ``GIT_CONFIG_VALUE_<n>``
    as one set and refuses every command when a numbered entry is missing, so naming any member names them all.
    """
    git_environment_config = re.compile(r"^GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)$")
    names = {name for name in environ if _CREDENTIAL_NAME.search(name)}
    if any(git_environment_config.match(name) for name in names):
        names.update(name for name in environ if git_environment_config.match(name))
    return sorted(names)


def _scrub_credential_environment() -> None:
    for name in _credential_environment_names(os.environ):
        os.environ.pop(name, None)


def _account_home() -> Path:
    """Get the OS account's home independently of the incoming environment."""
    if sys.platform == "win32":
        import ctypes

        # CSIDL_PROFILE resolves the actual Windows profile even if USERPROFILE was overridden.
        profile = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x28, None, 0, profile):
            raise OSError("could not resolve the Windows user profile")
        return Path(profile.value)

    import pwd

    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _state_environment(root: Path) -> dict[str, str]:
    paths = {key: root / child for key, child in _STATE_SUBDIRECTORIES.items()}
    for directory in set(paths.values()):
        directory.mkdir(parents=True, exist_ok=True)
    return {key: str(directory) for key, directory in paths.items()}


def _user_state_breach(root: Path) -> str:
    if not Path.home().resolve().is_relative_to(root):
        return "Path.home() resolved outside the isolation directory."
    for key in _STATE_SUBDIRECTORIES:
        path = Path(os.environ.get(key, ""))
        if not path.is_absolute() or not path.resolve().is_relative_to(root):
            return f"{key} resolved outside the isolation directory."
    return ""


def _bootstrap_user_state() -> tuple[Path, tempfile.TemporaryDirectory, Path]:
    try:
        home = _account_home()
        if not home.is_absolute():
            raise OSError("could not determine the account home")
        home = home.resolve()
        effective_home = Path.home()
        incoming_home = Path(os.environ.get("HOME") or effective_home)
        if not incoming_home.is_absolute() or not effective_home.is_absolute():
            raise pytest.UsageError(f"{_ISOLATION_ERROR} Path.home() is relative.")

        # Keep the short, drive-level pytest temp root on Windows, where the default temp
        # directory is normally inside the real user profile.
        if sys.platform == "win32":
            parent = Path(home.anchor) / SUITE_TEMPROOT_NAME
        else:
            parent = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp")
        parent = parent.resolve()
        if parent.is_relative_to(home):
            raise pytest.UsageError(f"{_ISOLATION_ERROR} The system temp directory is inside the real home.")
        if sys.platform == "win32":
            parent.mkdir(exist_ok=True)
        if any(name.startswith("ai_cli.") for name in sys.modules):
            raise pytest.UsageError(f"{_ISOLATION_ERROR} An ai_cli module was imported before conftest.")
        temporary = tempfile.TemporaryDirectory(prefix="ai-state-", dir=parent)
        root = Path(temporary.name).resolve()
        # Replace startup paths even when pytest was launched with the real account home.
        os.environ.update(_state_environment(root))
        for key in ("HOMEDRIVE", "HOMEPATH", "AI_CLI_CANONICAL_WORKTREE_REGISTRY"):
            os.environ.pop(key, None)
        _scrub_credential_environment()
        if breach := _user_state_breach(root):
            raise pytest.UsageError(f"{_ISOLATION_ERROR} {breach}")
    except (KeyError, OSError, RuntimeError) as exc:
        raise pytest.UsageError(_ISOLATION_ERROR) from exc
    return home, temporary, root


def _loaded_bootstrap() -> types.ModuleType | None:
    """Return the other module object that already ran this file's bootstrap, if any.

    A test that runs ``from tests.conftest import ...`` loads this file a second time
    under another module name (``tests`` is a namespace package). That copy must reuse
    the session's private tree: bootstrapping again would see ``ai_cli`` already imported.
    """
    for module in list(sys.modules.values()):
        if (
            module is not None
            and getattr(module, "__file__", None) == __file__
            and hasattr(module, "_SESSION_STATE_ROOT")
        ):
            return module
    return None


# Conftest and collection import modules with home-derived constants. Install the
# session environment before those imports, then check it again before fixture setup.
def _open_fork_sentinel(state_root: Path) -> tuple[int, tuple[int, int]] | None:
    """Open an unlinked O_CLOEXEC fd whose inode survives fork() and is closed atomically by execve()."""
    if not sys.platform.startswith("linux"):
        return None
    sentinel_path = state_root / f".fork-sentinel-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        fd = os.open(str(sentinel_path), os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        sentinel_path.unlink(missing_ok=True)
        return fd, (st.st_dev, st.st_ino)
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None


_PYTEST_RUN_MARKER_ENV = "AI_CLI_PYTEST_RUN_ID"
_PRIOR_BOOTSTRAP = _loaded_bootstrap()
if _PRIOR_BOOTSTRAP is None:
    _REAL_HOME, _SESSION_STATE_DIRECTORY, _SESSION_STATE_ROOT = _bootstrap_user_state()
    _SESSION_RUN_ID = f"aipt-{os.getpid()}-{secrets.token_hex(8)}"
    os.environ[_PYTEST_RUN_MARKER_ENV] = _SESSION_RUN_ID
    _WORKER_ROOTS_DIR = _SESSION_STATE_ROOT / "worker-roots"
    _FORK_SENTINEL = _open_fork_sentinel(_SESSION_STATE_ROOT)
    try:
        _SESSION_START_TIME = float(psutil.Process(os.getpid()).create_time())
    except (psutil.Error, OSError):
        _SESSION_START_TIME = 0.0
else:
    _REAL_HOME = _PRIOR_BOOTSTRAP._REAL_HOME
    _SESSION_STATE_DIRECTORY = _PRIOR_BOOTSTRAP._SESSION_STATE_DIRECTORY
    _SESSION_STATE_ROOT = _PRIOR_BOOTSTRAP._SESSION_STATE_ROOT
    _SESSION_RUN_ID = getattr(_PRIOR_BOOTSTRAP, "_SESSION_RUN_ID", f"aipt-{os.getpid()}-{secrets.token_hex(8)}")
    _WORKER_ROOTS_DIR = getattr(_PRIOR_BOOTSTRAP, "_WORKER_ROOTS_DIR", _SESSION_STATE_ROOT / "worker-roots")
    _FORK_SENTINEL = getattr(_PRIOR_BOOTSTRAP, "_FORK_SENTINEL", None)
    _SESSION_START_TIME = getattr(_PRIOR_BOOTSTRAP, "_SESSION_START_TIME", 0.0)

import ai_cli.config as _config_module  # noqa: E402
import ai_cli.session as _session_module  # noqa: E402
import ai_cli.session_naming as _session_naming_module  # noqa: E402
import ai_cli.trust as _trust_module  # noqa: E402
from ai_cli.canonical_worktrees import REGISTRY_FILENAME, get_canonical_worktree_registry_path  # noqa: E402
from ai_cli.git_repair import _GIT_TARGETING_VARS  # noqa: E402
from ai_cli.main import _REMOTE_SHELL_PROBE_CMD  # noqa: E402

SESSION_COMMON_WORDS = ("art", "bob", "ken", "max", "may", "sun")


@pytest.fixture(scope="session", autouse=True)
def _offline_word_list():
    from ai_cli import name_list, name_registry

    real_common_words = name_registry.common_words

    def refuse_download(url: str, timeout: float | None = None) -> bytes:
        pytest.fail(
            f"a test tried to download the word list from {url}: stub name_registry.common_words "
            "or pass it an explicit fetch",
            pytrace=False,
        )

    def session_common_words(policy: dict, *, fetch=None, read_only: bool = False) -> frozenset[str]:
        if fetch is None:
            return frozenset(SESSION_COMMON_WORDS)
        return real_common_words(policy, fetch=fetch, read_only=read_only)

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(name_list, "download", refuse_download)
        patcher.setattr(name_registry, "common_words", session_common_words)
        yield


@pytest.fixture(scope="session", autouse=True)
def _verify_user_state_isolation():
    try:
        # Validate the environment first: the production resolver can migrate a legacy directory.
        if breach := _user_state_breach(_SESSION_STATE_ROOT):
            pytest.exit(breach, returncode=pytest.ExitCode.USAGE_ERROR)
        if not _config_module.get_xdg_state_home().resolve().is_relative_to(_SESSION_STATE_ROOT):
            pytest.exit(
                "get_xdg_state_home() resolved outside the isolation directory.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )
    except (OSError, RuntimeError):
        pytest.exit(_ISOLATION_ERROR, returncode=pytest.ExitCode.USAGE_ERROR)


# Several launch tests patch sys.platform for the whole process. Read the interpreter's
# build config first, so a stdlib module first imported under a patched platform (zoneinfo,
# which pydantic imports when the first record loads the output settings) does not go
# looking for that platform's sysconfig data and fail.
sysconfig.get_config_vars()

# Every test gets its own isolated tmux default server directory. A test path that
# slips past its patches resolves tmux's DEFAULT socket, which is the operator's live
# server, and the spawn guard lets read-only queries through by design: a firstmate
# test read the live server's version that way. The directory name carries the owning
# worker's pid so a later run can tell a killed run's leftovers from a live run's.
TMUX_ISOLATION_PREFIX = "aitmx-"

# tmux sockets are AF_UNIX paths under a ~104-byte limit and macOS's $TMPDIR is a long
# /var/folders/<hash>/T/ path, so the short /tmp keeps the socket inside it. Windows has
# no /tmp, and no AF_UNIX tmux either, so tempfile's own default costs nothing there.
TMUX_ISOLATION_PARENT = "/tmp" if Path("/tmp").is_dir() else None

# Taken at import, before any fixture patches them or re-points PATH, so a teardown can
# always reach the private server it is cleaning up, whatever the test left in place.
_REAL_POPEN = subprocess.Popen
_REAL_RMTREE = shutil.rmtree
_TMUX_BINARY = shutil.which("tmux")

# Anything that puts a banner on the operator's screen or scripts their live
# terminal. Guarded at the process boundary rather than per call site because per-call
# discipline has now failed twice here, in two different subsystems: once when one
# test of seven siblings patched the log path but not ``subprocess.run``, so EVERY
# pytest run in this repo raised a real desktop notification, for weeks, and once
# when tests wrote the real iTerm2 profile directory.
#
# ``osascript`` covers both, and on purpose: ``native_banner.py`` uses it for the
# banner and ``iterm2.py:313`` uses it to script the running terminal, which is the
# same kind of escape. ``notify-send`` is the non-macOS branch of the same function,
# so it is reached on Linux AND Windows and is guarded everywhere rather than only
# where it happens to exist.
_DESKTOP_ESCAPE_BINARIES = frozenset({"osascript", "notify-send"})

_PROTECTED_TEST_BINARIES = (
    frozenset({"tmux", "claude", "agy", "agy.exe", "circusd", "circusd.exe", "direnv", "ssh", "mosh"})
    | _DESKTOP_ESCAPE_BINARIES
)

# Programs that RUN a command string handed to them, which is what makes a guard on the
# program name alone insufficient. Measured: a test drove
# ``os.execvp("zsh", ["zsh", "-c", "<real ssh command>; ..."])``, the program was ``zsh``
# and so not protected, ``ssh`` was only a substring of the payload the guard never read,
# and the exec REPLACED the pytest process -- the run ended mid-collection with exit 0, no
# summary and no results, while a real outbound SSH connection was attempted.
#
# Banning the shells themselves was rejected: many tests here legitimately run one (the
# generated engine script, the supervisor, the lease-redirection probes), and a blanket
# ban is the kind of rule that gets switched off or worked around. So a shell stays
# allowed and its command string is inspected instead.
#
# Matched lowercased and without a ``.exe`` suffix, because Windows argv carries the suffix in
# either case: the resolved Git Bash arrives as ``...\usr\bin\bash.EXE``.
_SHELL_PROGRAMS = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ash",
        "ksh",
        "mksh",
        "fish",
        "csh",
        "tcsh",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
    }
)

# A POSIX shell takes its command STRING after an option cluster ending in ``c`` -- ``-c``,
# but also ``-lc`` and ``-ic``, which production uses (``main.py`` builds a mosh remote
# command as ``<shell> -l -c <cmd>``). Anything else after the options is a script PATH,
# which is not a command string and is deliberately not scanned: a path is what the
# supervisor and engine-script tests pass.
_POSIX_SHELL_COMMAND_FLAG = re.compile(r"^-[A-Za-z]*c$")

# The Windows equivalents, compared lowercased. ``-encodedcommand`` takes base64 and so
# cannot be inspected; it is listed anyway so the payload is at least consumed as a
# command rather than mistaken for a script path.
_WINDOWS_SHELL_COMMAND_FLAGS = frozenset({"/c", "/k", "-command", "-encodedcommand"})

# Words inside a shell command string, split on the shell metacharacters that can abut a
# program name. A regex rather than ``shlex.split`` on purpose: shlex leaves ``(ssh`` and
# ``&&ssh`` as single tokens and raises on an unbalanced quote, and a guard that stops
# seeing a hazard because the payload quoting is odd is not a guard.
_SHELL_PAYLOAD_WORD = re.compile(r"[^\s;&|()<>'\"`$={}]+")

# Shell-laundered spawn attempts, recorded as well as refused for the reason the desktop
# escapes are: refusing alone does not report. A caller that swallows the exception --
# ``cli()`` is driven under ``except SystemExit`` and ``except Exception`` in several
# tests -- would otherwise be silently protected and never told.
_protected_spawn_attempts: list[str] = []

# The Windows branch of the same function, which the binary interception above cannot
# see at all. ``notifications._send_os_notification`` raises a toast there
# by calling ``windows_toasts.WindowsToaster.show_toast`` IN-PROCESS -- there is no subprocess to
# intercept, so a test that reaches that branch on Windows puts a real toast on the
# operator's screen while the guard reports nothing. Recorded under this name rather
# than a binary name because it is not a binary.
_DESKTOP_ESCAPE_IMPORT = "windows_toasts"

# Distinguishes "``windows_toasts`` was absent from ``sys.modules``" from "it was present and
# bound to ``None``", which is a real state a failed import can leave behind. ``None``
# would restore as a module that cannot be imported from.
_MISSING = object()

# The two registry keys that hold a persisted ``Path``, lowercased for comparison. Exactly
# the pair ``direnv_setup.refresh_windows_path`` reads and merges into this process.
_WINDOWS_ENVIRONMENT_SUBKEYS = frozenset(
    {
        r"system\currentcontrolset\control\session manager\environment",
        "environment",
    }
)

# Attempts are RECORDED as well as refused, because refusing alone does not report.
# ``notifications._send_os_notification`` wraps its spawn in ``except Exception`` and
# returns a failed result, so the guard's RuntimeError never reaches the test that
# caused it. Prevention without a report is how this class survived for weeks: the
# notification was visible on screen and invisible in the run.
_desktop_escape_attempts: list[str] = []

# iTerm2 is macOS-only, but ``icon_generator._dynamic_profile_dir`` and
# ``layout._dynamic_profile_dir`` both build this path from ``Path.home()`` with no
# platform branch, so an unredirected test creates a stray ``~/Library/...`` tree on
# Windows and Linux too. Guarding it everywhere is therefore correct rather than a
# macOS special case.
_ITERM2_PROFILE_PATH = Path("Library", "Application Support", "iTerm2", "DynamicProfiles")
_REAL_ITERM2_PROFILE_DIR = _REAL_HOME / _ITERM2_PROFILE_PATH
_COLLECTION_ITERM2_PROFILE_DIR = Path.home() / _ITERM2_PROFILE_PATH
_COLLECTION_CANONICAL_WORKTREE_REGISTRY = get_canonical_worktree_registry_path()


def suite_temproot(tempdir: str) -> Path:
    """Return the root this suite's runs keep their pytest temp dirs under.

    Out of the shared ``<tempdir>/pytest-of-<user>`` namespace on every OS. That namespace
    holds the base dir of every pytest run on the host, of every project, so one deletion
    there reaches all of them. A full local run here lost its live ``pytest-N`` base dir
    partway through (every later ``tmp_path`` setup raised ``FileNotFoundError`` from
    pytest's own ``os.scandir``) while no test of this suite deleted it and CI, alone on its
    host, stayed green. Inside this root pytest's numbered dirs, ``.lock`` files and
    retention work unchanged, so concurrent runs of this suite still coordinate exactly as
    pytest intends.

    On Windows the root also sits on the drive anchor, deliberately SHORT:

    Windows still enforces MAX_PATH (260) unless ``LongPathsEnabled`` is set,
    which needs admin and is therefore not available here. Two things make the
    suite's paths unusually long: pytest nests
    ``<temp>/pytest-of-<user>/pytest-N/<test-name>/``, and several tests build a
    Claude Code project directory whose *name* is an entire absolute path with
    every non-alphanumeric byte replaced by ``-`` (see
    ``ai_cli.session_launch.claude_resume._cc_project_dir``, which must keep matching Claude Code's own
    slugify and so cannot be shortened).

    Because that slug embeds the temp path, shortening the root shortens the
    path *twice over* -- once in the real path and again inside the slug. The
    default root here is 40 characters; this one is ~7, which measured a
    reduction from 270 characters (winerror 3) to comfortably under the limit.

    The drive is taken from the default temp dir rather than hardcoded so this
    does not assume ``C:``.
    """
    if sys.platform == "win32":
        return Path(Path(tempdir).anchor) / SUITE_TEMPROOT_NAME
    return Path(tempdir) / SUITE_TEMPROOT_NAME


def _repair_inherited_acl(target: Path, recurse: bool = False) -> None:
    """Re-enable ACL inheritance on ``target`` so Git for Windows can write under it.

    pytest creates ``pytest-of-<user>`` with ``mode=0o700``. CPython implements
    that on Windows as a *protected* DACL: inheritance disabled, with ACEs for
    SYSTEM, Administrators and ``OWNER RIGHTS`` only and NO explicit ACE for the
    current user. Directories git then creates underneath inherit no usable ACE,
    so Git for Windows' own access check refuses them -- ``git init`` and
    ``git clone`` both fail rc=128 with "could not create leading directories
    ... Permission denied". On a host whose domain trust is broken (seen here:
    ``icacls`` prints "The trust relationship between this workstation and the
    primary domain failed") ``OWNER RIGHTS`` does not rescue it.

    Measured remedies, both rc=0 and neither needing admin: ``/inheritance:e``
    and ``/reset``. ``chmod(0o777)`` from Python does NOT work -- on Windows it
    only toggles FILE_ATTRIBUTE_READONLY and cannot rewrite a DACL -- and a
    ``/grant`` of the user SID on a leaf directory alone also left the clone
    failing. Order matters: the repair has to land before any repo is created
    inside the directory, or git has already failed.
    """
    argv = ["icacls", str(target), "/inheritance:e", "/C", "/Q"]
    if recurse:
        argv.insert(3, "/T")
    # Best effort: a failure here leaves the pre-existing breakage in place and
    # the affected tests fail loudly, which is the honest outcome. Never fatal --
    # this runs for every session, and icacls may be absent on a stripped host.
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)


def temp_root_checkout(path: Path) -> Path | None:
    """Return the Git checkout ``path`` sits inside, resolved as the code under test resolves it.

    Tests build fixture repositories under ``tmp_path`` and hand them to code that walks up to a
    repository root. With the temp root itself inside a checkout, that walk leaves the fixture
    and lands on the real repository: a ``--basetemp`` under a linked worktree made ``ai register``
    rewrite the real checkout's ``.beads/config.yaml`` and add worktrees to it.
    """
    resolved = path.expanduser().resolve()
    root = _config_module._project_root(resolved)
    if root != resolved or _config_module._has_valid_git_marker(resolved):
        return root
    return None


def _refuse_temp_root_inside_a_checkout(config) -> None:
    """Stop the run before any test when its temp root would let fixtures reach a real repository."""
    basetemp = config.getoption("basetemp", None)
    if basetemp:
        path, source = Path(basetemp), "--basetemp"
    elif os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        path, source = Path(os.environ["PYTEST_DEBUG_TEMPROOT"]), "PYTEST_DEBUG_TEMPROOT"
    else:
        path, source = Path(tempfile.gettempdir()), "the system temp dir (TMPDIR/TEMP/TMP)"
    resolved = path.expanduser().resolve()
    if (basetemp or os.environ.get("PYTEST_DEBUG_TEMPROOT")) and (
        resolved.is_relative_to(_REAL_HOME) or (basetemp and _REAL_HOME.is_relative_to(resolved))
    ):
        raise pytest.UsageError(f"{source} overlaps the real home. Point it at a temporary directory.")
    if basetemp and _SESSION_STATE_ROOT.is_relative_to(resolved):
        raise pytest.UsageError(f"{source} contains the isolated user state directory. Choose a separate directory.")
    checkout = temp_root_checkout(path)
    if checkout is not None:
        raise pytest.UsageError(
            f"{source} {path} is inside the Git checkout {checkout}. Tests that resolve a repository "
            f"root from a temp dir would reach that real repository. Point it outside any checkout."
        )


def _cleanup_dead_symlinks_beside_a_concurrent_run(root: Path) -> None:
    """pytest's ``cleanup_dead_symlinks``, minus its race with another run sharing ``root``.

    With ``tmp_path_retention_policy = "failed"`` every passing run deletes its own base dir, so
    the root's ``pytest-current`` link is dead after each one. pytest checks that the link is
    dead and then unlinks it. Two runs of this suite ending together in the shared
    :func:`suite_temproot` both pass the check, the slower unlink raises
    ``FileNotFoundError`` from ``pytest_sessionfinish``, and a run whose every test passed
    exits 1. A link another run already removed is the outcome this cleanup wants.
    """
    for left_dir in root.iterdir():
        if left_dir.is_symlink() and not left_dir.resolve().exists():
            left_dir.unlink(missing_ok=True)


def pytest_configure(config):
    """Relocate the temp root to :func:`suite_temproot` before pytest first resolves ``basetemp``.

    On Windows this is also the MAX_PATH half of the Windows fix; the DACL half is handled
    lazily in :func:`_reject_real_agent_processes`.

    ``PYTEST_DEBUG_TEMPROOT`` is pytest's own hook for the root and is read
    lazily when the base temp dir is first needed, so setting it here is early
    enough. It is only set when the operator has not chosen a root themselves, and an
    explicit ``--basetemp`` still wins over it inside pytest. xdist workers and the inner
    pytest runs some tests start inherit it, so their dirs land in the same root.

    Patching pytest to stop requesting ``mode=0o700`` was tried and rejected:
    the mode is hardcoded at five separate call sites in ``_pytest.tmpdir``, and
    ``getbasetemp`` additionally *validates* that the root is not group/world
    accessible (``if (rootdir_stat.st_mode & 0o077) != 0``), so forcing it wide
    fights pytest's own security check.
    """
    _refuse_temp_root_inside_a_checkout(config)
    _configure_run_identity(config)
    # Patch both references. tmpdir imports the helper as a private module attribute.
    _pytest.pathlib.cleanup_dead_symlinks = _cleanup_dead_symlinks_beside_a_concurrent_run
    tmpdir_namespace = cast("dict[str, object]", vars(_pytest.tmpdir))
    tmpdir_namespace["cleanup_dead_symlinks"] = _cleanup_dead_symlinks_beside_a_concurrent_run
    if os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return
    root = suite_temproot(tempfile.gettempdir())
    try:
        if sys.platform == "win32":
            # Default mode: 0o700 would give this root the protected DACL described in
            # _repair_inherited_acl, and everything below it would inherit nothing usable.
            root.mkdir(parents=True, exist_ok=True)
        else:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A shared /tmp lets another user create this name first; pytest's own
            # ownership check covers only the pytest-of-<user> dir inside it.
            st = root.lstat()
            if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
                return
    except OSError:
        return  # fall back to the default root; the ACL repair still applies
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(root)


@pytest.fixture(scope="session", autouse=True)
def _repair_windows_temp_tree(tmp_path_factory):
    """Repair the session's temp roots once, before any test uses them.

    Covers ``pytest-of-<user>`` (the protected parent) and this session's base
    dir. Per-test directories need their own repair -- pytest applies
    ``mode=0o700`` to each of those too, so they do not exist yet here. That is
    handled per test in :func:`_make_tmp_path_deletable`.
    """
    if sys.platform != "win32":
        return
    base = tmp_path_factory.getbasetemp()
    _repair_inherited_acl(base.parent)
    _repair_inherited_acl(base)


def _command_program(command):
    """Return the executable name from a subprocess argument, if present."""
    if isinstance(command, (list, tuple)):
        command = command[0] if command else None
    elif isinstance(command, str):
        command = shlex.split(command)[0] if command else None
    if not command:
        return None
    # PTH119 is suppressed below deliberately: this extracts a program name from
    # an arbitrary subprocess argument, not from a filesystem path, and the two
    # are not interchangeable here. os.fspath may yield bytes, which Path()
    # rejects with TypeError, and this helper backstops every subprocess call in
    # the suite -- raising there would be worse than the lint finding.
    # os.path.basename also returns "" for a trailing-slash argument, where
    # Path().name returns the parent directory name instead.
    return os.path.basename(os.fspath(command))  # noqa: PTH119


def _tmux_argv_is_read_only(command) -> bool:
    """True for a tmux invocation that cannot create a session, server or window.

    The guard below matches on program NAME, which cannot tell `tmux new-session`
    from `tmux -V`. That coarseness is fine until production code legitimately
    needs to ASK tmux something during a launch: the launcher now reports the
    client and the running server's version so an operator can see which tmux a
    session is under, and neither query creates anything at all -- `-V` never
    contacts a server, and `display-message` fails cleanly when none is running.
    Rejecting those made a read-only diagnostic look like the hazard the guard
    exists for, which is a live session leaking out of a test.

    Deliberately an allowlist of exact subcommands, not a denylist: an unknown
    tmux subcommand stays rejected, so this cannot silently widen.
    """
    if isinstance(command, str):
        try:
            argv = shlex.split(command)
        except ValueError:
            return False
    elif isinstance(command, (list, tuple)):
        argv = [str(part) for part in command]
    else:
        return False
    if len(argv) < 2:
        return False
    if argv[1] in {"-V", "display-message", "list-panes"}:
        return True
    return argv[1] == "-S" and len(argv) >= 4 and argv[3] in {"display-message", "list-panes"}


def filesystem_is_case_insensitive(path: Path) -> bool:
    """Does ``path``'s filesystem resolve two spellings to one directory?

    Answered by asking the filesystem, never by guessing from ``sys.platform``: a
    case-insensitive volume can be mounted on Linux and a case-sensitive one on
    macOS, so a platform guess would be wrong in both directions. The probe
    creates one directory and removes it, so it leaves nothing behind.
    """
    probe = path / "aicli-case-probe"
    try:
        probe.mkdir()
    except OSError:
        return False
    try:
        return (path / "AICLI-CASE-PROBE").exists()
    finally:
        with contextlib.suppress(OSError):
            probe.rmdir()


def _case_insensitive_filesystem_impl(path: Path):
    """Fixture body, exposed so its skip contract can be tested directly."""
    if not filesystem_is_case_insensitive(path):
        pytest.skip(f"filesystem at {path} is case-sensitive, so it has no case-alias paths to test")
    yield path


@pytest.fixture
def interactive_terminal(monkeypatch):
    """Launches attach only with a terminal on stdin; the suite's stdin is never one."""

    class _Terminal:
        def isatty(self) -> bool:
            return True

        def __getattr__(self, name):
            return getattr(sys.__stdin__, name)

    monkeypatch.setattr(sys, "stdin", _Terminal())


@pytest.fixture
def case_insensitive_filesystem(tmp_path: Path):
    """Skip at SETUP unless this filesystem aliases case, so nothing gets built.

    A case-alias test used to create a worktree and *then* discover it could not
    run, throwing the checkout away — seconds of I/O on a throttled filesystem,
    every run, on every case-sensitive host.
    Deciding at fixture setup means the test body is never entered.
    """
    yield from _case_insensitive_filesystem_impl(tmp_path)


class _AlwaysUnauthorized(http.server.BaseHTTPRequestHandler):
    """Smallest remote that makes git ask for a credential: answer every request 401."""

    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.end_headers()

    def log_message(self, *args):
        pass  # keep the captured test output readable


@pytest.fixture
def remote_demanding_credentials():
    """Yield the URL of a loopback remote that answers every request with 401.

    This is the real protocol boundary for the credential-prompt containment:
    git reaches its credential step for real, so a test driven through here
    cannot pass by stubbing the behaviour under test. Shared because every
    module that runs unattended git subprocesses against a remote needs it.
    """
    server = http.server.HTTPServer(("127.0.0.1", 0), _AlwaysUnauthorized)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/repo.git"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


#: Prefix on every skip reason that means "tmux itself could not be used here", so the
#: session-level check below can recognise one without pattern-matching English.
#:
#: A plain substring search for "tmux" is NOT good enough, and that is the whole reason
#: this marker exists. Several deliberate skips mention tmux while saying nothing about
#: whether it is installed -- "real tmux server behavior unverified under MSYS2 CI", which
#: fires on Windows where tmux IS provisioned, and "the real-tmux tests need POSIX process
#: semantics, not just a tmux binary". Both would match a naive search and neither is a
#: provisioning problem, so a naive check would fail the Windows job on every run.
TMUX_UNUSABLE_SKIP = "tmux unusable"

#: What to do about it, shared so every tmux-provisioning failure says the same thing.
#: tmux is a HARD requirement of this suite, not an optional one: the tests
#: that drive a real tmux server fail rather than skip without it, and every CI platform
#: installs it explicitly.
TMUX_REQUIRED_REMEDY = (
    "tmux is a hard requirement of this test suite, not an optional one: install tmux and "
    "re-run. Every CI platform provisions it explicitly -- see the CI workflows in .github/workflows/."
)


def tmux_unusable_skip_reason(detail: str) -> str:
    """Format ``detail`` as a skip reason the session-level tmux check recognises."""
    return f"{TMUX_UNUSABLE_SKIP}: {detail}"


def is_tmux_unusable_skip(reason: str) -> bool:
    """Was this skip caused by tmux being unusable, rather than merely about tmux?"""
    return TMUX_UNUSABLE_SKIP in reason


def tmux_runnable() -> tuple[bool, str]:
    """Can ``tmux`` actually be executed here? Returns ``(runnable, reason)``.

    Presence on ``PATH`` is not the same question. A ``tmux`` that resolves but
    cannot start — an extracted bundle whose shared libraries are not on the
    loader path, a binary built against a different libc — makes every real-tmux
    test fail on an empty session list, which reads as a defect in the launch
    path rather than as a broken tool. ``shutil.which`` cannot see that: it stats
    the file and checks the executable bit, and the failure happens later, in the
    dynamic loader. So the probe is to run the thing.

    When it does not run, the PRODUCTION loader repair is applied before giving
    up, for two reasons. It is what `ai c` itself does on the next launch, so
    skipping here while the launcher succeeds would report the suite as unable to
    test a path that in fact works; and it is the only way these tests observe
    the repair against a real tmux server rather than a fixture. The repair installs nothing and only edits this process's environment,
    which real-tmux tests then inherit.

    Shared by every module that gates on a live tmux. It used to be copied per
    module, and the copies had already drifted in what they reported.

    Every failure reason carries :data:`TMUX_UNUSABLE_SKIP`, so a skip taken on one
    is machine-recognisable by :func:`pytest_sessionfinish` below.
    """
    if shutil.which("tmux") is None:
        return False, tmux_unusable_skip_reason("tmux binary not available on PATH")

    def _probe() -> tuple[bool, str]:
        try:
            probe = subprocess.run(["tmux", "-V"], capture_output=True, text=True, timeout=30, check=False)
        except OSError as exc:
            return False, tmux_unusable_skip_reason(f"tmux could not be executed: {exc}")
        except subprocess.TimeoutExpired:
            return False, tmux_unusable_skip_reason("tmux -V timed out")
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout or "").strip().splitlines()
            return False, tmux_unusable_skip_reason(
                f"tmux is on PATH but does not run: {detail[0] if detail else f'exit {probe.returncode}'}"
            )
        return True, ""

    runnable, reason = _probe()
    if runnable:
        return True, ""

    from ai_cli.tmux_setup import repair_tmux_loader_path

    repair = repair_tmux_loader_path()
    if not repair.repaired:
        return False, f"{reason} (loader repair did not help: {repair.detail})"
    return _probe()


#: Every skip this session took because tmux was unusable, as ``(nodeid, reason)``.
_tmux_unusable_skips: list[tuple[str, str]] = []


def _report_skip_reason(report) -> str:
    """The human reason from a skip report, or ``""`` if this is not a skip.

    Shape-tolerant on purpose. pytest represents a skip's ``longrepr`` as a
    ``(path, lineno, "Skipped: <reason>")`` triple, but this suite runs under
    ``-n auto`` and xdist round-trips every report through a serializer, so the
    triple can arrive at the controller as a list. An xfail's ``longrepr`` is
    neither shape.
    """
    longrepr = report.longrepr
    if not report.skipped or not isinstance(longrepr, (tuple, list)) or len(longrepr) != 3:
        return ""
    return str(longrepr[2])


def pytest_runtest_logreport(report):
    """Collect skips caused by an unusable tmux, for :func:`pytest_sessionfinish`."""
    reason = _report_skip_reason(report)
    if reason and is_tmux_unusable_skip(reason):
        _tmux_unusable_skips.append((report.nodeid, reason))


def tmux_skip_regression_message(skips, tmux_is_runnable: bool) -> str | None:
    """Why this run's tmux skips are a coverage regression, or ``None`` if they are not.

    Separated from the hook so the verdict is testable without driving a whole pytest
    session: the interesting part is the pairing of the two inputs, not the plumbing.

    A tmux skip on a host with no usable tmux is correct and reports nothing. The same
    skip on a host where tmux runs fine means the suite quietly covered less than it
    could, and that is the case worth failing on.
    """
    if not skips or not tmux_is_runnable:
        return None
    listed = "\n".join(f"  {nodeid}: {reason}" for nodeid, reason in skips)
    return (
        f"{len(skips)} test(s) skipped for lack of a usable tmux, on a host where tmux DOES run. "
        "That means this run covered less than the last one while looking just as green. It is "
        "the failure mode that hid a twelve-skip divergence until three unrelated tests happened "
        "to fail beside it: either tmux stopped working mid-run, or one of these "
        f"skips is misreporting its cause.\n{listed}"
    )


def _normalize_guard_path(path: str | Path) -> str:
    """Return a canonical, case-normalized filesystem path for root prefix matching."""
    return os.path.normcase(os.path.realpath(str(path))).rstrip("\\/")


def _is_python_executable(token: str) -> bool:
    """Return whether *token* names a Python interpreter executable."""
    base = Path(token).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base.startswith(("python", "pypy"))


_EXECNET_BOOTSTRAP_LINE = "import sys;exec(eval(sys.stdin.readline()))"
_PYTHON_BOOL_FLAGS = frozenset("bBdEiIOqPsSuvx")
_PYTHON_VALUE_FLAGS = frozenset("WX")


def _parse_python_invocation(cmdline: Sequence[str]) -> tuple[str, str, int] | None:
    """Return ``(kind, target, next_index)`` for a Python invocation after parsing interpreter flags."""
    if not cmdline or not _is_python_executable(cmdline[0]):
        return None
    index = 1
    while index < len(cmdline):
        token = cmdline[index]
        if token == "-":
            return ("stdin", "-", index + 1)
        if token == "--":
            if index + 1 < len(cmdline):
                return ("script", cmdline[index + 1], index + 2)
            return None
        if token.startswith("--"):
            if token == "--check-hash-based-pycs":
                index += 2
                continue
            if token.startswith("--check-hash-based-pycs="):
                index += 1
                continue
            return None
        if not token.startswith("-") or len(token) == 1:
            return ("script", token, index + 1)
        flags = token[1:]
        pos = 0
        consumed_next = False
        while pos < len(flags):
            ch = flags[pos]
            if ch in {"c", "m"}:
                rest = flags[pos + 1 :]
                if rest:
                    return (f"-{ch}", rest, index + 1)
                if index + 1 < len(cmdline):
                    return (f"-{ch}", cmdline[index + 1], index + 2)
                return None
            if ch in _PYTHON_VALUE_FLAGS:
                if pos + 1 >= len(flags):
                    consumed_next = True
                break
            if ch in _PYTHON_BOOL_FLAGS:
                pos += 1
                continue
            return None
        index += 2 if consumed_next else 1
    return None


def _cmdline_is_circusd(cmdline: list[str]) -> bool:
    """Return whether *cmdline* invokes a circusd daemon process."""
    if not cmdline:
        return False
    first = Path(cmdline[0]).name.lower()
    if first in {"circusd", "circusd.exe"}:
        return True
    parsed = _parse_python_invocation(cmdline)
    if parsed is None:
        return False
    kind, target, _ = parsed
    if kind == "script":
        return Path(target).name.lower() in {"circusd", "circusd.exe"}
    if kind == "-m":
        return target == "circus.circusd"
    return False


def _path_under_roots(candidate: str, normalized_roots: tuple[str, ...]) -> bool:
    """Return whether *candidate* resolves to one of *normalized_roots* or inside it."""
    if not candidate or not Path(candidate).is_absolute():
        return False
    try:
        resolved = _normalize_guard_path(candidate)
    except (OSError, ValueError):
        return False
    return any(resolved == root or resolved.startswith(root + os.sep) for root in normalized_roots)


def _cmdline_references_roots(cmdline: list[str], roots: tuple[str, ...]) -> bool:
    """Return whether any path-like argument in *cmdline* sits under one of *roots*."""
    normalized_roots = tuple(_normalize_guard_path(root) for root in roots if root)
    if not normalized_roots:
        return False
    for token in cmdline:
        candidates = [token]
        if "=" in token:
            candidates.append(token.split("=", 1)[1])
        for candidate in candidates:
            if candidate.startswith("ipc://"):
                candidate = candidate[len("ipc://") :]
            if _path_under_roots(candidate, normalized_roots):
                return True
    return False


_UV_RUN_VALUE_FLAGS = frozenset(
    {
        "-p",
        "--python",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--index",
        "--default-index",
        "--extra-index-url",
        "--find-links",
        "--env-file",
        "--config-file",
        "--cache-dir",
        "--color",
        "--extra",
        "--group",
        "--only-group",
        "--no-group",
        "--package",
        "--script",
    }
)


_MAX_PYTEST_CODE_BYTES = 256 * 1024
_COVERAGE_RUN_VALUE_FLAGS = frozenset(
    {
        "--concurrency",
        "--context",
        "--data-file",
        "--debug",
        "--include",
        "--omit",
        "--patch",
        "--rcfile",
        "--save-signal",
        "--source",
    }
)


def _python_code_runs_pytest(code: str) -> bool:
    """Return True if *code* imports pytest and invokes ``pytest.main`` or ``console_main``.

    Payloads larger than :data:`_MAX_PYTEST_CODE_BYTES` (256 KiB UTF-8) or containing
    NUL bytes are not parsed and return ``False`` (treated as non-runner) so adversarial
    or huge ``-c`` arguments cannot stall or abort the leak sweep.
    """
    if not code or "\x00" in code or len(code.encode("utf-8")) > _MAX_PYTEST_CODE_BYTES:
        return False
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    pytest_names: set[str] = set()
    main_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_names.add(alias.asname or "pytest")
        elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
            for alias in node.names:
                if alias.name in {"main", "console_main"}:
                    main_names.add(alias.asname or alias.name)
    if not pytest_names and not main_names:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in main_names:
            return True
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in pytest_names
            and func.attr in {"main", "console_main"}
        ):
            return True
    return False


def _coverage_run_target(cmdline: Sequence[str]) -> tuple[str, str] | None:
    """Return ``('-m', mod)`` or ``('script', path)`` for ``coverage run``, else ``None``."""
    if len(cmdline) < 3:
        return None
    first = Path(cmdline[0]).name.lower()
    if first in {"coverage", "coverage.exe"}:
        index = 1
    else:
        parsed = _parse_python_invocation(cmdline)
        if parsed is None:
            return None
        kind, target, next_index = parsed
        if (kind == "-m" and target == "coverage") or (
            kind == "script" and Path(target).name.lower() in {"coverage", "coverage.exe"}
        ):
            index = next_index
        else:
            return None
    if index >= len(cmdline) or cmdline[index] != "run":
        return None
    index += 1
    is_module = False
    while index < len(cmdline):
        token = cmdline[index]
        if token == "--":
            index += 1
            break
        if token in {"-m", "--module"}:
            is_module = True
            index += 1
            continue
        if token in _COVERAGE_RUN_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    if index >= len(cmdline):
        return None
    return ("-m" if is_module else "script", cmdline[index])


def _uv_wrapped_command(cmdline: Sequence[str]) -> list[str] | None:
    """Return the inner command executed by ``uv run ...`` or ``uvx ...``, else ``None``."""
    if len(cmdline) < 2:
        return None
    first = Path(cmdline[0]).name.lower()
    if first in {"uvx", "uvx.exe"}:
        index = 1
    elif first in {"uv", "uv.exe"}:
        index = 1
        while index < len(cmdline) and cmdline[index].startswith("-"):
            token = cmdline[index]
            if token in _UV_RUN_VALUE_FLAGS:
                index += 2
            else:
                index += 1
        if index >= len(cmdline) or cmdline[index] != "run":
            return None
        index += 1
    else:
        return None
    while index < len(cmdline):
        token = cmdline[index]
        if token == "--":
            index += 1
            break
        if token in _UV_RUN_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    return list(cmdline[index:]) if index < len(cmdline) else None


@functools.lru_cache(maxsize=256)
def _cmdline_is_pytest_runner_cached(cmdline: tuple[str, ...]) -> bool:
    if not cmdline:
        return False
    first = Path(cmdline[0]).name.lower()
    if first in {"pytest", "pytest.exe", "py.test", "py.test.exe"}:
        return True
    wrapped = _uv_wrapped_command(cmdline)
    if wrapped:
        return _cmdline_is_pytest_runner_cached(tuple(wrapped))
    cov_target = _coverage_run_target(cmdline)
    if cov_target is not None:
        cov_kind, cov_value = cov_target
        if cov_kind == "-m":
            return cov_value in {"pytest", "pytest.__main__", "py.test", "py.test.__main__"}
        return Path(cov_value).name.lower() in {"pytest", "pytest.exe", "py.test", "py.test.exe"}
    parsed = _parse_python_invocation(cmdline)
    if parsed is None:
        return False
    kind, target, _ = parsed
    if kind == "-m":
        return target in {"pytest", "pytest.__main__", "py.test", "py.test.__main__"}
    if kind == "script":
        return Path(target).name.lower() in {"pytest", "pytest.exe", "py.test", "py.test.exe"}
    if kind == "-c":
        return target.strip() == _EXECNET_BOOTSTRAP_LINE or _python_code_runs_pytest(target)
    return False


def _cmdline_is_pytest_runner(cmdline: Sequence[str]) -> bool:
    """Return whether *cmdline* belongs to pytest, ``uv run``/``coverage run`` pytest, or an execnet worker."""
    return _cmdline_is_pytest_runner_cached(tuple(cmdline))


def _ancestor_pids(pid: int) -> set[int]:
    """Return *pid* and its live ancestor PIDs so a sweep never signals itself."""
    ancestors = {pid}
    try:
        current = psutil.Process(pid)
        for parent in current.parents():
            ancestors.add(parent.pid)
    except (psutil.Error, OSError):
        pass
    return ancestors


_PROCESS_CATEGORY_SHELLS = _SHELL_PROGRAMS
_PROCESS_CATEGORY_TMUX = frozenset({"tmux", "tmux.exe", "psmux", "psmux.exe", "pmux", "pmux.exe"})


def _process_category(cmdline: Sequence[str]) -> str:
    """Map *cmdline* to a fixed non-sensitive process label without echoing arbitrary argv[0]."""
    if not cmdline:
        return "process"
    base = Path(cmdline[0]).name.lower()
    if base in _PROCESS_CATEGORY_SHELLS:
        return "shell"
    if base in _PROCESS_CATEGORY_TMUX:
        return "tmux"
    if _is_python_executable(cmdline[0]):
        return "python"
    tool = base.removesuffix(".exe")
    if tool in {
        "cat",
        "direnv",
        "dolt",
        "git",
        "mosh-client",
        "mosh-server",
        "script",
        "sleep",
        "socat",
        "ssh",
        "tail",
        "timeout",
        "uv",
    }:
        return tool
    return "process"


def _sanitize_owner_test(raw: str | None) -> str | None:
    """Return a validated, non-sensitive pytest nodeid from ``PYTEST_CURRENT_TEST``, or ``None``."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > 240:
        return None
    if ".." in candidate or "=" in candidate or "\\" in candidate:
        return None
    if candidate.startswith("/") or not re.match(
        r"^[A-Za-z0-9_./-]+\.py::[A-Za-z0-9_.\[\]:,@/+ -]+(?: \((?:setup|call|teardown)\))?$",
        candidate,
    ):
        return None
    return candidate


def _infer_owner_test_from_paths(cwd: str, cmdline: Sequence[str], normalized_roots: tuple[str, ...]) -> str | None:
    """Extract a pytest ``tmp_path`` test-directory basename under *normalized_roots*, or ``None``."""
    candidates: list[str] = []
    if cwd:
        candidates.append(cwd)
    for token in cmdline:
        if token and ("/" in token or "\\" in token):
            candidates.append(token)
    for raw_path in candidates:
        try:
            normalized = _normalize_guard_path(raw_path)
        except (OSError, ValueError):
            continue
        for root in normalized_roots:
            if normalized == root or not _path_under_roots(normalized, (root,)):
                continue
            try:
                rel = Path(normalized).relative_to(Path(root))
            except ValueError:
                continue
            for part in rel.parts:
                if re.match(r"^test_[A-Za-z0-9_.-]{1,120}$", part):
                    return f"tmp_dir:{part}"
    return None


def _resolve_owner_test(
    env: dict[str, str], cwd: str, cmdline: Sequence[str], normalized_roots: tuple[str, ...]
) -> str | None:
    """Return the redacted test or fixture identifier that spawned a leaked process."""
    from_env = _sanitize_owner_test(env.get("PYTEST_CURRENT_TEST"))
    if from_env is not None:
        return from_env
    return _infer_owner_test_from_paths(cwd, cmdline, normalized_roots)


def _configure_run_identity(config) -> None:
    """Assign a fresh run id per controller and publish worker state roots before tests run."""
    global _SESSION_RUN_ID
    if hasattr(config, "workerinput"):
        workerinput = getattr(config, "workerinput", None)
        if not isinstance(workerinput, dict):
            raise RuntimeError("xdist worker is missing controller leak-guard registration metadata")
        roots_dir = workerinput.get("ai_cli_worker_roots_dir")
        inherited_run_id = workerinput.get("ai_cli_run_id")
        if (
            not isinstance(roots_dir, str)
            or not roots_dir.strip()
            or not isinstance(inherited_run_id, str)
            or not inherited_run_id.strip()
        ):
            raise RuntimeError("xdist worker is missing controller leak-guard registration metadata")
        worker_id = str(workerinput.get("workerid", os.getpid()))
        target_dir = Path(roots_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"root": _normalize_guard_path(_SESSION_STATE_ROOT)}) + "\n"
        tmp_record = target_dir / f".{worker_id}.{os.getpid()}.tmp"
        tmp_record.write_text(payload, encoding="utf-8")
        tmp_record.replace(target_dir / f"{worker_id}.root")
        _SESSION_RUN_ID = inherited_run_id
        os.environ[_PYTEST_RUN_MARKER_ENV] = inherited_run_id
        return
    _SESSION_RUN_ID = f"aipt-{os.getpid()}-{secrets.token_hex(8)}"
    os.environ[_PYTEST_RUN_MARKER_ENV] = _SESSION_RUN_ID
    _WORKER_ROOTS_DIR.mkdir(parents=True, exist_ok=True)


_RUN_OWNER_RECORD = "pytest-owner.json"


def _record_run_owner(root: Path, run_id: str) -> None:
    """Write which process owns *root*, so a later run can tell when that process is gone."""
    payload = json.dumps({"pid": os.getpid(), "create_time": _SESSION_START_TIME, "run_id": run_id}) + "\n"
    tmp_record = root / f".{_RUN_OWNER_RECORD}.{os.getpid()}.tmp"
    with contextlib.suppress(OSError):
        tmp_record.write_text(payload, encoding="utf-8")
        tmp_record.replace(root / _RUN_OWNER_RECORD)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """Pass this controller's run id and worker-root registry directory to each xdist worker."""
    node.workerinput["ai_cli_run_id"] = _SESSION_RUN_ID
    node.workerinput["ai_cli_worker_roots_dir"] = str(_WORKER_ROOTS_DIR)


@dataclass(frozen=True)
class LeakedProcess:
    """Identity-pinned record for a surviving process started by this pytest run."""

    pid: int
    create_time: float
    category: str
    reason: str
    process: psutil.Process | None = None


def _make_leaked_process(
    *,
    pid: int,
    create_time: float,
    category: str,
    reason: str,
    process: psutil.Process | None = None,
    owner_test: str | None = None,
) -> LeakedProcess:
    """Create a ``LeakedProcess`` carrying optional redacted test attribution."""
    leak = LeakedProcess(pid=pid, create_time=create_time, category=category, reason=reason, process=process)
    object.__setattr__(leak, "owner_test", owner_test)
    return leak


def _own_cmdline() -> list[str]:
    try:
        return list(psutil.Process(os.getpid()).cmdline() or [])
    except (psutil.Error, OSError, SystemError):
        return []


def _own_environ() -> dict[str, str]:
    try:
        return dict(psutil.Process(os.getpid()).environ() or {})
    except (psutil.Error, OSError, SystemError):
        return {}


def _process_has_fork_sentinel(pid: int) -> bool:
    """Return True iff *pid* still holds this process's unlinked O_CLOEXEC fork sentinel fd."""
    if _FORK_SENTINEL is None:
        return False
    fd, expected_id = _FORK_SENTINEL
    try:
        st = Path(f"/proc/{pid}/fd/{fd}").stat()
        return (st.st_dev, st.st_ino) == expected_id
    except OSError:
        return False


def _has_nested_pytest_runner_ancestor(
    proc: psutil.Process,
    stop_pids: set[int],
    *,
    fail_closed: bool = False,
) -> bool:
    """Return True if any live ancestor of *proc* strictly below *stop_pids* is a pytest runner."""
    try:
        parents = proc.parents()
    except (psutil.Error, OSError):
        return fail_closed
    for parent in parents:
        if parent.pid in stop_pids:
            break
        try:
            parent_cmdline = list(parent.cmdline() or [])
        except (psutil.Error, OSError, SystemError):
            if fail_closed:
                return True
            continue
        if _cmdline_is_pytest_runner(parent_cmdline):
            return True
    return False


def _is_descendant_of(proc: psutil.Process, ancestor_pid: int) -> bool:
    """Return True if *ancestor_pid* appears in *proc*'s live parent chain."""
    try:
        return any(parent.pid == ancestor_pid for parent in proc.parents())
    except (psutil.Error, OSError):
        return False


def _descendant_is_owned(proc: psutil.Process, expected_run_id: str, stop_pids: set[int] | None = None) -> bool:
    """Return whether *proc* is safe to signal as an owned descendant of a leaked root."""
    try:
        cmdline = list(proc.cmdline() or [])
    except (psutil.Error, OSError, SystemError):
        return False
    if _cmdline_is_pytest_runner(cmdline):
        return False
    boundary = _ancestor_pids(os.getpid()) if stop_pids is None else stop_pids
    if _has_nested_pytest_runner_ancestor(proc, boundary, fail_closed=True):
        return False
    try:
        env = proc.environ()
    except (psutil.Error, OSError, SystemError):
        return False
    return env.get(_PYTEST_RUN_MARKER_ENV) == expected_run_id


def _process_snapshot(attrs: list[str]):
    """Yield processes with ``info`` filled, skipping one whose read fails because it exited mid-read."""
    for proc in psutil.process_iter():
        try:
            proc.info = proc.as_dict(attrs=attrs)
        except (psutil.Error, OSError, SystemError):
            continue
        yield proc


def find_surviving_pytest_processes(
    roots: tuple[str, ...],
    *,
    run_id: str | None = None,
    exclude_pids: set[int] | None = None,
    min_create_time: float | None = None,
    only_descendants_of_self: bool = False,
    processes=None,
) -> list[LeakedProcess]:
    """Return identity-pinned records for run-owned non-runner processes referencing *roots*.

    Ownership is proved via the inherited ``AI_CLI_PYTEST_RUN_ID`` environment marker
    (any test building a clean ``env={...}`` from scratch must forward that variable to
    participate in the sweep), or on Linux via a direct fork-without-exec child that
    still holds this process's unlinked ``O_CLOEXEC`` fork sentinel fd and matches its
    ``ppid``, ``cmdline``, and ``/proc/<pid>/environ``.

    Known limitations of runner exclusion: indirect outer wrappers such as ``tox``/``nox``
    (whose command lines do not identify pytest directly, though their child pytest
    processes and subtrees are still excluded) and double-forked ``circusd --daemon``
    processes started under nested runners that never load this conftest and detach from
    its parent chain while keeping the outer run marker remain outside the exclusion
    boundary.
    """
    normalized_roots = tuple(_normalize_guard_path(root) for root in roots if root)
    expected_run_id = _SESSION_RUN_ID if run_id is None else run_id
    if not normalized_roots or not expected_run_id:
        return []
    if min_create_time is None and processes is None and _SESSION_START_TIME > 0:
        min_create_time = _SESSION_START_TIME - 1.0
    own_pid = os.getpid()
    own_argv = _own_cmdline() if processes is None else []
    own_env = _own_environ() if processes is None else {}
    own_ancestors = _ancestor_pids(own_pid)
    excluded = set(exclude_pids or ()) | own_ancestors
    matches: list[LeakedProcess] = []
    iterator = processes if processes is not None else _process_snapshot(["pid", "cmdline", "status", "create_time"])
    for proc in iterator:
        try:
            if isinstance(proc, dict):
                pid = int(proc["pid"])
                cmdline = list(proc.get("cmdline") or [])
                status = proc.get("status")
                create_time = float(proc.get("create_time") or 0.0)
                cwd = str(proc.get("cwd") or "")
                env = proc.get("environ") or {}
                raw_ppid = proc.get("ppid")
                ppid = int(raw_ppid) if raw_ppid is not None else None
                fork_match_argv = list(proc.get("own_cmdline") or own_argv)
                fork_match_env = dict(proc.get("own_environ") or own_env)
                has_fork_sentinel = bool(proc.get("fork_sentinel", False))
                dict_ancestor_cmdlines = list(proc.get("ancestor_cmdlines") or [])
                dict_ancestor_pids: set[int] = {int(anc) for anc in (proc.get("ancestor_pids") or ())}
                if ppid is not None:
                    dict_ancestor_pids.add(ppid)
                handle = proc.get("process")
            else:
                info = getattr(proc, "info", {})
                pid = int(info["pid"])
                cmdline = list(info.get("cmdline") or [])
                status = info.get("status")
                raw_create = info.get("create_time")
                create_time = float(raw_create) if isinstance(raw_create, (int, float)) else float(proc.create_time())
                try:
                    env = proc.environ()
                except (psutil.Error, OSError, SystemError):
                    env = {}
                try:
                    cwd = proc.cwd() or ""
                except (psutil.Error, OSError):
                    cwd = ""
                ppid = None
                with contextlib.suppress(psutil.Error, OSError):
                    ppid = proc.ppid()
                fork_match_argv = own_argv
                fork_match_env = own_env
                has_fork_sentinel = _process_has_fork_sentinel(pid)
                dict_ancestor_cmdlines = []
                dict_ancestor_pids = set()
                handle = proc
        except (psutil.Error, KeyError, TypeError, ValueError, OSError):
            continue
        if pid in excluded or status == psutil.STATUS_ZOMBIE:
            continue
        by_cmdline = _cmdline_references_roots(cmdline, normalized_roots)
        by_cwd = _path_under_roots(cwd, normalized_roots)
        is_fork_only = (
            sys.platform.startswith("linux")
            and ppid == own_pid
            and has_fork_sentinel
            and bool(fork_match_argv)
            and cmdline == fork_match_argv
            and bool(fork_match_env)
            and env == fork_match_env
        )
        if not (by_cmdline or by_cwd or is_fork_only):
            continue
        has_marker = env.get(_PYTEST_RUN_MARKER_ENV) == expected_run_id
        if not (has_marker or is_fork_only):
            continue
        if only_descendants_of_self and not is_fork_only:
            if isinstance(proc, dict):
                if own_pid not in dict_ancestor_pids:
                    continue
            elif handle is None or not _is_descendant_of(handle, own_pid):
                continue
        if min_create_time is not None and create_time > 0.0 and create_time < min_create_time:
            continue
        if _cmdline_is_circusd(cmdline):
            continue
        if not is_fork_only:
            if _cmdline_is_pytest_runner(cmdline):
                continue
            if any(_cmdline_is_pytest_runner(anc_cmd) for anc_cmd in dict_ancestor_cmdlines):
                continue
            if handle is not None and _has_nested_pytest_runner_ancestor(handle, own_ancestors):
                continue
        if by_cmdline and by_cwd:
            reason = "cmdline+cwd"
        elif by_cmdline:
            reason = "cmdline"
        elif by_cwd:
            reason = "cwd"
        else:
            reason = "fork-child"
        matches.append(
            _make_leaked_process(
                pid=pid,
                create_time=create_time,
                category=_process_category(cmdline),
                reason=reason,
                process=handle,
                owner_test=_resolve_owner_test(env, cwd, cmdline, normalized_roots),
            )
        )
    if processes is None:
        matches.extend(_unmatched_spawning_parents(matches, own_pid, excluded, normalized_roots))
    return sorted(matches, key=lambda item: item.pid)


def _unmatched_spawning_parents(
    matches: Sequence[LeakedProcess],
    own_pid: int,
    excluded: set[int],
    normalized_roots: tuple[str, ...] = (),
) -> list[LeakedProcess]:
    """Return this run's spawned processes the scan missed that are parents of a matched leak.

    A Windows virtual-environment ``python.exe`` is a launcher that starts the base interpreter
    as its child, so a leaked tree is launcher, interpreter, launcher, interpreter. A failed
    read of the top launcher alone dropped it from the scan while its children matched, and the
    report then named every process but the one the test spawned.
    """
    known = {leak.pid for leak in matches}
    found: list[LeakedProcess] = []
    for leak in matches:
        if leak.process is None:
            continue
        try:
            parents = leak.process.parents()
        except (psutil.Error, OSError):
            continue
        for parent in parents:
            if parent.pid in excluded:
                break
            if parent.pid in known:
                continue
            try:
                cmdline = list(parent.cmdline() or [])
                create_time = float(parent.create_time())
            except (psutil.Error, OSError, SystemError):
                continue
            if (
                _cmdline_is_pytest_runner(cmdline)
                or _cmdline_is_circusd(cmdline)
                or not _is_descendant_of(parent, own_pid)
            ):
                break
            try:
                parent_env = parent.environ()
            except (psutil.Error, OSError, SystemError):
                parent_env = {}
            try:
                parent_cwd = parent.cwd() or ""
            except (psutil.Error, OSError):
                parent_cwd = ""
            owner_test = _resolve_owner_test(parent_env, parent_cwd, cmdline, normalized_roots) or getattr(
                leak, "owner_test", None
            )
            known.add(parent.pid)
            found.append(
                _make_leaked_process(
                    pid=parent.pid,
                    create_time=create_time,
                    category=_process_category(cmdline),
                    reason="parent of a leaked process",
                    process=parent,
                    owner_test=owner_test,
                )
            )
    return found


def reap_surviving_pytest_processes(
    leaks: Sequence[LeakedProcess],
    *,
    run_id: str | None = None,
) -> ReapOutcome:
    """Stop every identity-pinned leaked pytest-tree process and owned descendants without killpg."""
    handles = [leak.process for leak in leaks if leak.process is not None]
    if not handles:
        return ReapOutcome(survivors=[], unconfirmed=[])
    expected = {leak.pid: leak.create_time for leak in leaks if leak.process is not None and leak.create_time > 0.0}
    expected_run_id = _SESSION_RUN_ID if run_id is None else run_id
    stop_pids = _ancestor_pids(os.getpid())
    return reap_verified_processes(
        handles,
        expected_create_times=expected or None,
        predicate=lambda proc: _descendant_is_owned(proc, expected_run_id, stop_pids=stop_pids),
    )


def process_leak_failure_message(
    leaks: Sequence[LeakedProcess],
    *,
    outcome: ReapOutcome | None = None,
) -> str | None:
    """Format a redacted failure message for leaked pytest-tree processes, or ``None``."""
    if not leaks:
        return None
    survivors = outcome.survivors if outcome is not None else []
    unconfirmed = outcome.unconfirmed if outcome is not None else []
    lines = [
        f"  pid {leak.pid}: {leak.category} (matched via {leak.reason}) [owner: {getattr(leak, 'owner_test', None) or 'unknown'}]"
        for leak in leaks
    ]
    if survivors:
        survivor_pids = ", ".join(str(proc.pid) for proc in survivors)
        lines.append(f"  survivors still alive after reap: {survivor_pids}")
    if unconfirmed:
        unconfirmed_pids = ", ".join(str(proc.pid) for proc in unconfirmed)
        lines.append(f"  unconfirmed (access denied during reap): {unconfirmed_pids}")
    listed = "\n".join(lines)
    status_phrase = (
        "survived the test run (reap incomplete)"
        if (survivors or unconfirmed)
        else "survived the test run and were reaped"
    )
    return (
        f"{len(leaks)} pytest-tree process(es) {status_phrase}. "
        "Own subprocess trees with process_ownership.owned_process / watch_tmux_directory "
        "so every child group and private tmux server ends at teardown:\n"
        f"{listed}"
    )


_worker_state_roots: list[str] = []
_worker_leak_messages: list[str] = []


def _read_registered_worker_roots(roots_dir: Path) -> list[str]:
    """Read validated absolute worker state roots from ``*.root`` JSON records."""
    roots: list[str] = []
    if not roots_dir.is_dir():
        return roots
    for entry in sorted(roots_dir.glob("*.root")):
        try:
            raw = entry.read_text(encoding="utf-8")
            if "\x00" in raw or not raw.endswith("\n"):
                continue
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                continue
            root = payload.get("root")
            if not isinstance(root, str) or not root or "\x00" in root:
                continue
            root_path = Path(root)
            if not root_path.is_absolute() or not root_path.name.startswith("ai-state-"):
                continue
            normalized = _normalize_guard_path(root_path)
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            continue
        if normalized not in roots:
            roots.append(normalized)
    return roots


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """Collect each xdist worker's isolated state root and leak reports for controller-level sweeps."""
    workeroutput = getattr(node, "workeroutput", None)
    if isinstance(workeroutput, dict):
        root = workeroutput.get("ai_cli_state_root")
        if isinstance(root, str) and root and "\x00" not in root:
            root_path = Path(root)
            if root_path.is_absolute() and root_path.name.startswith("ai-state-"):
                with contextlib.suppress(OSError, ValueError):
                    normalized = _normalize_guard_path(root_path)
                    if normalized not in _worker_state_roots:
                        _worker_state_roots.append(normalized)
        leak_msg = workeroutput.get("ai_cli_process_leak_message")
        if isinstance(leak_msg, str) and leak_msg:
            _worker_leak_messages.append(leak_msg)


def _session_circusd_roots(config) -> tuple[str, ...]:
    """Return the temp and isolated-state roots owned by this process."""
    roots: list[str] = [_normalize_guard_path(_SESSION_STATE_ROOT)]
    tmp_factory = getattr(config, "_tmp_path_factory", None)
    basetemp = getattr(tmp_factory, "_basetemp", None)
    if basetemp is not None:
        normalized_base = _normalize_guard_path(basetemp)
        if normalized_base not in roots:
            roots.append(normalized_base)
    return tuple(roots)


def _session_sweep_roots(config) -> tuple[str, ...]:
    """Return all session roots for controller-level sweeps, including pre-registered xdist workers."""
    roots = list(_session_circusd_roots(config))
    if not hasattr(config, "workerinput"):
        for worker_root in _worker_state_roots:
            if worker_root not in roots:
                roots.append(worker_root)
        for worker_root in _read_registered_worker_roots(_WORKER_ROOTS_DIR):
            if worker_root not in roots:
                roots.append(worker_root)
    return tuple(roots)


class CircusdLeak(tuple):
    """Two-tuple ``(pid, cmdline)`` that also pins ``psutil.Process`` identity from discovery."""

    create_time: float
    process: psutil.Process | None

    def __new__(
        cls,
        pid: int,
        cmdline: list[str],
        *,
        create_time: float = 0.0,
        process: psutil.Process | None = None,
    ):
        obj = super().__new__(cls, (pid, cmdline))
        obj.create_time = create_time
        obj.process = process
        return obj


def find_surviving_pytest_circusd(
    roots: tuple[str, ...],
    *,
    run_id: str | None = None,
    processes=None,
) -> list[tuple[int, list[str]]]:
    """Return identity-pinned ``(pid, cmdline)`` records for live run-owned circusd daemons."""
    if not roots:
        return []
    own_pid = os.getpid()
    own_ancestors = _ancestor_pids(own_pid)
    expected_run_id = _SESSION_RUN_ID if run_id is None else run_id
    matches: list[tuple[int, list[str]]] = []
    iterator = processes if processes is not None else _process_snapshot(["pid", "cmdline", "create_time"])
    for proc in iterator:
        try:
            if isinstance(proc, dict):
                pid = int(proc["pid"])
                cmdline = list(proc.get("cmdline") or [])
                has_env_field = "environ" in proc
                env = proc.get("environ")
                create_time = float(proc.get("create_time") or 0.0)
                dict_ancestor_cmdlines = list(proc.get("ancestor_cmdlines") or [])
                handle = proc.get("process")
            else:
                info = getattr(proc, "info", {})
                pid = int(info["pid"])
                cmdline = list(info.get("cmdline") or [])
                raw_create = info.get("create_time")
                create_time = float(raw_create) if isinstance(raw_create, (int, float)) else float(proc.create_time())
                has_env_field = True
                try:
                    env = proc.environ()
                except (psutil.Error, OSError, SystemError):
                    env = {}
                dict_ancestor_cmdlines = []
                handle = proc
        except (psutil.Error, KeyError, TypeError, ValueError, OSError):
            continue
        if pid == own_pid:
            continue
        if (
            (processes is None or has_env_field)
            and expected_run_id
            and (env or {}).get(_PYTEST_RUN_MARKER_ENV) != expected_run_id
        ):
            continue
        if _cmdline_is_circusd(cmdline) and _cmdline_references_roots(cmdline, roots):
            if any(_cmdline_is_pytest_runner(anc_cmd) for anc_cmd in dict_ancestor_cmdlines):
                continue
            if handle is not None and _has_nested_pytest_runner_ancestor(handle, own_ancestors):
                continue
            matches.append(CircusdLeak(pid, cmdline, create_time=create_time, process=handle))
    return sorted(matches, key=lambda item: item[0])


def reap_surviving_pytest_circusd(
    leaks: Sequence[tuple[int, list[str]]],
    *,
    run_id: str | None = None,
) -> ReapOutcome:
    """Stop every identity-pinned leaked pytest circusd daemon and owned children without killpg."""
    handles: list[psutil.Process] = []
    expected_create_times: dict[int, float] = {}
    for leak in leaks:
        if not isinstance(leak, CircusdLeak) or leak.process is None or leak.create_time <= 0.0:
            raise TypeError("reap_surviving_pytest_circusd requires identity-pinned CircusdLeak records")
        pid = int(leak[0])
        handles.append(leak.process)
        expected_create_times[pid] = leak.create_time
    if not handles:
        return ReapOutcome(survivors=[], unconfirmed=[])
    expected_run_id = _SESSION_RUN_ID if run_id is None else run_id
    stop_pids = _ancestor_pids(os.getpid())
    return reap_verified_processes(
        handles,
        expected_create_times=expected_create_times,
        predicate=lambda proc: _descendant_is_owned(proc, expected_run_id, stop_pids=stop_pids),
    )


def circusd_leak_failure_message(
    leaks: Sequence[tuple[int, list[str]]],
    *,
    outcome: ReapOutcome | None = None,
) -> str | None:
    """Format a redacted failure message for leaked pytest circusd daemons, or ``None``."""
    if not leaks:
        return None
    survivors = outcome.survivors if outcome is not None else []
    unconfirmed = outcome.unconfirmed if outcome is not None else []
    lines = [f"  pid {pid}: circusd" for pid, _cmdline in leaks]
    if survivors:
        lines.append(f"  survivors still alive after reap: {', '.join(str(proc.pid) for proc in survivors)}")
    if unconfirmed:
        lines.append(f"  unconfirmed (access denied during reap): {', '.join(str(proc.pid) for proc in unconfirmed)}")
    listed = "\n".join(lines)
    status_phrase = (
        "survived the test run (reap incomplete)"
        if (survivors or unconfirmed)
        else "survived the test run and were reaped"
    )
    return (
        f"{len(leaks)} pytest-path circusd daemon(s) {status_phrase}. "
        "Stop any test-owned circusd and its watchers at teardown via "
        "managed_circusd / stop_circusd_by_pidfile, or mock _ensure_circusd / subprocess.Popen:\n"
        f"{listed}"
    )


def _dead_run_owner(root: Path) -> str | None:
    """Return the run id of *root*'s owner when its record proves that process has exited."""
    try:
        payload = json.loads((root / _RUN_OWNER_RECORD).read_text(encoding="utf-8"))
        pid = int(payload["pid"])
        create_time = float(payload["create_time"])
        run_id = payload["run_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(run_id, str) or not run_id or pid <= 0 or create_time <= 0.0:
        return None
    try:
        if abs(psutil.Process(pid).create_time() - create_time) < 1.0:
            return None
    except psutil.NoSuchProcess:
        return run_id
    except (psutil.Error, OSError):
        return None
    return run_id


def agy_scratch_prefix() -> str:
    """The name prefix of the scratch directory an agy bridge test makes."""
    return ".agy-test-"


def agy_scratch_base() -> Path | None:
    """Where an agy bridge test makes its scratch: outside ``/tmp`` and ``/run``, which the bridge refuses."""
    for base in (Path.cwd().resolve(), Path.home().resolve()):
        if not (base.is_relative_to(Path("/tmp")) or base.is_relative_to(Path("/run"))):
            return base
    return None


def record_run_owner(root: Path) -> None:
    """Mark *root* as this process's, so the next run removes it if this one is killed first."""
    _record_run_owner(root, _SESSION_RUN_ID)


def sweep_dead_run_roots(parent: Path, *, keep: tuple[str, ...] = (), pattern: str = "ai-state-*") -> list[Path]:
    """Stop the circusd daemons a killed run left under its state root, then remove the root.

    A run that dies before session teardown never reaches its own leak guard, so the
    next run does the cleanup for it. Only a root whose owner record names an exited
    process is touched; a root with no readable record is left alone. ``pattern`` picks
    the roots: the state roots by default, or the agy bridge scratch a test made.
    """
    removed: list[Path] = []
    try:
        candidates = sorted(parent.glob(pattern))
    except OSError:
        return removed
    for root in candidates:
        if not root.is_dir() or _normalize_guard_path(root) in keep:
            continue
        run_id = _dead_run_owner(root)
        if run_id is None:
            continue
        roots = (_normalize_guard_path(root),)
        leaks = find_surviving_pytest_circusd(roots, run_id=run_id)
        if leaks:
            outcome = reap_surviving_pytest_circusd(leaks, run_id=run_id)
            if outcome.survivors or outcome.unconfirmed:
                continue
        shutil.rmtree(root, ignore_errors=True)
        if not root.exists():
            removed.append(root)
    return removed


def pytest_sessionstart(session):
    """Record this run as its state root's owner, then clean up after earlier runs that were killed."""
    _record_run_owner(_SESSION_STATE_ROOT, _SESSION_RUN_ID)
    if hasattr(session.config, "workerinput"):
        return
    removed = sweep_dead_run_roots(_SESSION_STATE_ROOT.parent, keep=_session_circusd_roots(session.config))
    scratch_base = agy_scratch_base()
    if scratch_base is not None:
        removed += sweep_dead_run_roots(scratch_base, pattern=f"{agy_scratch_prefix()}*")
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if removed and reporter is not None:
        reporter.write_line(f"removed {len(removed)} state root(s) left by earlier runs that were killed")


@pytest.fixture(scope="session", autouse=True)
def _fail_on_leaked_circusd(request):
    """Fail and reap if any circusd daemon referencing this session's roots survives."""
    yield
    leaks = find_surviving_pytest_circusd(_session_circusd_roots(request.config))
    if not leaks:
        return
    outcome = reap_surviving_pytest_circusd(leaks)
    message = circusd_leak_failure_message(leaks, outcome=outcome)
    if message is not None:
        pytest.fail(message)


def _run_sessionfinish_guards(session) -> None:
    """Execute worker or controller leak/skip guards after all fixture teardown completes."""
    if hasattr(session.config, "workerinput"):
        worker_roots = _session_circusd_roots(session.config)
        worker_leaks = find_surviving_pytest_processes(worker_roots, only_descendants_of_self=True)
        worker_leak_message: str | None = None
        if worker_leaks:
            worker_outcome = reap_surviving_pytest_processes(worker_leaks)
            worker_leak_message = process_leak_failure_message(worker_leaks, outcome=worker_outcome)
        workeroutput = getattr(session.config, "workeroutput", None)
        if isinstance(workeroutput, dict):
            workeroutput["ai_cli_state_root"] = str(_SESSION_STATE_ROOT)
            if worker_leak_message is not None:
                workeroutput["ai_cli_process_leak_message"] = worker_leak_message
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    tmux_message = tmux_skip_regression_message(_tmux_unusable_skips, tmux_runnable()[0])
    if tmux_message is not None:
        if reporter is not None:
            reporter.write_sep("=", "tmux coverage regression", red=True, bold=True)
            reporter.write_line(tmux_message)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if _worker_leak_messages:
        if reporter is not None:
            reporter.write_sep("=", "leaked pytest-tree processes (worker)", red=True, bold=True)
            for msg in _worker_leak_messages:
                reporter.write_line(msg)
        _worker_leak_messages.clear()
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    sweep_roots = _session_sweep_roots(session.config)
    leaks = find_surviving_pytest_circusd(sweep_roots)
    if leaks:
        circusd_outcome = reap_surviving_pytest_circusd(leaks)
        circusd_message = circusd_leak_failure_message(leaks, outcome=circusd_outcome)
        if circusd_message is not None:
            if reporter is not None:
                reporter.write_sep("=", "leaked pytest circusd daemon", red=True, bold=True)
                reporter.write_line(circusd_message)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
    proc_leaks = find_surviving_pytest_processes(sweep_roots)
    if proc_leaks:
        outcome = reap_surviving_pytest_processes(proc_leaks)
        proc_message = process_leak_failure_message(proc_leaks, outcome=outcome)
        if proc_message is not None:
            if reporter is not None:
                reporter.write_sep("=", "leaked pytest-tree processes", red=True, bold=True)
                reporter.write_line(proc_message)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """Fail a run that skipped tmux tests despite tmux being usable or leaked processes.

    Session-scoped rather than per test because the signal is a COUNT: each individual
    skip looks reasonable in isolation, and it is only the total moving between two runs
    of the same commit that reveals coverage was lost.

    Under ``-n auto`` this must decide on the controller alone. Workers each see only
    their own shard, and the controller receives every worker's reports, so a worker
    deciding would report a fraction of the truth and set an exit status xdist does not
    use for the run's verdict.

    ``wrapper=True, trylast=True`` makes this the innermost wrapper around pytest's
    runner teardown so the ``finally`` block always runs after pending fixture
    finalizers finish (even if a finalizer raises on an early stop) and before xdist
    transmits ``workeroutput`` or the terminal reporter prints its summary.

    ``tmux_runnable`` is probed here rather than at import so the cost -- a real
    subprocess -- is paid only by a run that has something to decide.
    """
    active_exc: BaseException | None = None
    try:
        return (yield)
    except BaseException as exc:
        active_exc = exc
        raise
    finally:
        try:
            _run_sessionfinish_guards(session)
        except Exception as guard_exc:
            if active_exc is not None:
                raise BaseExceptionGroup(
                    "session teardown and leak guard both raised",
                    [active_exc, guard_exc],
                ) from active_exc
            raise


def _command_argv(command) -> list[str]:
    """Return ``command`` as an argv list, however subprocess was handed it."""
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command]
    if isinstance(command, str):
        try:
            return shlex.split(command)
        except ValueError:
            return command.split()
    return []


def shell_command_payloads(argv) -> list[str]:
    """Command STRINGS this argv hands a shell to run, in argv order.

    Only the argument of a command-string option is returned. A script path is not a
    command string and is excluded on purpose -- ``zsh -o NO_BG_NICE /tmp/supervisor`` and
    ``bash script.sh`` are how several tests here run a generated script, and scanning a
    path would charge them for the directory they happen to sit in.

    Exposed (not underscore-private) so the extraction can be tested directly rather than
    only observed through a refusal.
    """
    tokens = _command_argv(argv)
    payloads = []
    for index, token in enumerate(tokens[1:], start=1):
        is_command_flag = _POSIX_SHELL_COMMAND_FLAG.match(token) or token.lower() in _WINDOWS_SHELL_COMMAND_FLAGS
        if is_command_flag and index + 1 < len(tokens):
            payloads.append(tokens[index + 1])
    return payloads


def _test_temp_roots() -> tuple[str, ...]:
    """Every root a pytest temp directory can live under, as real paths.

    ``PYTEST_DEBUG_TEMPROOT`` is included because :func:`pytest_configure` relocates the
    root, and on Windows to a short path on the drive anchor, which is NOT under
    ``tempfile.gettempdir()``.
    """
    roots = [tempfile.gettempdir()]
    relocated = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    if relocated:
        roots.append(relocated)
    # normcase as well as realpath: Windows paths compare case-insensitively, and a drive
    # letter reaches this in both spellings (``C:\aipt`` from the relocated root,
    # ``c:\aipt\...`` from a resolved stub). A case-sensitive comparison would call a stub
    # inside the temp tree the operator's own binary and refuse a legitimate test.
    return tuple(os.path.normcase(os.path.realpath(root)) for root in roots)


def payload_word_reaches_a_real_binary(word: str) -> bool:
    """Would a shell running ``word`` reach a binary outside this run's temp tree?

    The question the guard actually needs, and the reason it is not simply "does the payload
    mention a protected name". Tests here legitimately run a protected NAME through a shell
    after putting their own stub on a clean PATH -- ``test_session_launch_shell_resolution``
    writes a ``claude`` and a ``direnv`` into a temp bin directory and drives the generated
    launch command through the interpreter it chose, which is the only way that path is
    observed end to end. Refusing those would be a regression wearing a guard's clothes, the
    same trap :func:`_tmux_argv_is_read_only` exists to avoid for ``tmux -V``.

    Resolution mirrors what the shell itself would do: a word carrying a separator is used as
    the path it is, a bare name goes through ``PATH`` as the test has set it. An unresolvable
    name is not a hazard, because the shell could not run it either.
    """
    looks_like_path = os.sep in word or (os.altsep is not None and os.altsep in word)
    resolved = word if looks_like_path else shutil.which(word)
    if resolved is None:
        return False
    try:
        real = os.path.normcase(os.path.realpath(resolved))
    except OSError:
        return True  # cannot prove it is a stub, so treat it as the operator's own
    return not any(real.startswith(root + os.sep) for root in _test_temp_roots())


def shell_payload_protected_binary(program, argv, allowed_binaries=frozenset()) -> str | None:
    """The protected binary a shell's command string would really run, or ``None``.

    This is the shell-payload half of the guard: the program is allowed, the string it is
    told to run is not. Matching is on each word's BASENAME, so ``/usr/bin/ssh`` and a
    bare ``ssh`` are the same finding, and each candidate is then checked against
    :func:`payload_word_reaches_a_real_binary` so a test's own stub stays usable.

    ``allowed_binaries`` is honoured exactly as it is for a direct spawn -- a ``real_tmux``
    test may drive tmux through a shell for the same reason it may drive it directly.
    """
    if program is None or program.lower().removesuffix(".exe") not in _SHELL_PROGRAMS:
        return None
    protected = _PROTECTED_TEST_BINARIES - allowed_binaries
    for payload in shell_command_payloads(argv):
        for word in _SHELL_PAYLOAD_WORD.findall(payload):
            name = os.path.basename(word)  # noqa: PTH119 -- a shell word, not a filesystem path
            if name in protected and payload_word_reaches_a_real_binary(word):
                return name
    return None


def _reject_real_agent_process(command, allowed_binaries=frozenset(), argv=None):
    """Fail loudly when a test reaches a real agent, transport, or tmux boundary.

    ``argv`` carries the full argument vector when the caller cannot pass it as
    ``command``: ``os.execvp`` takes the program and the argv as two separate arguments, so
    the guard would otherwise see only ``zsh`` and never the ``-c`` string that is the
    whole hazard: a shell whose ``-c`` payload runs a protected binary.
    """
    program = _command_program(command)
    if program == "tmux" and _tmux_argv_is_read_only(command):
        return
    if program in _DESKTOP_ESCAPE_BINARIES - allowed_binaries:
        _desktop_escape_attempts.append(program)
        raise RuntimeError(
            f"test attempted to reach the operator's desktop through a real `{program}` process. "
            "Patch subprocess.run (or the notifier itself), not only the paths it writes: "
            "redirecting the log while leaving the spawn live is exactly how one test put a "
            "banner on the screen on every run for weeks. Asserting a notification WOULD be sent "
            "is fine -- do it against a mock."
        )
    if program in _PROTECTED_TEST_BINARIES - allowed_binaries:
        raise RuntimeError(
            f"test attempted to spawn a real `{program}` process — "
            "mock subprocess.run, subprocess.Popen, or os.execvp explicitly in this test"
        )
    laundered = shell_payload_protected_binary(program, argv if argv is not None else command, allowed_binaries)
    if laundered:
        _protected_spawn_attempts.append(laundered)
        raise RuntimeError(
            f"test attempted to run a real `{laundered}` through a `{program}` command string. "
            "A shell is allowed here; using one as a laundering route to a protected binary is "
            "not. Measured: an os.execvp of a shell whose -c payload ran ssh "
            "REPLACED the pytest process, so the run ended mid-collection with exit 0, no "
            "summary and no results, and a real outbound connection was attempted. Mock "
            "subprocess.run, subprocess.Popen or os.execvp explicitly in this test."
        )


class _RefusingToast:
    """Stands in for ``windows_toasts.Toast``; holds what a toast would have shown."""

    def __init__(self, text_fields=None, **kwargs):
        self.text_fields = list(text_fields or [])
        self.launch_action = kwargs.get("launch_action")


class _RefusingWindowsToaster:
    """Stands in for ``windows_toasts.WindowsToaster`` so a Windows toast is refused and recorded."""

    def __init__(self, application_text: str) -> None:
        self.application_text = application_text

    def show_toast(self, toast) -> None:
        """Refuse the toast the way :func:`_reject_real_agent_process` refuses a spawn.

        ``RuntimeError`` rather than ``ImportError`` on purpose: an ``ImportError`` would
        read as "library missing" and hide that a test reached the live branch. The
        ``RuntimeError`` is caught by ``_send_os_notification`` and reported as a failed
        result, and the record below is what the teardown check turns into a test failure.
        """
        del toast
        _desktop_escape_attempts.append(_DESKTOP_ESCAPE_IMPORT)
        raise RuntimeError(
            "test attempted to reach the operator's desktop through a real Windows toast. "
            "This branch takes no subprocess, so patch `ai_cli.notifications` itself (or "
            "the windows_toasts import) rather than a spawn boundary. Asserting a notification "
            "WOULD be sent is fine -- do it against a mock."
        )


class _RefusingInteractableWindowsToaster(_RefusingWindowsToaster):
    """Stands in for ``windows_toasts.InteractableWindowsToaster``, the toaster a configured AUMID selects."""

    def __init__(self, application_text: str, notifier_aumid: str | None = None) -> None:
        super().__init__(application_text)
        self.notifier_aumid = notifier_aumid


@pytest.fixture(scope="session", autouse=True)
def _refuse_real_windows_toasts():
    """Shadow ``windows_toasts`` for the whole run so the Windows toast branch cannot fire.

    Installed unconditionally, on every platform, for the same reason the binary guard
    is: the branch is selected by ``sys.platform``, and tests force that value in order
    to exercise the Windows path from a Mac or Linux host. Gating this on the host OS
    would leave the branch unguarded on the one platform where it is the live one.

    Shadowing rather than ``setdefault``: on Windows the real module is installed and
    would otherwise win and raise a real toast. Elsewhere the import would fail, which
    reports "library missing" and hides that the live branch was reached.
    """
    stub = types.ModuleType(_DESKTOP_ESCAPE_IMPORT)
    stub.Toast = _RefusingToast  # type: ignore[attr-defined]
    stub.WindowsToaster = _RefusingWindowsToaster  # type: ignore[attr-defined]
    stub.InteractableWindowsToaster = _RefusingInteractableWindowsToaster  # type: ignore[attr-defined]
    saved = sys.modules.get(_DESKTOP_ESCAPE_IMPORT, _MISSING)
    sys.modules[_DESKTOP_ESCAPE_IMPORT] = stub
    try:
        yield stub
    finally:
        if saved is _MISSING:
            del sys.modules[_DESKTOP_ESCAPE_IMPORT]
        else:
            sys.modules[_DESKTOP_ESCAPE_IMPORT] = cast(types.ModuleType, saved)


@pytest.fixture(scope="session", autouse=True)
def _refuse_real_windows_registry_reads():
    """Shadow ``winreg`` for the whole run so no test can reread the real PATH.

    ``direnv_setup.refresh_windows_path`` is the sole consumer. It exists to merge the
    machine's persisted ``Path`` into THIS process after an installer wrote the registry
    rather than the environment -- so it mutates ``os.environ["PATH"]`` as its whole
    purpose. On the launch path that runs inside ``ensure_direnv``, and a launch test
    that blanket-mocks ``subprocess.run`` to succeed makes every package manager "exit
    0", which is what carries the real registry into a test process' own PATH.

    That produced an order-dependent, Windows-only failure. The mutation is not undone
    unless the test happens to wrap ``os.environ`` in a restoring ``patch.dict``, so the
    FIRST launch test to run in an xdist worker changed PATH for every later test in it.
    A test asserting that the environment it set is the environment forwarded to ``tmux
    new-session`` then passed or failed purely on whether it drew that first slot --
    green on the same commit one run later.

    Refusing the read, rather than the mutation, is what makes this total: with both
    registry roots unreadable the function takes its own documented "unreadable
    registry" branch and returns False without touching PATH. Refusing quietly, unlike
    the desktop-escape guards, because reading a registry key harms nobody -- there is
    no escape to report, only a shared mutable to keep out of the suite.

    Only the two environment subkeys are refused, and every other key is handed to the
    real module. ``winreg`` is shared with the standard library and with dependencies --
    ``mimetypes`` and ``webbrowser`` both reach for it on Windows -- and any of them
    importing it late enough to see this stub would get an unrelated, hard-to-place
    failure from a blanket refusal. Narrowing to the keys that carry PATH leaves the
    guard total for the hazard and invisible to everything else.

    Installed only where a real ``winreg`` exists, because that is the only place a real
    registry can be read. On a host without one, a forced ``sys.platform == "win32"``
    already reaches the consumer's own "no winreg" branch, so there is nothing to refuse.
    A stub there would also lie: dependencies treat "``import winreg`` succeeds" as "this
    is Windows". ``dateutil.tz.win`` (python-dateutil 4) does ``import winreg`` and then
    calls ``winreg.ConnectRegistry`` at import time, so a POSIX-side stub turned its
    documented ImportError into an AttributeError inside any test that first imported
    ``freezegun``. Tests that want the Windows branch inject their own fake
    (``monkeypatch.setitem(sys.modules, "winreg", ...)``), which wins on every host.
    """
    try:
        import winreg as real
    except ImportError:
        yield None
        return

    def _open_key(root, subkey, *args, **kwargs):
        if str(subkey).lower() in _WINDOWS_ENVIRONMENT_SUBKEYS:
            raise OSError(f"{subkey!r} is shadowed in tests; inject a fake winreg to exercise this branch")
        return vars(real)["OpenKey"](root, subkey, *args, **kwargs)

    stub = types.ModuleType("winreg")
    for name in dir(real):
        if not name.startswith("__"):
            setattr(stub, name, getattr(real, name))
    stub.OpenKey = _open_key  # type: ignore[attr-defined]
    stub.OpenKeyEx = _open_key  # type: ignore[attr-defined]
    saved = sys.modules.get("winreg", _MISSING)
    sys.modules["winreg"] = stub
    try:
        yield stub
    finally:
        if saved is _MISSING:
            del sys.modules["winreg"]
        else:
            sys.modules["winreg"] = cast(types.ModuleType, saved)


def _retire_tmux_isolation_dir(tmux_tmpdir: Path) -> None:
    """Kill every tmux server listening under ``tmux_tmpdir``, then remove it. Never raises.

    tmux puts the default socket at ``<TMUX_TMPDIR>/tmux-<uid>/default``, so a socket
    exists here only if something under test started a server with a bare ``tmux``.
    """
    if _TMUX_BINARY is not None:
        for socket in tmux_tmpdir.glob("tmux-*/*"):
            try:
                killer = _REAL_POPEN(
                    [_TMUX_BINARY, "-S", str(socket), "kill-server"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                continue
            try:
                killer.wait(timeout=30)
            except subprocess.TimeoutExpired:
                killer.kill()
                killer.wait()
    _REAL_RMTREE(tmux_tmpdir, ignore_errors=True)


def _tmux_isolation_dir_owner(entry: Path) -> int | None:
    """The pid in a :data:`TMUX_ISOLATION_PREFIX` directory's name, or ``None`` if it is not one."""
    owner = entry.name.removeprefix(TMUX_ISOLATION_PREFIX).split("-", 1)[0]
    if not owner.isdigit():
        return None
    try:
        st = entry.lstat()
    except OSError:
        return None
    # Another user's directory, or a symlink planted in a shared /tmp, is never ours to reap.
    if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        return None
    return int(owner)


@pytest.fixture(scope="session", autouse=True)
def _reap_tmux_isolation_dirs_of_killed_runs():
    """Kill the private tmux servers a killed run left behind, before this run starts.

    A killed run skips every teardown, so :func:`_isolate_tmux_default_server` cannot
    clean up after it. Only a directory whose owning pid is gone is touched: other
    suites run concurrently on the same host, and their servers are live.
    """
    parent = Path(TMUX_ISOLATION_PARENT or tempfile.gettempdir())
    for entry in parent.glob(f"{TMUX_ISOLATION_PREFIX}*"):
        owner = _tmux_isolation_dir_owner(entry)
        if owner is not None and not psutil.pid_exists(owner):
            _retire_tmux_isolation_dir(entry)


@pytest.fixture(autouse=True)
def _isolate_tmux_default_server(request, monkeypatch):
    """Point tmux's default server at a private, per-test directory.

    ``TMUX`` is removed as well as ``TMUX_TMPDIR`` redirected, because a run started
    inside a tmux pane inherits ``TMUX``, which names the operator's socket outright and
    wins over ``TMUX_TMPDIR``. Tests that drive a real server pass ``-S <socket>`` and
    are unaffected. Any server a bare ``tmux`` call starts lives only as long as the test.
    """
    tmux_tmpdir = Path(tempfile.mkdtemp(prefix=f"{TMUX_ISOLATION_PREFIX}{os.getpid()}-", dir=TMUX_ISOLATION_PARENT))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmpdir))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    if request.node.get_closest_marker("real_tmux") and os.name == "posix":
        with watch_tmux_directory(tmux_tmpdir):
            yield tmux_tmpdir
    else:
        try:
            yield tmux_tmpdir
        finally:
            _retire_tmux_isolation_dir(tmux_tmpdir)


@pytest.fixture(autouse=True)
def _reject_real_agent_processes(request, monkeypatch):
    """Prevent test launches from creating live tmux/agent processes.

    Session-launch tests that patch ``os.execvp`` must also patch ``subprocess.run``
    when execution can reach the detached tmux creation step.  These outer patches
    allow explicit test-level ``patch(...)`` calls to replace them, while turning a
    missed mock into a clear failure instead of an orphaned live session.
    """
    # subprocess.run and subprocess.Popen both need the real_tmux allowance —
    # the isolated-socket integration tests use `run` for the tmux_server
    # fixture's own teardown cleanup (`tmux -S <sock> kill-server`, which runs
    # after each test's own tighter-scoped mocks have already exited) and
    # libtmux itself uses `Popen` internally for every tmux command it issues
    # against that same isolated socket. execvp is deliberately excluded even
    # for real_tmux tests: every test in that suite already self-mocks
    # os.execvp (a real execvp("tmux", ...) call never returns on success, so
    # letting one slip through would silently replace the pytest worker
    # process instead of failing loudly), and libtmux never calls it.
    allowed: set[str] = set()
    if request.node.get_closest_marker("real_tmux"):
        allowed.add("tmux")
    if request.node.get_closest_marker("real_circusd"):
        allowed.update({"circusd", "circusd.exe"})
    allowed_binaries = frozenset(allowed)
    real_run = subprocess.run
    real_popen = subprocess.Popen
    real_execvp = os.execvp
    repaired: list[bool] = []

    def repair_temp_acl_for_git(command) -> None:
        """On Windows, fix this test's temp-dir DACL the first time it runs git.

        Deliberately lazy and keyed on git, because the repair costs an
        ``icacls`` process and only git needs it: measured unconditionally per
        test it roughly doubled a fast test file's runtime (26s -> 56s), while
        the tests that actually shell out to git are a small minority.

        Why it is needed at all: pytest creates every temp directory with
        ``mode=0o700``, which CPython implements on Windows as a protected DACL
        naming no ACE for the current user, so Git for Windows cannot create
        anything underneath it (see :func:`_repair_inherited_acl`). Repairing the
        session roots is not sufficient -- each per-test directory is protected
        in its own right.
        """
        if sys.platform != "win32" or repaired or _command_program(command) != "git":
            return
        repaired.append(True)
        if "tmp_path" in request.fixturenames:
            _repair_inherited_acl(request.getfixturevalue("tmp_path"), recurse=True)

    def guarded_run(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        _reject_real_agent_process(command, allowed_binaries)
        repair_temp_acl_for_git(command)
        return real_run(*args, **kwargs)

    def guarded_popen(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        _reject_real_agent_process(command, allowed_binaries)
        repair_temp_acl_for_git(command)
        return real_popen(*args, **kwargs)

    def guarded_execvp(*args, **kwargs):
        command = args[0] if args else kwargs.get("file")
        # execvp's argv is its SECOND argument, and it carries the -c payload the
        # program name alone cannot reveal.
        argv = args[1] if len(args) > 1 else kwargs.get("args")
        _reject_real_agent_process(command, argv=argv)
        return real_execvp(*args, **kwargs)

    # Share the test's undo stack: a separate patch context can exit before
    # monkeypatch restores a test override, resurrecting this expired guard with
    # the previous test's allowances. Reverse restoration on one stack leaves
    # the original process boundaries in place for the next test.
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=guarded_run))
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=guarded_popen))
    monkeypatch.setattr(os, "execvp", MagicMock(side_effect=guarded_execvp))


@pytest.fixture(autouse=True)
def _windows_handoff_is_an_exec(monkeypatch):
    """Hand the launcher's Windows run-and-wait handoff to ``os.execvp``.

    ``session_launch.terminal._exec_handoff`` runs its program as a waited-for child on Windows, which
    has no exec. The suite's launch tests intercept the handoff by patching
    ``os.execvp``, so this routes it there, and every such test intercepts it on
    Windows, or with ``sys.platform`` faked as Windows, too. Looked up at call time,
    so a test's own ``os.execvp`` patch applies. Tests of the Windows handoff itself
    put back the function they imported.
    """
    from ai_cli.session_launch import terminal as launch_terminal

    monkeypatch.setattr(launch_terminal, "_run_on_this_console", lambda file, args: os.execvp(file, args))


@pytest.fixture(autouse=True)
def _installed_build_reads_this_migration_format(monkeypatch):
    """Report the installed ``ai`` as current, so no migration test probes or updates the real tool.

    A test of the probe or the update path replaces this with its own stub.
    """
    from ai_cli import session_migrate_cli
    from ai_cli.session_migrate import MIGRATION_FORMAT

    monkeypatch.setattr(session_migrate_cli, "_installed_migration_format", lambda: ("ai", MIGRATION_FORMAT))


@pytest.fixture
def expect_desktop_escape():
    """Opt out of the teardown check below, for tests that DRIVE the guard on purpose.

    Returns the record so a test can assert what was attempted. Requesting this fixture
    is what suppresses the failure, checked by name rather than by fixture finalisation
    order, because that order is not something to bet a guard on -- which is also why
    this fixture has no teardown of its own to sequence.
    """
    return _desktop_escape_attempts


@pytest.fixture(autouse=True)
def _fail_on_desktop_escape(request):
    """Fail any test that tried to put a banner on the operator's screen.

    The refusal in :func:`_reject_real_agent_process` is the prevention; this is the
    report. Both are needed: ``notifications._send_os_notification`` catches
    ``Exception`` and returns a failed result, so a test that reaches it would be
    silently protected and never told. A guard that prevents without reporting leaves
    the next author free to write the same mistake.
    """
    _desktop_escape_attempts.clear()
    yield
    attempted = list(_desktop_escape_attempts)
    _desktop_escape_attempts.clear()
    if "expect_desktop_escape" in request.fixturenames:
        return
    assert not attempted, (
        f"this test tried to spawn {sorted(set(attempted))} and reach the operator's desktop. "
        "The spawn was refused, so nothing appeared on screen -- but patch the notifier or "
        "subprocess.run in the test rather than relying on this guard. Patching only the paths "
        "the notifier writes is not enough: that is exactly how a banner reached the screen on every run."
    )


@pytest.fixture
def expect_protected_spawn():
    """Opt out of the laundered-spawn report below, for tests that DRIVE that guard.

    Returns the record so a test can assert what was attempted. Requesting the fixture is
    what suppresses the failure, checked by name rather than by finalisation order, for the
    reason :func:`expect_desktop_escape` is.
    """
    return _protected_spawn_attempts


@pytest.fixture(autouse=True)
def _fail_on_laundered_protected_spawn(request):
    """Fail any test that ran a protected binary through a shell command string.

    The refusal in :func:`_reject_real_agent_process` is the prevention; this is the report,
    and both are needed for the same reason they are for the desktop escapes: the refusal
    travels as a ``RuntimeError`` through code that catches broadly, so a test can be
    silently protected and never told it wrote the mistake.
    """
    _protected_spawn_attempts.clear()
    yield
    attempted = list(_protected_spawn_attempts)
    _protected_spawn_attempts.clear()
    if "expect_protected_spawn" in request.fixturenames:
        return
    assert not attempted, (
        f"this test asked a shell to run {sorted(set(attempted))}, which is a protected binary. "
        "The spawn was refused, so nothing real was reached -- but mock subprocess.run, "
        "subprocess.Popen or os.execvp in the test rather than relying on this guard. An "
        "unrefused one replaces the pytest process and the run reports success with no results."
    )


def snapshot_tree(path: Path) -> dict[str, tuple[int, int]] | None:
    """Fingerprint every entry under ``path``, or return None when it does not exist.

    Returns a mapping of POSIX-relative name to ``(size, mtime_ns)``. ``None`` is a
    distinct answer from ``{}`` on purpose: "the directory is absent" and "the
    directory exists and is empty" are different states, and a test that merely
    *creates* the real iTerm2 profile directory has already polluted the machine
    even though it wrote no profile into it.

    Exposed (not underscore-private) so the guard's detection logic can be tested
    directly rather than only observed in passing.
    """
    if not path.is_dir():
        return None
    snapshot: dict[str, tuple[int, int]] = {}
    for entry in sorted(path.rglob("*")):
        try:
            stat = entry.stat()
        except OSError:
            # Vanished mid-walk: record a sentinel so it still counts as a difference.
            snapshot[entry.relative_to(path).as_posix()] = (-1, -1)
            continue
        snapshot[entry.relative_to(path).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def describe_tree_change(
    before: dict[str, tuple[int, int]] | None,
    after: dict[str, tuple[int, int]] | None,
) -> str:
    """Describe how two :func:`snapshot_tree` results differ; "" when identical."""
    if before == after:
        return ""
    if before is None:
        return "directory did not exist before the test and does now"
    if after is None:
        return "directory existed before the test and was removed"
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(name for name in set(before) & set(after) if before[name] != after[name])
    parts = []
    if added:
        parts.append(f"added {added}")
    if removed:
        parts.append(f"removed {removed}")
    if modified:
        parts.append(f"modified {modified}")
    return "; ".join(parts)


@pytest.fixture(autouse=True)
def _redirect_home_away_from_the_operator(monkeypatch, tmp_path_factory):
    """Give each test fresh user state, including the base dirs Windows uses instead of XDG."""
    root = tmp_path_factory.mktemp("user_state")
    for key, value in _state_environment(root).items():
        monkeypatch.setenv(key, value)


def home_redirect_breach() -> str:
    """Describe how the operator's real home is still reachable; "" when it is not.

    The property enforced is "home is not the REAL home", deliberately NOT "home is
    exactly this fixture's redirect target". Plenty of tests legitimately re-point
    ``HOME`` at a ``tmp_path`` of their own; that is correct isolation reaching the same
    end by its own route, and demanding they match this fixture's directory failed 72 of
    them for doing the right thing. What must never happen is ``Path.home()`` resolving
    back to the directory iTerm2 is watching.

    Checks only THIS process's own environment, which is what makes it usable as a gate:
    the answer cannot be changed by another process on the machine. Every route
    ``Path.home()`` can take is covered -- POSIX ``expanduser`` reads ``HOME``,
    ``ntpath.expanduser`` reads ``USERPROFILE`` and then ``HOMEDRIVE`` + ``HOMEPATH``.
    The last two are checked as a pair because neither alone reconstructs a home.
    """
    real_home = str(_REAL_HOME)
    breaches = []
    resolved = _pathlib_home()
    if resolved is not None and resolved == real_home:
        breaches.append(f"Path.home() resolved to the operator's real home {real_home}")
    breaches += [
        f"{var} points at the real home" for var in ("HOME", "USERPROFILE") if os.environ.get(var) == real_home
    ]
    drive, tail = os.environ.get("HOMEDRIVE"), os.environ.get("HOMEPATH")
    # Compared in string space, not by constructing a Path: see _pathlib_home for why
    # pathlib cannot be relied on to answer here.
    if drive and tail and os.path.normpath(drive + tail) == os.path.normpath(real_home):
        breaches.append("HOMEDRIVE + HOMEPATH reconstruct the real home")
    return "; ".join(breaches)


def _pathlib_home() -> str | None:
    """``Path.home()`` as a string, or None when pathlib refuses to answer.

    ``pathlib.Path`` dispatches on ``os.name``, and a test that patches ``os.name``
    to ``"nt"`` to exercise a Windows branch -- ``test_runaway_loop_guards.py`` does --
    makes every subsequent ``Path(...)`` a ``WindowsPath``, which refuses to
    instantiate on POSIX below Python 3.14 (``NotImplementedError`` to 3.12,
    ``pathlib.UnsupportedOperation`` in 3.13).

    The guard below runs during teardown, and its teardown runs BEFORE monkeypatch's
    undo -- it depends on the redirect fixture, which depends on ``monkeypatch``, so
    ``monkeypatch`` finalises last. The patch is therefore still in force here, and
    raising would turn a PASSING test into a teardown ERROR. That is exactly how this
    first reached CI: three Linux jobs and the macOS job went red reporting
    ``3125 passed ... 1 error`` while a local run on 3.14, where the instantiation is
    allowed, was clean.

    Returning None loses no enforcement. On POSIX ``Path.home()`` reads ``HOME``, and
    on Windows ``USERPROFILE`` then ``HOMEDRIVE``+``HOMEPATH``; the caller checks all
    four directly, in string space, unaffected by ``os.name``.
    """
    try:
        return str(Path.home())
    except Exception:
        return None


@pytest.fixture(autouse=True)
def _guard_real_iterm2_profile_dir(_redirect_home_away_from_the_operator):
    """Check the redirect before monkeypatch restores the session environment."""
    before = snapshot_tree(_COLLECTION_ITERM2_PROFILE_DIR)
    yield
    breach = home_redirect_breach()
    assert not breach, (
        f"the operator's real home became reachable during this test, exposing "
        f"{_REAL_ITERM2_PROFILE_DIR}: {breach}. iTerm2 watches that directory and "
        "re-enumerates every entry on any filesystem event, so a write there mutates the "
        "operator's live terminal, and session._sweep_stale_iterm2_profiles deletes from "
        "it. Re-pointing HOME at a tmp_path of your own is fine; pointing it back at the "
        "real home is not."
    )
    change = describe_tree_change(before, snapshot_tree(_COLLECTION_ITERM2_PROFILE_DIR))
    if change:
        warnings.warn(
            f"the collection-time iTerm2 profile directory changed while this test ran: {change}",
            stacklevel=1,
        )


def _file_fingerprint(path: Path) -> tuple[bool, int, int]:
    """``(exists, size, mtime_ns)`` for one file, tolerant of it being absent."""
    try:
        stat = path.stat()
    except OSError:
        return (False, -1, -1)
    return (True, stat.st_size, stat.st_mtime_ns)


def canonical_registry_breach() -> str:
    """Describe how the operator's real canonical-worktree registry is reachable; "" if not.

    The enforced property is "the registry this process resolves is not the operator's own",
    which is a fact about this process alone and so deterministic -- the same choice
    :func:`home_redirect_breach` makes, and for the same reason: the real file has other
    legitimate writers (a live ``ai c`` launch, another checkout running its suite), so
    watching it for changes would charge innocent tests for a peer's write.

    Resolution goes through the production resolver rather than a copy of its rules, so a
    later change to where the registry lives cannot leave this guard checking the wrong
    path. It answers ``""`` when pathlib refuses to construct a path at all, for the reason
    :func:`_pathlib_home` returns None -- a test that patches ``os.name`` to ``"nt"`` is
    still under that patch during teardown, and raising here would turn a passing test into
    a teardown error.
    """
    try:
        resolved = str(get_canonical_worktree_registry_path())
    except Exception:
        return ""
    collection_registry = str(_COLLECTION_CANONICAL_WORKTREE_REGISTRY)

    def comparable(path: str) -> str:
        # normcase as well as normpath, because Windows paths compare case-insensitively and
        # the same registry arrives spelled both ways -- LOCALAPPDATA as the environment sets
        # it, and the import-time constant as pathlib built it.
        return os.path.normcase(os.path.normpath(path))

    if comparable(resolved) == comparable(collection_registry):
        return f"the registry resolved to the collection-time file {collection_registry}"
    # Compared in string space, and under the real HOME rather than only against the one
    # POSIX path, because the resolver is platform-branched: on Windows it reads
    # LOCALAPPDATA, which the HOME redirect does not clear, so a Windows run resolves a
    # DIFFERENT file that is just as much the operator's own.
    if comparable(resolved).startswith(comparable(str(_REAL_HOME)) + os.sep):
        return f"the registry resolved to {resolved}, inside the operator's real home"
    return ""


@pytest.fixture(autouse=True)
def _redirect_canonical_worktree_registry(monkeypatch, tmp_path_factory):
    """Point the canonical-worktree registry at a per-test file.

    Measured 2026-09-27: the operator's real registry held 938 entries, 935 of them pytest
    temp paths like ``.../pytest-of-<user>/pytest-1/popen-gw6/test_.../worktrees/<name>-1``
    -- per-test worktrees that registered themselves into live operator state and were never
    removed when their temp directory was. The registry is the authoritative answer to "is
    this path a canonical session worktree", which deletion guards ask before removing one,
    and one that is 99.7% test noise cannot answer it.

    At the PROCESS BOUNDARY, not per call site, because per-call discipline has already
    failed twice in this file for exactly this class (the desktop banner and the iTerm2
    profile directory above): a launch
    test reaches ``register_canonical_worktree`` several frames down and has no reason to
    know a registry write is involved.

    Via the registry's own absolute-path override rather than by redirecting HOME or
    XDG_DATA_HOME, because the override is consulted FIRST and on every platform. The HOME
    redirect above happens to cover the POSIX route, but ``get_xdg_data_home`` reads
    LOCALAPPDATA on Windows and ignores XDG_DATA_HOME entirely there, so neither of those
    levers isolates a Windows run. Tests that exercise resolution itself set or delete this
    variable themselves, and their inner ``monkeypatch`` still wins.
    """
    registry = tmp_path_factory.mktemp("canonical_worktrees") / REGISTRY_FILENAME
    monkeypatch.setenv("AI_CLI_CANONICAL_WORKTREE_REGISTRY", str(registry))
    return registry


@pytest.fixture(autouse=True)
def _guard_real_canonical_worktree_registry(_redirect_canonical_worktree_registry):
    """Check the registry redirect before monkeypatch restores the session environment."""
    before = _file_fingerprint(_COLLECTION_CANONICAL_WORKTREE_REGISTRY)
    yield
    breach = canonical_registry_breach()
    assert not breach, (
        f"this test could write the operator's real canonical-worktree registry: {breach}. That "
        "registry is what deletion guards read to decide whether a path is a canonical session "
        "worktree, and test entries make it unusable for that (once, 935 of 938 entries "
        "were pytest temp paths). Point AI_CLI_CANONICAL_WORKTREE_REGISTRY at a tmp_path of your "
        "own if this test needs its own registry; do not point it back at the real one."
    )
    if _file_fingerprint(_COLLECTION_CANONICAL_WORKTREE_REGISTRY) != before:
        warnings.warn(
            "the collection-time canonical-worktree registry changed while this test ran",
            stacklevel=1,
        )


#: The host alias every launch in the suite resolves, unless a test patches its own.
TEST_HOST_ALIAS = "tst"


@pytest.fixture
def register_repo():
    """Give a fixture repository real, locally discoverable naming metadata.

    Opt in at repository creation, before cloning when the metadata must reach
    worktrees or child processes. Never bypass the production naming checks.
    """

    def register(repo: Path, prefix: str) -> None:
        with (repo / "pyproject.toml").open("x", encoding="utf-8") as handle:
            handle.write(f'[tool.ai-cli]\ntask_prefix = "{prefix}"\n')

    return register


@pytest.fixture(autouse=True)
def _hermetic_host_alias(monkeypatch, tmp_path_factory):
    """Resolve the host alias from a temp file, never this machine's identity or config.

    Session names carry the host alias, and it is read at call time from the environment
    repo's checkout under ``projects_dir`` -- which the fixture above points at this checkout's
    own parent, so on a developer machine the suite would otherwise read that machine's
    real registry and on CI find none at all. Tests of the resolution itself restore the
    real ``host_id``/``alias_sources``, captured at import before this fixture runs.
    """
    alias_file = tmp_path_factory.mktemp("host_alias") / _session_naming_module.ALIAS_FILENAME
    alias_file.write_text(f'[aliases]\ntest-host = "{TEST_HOST_ALIAS}"\n', encoding="utf-8")
    # Naming tests restore the real refresh explicitly; ordinary launches must never
    # inspect the operator's login profile or global tmux environment.
    monkeypatch.setattr("ai_cli.host_env.refresh_host_env", lambda config: None)
    monkeypatch.setattr(_session_naming_module, "host_id", lambda: "test-host")
    monkeypatch.setattr(_session_naming_module, "alias_sources", lambda: [alias_file])


@pytest.fixture(autouse=True)
def _index_session_names_by_default(monkeypatch):
    """Every test runs with human names off unless it asks for them.

    Names off keeps a test that only reattaches an existing index session off the name
    registry; on a developer's main checkout that registry can be the real shared one a
    sibling repository publishes. A new session never takes an index, so with names off a
    launch that would start one refuses: a launch test names its session through
    ``launch_naming`` instead, and a test of human names sets this variable itself or
    deletes it.
    """
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "0")


@pytest.fixture(autouse=True)
def _isolate_workspace_trust_registry(monkeypatch, tmp_path_factory):
    """Keep workspace-trust registration out of the real home directory.

    ``create_worktree()`` registers its newly-created checkout in Claude Code's
    home-level trust registry. Under xdist, otherwise-isolated test repositories
    concurrently read and replace that one file. Seed a distinct registry for
    each test so the real integration path stays exercised without sharing
    state across workers or with the user.
    """
    trust_registry = tmp_path_factory.mktemp("claude_trust") / ".claude.json"
    trust_registry.write_text('{"projects": {}}\n')
    monkeypatch.setattr(_trust_module, "_claude_json_path", lambda: trust_registry)


@pytest.fixture(autouse=True)
def _strip_git_targeting_env_vars(monkeypatch):
    """Never inherit GIT_DIR/GIT_WORK_TREE/etc. into test subprocesses.

    `git_repair._git_env()` already strips these before every git subprocess the app's own
    code issues, specifically because they redirect git's repo/worktree targeting rather than
    honoring `-C`/`cwd` — see that module's docstring for the full rationale. Tests
    that shell out to `git` directly in their own ephemeral fixture repos (`test_sync.py`,
    `test_trust.py`, `test_setup.py`, `test_git_repair.py`) never got the
    same protection. Confirmed live: invoking the full suite through this repo's own pre-commit
    pre-push hook — which manipulates the index/work-tree via these exact variables while
    staging unstaged changes for the hook run — reproduced 17 failures + 9 errors that were
    100% absent running the identical suite/command directly (bypassing pre-commit). Stripping
    them for the whole test session removes the leak at its source, matching the app's own
    established pattern instead of requiring every git-shelling test to defend itself.
    """
    for var in _GIT_TARGETING_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _strip_inherited_direnv_vars(monkeypatch):
    """Never inherit the runner's direnv state into test subprocesses.

    A suite launched from inside a direnv-loaded checkout carries ``DIRENV_DIFF`` and its
    siblings. A real session script started by a test runs ``direnv export`` from its own
    temporary worktree, which reads that inherited diff, unloads the developer's checkout and
    restores the PATH saved before it -- dropping the test's stand-in binaries, so the REAL
    agent CLI starts instead of the fake one. Stripping them here covers every test that
    spawns a shell, rather than each one remembering to.
    """
    for var in [name for name in os.environ if name.startswith("DIRENV_")]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _strip_inherited_supervisor_vars(monkeypatch):
    """Never inherit the runner's own session supervisor state into test subprocesses.

    A suite launched from inside a managed session carries that supervisor's
    ``AI_CLI_RUN_GENERATION`` and ``AI_CLI_SUPERVISOR_*`` exports. A fixture supervisor
    started by a test then passes the runner's generation to its child, which skips
    acquiring its own, so every ``running`` transition is refused as a stale generation
    and the child never starts its agent.
    """
    for var in [
        name for name in os.environ if name == "AI_CLI_RUN_GENERATION" or name.startswith("AI_CLI_SUPERVISOR_")
    ]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _strip_inherited_launch_reason(monkeypatch):
    """Never inherit the runner's own launch reason into test subprocesses.

    A suite launched from inside a relaunched session carries that session's
    ``AI_CLI_LAUNCH_REASON``. A session script started by a test reads it and treats its first
    agent start as a restart, so it resumes a transcript or refuses to launch where the test
    expected a fresh start. A test that needs a reason sets one itself.
    """
    from ai_cli.iterm2_restore import LAUNCH_REASON_VAR

    monkeypatch.delenv(LAUNCH_REASON_VAR, raising=False)


def _launch_handoff_environment() -> tuple[str, ...]:
    """The variables a launch rewrites in its own environment for the engine it hands off to."""
    from ai_cli import agy_session, launch_logging
    from ai_cli.background_attach import PARENT_AGENT_IDENTITY_ENV

    return (
        "AI_CLI_LAUNCH_REEXEC",
        *PARENT_AGENT_IDENTITY_ENV,
        launch_logging.AGENT_DIAGNOSTIC_ENV,
        "AI_SESSION_NAME",
        "AI_CLI_SESSION_NAME",
        "CLAUDE_CODE_TASK_LIST_ID",
        "AI_TMUX_SESSION",
        "AGY_RUN_AGY_BIN",
        agy_session.SLOT_RECORD_ENV,
        agy_session.LAUNCH_TOKEN_ENV,
        agy_session.SIGN_IN_VERIFIED_ENV,
    )


@pytest.fixture(autouse=True)
def _isolate_launch_handoff_environment(monkeypatch):
    """No test sees, or leaves behind, what a launch wrote into its own environment.

    Just before ``execvp`` a launch rewrites ``os.environ`` for the engine that inherits it:
    it drops the launching agent's session identity, consumes its caller's diagnostic-file
    address, pins the session name and, for Antigravity, exports the slot record, the
    launch token and the runner. A test that patches the hand-off keeps every one of those
    writes, so a later test in the same worker passed or failed on test order (one launch
    announced "Continuing" instead of "Starting" after another left ``AI_CLI_LAUNCH_REEXEC``).

    Only these named variables, never the whole environment: anything else a test leaves
    changed is still a leak to fix where it lives. Setting each through ``monkeypatch``
    first records its current value, or its absence, so teardown restores it.
    """
    for name in _launch_handoff_environment():
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _no_real_nats_connections(request, monkeypatch):
    """Never let a test open a real NATS connection (the same class as the git variables above).

    Fleet event publishers are fire-and-forget: they build a ``NATSClient`` and
    ``asyncio.run(...)`` a publish, wrapped in ``except Exception: pass``. That
    swallows a *failure* but cannot shorten a *hang*, so tests must not exercise
    the network instead of their intended behavior.

    The block is applied to ``nats.connect`` -- the actual network boundary -- rather than
    to ``NATSClient.connect``. Overriding the latter would also neutralise the many tests
    that legitimately drive ``connect()`` with their own ``nats.connect`` mock (retry
    behaviour, JetStream handle setup); those tests patch this same name inside their own
    ``with`` block, which nests inside this fixture and therefore still wins.

    Tests that genuinely want a live server opt out with the ``real_nats`` marker.
    """
    if request.node.get_closest_marker("real_nats"):
        yield
        return

    import nats

    from ai_cli.messaging import NoServersError

    async def _refuse(*args, **kwargs):
        raise NoServersError("NATS connections are blocked in tests")

    monkeypatch.setattr(nats, "connect", _refuse)
    yield


@pytest.fixture(autouse=True)
def _nats_is_the_default_bus(request, monkeypatch):
    """Resolve ``[messaging] backend = "auto"`` to NATS on every OS, Windows included.

    The callers' tests fake the NATS client, and their parity is defined with the NATS
    backend. The shipped config template sets ``auto`` itself, so the pin acts where
    ``auto`` is resolved. A test of ``auto`` opts out with the ``auto_bus_backend`` marker;
    a test of the local backend sets ``backend = "local"``.
    """
    if request.node.get_closest_marker("auto_bus_backend"):
        return
    from ai_cli import event_bus

    resolve = event_bus._resolve_backend
    monkeypatch.setattr(
        event_bus, "_resolve_backend", lambda backend: "nats" if backend == "auto" else resolve(backend)
    )


@pytest.fixture(autouse=True)
def _telemetry_ends_with_the_test():
    """Drop log records buffered for telemetry, and any attached launch log, when a test ends.

    The output module buffers every warning and error for telemetry and stores the
    batch at the next ``flush_sinks()``, which ``atexit`` also runs. Left in place, a
    test's records would be stored by a later test's flush, or by this process's
    exit after HOME is restored, which writes the operator's real telemetry store.
    """
    yield
    from ai_cli import output

    output._telemetry_buffer.clear()
    output.attach_file_sink(None)


@pytest.fixture(autouse=True)
def _undated_output_lines(request):
    """Render lines without the datetime element unless a test is about it.

    The shipped default leads every line with the wall-clock time, which no line
    assertion written as ``[tag] text`` can match. The datetime's own tests, and any
    test that pins the full shipped line, opt out with the ``shipped_output_datetime``
    marker and freeze the clock themselves. The shipped table is cached and every
    reader (the renderer's defaults, the validator's merge) shares that one dict, so
    it is switched off in place and restored after the test. A fresh interpreter, such
    as a generated session script's ``ai internal emit``, still renders the shipped line.
    """
    if request.node.get_closest_marker("shipped_output_datetime"):
        yield
        return

    from ai_cli import output_settings

    datetime_element = output_settings.shipped_table()["elements"]["datetime"]
    shipped = datetime_element["enabled"]
    datetime_element["enabled"] = False
    output_settings.defaults.cache_clear()
    output_settings._loaded = None
    try:
        yield
    finally:
        datetime_element["enabled"] = shipped
        output_settings.defaults.cache_clear()
        output_settings._loaded = None


@pytest.fixture(autouse=True)
def _projects_dir_contains_the_checkout(monkeypatch):
    """Make ``projects_dir`` resolve to this checkout's own parent directory.

    ``is_current_project_resolved()`` reads the real filesystem: it answers True
    when cwd is physically under ``projects_dir``.  Session-launch tests that
    patch ``get_project_prefix`` intend to bypass project resolution entirely,
    but that later-added guard runs before the prefix is ever used, so they only
    passed on a machine where the checkout happened to sit at
    ``~/projects/<name>`` — the default. On any other layout (a work machine
    where repos live on a mounted volume, CI checking out to ``/build``, a
    plain ``git clone`` into ``~/src``) the guard short-circuits the launch with
    "no project resolved" and 22 launch tests fail for a reason that has nothing
    to do with what they assert.

    Pointing ``projects_dir`` at the checkout's parent restores that implicit
    assumption for every layout, rather than requiring each launch test to
    defend itself — the same "fix it once at the process boundary" approach the
    ``GIT_*`` scrub above takes. Tests that specifically exercise resolution
    (both the True and False cases) patch ``_get_projects_dir`` or
    ``is_current_project_resolved`` themselves, and those inner patches still
    win.
    """
    checkout_parent = Path(__file__).resolve().parent.parent.parent
    monkeypatch.setattr(_config_module, "_get_projects_dir", lambda: checkout_parent)
    monkeypatch.setattr(_session_module, "_get_projects_dir", lambda: checkout_parent)


def dolt_supervisor_is_the_hosts(script: Path) -> bool:
    """Whether a resolved Dolt supervisor script lives outside this run's temp tree."""
    resolved = os.path.normcase(os.path.realpath(script))
    return not any(resolved == root or resolved.startswith(root + os.sep) for root in _test_temp_roots())


@pytest.fixture(autouse=True)
def _refuse_the_hosts_dolt_supervisor(monkeypatch):
    """Never let a session-launch test discover the host's own Dolt supervisor.

    ``_projects_dir_contains_the_checkout`` points ``projects_dir`` at the checkout's
    parent. In a main-tree checkout at ``~/projects/<repo>`` that parent is the real
    projects directory, so ``_dolt_server_script()`` finds a sibling
    checkout's ``scripts/dolt_server.py`` and every ``cli()`` launch test runs it,
    through whatever ``subprocess.run`` stub the test installed for SSH. In a worktree
    or a CI checkout there is no such sibling, so the same tests pass there and fail
    only on a developer's main tree. A supervisor a test planted under its own temp
    tree (``[dolt_server] script_path`` or a patched ``projects_dir``) still resolves.
    """
    from ai_cli.session_cli import services as _services_module

    real = _services_module._dolt_server_script

    def hermetic():
        script = real()
        if script is not None and dolt_supervisor_is_the_hosts(script):
            return None
        return script

    monkeypatch.setattr(_services_module, "_dolt_server_script", hermetic)


@pytest.fixture(autouse=True)
def _refuse_the_hosts_wake_sidecar(monkeypatch, tmp_path_factory):
    """Never let a session-launch test run the host's ``agent-wake``; a fake under the test temp root is found."""
    from ai_cli.session_launch import terminal as launch_terminal

    real = launch_terminal._agent_wake
    test_root = tmp_path_factory.getbasetemp().resolve()

    def hermetic():
        found = real()
        if found is None or test_root not in Path(found).resolve().parents:
            return None
        return found

    monkeypatch.setattr(launch_terminal, "_agent_wake", hermetic)


@pytest.fixture(autouse=True)
def _reset_registry_cache():
    """Reset the project registry cache before each test."""
    _config_module._registry_cache = None
    yield
    _config_module._registry_cache = None


@pytest.fixture(autouse=True)
def _restore_process_working_directory():
    """Keep one test's temporary CLI directory from leaking to the next test."""
    checkout_root = Path(__file__).resolve().parent.parent
    try:
        original_cwd = Path.cwd()
    except OSError:
        original_cwd = checkout_root
        os.chdir(original_cwd)

    yield

    try:
        os.chdir(original_cwd)
    except OSError:
        os.chdir(checkout_root)


@pytest.fixture(autouse=True)
def _no_real_session_reaper_spawn(request, monkeypatch):
    """Keep a test's local `ai c` launch from starting the real stale-session reaper.

    Every local Claude launch calls ``_start_stale_session_reaper_for_launch``, which
    ``Popen``s ``ai session-reaper start`` detached, and ``ai`` resolves to the INSTALLED
    package on PATH, not the code under test. The spawn guard above matches program names
    and ``ai`` is not one it refuses, so a chief-launch test left a real reaper start behind
    (measured: four "stale-session-reaper: failed to start" lines after
    tests/test_firstmate.py passed). Tests that drive the scheduler itself opt out
    with the ``real_reaper_spawn`` marker and mock ``subprocess.Popen`` themselves.

    The no-op goes on the test's own monkeypatch stack, not a ``patch`` context. Earlier
    autouse fixtures already requested ``monkeypatch``, so its undo runs after this
    fixture's teardown: a ``patch`` context restored the real function first, and then a
    test's own ``monkeypatch.setattr`` of the same name put this no-op back, leaving it
    installed for every later test on that worker.
    """
    if request.node.get_closest_marker("real_reaper_spawn"):
        return
    monkeypatch.setattr("ai_cli.process_manager._start_stale_session_reaper_for_launch", MagicMock())


@pytest.fixture(autouse=True)
def _isolate_quota_state(tmp_path_factory, monkeypatch):
    """Hermetic quota/statusline tests — never touch real user quota state.

    1. **Real quota DB.** ``_get_quota_db_path()`` falls back to the real
       ``~/.local/state/ai-cli/quota.db`` when no override is set, so an unisolated
       test reads/writes real quota history. Redirect it to a per-test tmp file.
    2. **Real reset-anchor file.** ``_get_reset_anchor_path()`` was never
       redirected, so any test reaching ``record_quota_snapshot(reset_at=...)`` wrote the
       real ``~/.local/state/ai-cli/quota-reset-anchor.txt``. That file *defines* the quota
       week boundary, and ``_get_current_week_start()`` re-reads it on every call — so one
       xdist worker's write moved another worker's boundary mid-test. The row a test just
       recorded then carried a different ``week_start`` than the one the statusline queried
       and no rows came back. Redirect it to a per-test tmp path so the anchor resolves to
       the deterministic built-in default.

    ``set_db_path`` tests re-set the path, and the anchor-persistence tests patch
    ``_get_reset_anchor_path`` with their own path — an inner patch that still wins over this one.
    """
    import ai_cli.quota_db as _qdb

    tmp_db = tmp_path_factory.mktemp("quota_state") / "quota.db"
    _qdb.set_db_path(tmp_db)
    tmp_anchor = tmp_path_factory.mktemp("quota_anchor") / "quota-reset-anchor.txt"
    monkeypatch.setattr(_qdb, "_get_reset_anchor_path", lambda: tmp_anchor)
    try:
        yield
    finally:
        _qdb.set_db_path(None)


@pytest.fixture(autouse=True)
def _suppress_auto_update():
    """Suppress _auto_update_if_stale for all tests.

    Without this, tests that call cli() trigger a real subprocess.run(["ai", ...])
    when the git HEAD doesn't match the last-update stamp file, causing
    FileNotFoundError in environments where 'ai' isn't on PATH (e.g. pre-push hook).
    """
    with patch("ai_cli.self_update._auto_update_if_stale"):
        yield


@pytest.fixture(autouse=True)
def _suppress_background_name_reconcile(monkeypatch):
    """Keep each launch a test drives from starting a real ``ai reconcile-names`` process.

    The trigger's own tests put the real spawn back and record the process it would start.
    """
    from ai_cli import name_reconcile_trigger

    monkeypatch.setattr(name_reconcile_trigger, "_spawn", lambda argv, log: None)


def _run_cli_with_args(argv, config_override=None, capture_ssh_runner=False):
    """Helper: invoke cli() with argv, capturing execvp calls.

    os.execvp replaces the process in real usage, so we raise SystemExit
    to simulate that — otherwise execution falls through to later exec calls.

    ``capture_ssh_runner=True`` returns the mock for
    ``transport.run_ssh_with_reconnect`` instead of the ``execvp`` mock. The
    pure-SSH remote path stopped ``execvp``-ing a shell -- it runs
    in-process now so a dropped link can be reattached and the terminal handed
    back -- so tests of THAT path assert against the ssh argv list passed to the
    runner, rather than against a joined shell string. Every other path (mosh,
    ``ai ssh``, tmux attach) still execs and still uses the default.
    """
    config = config_override or {}

    def remote_preflight(command, **_kwargs):
        if isinstance(command, (list, tuple)) and any("dolt_server.py" in str(part) for part in command):
            # Not a remote-SSH command at all -- _ensure_dolt_server's local advisory
            # probe runs before every session launch and shares this same mocked
            # subprocess.run. Its argv has no shell string to parse below.
            return make_subprocess_result(stdout='{"status": "healthy"}')
        if _command_program(command) == "tmux":
            return make_subprocess_result(returncode=1)
        if command[-1] == _REMOTE_SHELL_PROBE_CMD:
            return make_subprocess_result(stdout="zsh\n")
        remote_command = shlex.split(command[-1])[-1]
        tokens = shlex.split(remote_command)
        if "update" in tokens and "ai" in tokens:
            return make_subprocess_result(stdout="current")
        if "resolve-chief-session" in tokens:
            # A remote host with no chief running answers nothing, so the caller keeps its placeholder.
            return make_subprocess_result(returncode=1)
        allocation_index = tokens.index("allocate-session-name")
        engine, project_prefix, name = tokens[allocation_index + 1 : allocation_index + 4]
        session_id, ai_name = _session_module.build_session_name(engine, project_prefix, name, is_remote=True)
        return make_subprocess_result(stdout=json.dumps({"session_id": session_id, "ai_name": ai_name}))

    with (
        patch("sys.argv", argv),
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.session.is_current_project_resolved", return_value=True),
        patch("ai_cli.session.get_project_prefix", return_value="test-project"),
        patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
        patch("ai_cli.transport.run_ssh_with_reconnect", return_value=0) as mock_ssh_runner,
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.self_update._auto_update_if_stale"),
        patch("ai_cli.main.subprocess.run", side_effect=remote_preflight),
    ):
        from ai_cli.main import cli

        try:
            cli()
        except SystemExit:
            pass
        return mock_ssh_runner if capture_ssh_runner else mock_exec


#: Placeholder values for the settings an environment supplies to ``ai c -F`` and to the
#: worktree markers ``ai migrate-session`` rewrites. Nothing in the package defaults them, so
#: a test that exercises one merges this into the config it hands the launcher.
CHIEF_PROJECT = "myhub"
ENVIRONMENT_CONFIG = {
    "firstmate": {
        "project": CHIEF_PROJECT,
        "session_name": "chief",
        "instance_key_prefix": "example-chief",
        "homes_dir": f"{CHIEF_PROJECT}/firstmate",
    },
    "worktree": {"marker_prefix": "hub"},
}


def with_environment_config(config: dict | None = None) -> dict:
    """``config`` with :data:`ENVIRONMENT_CONFIG`'s sections added (its own keys win)."""
    merged = {section: dict(values) for section, values in ENVIRONMENT_CONFIG.items()}
    for section, values in (config or {}).items():
        merged[section] = {**merged.get(section, {}), **values} if isinstance(values, dict) else values
    return merged


def run_cli(argv, config=None, env=None):
    """Invoke cli() with argv. Returns (exit_code, stdout, stderr)."""
    from ai_cli.main import cli

    _config = config or {}
    _env = env or {}
    with (
        patch("sys.argv", argv),
        patch("ai_cli.config.load_config", return_value=_config),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.self_update._auto_update_if_stale"),
        patch.dict(os.environ, _env),
    ):
        stdout_cap = io.StringIO()
        stderr_cap = io.StringIO()
        try:
            with patch("sys.stdout", stdout_cap), patch("sys.stderr", stderr_cap):
                cli()
            exit_code = 0
        except SystemExit as e:
            exit_code = e.code if isinstance(e.code, int) else 0
        return exit_code, stdout_cap.getvalue(), stderr_cap.getvalue()


def make_subprocess_result(returncode=0, stdout="", stderr=""):
    """Factory for subprocess.run/check_output return value."""
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


def is_update_child(command) -> bool:
    """Whether ``command`` is the launch's `ai update` child: this interpreter running ``ai_cli.main update``."""
    from ai_cli.self_update import _UPDATE_CHILD

    return isinstance(command, (list, tuple)) and tuple(command[:4]) == _UPDATE_CHILD and command[4:5] == ["update"]


def remote_allocation_reply(command):
    """What ``ai internal allocate-session-name`` prints on a remote host with no live sessions.

    ``ai c -R`` asks the remote host which session a slot resolves to, numeric slots
    included. Returns the reply for an ssh call that runs the allocator,
    or None for any other command, so a fake ``subprocess.run`` can answer it first.
    """
    if not isinstance(command, (list, tuple)) or not command or "allocate-session-name" not in str(command[-1]):
        return None
    tokens = shlex.split(shlex.split(command[-1])[-1])
    engine, project_prefix, name = tokens[tokens.index("allocate-session-name") + 1 :][:3]
    with patch("ai_cli.session._tmux_session_names", return_value=[]):
        session_id, ai_name = _session_module.build_session_name(engine, project_prefix, name, is_remote=True)
    return make_subprocess_result(stdout=json.dumps({"session_id": session_id, "ai_name": ai_name}))


def make_iterm2_config(
    palette=None,
    enabled=True,
    color_enabled=True,
    collision_avoidance=True,
    projects=None,
    sessions=None,
    defaults=None,
):
    """Factory for iterm2 config dicts.

    ``projects``: dict mapping project_name → {tab_color, icon_color, ...}
    ``sessions``: dict mapping ai_name → {tab_color, icon_color, ...}
    ``defaults``: dict with default settings applied to all sessions
    """
    palette = palette or {"red": "#e74c3c", "blue": "#1e88e5", "green": "#2ecc71"}
    cfg = {
        "iterm2": {
            "enabled": enabled,
            "color": {"enabled": color_enabled, "collision_avoidance": collision_avoidance},
            "palette": palette,
        }
    }
    if defaults:
        cfg["iterm2"]["defaults"] = defaults
    if projects:
        cfg["iterm2"]["projects"] = projects
    if sessions:
        cfg["iterm2"]["sessions"] = sessions
    return cfg


def _make_list_panes_output(*entries):
    """Build mock tmux list-panes -a output.

    Each entry: (session_name, last_attached, pane_cmd) or
                (session_name, last_attached, pane_cmd, attached_count).
    attached_count defaults to 0 (no clients attached).
    """
    rows = []
    for entry in entries:
        if len(entry) == 3:
            name, last, cmd = entry
            attached = 0
        else:
            name, last, cmd, attached = entry
        rows.append(f"{name}|{last}|{attached}|{cmd}")
    lines = "\n".join(rows)
    mock = MagicMock()
    mock.returncode = 0
    mock.stdout = lines
    return mock


def _make_numbered_dir_never_reused(
    root: Path, prefix: str, mode: int = 0o700, *, issued: dict[tuple[str, str], int]
) -> Path:
    """pytest's ``make_numbered_dir``, numbering past every number ``issued`` records for the prefix."""
    key = (str(root), prefix.lower())
    for _ in range(10):
        on_disk = max(map(_pytest.pathlib.parse_num, _pytest.pathlib.find_suffixes(root, prefix)), default=-1)
        number = max(on_disk, issued.get(key, -1)) + 1
        issued[key] = number
        path = root.joinpath(f"{prefix}{number}")
        try:
            path.mkdir(mode=mode)
        except OSError:
            continue
        _pytest.pathlib._force_symlink(root, prefix + "current", path)
        return path
    raise OSError(f"could not create numbered dir with prefix {prefix} in {root} after 10 tries")


@pytest.fixture(scope="session", autouse=True)
def _tmp_path_never_reused():
    """Never hand a test the ``tmp_path`` an earlier test in this process was given.

    pytest names a test's dir after the first 30 characters of the test name and takes the
    highest number on disk plus one. ``tmp_path_retention_policy = "failed"`` deletes each
    passing test's dir, so every later test sharing those 30 characters (every case of a
    parametrized test does) got the same path back. Whatever still wrote under the earlier
    test's path then wrote into the later test's dir: on a macOS CI worker a fixture's
    ``(tmp_path / "fleet").mkdir()`` raised ``FileExistsError`` on a dir it had just been
    given. ``_pytest.tmpdir`` looks ``make_numbered_dir`` up on each ``mktemp``, so swapping
    it for the session covers ``tmp_path`` and ``tmp_path_factory.mktemp``; the base dir's
    ``pytest-N`` numbering goes through ``_pytest.pathlib`` and is unchanged.
    """
    tmpdir_namespace = cast("dict[str, object]", vars(_pytest.tmpdir))
    original = tmpdir_namespace["make_numbered_dir"]
    tmpdir_namespace["make_numbered_dir"] = functools.partial(_make_numbered_dir_never_reused, issued={})
    yield
    tmpdir_namespace["make_numbered_dir"] = original


@pytest.fixture(autouse=True)
def _make_tmp_path_deletable(tmp_path: Path):
    """Clear read-only bits under ``tmp_path`` so pytest can actually delete it.

    Tests here build real git repos in ``tmp_path``. Git writes loose objects
    mode 0444, and on Windows ``shutil.rmtree`` cannot unlink a read-only file
    (``DeleteFile`` returns ACCESS_DENIED). pytest's tmp_path cleanup passes no
    ``onexc`` handler, so the failure is swallowed and the directory survives as
    a live git repo named after the test function -- which any editor that adopts
    nearby repositories then lists as a project.

    Such repositories can accumulate on Windows before the mechanism is traced.

    Deliberately unconditional rather than a ``sys.platform`` branch -- POSIX
    ``rmtree`` only needs write on the parent directory, so this is a no-op cost
    on Linux and macOS instead of a platform special case.

    The Windows DACL problem that used to need a repair here is prevented
    upstream instead -- see :func:`_stop_pytest_protecting_temp_dirs`, which stops
    pytest requesting ``mode=0o700`` at all. Repairing per test also worked but
    cost an ``icacls`` process per test, roughly doubling a fast file's runtime.
    """
    yield
    if not tmp_path.exists():
        return
    for path in tmp_path.rglob("*"):
        try:
            if path.is_file() or path.is_dir():
                path.chmod(0o700)
        except OSError:
            continue


#: The boot identity every test sees unless it injects another one.
TEST_BOOT_ID = "test-boot-0000"


@pytest.fixture(autouse=True)
def _fixed_boot_id(monkeypatch):
    """Pin the session registry's boot-identity reader so no test runs the OS tool behind it.

    On macOS the real reader runs ``sysctl``; a test faking ``subprocess.run`` for tmux or
    osascript would otherwise receive that call too, on the macOS CI leg only.
    """
    monkeypatch.setattr("ai_cli.session_registry.current_boot_id", lambda: TEST_BOOT_ID, raising=False)


@contextlib.contextmanager
def hold_file_lock(path: Path):
    """Hold an exclusive OS lock on ``path`` in a separate live process.

    Yields a ``release`` callable that ends the holder, as a finished or killed peer
    does. The holder also exits on its own after 60 s, so a failed test cannot leave
    it running.
    """
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, sys, threading, portalocker\n"
            "threading.Timer(60, os._exit, (0,)).start()\n"
            f"f = open({str(path)!r}, 'a')\n"
            "portalocker.lock(f, portalocker.LOCK_EX | portalocker.LOCK_NB)\n"
            "print('held', flush=True)\n"
            "sys.stdin.read()\n"
            "os._exit(0)\n",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    def release() -> None:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)

    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        yield release
    finally:
        release()


@pytest.fixture(params=["git", "sqlite", "dolt"])
def registry_backend(request, monkeypatch):
    """Run a session-name test once per registry backend; see ``tests/name_fleet.py``.

    A run without the ``dolt`` program reports the Dolt case as skipped, never as passed;
    in CI, where the workflow installs it, a missing binary fails the test instead.
    """
    import name_fleet

    if request.param == "dolt" and shutil.which("dolt") is None:
        if os.environ.get("CI"):
            pytest.fail("the dolt program is not installed, and CI must run every Dolt registry test")
        pytest.skip("the dolt program is not installed: the Dolt registry case was not run")
    monkeypatch.setattr(name_fleet, "BACKEND", request.param)
    return request.param


# The per-test bound for a case that runs the real `dolt` program. The suite-wide 300 s
# bound is sized for Linux, where these cases take seconds. On a hosted Windows runner
# each Dolt call costs seconds: these cases took 100-250 s there, and three were killed
# at 300 s with the worker (CI run 43786033751), so they get their own, wider bound.
DOLT_TEST_TIMEOUT_S = 900


def pytest_collection_modifyitems(config, items):
    """Collect a test marked ``registry_backends(...)`` only for the backends it names,
    and give every real-Dolt case the Dolt time bound unless it sets its own."""
    kept, dropped = [], []
    for item in items:
        marker = item.get_closest_marker("registry_backends")
        backend = getattr(getattr(item, "callspec", None), "params", {}).get("registry_backend")
        (dropped if marker and backend and backend not in marker.args else kept).append(item)
        runs_dolt = backend == "dolt" or item.path.name == "test_name_dolt.py"
        if runs_dolt and item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(DOLT_TEST_TIMEOUT_S))
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


@pytest.fixture(autouse=True)
def _launch_reporter_isolated():
    """Give every test the reporter state it started with, whatever a test installs.

    The host id refresh prints a launch phase only while a launch reporter is
    installed. One left installed by an earlier test on the same worker made later
    commands print that phase on stderr, and tests that assert an empty stderr
    failed depending on how the run was split across workers.
    """
    from ai_cli import launch_reporter

    active, fallback = launch_reporter._active, launch_reporter._fallback
    yield
    launch_reporter._active, launch_reporter._fallback = active, fallback
