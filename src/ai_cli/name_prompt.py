"""Choosing a session name by hand: the ``-N/--name`` flow (AC-SM-1).

A hand-chosen name passes the same checks a picked one does, because a name one typo
from another session's cannot name one session past doubt whoever chose it. The flow:

``start``
    A held, confusable or alias name is refused with its reason. A known name inside
    the limits is reserved; a known name outside them shows the limits. An unknown
    name asks whether to add it, and a dictionary word inside the limits asks whether
    to use it anyway. ``allow_name`` answers yes to either for the value given. Without
    a terminal, each of these that needs an answer exits 2 instead, naming
    ``--allow-name`` and ``ai add-name``.
``ask_add``
    ``y``/``yes`` adds the name (when it is inside the limits), and a word to the
    published ``keep_names``, and reserves it in one commit; ``n``/``no`` goes to the
    free-text question; any other value is another name, checked from ``start``;
    an empty line asks again.
``ask_free``
    ``auto`` picks a name. An empty line cancels with exit 2 and the original refusal
    reason. Any other value goes through the checks again; an unknown one inside the
    limits is added without a second question, because typing it here is the request
    to add it.
writing
    The reservation is pushed. A new tip that no longer allows a hand-chosen name
    sends the flow back to the free-text question with the reason. A picked name that
    cannot be published takes one of this machine's spares; a hand-chosen one never
    does, because a spare is not the name asked for.

End of input or Ctrl-C at any question exits 130 having written nothing.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable
from dataclasses import dataclass

from . import name_registry as reg
from . import session_naming

QUESTION = 'Name to use instead, or "auto" to pick one:'
ANSWERS = "[y/n, or type another name]"
EXIT_REFUSED = 2
EXIT_UNREACHABLE = 75
EXIT_ABORTED = 130

_SESSION_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_TAG_PREFIX_RE = re.compile(r"^\[[a-z]+\]\s+(?:[a-z_-]+:\s+)?")
_HARD_REFUSAL_MARKERS = (
    "is held by",
    "one edit from",
    "are a prefix pair",
    "is a repo or host alias",
    "is rejected",
    "configured limit is",
)


class PromptExit(Exception):
    """The flow ended without a session: ``code`` is the exit status, ``message`` why."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        verdict: str | None = None,
        candidate: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.verdict = verdict
        self.candidate = candidate


@dataclass(frozen=True)
class RemoteNameRefusal:
    """A hand-chosen name refusal reported by ``ai internal allocate-session-name``."""

    verdict: str
    candidate: str
    reason: str


class RemoteAllocationRefusedError(RuntimeError):
    """The remote allocator exited 2 because the requested hand-chosen name was refused."""

    def __init__(self, refusal: RemoteNameRefusal, raw_message: str) -> None:
        super().__init__(raw_message)
        self.refusal = refusal


@dataclass(frozen=True)
class PromptIO:
    """How the flow talks to the person launching.

    ``ask`` returns the line typed, or None at end of input; Ctrl-C raises
    KeyboardInterrupt. ``say`` prints one message.
    """

    terminal: bool
    ask: Callable[[str], str | None]
    say: Callable[[str], None]


@dataclass(frozen=True)
class _Choice:
    """A name to reserve: ``add`` puts it in the database, ``allow_word`` in ``keep_names``."""

    name: str
    add: bool
    allow_word: bool = False


@dataclass(frozen=True)
class _Refused:
    """Ask the free-text question next, preserving ``reason`` if the user cancels."""

    reason: str


@dataclass(frozen=True)
class _NextCandidate:
    """Check ``name`` next, preserving ``reason`` from the declined candidate."""

    name: str
    reason: str


def _unknown_refusal(candidate: str) -> str:
    return (
        f"{candidate} is not in the name database; launch with --allow-name to add it, or add it with "
        f"`ai add-name {candidate}`, then launch again"
    )


def _prompt_question(candidate: str, *, word: bool) -> str:
    if word:
        return f"{candidate} is also an English word. Use it as a name anyway? {ANSWERS}"
    return f"{candidate} is not in the name database. Add it? {ANSWERS}"


def parse_remote_refusal(
    returncode: int,
    stdout: str,
    stderr: str,
    *,
    requested_name: str | None = None,
) -> RemoteNameRefusal | None:
    """Parse a hand-chosen name refusal from ``allocate-session-name`` output, or return None."""
    if returncode != EXIT_REFUSED:
        return None
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(payload, dict)
            and payload.get("refused") is True
            and isinstance(payload.get("verdict"), str)
            and isinstance(payload.get("reason"), str)
        ):
            raw_candidate = payload.get("candidate")
            candidate = (
                raw_candidate.lower()
                if isinstance(raw_candidate, str) and raw_candidate
                else (requested_name or "").lower()
            )
            return RemoteNameRefusal(verdict=payload["verdict"], candidate=candidate, reason=payload["reason"])
    if not requested_name:
        return None
    cleaned_lines = [_TAG_PREFIX_RE.sub("", line.strip()) for line in (stderr or stdout).splitlines() if line.strip()]
    detail = "\n".join(cleaned_lines).strip()
    if not detail:
        return None
    lowered_name = requested_name.lower()
    if "is an English dictionary word" in detail:
        return RemoteNameRefusal(verdict="word", candidate=lowered_name, reason=detail)
    if "is not in the name database" in detail:
        return RemoteNameRefusal(verdict="unknown", candidate=lowered_name, reason=detail)
    if any(marker in detail for marker in _HARD_REFUSAL_MARKERS):
        return RemoteNameRefusal(verdict="refused", candidate=lowered_name, reason=detail)
    return None


