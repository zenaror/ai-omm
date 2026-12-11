"""Small, versioned handoff reads and compare-and-swap field updates."""
from __future__ import annotations

import json
import re

from .errors import OMMError
from .redaction import find_credentials

_FIELDS = ("summary", "blockers", "open_questions", "next_actions")
_MUTABLE = set(_FIELDS) | {"status", "repository", "branch", "git_revision", "session_id"}


def _hash(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("Use o SHA-256 completo do handoff.")
    return value.lower()


def read_handoff_page(omm, scope="global", workstream_id=None, field="summary",
                      start_char=0, max_chars=2500, expected_sha256=None,
                      known_sha256=None):
    """Read one field, with a full-state digest; unchanged versions omit content."""
    if field not in (*_FIELDS, "digest"):
        raise ValueError("Campo de handoff desconhecido.")
    if type(start_char) is not int or start_char < 0 or type(max_chars) is not int or not 1 <= max_chars <= 12000:
        raise ValueError("Use start_char >= 0 e max_chars entre 1 e 12000.")
    if expected_sha256 is not None:
        expected_sha256 = _hash(expected_sha256)
    if known_sha256 is not None:
        known_sha256 = _hash(known_sha256)
    current = omm.get_handoff(scope, workstream_id)
    state, digest = current["state"], current["sha256"]
    if expected_sha256 is not None and expected_sha256 != digest:
        raise OMMError("VERSION_CONFLICT", "O handoff mudou durante a leitura.",
                       "Leia o novo digest e reinicie a leitura necessária.")
    value = state.get(field, "" if field == "summary" else [])
    body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if field == "digest":
        body = ""
    if start_char > len(body):
        raise ValueError("start_char ultrapassa o campo.")
    unchanged = known_sha256 == digest
    end = start_char if unchanged else min(start_char + max_chars, len(body))
    return {
        "scope": current["scope"], "workstream_id": current["workstream_id"], "sha256": digest,
        "status": state.get("status", ""), "git_revision": state.get("git_revision"),
        "repository": state.get("repository"), "branch": state.get("branch"),
        "updated_at": state.get("updated_at"), "field": field,
        "summary_chars": len(state.get("summary") or ""),
        "blocker_count": len(state.get("blockers") or []),
        "question_count": len(state.get("open_questions") or []),
        "next_action_count": len(state.get("next_actions") or []),
        "unchanged": unchanged, "content": body[start_char:end],
        "start_char": start_char, "total_chars": len(body),
        "next_start_char": end if not unchanged and end < len(body) else None,
        "selection_warning": current.get("selection_warning"),
        "checkpoint_exists": bool(state.get("updated_at")),
    }


def patch_handoff(omm, scope, expected_sha256, changes, actor="agent", workstream_id=None):
    """Update selected known fields under the existing reentrant operation lock."""
    expected = _hash(expected_sha256)
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200 or find_credentials(actor):
        raise ValueError("Informe um identificador de autor curto, sem credenciais.")
    if not isinstance(changes, dict) or not changes or set(changes) - _MUTABLE:
        raise ValueError("Informe apenas campos editáveis do handoff.")
    for key, value in changes.items():
        if key in {"blockers", "open_questions", "next_actions"}:
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError("Bloqueios, perguntas e ações precisam ser listas de texto.")
        elif key in {"status", "summary"}:
            if not isinstance(value, str) or (key == "status" and not value.strip()):
                raise ValueError("Estado e resumo precisam ser texto.")
        elif value is not None and not isinstance(value, str):
            raise ValueError("Metadados precisam ser texto ou nulos.")
    if find_credentials(json.dumps(changes, ensure_ascii=False)):
        raise ValueError("Não inclua credenciais no handoff.")
    with omm.operation_lock():
        current = omm.get_handoff(scope, workstream_id)
        state = current["state"]
        if current["sha256"] != expected:
            raise OMMError("VERSION_CONFLICT", "O handoff mudou; nada foi gravado.",
                           "Leia o campo necessário na nova versão e mescle novamente.")
        if (not state.get("updated_at") or state.get("scope", "default") != current["scope"]
                or state.get("workstream_id") != workstream_id or current.get("selection_warning")):
            raise OMMError("INVALID_ARGUMENT", "A seleção não tem um checkpoint próprio.",
                           "Confira o escopo e use a gravação completa explícita para um novo checkpoint.")
        allowed = _MUTABLE | {"schema_version", "scope", "workstream_id", "updated_at", "updated_by"}
        if set(state) - allowed:
            raise ValueError("O checkpoint tem campos legados; use a atualização completa após revisão.")
        merged = {**state, **changes}
        if merged == state:
            return {"sha256": expected, "changed": False, "scope": current["scope"]}
        omm.handoff(merged["status"], merged["summary"], merged.get("blockers", []),
                    merged.get("open_questions", []), merged.get("next_actions", []), actor,
                    merged.get("session_id"), workstream_id, current["scope"], expected,
                    merged.get("repository"), merged.get("branch"), merged.get("git_revision"))
        return {"sha256": omm.get_handoff(current["scope"], workstream_id)["sha256"],
                "changed": True, "scope": current["scope"]}
