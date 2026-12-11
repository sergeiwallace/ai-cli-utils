"""Owning-host launch registration and lifecycle handoff adapters."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import portalocker

from . import config, host_fence, name_registry, session_registry
from . import session_run_state as state


def register_launch(
    name: str,
    *,
    engine: str,
    cwd: Path,
    project: str,
    options: dict,
    extra_args: list[str],
    project_prefix: str = "",
    new_start: bool = False,
    probe: bool = False,
) -> None:
    if probe:
        return
    cfg = config.load_config()
    host = cfg.get("machine", {}).get("host_id") or state.registry.load_registry()["machine"]
    argv = ["ai", engine, name]
    if project:
        argv += ["-p", project]
    if project_prefix:
        argv += ["--project-prefix", project_prefix]
    for key, flag in (
        ("once", "--once"),
        ("bare", "--bare"),
        ("sandbox", "--sandbox"),
        ("unlocked", "--unlocked"),
        ("no_worktree", "--no-worktree"),
        ("no_direnv", "--no-direnv"),
        ("is_remote", "--is-remote"),
    ):
        if options.get(key):
            argv.append(flag)
    if engine == "g" and isinstance(options.get("agy_options"), dict):
        from .launch_permissions import AgyLaunchOverrides

        overrides = AgyLaunchOverrides.from_recipe_dict(options.get("agy_options"))
        if overrides is not None:
            argv.extend(overrides.cli_args())
    argv += extra_args
    state.register(
        name,
        recipe={
            "session_name": name,
            "owning_host": host,
            "cwd": str(cwd),
            "project": project,
            "engine": engine,
            "options": options,
            "extra_args": extra_args,
            "shell": os.environ.get("SHELL", ""),
            "argv": argv,
        },
        host=host,
        new_start=new_start,
    )
    # Unit installation is independent of on_boot and never delays a lifecycle write.
    if state.settings()["publish"]["repo"] and os.name != "nt":
        try:
            subprocess.Popen(
                [sys.executable, "-m", "ai_cli.main", "sessions", "publish-timer", "install"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            state.LOGGER.error(
                "publication timer installation could not be started; run ai sessions publish-timer install"
            )


def launched_with(name: str, option: str) -> bool:
    """Whether session ``name`` was launched with ``option`` (a :func:`register_launch` options key).

    For a process the session script starts long after its launch, which was handed
    nothing but the session's name. An unreadable registry or an unregistered name
    reads as "not launched with it".
    """
    try:
        record = next(
            record
            for record in state.registry.load_registry()["sessions"]
            if record.get("kind") == "local" and record.get("name") == name
        )
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return False
    options = (record.get("boot_recipe") or {}).get("options") or {}
    return bool(options.get(option)) if isinstance(options, dict) else False


def single_run_command(
    name: str, command: list[str], launch_log: str | None = None, *, probe: bool = False
) -> list[str]:
    log_args = ["--launch-log", launch_log] if launch_log else []
    probe_args = ["--probe"] if probe else []
    return [sys.executable, "-m", "ai_cli.main", "sessions", "_run", *log_args, *probe_args, name, "--", *command]


def single_run_shell(name: str, command: list[str], launch_log: str | None = None, *, probe: bool = False) -> str:
    return shlex.join(single_run_command(name, command, launch_log, probe=probe))


def handoff(name: str, delegate, *, authorization: str = ""):
    def wrapped(file, args):
        import psutil

        generation = state.begin(name, command=list(args), authorization=authorization)
        if not state.mark_running(name, generation=generation):
            raise RuntimeError("startup persistence failed; agent was not started")
        try:
            owner = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "ai_cli.session_bare_owner",
                    str(os.getpid()),
                    str(psutil.Process().create_time()),
                    name,
                    generation,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            from .session_bare_owner import settle

            settle(name, generation, "unknown")
            raise
        cause = "manual_exit"
        try:
            return delegate(file, args)
        except OSError:
            cause = "unknown"
            raise
        finally:
            try:
                if owner.stdin is not None:
                    owner.stdin.write(b"cancel")
                    owner.stdin.close()
            except BrokenPipeError:
                pass
            owner.wait()
            from .session_bare_owner import settle

            settle(name, generation, cause)

    return wrapped


def reattach(name: str) -> None:
    for record in state.registry.load_registry()["sessions"]:
        if record.get("kind") == "local" and record.get("name") == name and record.get("boot_recipe"):
            state.register(name, recipe=record["boot_recipe"], host=record.get("owning_host", ""))
            return
    state.LOGGER.warning("legacy session has no complete boot recipe; boot replay requires an explicit new launch")


def admit(reporter, session_id: str, boot_authorization: str, name, restored, detached: bool):
    authorization = boot_authorization or ("explicit" if name and not restored else "")
    start = boot_authorization or ("explicit" if not restored else "")

    def admit_and_reserve(doc):
        prior = next(
            (row for row in doc["sessions"] if row.get("kind") == "local" and row.get("name") == session_id), {}
        )
        if refusal := host_fence.refusal(doc, start) or state.start_refusal(prior, authorization):
            raise ValueError(refusal)
        return host_fence.reserve(doc, session_id)

    try:
        registry = name_registry.discover().registry
        title = state.canonical_name(session_id)
        if registry is not None and (retirement := name_registry.cached_retirement(registry, title)):
            raise ValueError(f"{title} is {retirement} and its name stays reserved")
        session_registry._mutate(admit_and_reserve, dirty=False, timeout=2)
    except (
        ValueError,
        OSError,
        session_registry.RegistryError,
        name_registry.RegistryError,
        portalocker.exceptions.LockException,
    ) as exc:
        refusal = (
            str(exc)
            if isinstance(exc, ValueError)
            else (f"cannot access session launch state: {type(exc).__name__}; launch refused")
        )
        reporter.error("session", refusal)
        if detached:
            raise RuntimeError(refusal) from exc
        sys.exit(1)
    return start, state.start_env_flags(start)