def choose_by_hand(
    registry: reg.Registry,
    slot: reg.Slot,
    value: str,
    *,
    io: PromptIO,
    words: frozenset[str],
    added_by: str,
    rng: random.Random | None = None,
    reserved_names: frozenset[str] | None = None,
    allow_name: bool = False,
) -> reg.Reservation:
    """Run the flow for ``--name value``; return the reservation it ends in, or raise :class:`PromptExit`.

    ``allow_name`` (``ai c --allow-name``) adds ``value`` to the database, and a
    dictionary word to ``keep_names``, without asking; it never applies to another
    name typed at a question.
    """
    try:
        registry.snapshot()
    except reg.RegistryUnreachableError as exc:
        raise PromptExit(
            EXIT_UNREACHABLE,
            f"{value.lower()} cannot be proved free because the registry is unreachable ({exc}); "
            "nothing was created and no spare was taken",
        ) from exc
    candidate: str | None = value.lower()
    from_free = False
    given = True
    original_reason: str | None = None
    try:
        while True:
            if candidate is None:
                answer = io.ask(QUESTION)
                if answer is None:
                    raise PromptExit(EXIT_ABORTED, "end of input; nothing was created")
                cleaned = answer.strip().lower()
                if not cleaned:
                    raise PromptExit(EXIT_REFUSED, original_reason or "cancelled; nothing was created")
                candidate, from_free, given = cleaned, True, False
            if from_free and candidate == "auto":
                return _write_picked(registry, slot, io, words, rng, reserved_names=reserved_names)
            decision = _decide(
                registry, slot, candidate, io, words, from_free=from_free, allow_name=allow_name and given
            )
            if isinstance(decision, _Refused):
                if original_reason is None:
                    original_reason = decision.reason
                candidate = None
                continue
            if isinstance(decision, _NextCandidate):
                if original_reason is None:
                    original_reason = decision.reason
                candidate, from_free, given = decision.name, decision.name == "auto", False
                continue
            try:
                return reg.reserve_hand_chosen(
                    registry,
                    decision.name,
                    slot,
                    add=decision.add,
                    via="launch-prompt",
                    added_by=added_by,
                    words=words,
                    reserved_names=reserved_names,
                    allow_word=decision.allow_word,
                )
            except reg.HandChosenRefusedError as exc:
                if not io.terminal or exc.verdict == "ownership":
                    raise PromptExit(EXIT_REFUSED, str(exc), verdict=exc.verdict, candidate=decision.name) from exc
                if original_reason is None:
                    original_reason = str(exc)
                io.say(str(exc))
                candidate = None
            except (reg.RegistryUnreachableError, reg.RegistryContendedError) as exc:
                raise PromptExit(
                    EXIT_UNREACHABLE,
                    f"the registry could not be written after {registry.attempts} attempts ({exc}); nothing was "
                    "created and no spare was taken, because a spare is not the name you chose",
                ) from exc
    except KeyboardInterrupt:
        raise PromptExit(EXIT_ABORTED, "cancelled; nothing was created") from None


def _decide(
    registry: reg.Registry,
    slot: reg.Slot,
    candidate: str,
    io: PromptIO,
    words: frozenset[str],
    *,
    from_free: bool,
    allow_name: bool = False,
) -> _Choice | _NextCandidate | _Refused:
    """The choice to reserve, another name typed at the y/n question, or a refusal leading to the free-text question."""
    snapshot = registry.snapshot()
    verdict, reason = reg.check_hand_chosen(snapshot, candidate, slot, words)
    if verdict in ("held", "rejected", "confusable", "alias", "limits", "ownership", "unreachable"):
        return _refuse(io, reason, verdict=verdict, candidate=candidate)
    if verdict in ("ok", "spare"):
        return _Choice(candidate, add=False)
    out_of_limits = reg.limits_reason(candidate, snapshot.policy)
    word = verdict == "word"
    if word and out_of_limits:
        return _refuse(io, out_of_limits, verdict="limits", candidate=candidate)
    if allow_name or (from_free and not word):
        if out_of_limits:
            return _refuse(io, out_of_limits, verdict="limits", candidate=candidate)
        return _Choice(candidate, add=True, allow_word=word)
    refusal_reason = reason if word else _unknown_refusal(candidate)
    if not io.terminal:
        raise PromptExit(EXIT_REFUSED, refusal_reason, verdict="word" if word else "unknown", candidate=candidate)
    question = _prompt_question(candidate, word=word)
    while True:
        answer = io.ask(question)
        if answer is None:
            raise PromptExit(EXIT_ABORTED, "end of input; nothing was created")
        answer = answer.strip().lower()
        if answer in ("y", "yes"):
            if out_of_limits:
                return _refuse(io, out_of_limits, verdict="limits", candidate=candidate)
            return _Choice(candidate, add=True, allow_word=word)
        if answer in ("n", "no"):
            return _Refused(refusal_reason)
        if answer:
            return _NextCandidate(answer, refusal_reason)


