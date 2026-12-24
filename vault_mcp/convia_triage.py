"""Triage strict, hors LLM, des projections ConvIA.

Ce module ne modifie jamais la base, le RAW, le Wiki ou l'index RAG.
Le retour ``KEEP`` est volontairement le comportement par défaut.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


VERSION = "convia-triage-v1"
KEEP = "KEEP"
NO_USER = "no_user_content"
TRIVIAL = "trivial_closed_set"
EXACT_PROBE = "probe_reply_exactly"

_ROLE = re.compile(r"(?m)^## (User|Assistant)\s*$")
_EVENTS = re.compile(r"(?mi)^# Technical events relevant to analysis\s*$")
_TRIVIAL = frozenset({"ok", "okay", "allo", "hy", "hi", "hello", "salut", "bonjour", "merci", "thanks"})
_PROBE = re.compile(
    r"(?i)^(?:reply(?:\s+with)?|respond|reponds|réponds)"
    r"\s+(?:exactly|exactement|uniquement|only)(?:\s+(?:with|by|par))?\s*[: ]\s*"
    r"([A-Za-z][A-Za-z0-9_-]{1,63})\s*[.!]?\s*$"
)
_GENERIC_ASSISTANT = re.compile(
    r"(?i)^(?:bonjour(?:\s+[\w-]+)?\s*[!,.]?\s*|hello\s*[!,.]?\s*|hey there\s*[!,.]?\s*)"
    r"(?:(?:comment puis-je vous aider|how can i help you|what can i help you with|"
    r"que puis-je faire pour vous).*)?$"
)
_CONTINUATION = re.compile(r"(?i)\b(branch(?:e)?|continuation|reprise|resume|follow-up|suite de)\b")


@dataclass(frozen=True)
class Decision:
    reason: str = KEEP
    classifier_version: str = VERSION

    @property
    def skipped(self) -> bool:
        return self.reason != KEEP


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip()
    value = re.sub(r"\s+", " ", value)
    return value.strip('"\'“” ').strip()


def _parse(projection: str) -> tuple[str, list[str], list[str]] | None:
    """Lecture prudente du format canonique (# Conversation, ## User/Assistant)."""
    if not isinstance(projection, str) or not projection.startswith("# Conversation"):
        return None
    if _EVENTS.search(projection) or "<local-command-" in projection.lower():
        return None
    matches = list(_ROLE.finditer(projection))
    if not matches:
        return None
    prefix = projection[: matches[0].start()]
    users: list[str] = []
    assistants: list[str] = []
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(projection)
        value = _normalize(projection[match.end():end])
        if match.group(1) == "User":
            users.append(value)
        else:
            assistants.append(value)
    return prefix, users, assistants


def classify(projection: str, *, continuation: bool = False) -> Decision:
    """Skip uniquement si la conversation COMPLETE est trivialement sans intérêt.

    Les conversations de moins de 2 KiB ne sont pas spéciales ici : la taille
    présélectionne éventuellement un batch, elle ne décide jamais un skip.
    """
    parts = _parse(projection)
    if parts is None or continuation:
        return Decision()
    header, users, assistants = parts
    if _CONTINUATION.search(header):
        return Decision()
    if len(users) > 2 or len(assistants) > 2:
        return Decision()
    if not users:
        if not assistants or all(not a or _GENERIC_ASSISTANT.fullmatch(a) for a in assistants):
            return Decision(NO_USER)
        return Decision()
    if any(not u for u in users):
        return Decision()
    if len(users) == 1:
        probe = _PROBE.fullmatch(users[0])
        if probe and (
            not assistants or (len(assistants) == 1 and assistants[0] == probe.group(1))
        ):
            return Decision(EXACT_PROBE)
    if all(u.lower().strip(".!?") in _TRIVIAL for u in users):
        if all(_GENERIC_ASSISTANT.fullmatch(a) for a in assistants):
            return Decision(TRIVIAL)
        if not assistants:
            return Decision(TRIVIAL)
    return Decision()