def _refuse(io: PromptIO, reason: str, *, verdict: str, candidate: str) -> _Refused:
    """Say why the value is refused, so the caller asks again; without a terminal, exit 2."""
    if not io.terminal or verdict == "ownership":
        raise PromptExit(EXIT_REFUSED, reason, verdict=verdict, candidate=candidate)
    io.say(reason)
    return _Refused(reason)


def choose_remote_by_hand(
    value: str,
    *,
    io: PromptIO,
    allocate: Callable[[str | None, bool], tuple[str, str]],
    allow_name: bool = False,
) -> tuple[str, str]:
    """Run the hand-chosen name prompt locally around a remote ``allocate-session-name`` call."""
    candidate: str | None = value.lower()
    from_free = False
    given = True
    original_reason: str | None = None
    try:
        while True:
            if candidate is None:
                answer = io.ask(QUESTION)
                if answer is None:
                    raise PromptExit(EXIT_ABORTED, "end of input; nothing was created")
                cleaned = answer.strip().lower()
                if not cleaned:
                    raise PromptExit(EXIT_REFUSED, original_reason or "cancelled; nothing was created")
                if cleaned == "auto":
                    return allocate(None, False)
                candidate, from_free, given = cleaned, True, False
            if not given and not _SESSION_TOKEN_RE.fullmatch(candidate):
                io.say(f'"{candidate}" is not lowercase letters only.')
                candidate = None
                continue
            try:
                return allocate(candidate, allow_name and given)
            except RemoteAllocationRefusedError as exc:
                refusal = exc.refusal
                if original_reason is None:
                    original_reason = refusal.reason
                if not io.terminal or refusal.verdict == "ownership":
                    raise PromptExit(
                        EXIT_REFUSED,
                        refusal.reason,
                        verdict=refusal.verdict,
                        candidate=refusal.candidate,
                    ) from exc
                if refusal.verdict == "unknown" and from_free:
                    try:
                        return allocate(refusal.candidate, True)
                    except RemoteAllocationRefusedError as retry_exc:
                        io.say(retry_exc.refusal.reason)
                        candidate = None
                        continue
                if refusal.verdict in ("word", "unknown"):
                    question = _prompt_question(refusal.candidate, word=refusal.verdict == "word")
                    while True:
                        answer = io.ask(question)
                        if answer is None:
                            raise PromptExit(EXIT_ABORTED, "end of input; nothing was created") from None
                        cleaned = answer.strip().lower()
                        if cleaned in ("y", "yes"):
                            try:
                                return allocate(refusal.candidate, True)
                            except RemoteAllocationRefusedError as retry_exc:
                                io.say(retry_exc.refusal.reason)
                                candidate = None
                                break
                        if cleaned in ("n", "no"):
                            candidate = None
                            break
                        if cleaned == "auto":
                            return allocate(None, False)
                        if cleaned:
                            candidate, from_free, given = cleaned, False, False
                            break
                    continue
                io.say(refusal.reason)
                candidate = None
    except KeyboardInterrupt:
        raise PromptExit(EXIT_ABORTED, "cancelled; nothing was created") from None


def _write_picked(
    registry: reg.Registry,
    slot: reg.Slot,
    io: PromptIO,
    words: frozenset[str],
    rng: random.Random | None,
    *,
    reserved_names: frozenset[str] | None = None,
) -> reg.Reservation:
    from . import session_title

    try:
        resolved_reserved = session_title.resolve_reserved_names() if reserved_names is None else reserved_names
    except session_title.TitleError as exc:
        raise PromptExit(EXIT_REFUSED, str(exc)) from exc
    try:
        return reg.reserve_picked(
            registry, slot, spool=reg.read_spool(), words=words, rng=rng, reserved_names=resolved_reserved
        )
    except session_naming.NamePoolExhaustedError as exc:
        raise PromptExit(1, str(exc)) from exc
    except (reg.RegistryUnreachableError, reg.RegistryContendedError) as failure:
        try:
            reservation = reg.take_spare(registry, slot, cause=str(failure), reserved_names=resolved_reserved)
        except reg.SparesExhaustedError as exc:
            raise PromptExit(EXIT_UNREACHABLE, str(exc)) from exc
        io.say(f"offline: using reserved spare {reservation.name} ({failure})")
        return reservation
