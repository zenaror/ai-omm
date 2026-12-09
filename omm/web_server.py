"""Small stdlib HTTP server for managing a trusted local OMM."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from urllib.parse import parse_qs, unquote, urlsplit

from .service import OMM
from .topology import TopologyError, load_topology
from .backup_state import read_backup_state
from .sync import SyncError, sync_with_backup
from .backup_worker import BackupError
from .skills import resolve_skill_chain, skill_catalog
from .errors import error_report
from .source_documents import read_source_batch
from .image_evidence import CARD_SUFFIX
from .image_transfer import MAX_UPLOAD_BYTES, parse_upload


def _json_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    result = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            result.append(json.loads(line))
    return result


def _skills(root: Path) -> list[dict]:
    result = []
    for document in skill_catalog(root):
        path = root / "skills" / document.name / "SKILL.md"
        result.append({
            "name": document.name,
            "scope": document.scope,
            "description": document.description[:240],
            "inherits": list(document.inherits),
            "source": path.relative_to(root).as_posix(),
        })
    return result


def _tree_stats(root: Path) -> tuple[int, float, list[Path]]:
    """Summarize a canonical folder in one walk for the management screen."""
    total_bytes = 0
    newest_change = 0.0
    markdown_files: list[Path] = []
    if not root.exists():
        return total_bytes, newest_change, markdown_files
    for directory, _, filenames in os.walk(root):
        for filename in filenames:
            path = Path(directory, filename)
            try:
                stat = path.stat()
            except OSError:
                continue
            total_bytes += stat.st_size
            if not path.is_symlink():
                newest_change = max(newest_change, stat.st_mtime)
                if path.suffix.lower() == ".md":
                    markdown_files.append(path)
    return total_bytes, newest_change, markdown_files


def dashboard_data(omm: OMM, query: str = "", scope: str = "", show_archived: bool = False) -> dict:
    """Return canonical data for the screen; SQLite is used only to find active notes."""
    with omm.operation_lock():
        catalog = omm.project_catalog()
        scope = catalog.canonical(scope) if scope else scope
        family = set(catalog.family(scope)) if scope else set()
        all_records = omm.records()
        active = [r for r in all_records if r.status == "active"]
        removed = [r for r in all_records if r.status != "active"]
        context_preview = None
        source_root = omm.root / "sources"
        source_scopes = {p.name for p in source_root.iterdir() if p.is_dir()} if source_root.exists() else set()
        handoffs = _json_lines(omm.store.handoffs_path)
        workstreams = omm.store.workstreams()
        continuity_scopes = {item.get("scope", "default") for item in handoffs + workstreams
                             if isinstance(item.get("scope", "default"), str)
                             and item.get("scope", "default").strip()}
        scopes = sorted({catalog.canonical(name) for name in
                         ({r.scope for r in all_records} | source_scopes | continuity_scopes | {"global"})})
        source_hits = []
        if query.strip():
            matched_ids = {r.id for r in omm.search(query, 100, scopes=[scope] if scope else None)}
            source_hits = [
                {"id": hit.id, "scope": hit.scope, "heading": hit.heading,
                 "content": hit.content[:1000], "truncated": len(hit.content) > 1000,
                 "source": hit.source, "evidence_path": hit.path if hit.path.endswith(CARD_SUFFIX) else None}
                for hit in omm.search_sources(query, 8, scopes=[scope] if scope else None)
            ]
            context_scopes = [scope] if scope else ["global"]
            if scope and scope != "global":
                context_scopes.insert(0, "global")
            context_text = omm.context(query, 5, scopes=context_scopes,
                                       state_scope=scope or "global", include_sources=False,
                                       budget_chars=5000)
            context_preview = {
                "content": context_text,
                "characters": len(context_text),
                "estimated_tokens": math.ceil(len(context_text) / 4),
            }
            if show_archived:
                needle = query.casefold()
                archived_matches = {r.id for r in removed if needle in (r.title + " " + r.content + " " + r.source).casefold()}
                matched_ids |= archived_matches
            chosen = [r for r in all_records if r.id in matched_ids]
        else:
            chosen = active + (removed if show_archived else [])
        if scope:
            chosen = [r for r in chosen if r.scope in family]
        chosen.sort(key=lambda r: r.created_at, reverse=True)
        records = [{
            "id": r.id, "kind": r.kind, "title": r.title, "content": r.content,
            "source": r.source, "evidence": r.evidence, "scope": r.scope,
            "status": r.status, "created_at": r.created_at, "tags": r.tags, "canonical_scope": catalog.canonical(r.scope),
        } for r in chosen[:200]]

        open_questions = sorted(
            (r for r in active if r.kind == "unknown"),
            key=lambda record: record.created_at,
            reverse=True,
        )
        open_question_items = [{
            "id": r.id, "title": r.title, "content": r.content,
            "source": r.source, "evidence": r.evidence, "scope": catalog.canonical(r.scope),
            "original_scope": r.scope, "created_at": r.created_at,
        } for r in open_questions]

        kinds: dict[str, int] = {}
        by_scope: dict[str, int] = {}
        for r in active:
            kinds[r.kind] = kinds.get(r.kind, 0) + 1
            canonical = catalog.canonical(r.scope)
            by_scope[canonical] = by_scope.get(canonical, 0) + 1
        memory_root = omm.root / "memory"
        memory_bytes, memory_change, _ = _tree_stats(memory_root)
        source_bytes, source_change, source_markdown = _tree_stats(source_root)
        index_path = omm.root / ".omm" / "index.sqlite3"
        index_bytes = index_path.stat().st_size if index_path.exists() else 0
        index_updated_at = datetime.fromtimestamp(index_path.stat().st_mtime).astimezone().isoformat(timespec="minutes") if index_path.exists() else None
        # An incremental note update can make the DB newer than stale sources.
        # Compare its recorded version, not modification dates, without rebuilding.
        index_current = False
        source_chunk_count = 0
        try:
            if omm.retriever.has_expected_schema():
                index_current = omm.retriever.indexed_fingerprint() == omm._canonical_fingerprint()
                source_chunk_count = omm.source_chunk_count()
        except (OSError, sqlite3.Error, RuntimeError):
            pass  # Canonical notes remain visible when the disposable index fails.
        backup_commit_at = None
        try:
            backup_commit_at = subprocess.run(
                ["git", "-C", str(omm.root), "log", "-1", "--format=%cI", "--", "memory", "skills", "sources"],
                capture_output=True, text=True, check=False, timeout=2,
            ).stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass
        skills = _skills(omm.root)
        try:
            topology = load_topology(omm.root)
        except TopologyError:
            topology = {}
        profiles = topology.get("project_profiles", {})
        profile = profiles.get(scope, {}) if scope else {}
        agents = [{**agent, "scope": scope} for agent in profile.get("agents", [])]
        if scope and not agents:
            for agent in topology.get("subagents", []):
                activation = str(agent.get("activation", ""))
                normalized_scope = scope.replace("-", "_")
                applies = normalized_scope in activation or scope in agent.get("name", "")
                if applies:
                    agents.append({**agent, "scope": scope})
        directly_applicable = [item for item in skills
                               if item["scope"] in {"global", "cross-project-domain", f"project:{scope}"}]
        inherited_by: dict[str, set[str]] = {}
        if scope:
            for item in directly_applicable:
                try:
                    chain = resolve_skill_chain(omm.root, item["name"])
                except ValueError:
                    continue
                for ancestor in chain[:-1]:
                    inherited_by.setdefault(ancestor.name, set()).add(item["name"])
        skills_by_name = {item["name"]: item for item in skills}
        applicable_names = {item["name"] for item in directly_applicable} | set(inherited_by)
        applicable_skills = []
        for name in sorted(applicable_names):
            item = dict(skills_by_name[name])
            item["inherited"] = name not in {skill["name"] for skill in directly_applicable}
            item["inherited_by"] = sorted(inherited_by.get(name, set()))
            applicable_skills.append(item)
        shared_knowledge = profile.get("shared_project_knowledge", [])
        project_sources = []
        selected_source_root = source_root if scope in scopes and scope and source_root.exists() else None
        if selected_source_root and selected_source_root.is_dir():
            for path in sorted(path for path in source_markdown
                               if path.relative_to(source_root).parts[0] in family):
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(omm.root).as_posix()
                with path.open("r", encoding="utf-8") as source_file:
                    preview = source_file.read(4096)
                first_heading = next(
                    (line.strip()[2:].strip() for line in preview.splitlines()
                     if line.lstrip().startswith("# ")),
                    path.stem.replace("-", " "),
                )
                project_sources.append({"path": relative, "title": first_heading,
                                        "image_evidence": path.name.endswith(CARD_SUFFIX),
                                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                        "bytes": path.stat().st_size,
                                        "file_modified_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()})
            project_sources.sort(key=lambda item: (item["file_modified_at"], item["path"]), reverse=True)
        scoped_records = [r for r in active if r.scope in family] if scope else []
        selected_handoff = next((h for h in reversed(handoffs)
                                 if scope and h.get("scope", "default") == scope), None)
        if scope and selected_handoff is None:
            historical = [h for h in handoffs if h.get("scope", "default") in family]
            selected_handoff = max(historical, key=lambda h: h.get("updated_at") or "", default=None)
        organization = {
            "scope": scope,
            "display_name": catalog.label(scope, profile.get("display_name", scope or "Todos os projetos")),
            "agents": agents,
            "skills": applicable_skills if scope else skills,
            "shared_project_knowledge": shared_knowledge,
            "sources": project_sources,
            "active_memory_count": len(scoped_records),
            "unknown_count": sum(r.kind == "unknown" for r in scoped_records),
            "handoff": selected_handoff,
            "aliases": catalog.family(scope)[1:] if scope else [],
        }
        scope_labels = {name: catalog.label(name, profiles.get(name, {}).get(
            "display_name", name.replace("-", " ").title())) for name in scopes}
        skill_bytes = sum((omm.root / item["source"]).stat().st_size for item in skills)
        policies = _json_lines(omm.store.policies_path)
        scoped_handoffs = [h for h in handoffs if not scope or h.get("scope", "default") in family]
        pending_proposals = omm.proposals(pending_only=True)
        if scope:
            pending_proposals = [item for item in pending_proposals
                                 if item["record"].get("scope") in family | {"global"}]
        return {
            "query": query.strip(),
            "summary": {
                "active_count": len(active), "archived_count": len(removed),
                "unknown_count": sum(r.kind == "unknown" for r in active),
                "memory_bytes": memory_bytes, "skill_count": len(skills),
                "skill_bytes": skill_bytes, "source_bytes": source_bytes,
                "index_bytes": index_bytes, "index_updated_at": index_updated_at,
                "index_current": index_current,
                "backup_commit_at": backup_commit_at,
                "backup_status": read_backup_state(omm.root),
                "source_chunk_count": source_chunk_count, "policy_count": len(policies),
                "handoff_count": len(handoffs), "agent_count": len(agents),
                "kinds": kinds, "scopes": by_scope,
            },
            "scopes": scopes,
            "scope_labels": scope_labels,
            "scope_categories": {name: catalog.category(name) for name in scopes},
            "scope_aliases": catalog.aliases,
            "records": records,
            "open_questions": open_question_items,
            "source_hits": source_hits,
            "context_preview": context_preview,
            "proposals": pending_proposals[:20],
            "proposal_count": len(pending_proposals),
            "proposal_ids": [item["id"] for item in pending_proposals],
            "organization": organization,
            "policies": [p for p in policies if not scope or p.get("scope", "default") in family],
            "handoff": selected_handoff if scope else (scoped_handoffs[-1] if scoped_handoffs else None),
            "skills": skills,
            "agents": agents,
        }


def make_handler(omm: OMM):
    web_root = Path(__file__).with_name("web")

    class Handler(BaseHTTPRequestHandler):
        server_version = "OMMWeb/0.1"

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'")
            self.send_header("Cache-Control", "no-store")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # A browser may leave while sync/search is busy. Do not attempt a
                # second error response over the same disconnected socket.
                pass

        def _send_json(self, status: int, value: dict) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _authorized(self) -> bool:
            password = os.getenv("OMM_WEB_PASSWORD", "")
            if not password:
                return True
            expected_user = os.getenv("OMM_WEB_USERNAME", "omm")
            supplied = self.headers.get("Authorization", "")
            try:
                scheme, encoded = supplied.split(" ", 1)
                if scheme.lower() != "basic":
                    raise ValueError("not basic auth")
                username, candidate = base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
            except (ValueError, UnicodeError, binascii.Error):
                username, candidate = "", ""
            valid_user = hmac.compare_digest(username.encode(), expected_user.encode())
            valid_password = hmac.compare_digest(candidate.encode(), password.encode())
            if valid_user and valid_password:
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="OMM", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return False

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            try:
                return urlsplit(origin).netloc.lower() == self.headers.get("Host", "").lower()
            except ValueError:
                return False

        def _authorized_image(self) -> bool:
            supplied = self.headers.get("Authorization", "")
            if supplied.lower().startswith("bearer "):
                expected = os.getenv("OMM_MCP_TOKEN", "")
                token = supplied[7:]
                if expected and hmac.compare_digest(token.encode(), expected.encode()):
                    return True
                self._send_json(401, {"error": "Token de acesso recusado."})
                return False
            return self._authorized()

        def _image_error(self, error: Exception) -> None:
            report = error_report(error, "image_evidence")["error"]
            status = 404 if isinstance(error, FileNotFoundError) else 400
            if report["code"] == "VERSION_CONFLICT":
                status = 409
            self._send_json(status, {"error": report["message"], "code": report["code"],
                                     "recovery": report["recovery"]})

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            parsed = urlsplit(self.path)
            if parsed.path in {"/api/images", "/api/images/content"}:
                if not self._authorized_image():
                    return
                params = parse_qs(parsed.query)
                try:
                    if parsed.path == "/api/images":
                        self._send_json(200, omm.list_images(params.get("scope", [""])[0],
                                                            int(params.get("offset", ["0"])[0]), 10))
                    else:
                        raw, mime, _ = omm.read_image(params.get("path", [""])[0], params.get("variant", ["preview"])[0])
                        self._send(200, raw, mime)
                except (OSError, ValueError, TypeError) as exc:
                    self._image_error(exc)
                return
            if not self._authorized():
                return
            if parsed.path == "/":
                self._send(200, (web_root / "index.html").read_bytes(), "text/html; charset=utf-8")
                return
            if parsed.path in {"/app.js", "/styles.css"}:
                content_type = "text/javascript; charset=utf-8" if parsed.path.endswith(".js") else "text/css; charset=utf-8"
                self._send(200, (web_root / parsed.path.lstrip("/")).read_bytes(), content_type)
                return
            if parsed.path == "/api/source":
                params = parse_qs(parsed.query)
                try:
                    request = {"path": params.get("path", [""])[0],
                               "start_char": int(params.get("start_char", ["0"])[0]),
                               "max_chars": 16000}
                    if "expected_sha256" in params:
                        request["expected_sha256"] = params["expected_sha256"][0]
                    self._send_json(200, read_source_batch(omm.root, [request]))
                except (OSError, ValueError, TypeError) as exc:
                    report = error_report(exc, "read_source_batch")["error"]
                    status = 409 if report["code"] == "VERSION_CONFLICT" else (404 if report["code"] == "NOT_FOUND" else 400)
                    self._send_json(status, {"error": report["message"], "recovery": report["recovery"]})
                return
            if parsed.path == "/api/dashboard":
                params = parse_qs(parsed.query)
                query = params.get("q", [""])[0][:300]
                scope = params.get("scope", [""])[0][:120]
                archived = params.get("archived", ["0"])[0] == "1"
                try:
                    self._send_json(200, dashboard_data(omm, query, scope, archived))
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(500, {"error": f"Não foi possível ler a memória: {exc}"})
                return
            self._send_json(404, {"error": "Página não encontrada."})

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            is_image = urlsplit(self.path).path == "/api/images"
            if not (self._authorized_image() if is_image else self._authorized()):
                return
            if not self._same_origin():
                self._send_json(403, {"error": "Pedido recusado: a página de origem não é a OMM."})
                return
            if is_image:
                if os.getenv("OMM_MCP_ADMIN_TOKEN") and self.headers.get("Authorization", "").lower().startswith("bearer "):
                    self._send_json(403, {"error": "Use a conexão ADM ou a autenticação do painel."})
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get("Transfer-Encoding") or not 1 <= size <= MAX_UPLOAD_BYTES:
                        self.close_connection = True
                        self._send_json(413, {"error": "Cada imagem precisa ter até 10 MiB. Envie um arquivo por pedido."})
                        return
                    self.connection.settimeout(30)
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise ValueError("Envio incompleto.")
                    scope, raw, metadata = parse_upload(self.headers.get("Content-Type", ""), body)
                    result = omm.import_image(scope, raw, metadata)
                    self._send_json(200 if result["status"] == "already_present" else 201, result)
                except (OSError, ValueError, TypeError) as exc:
                    self._image_error(exc)
                return
            if urlsplit(self.path).path == "/api/proposals/review-batch":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if size < 1 or size > 512000:
                        raise ValueError("Pedido inválido ou grande demais.")
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict) or payload.get("action") not in {"approve", "reject"}:
                        raise ValueError("Escolha aprovar ou recusar as sugestões.")
                    approve = payload["action"] == "approve"
                    result = omm.review_proposals(payload.get("ids"), approve)
                    verb = "aprovadas" if approve else "recusadas"
                    message = f"{result['reviewed']} sugestões {verb}."
                    if result["skipped"]:
                        message += f" {result['skipped']} já revisadas ou indisponíveis foram ignoradas."
                    if result["index_pending"]:
                        message += " As decisões estão salvas; a busca será atualizada na próxima consulta."
                    self._send_json(200, {**result, "message": message})
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": str(exc) or "Pedido inválido."})
                except (OSError, sqlite3.Error, RuntimeError) as exc:
                    report = error_report(exc, "review_proposals")["error"]
                    self._send_json(503, {"error": report["message"], "code": report["code"],
                                          "recovery": "Atualize a lista para conferir o que foi guardado antes de tentar novamente."})
                return
            proposal_match = re.fullmatch(r"/api/proposals/([A-Za-z0-9-]+)/review", urlsplit(self.path).path)
            if proposal_match:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if size < 1 or size > 2048:
                        raise ValueError("pedido inválido")
                    payload = json.loads(self.rfile.read(size))
                    action = payload.get("action")
                    if action not in {"approve", "reject"}:
                        raise ValueError("Escolha aprovar ou recusar a sugestão.")
                    proposal = omm.review_proposal(unquote(proposal_match.group(1)), action == "approve")
                    message = "Sugestão aprovada e adicionada à busca." if action == "approve" else "Sugestão recusada; o histórico foi preservado."
                    if proposal["index_pending"]:
                        message = "Sugestão aprovada e guardada. A busca será atualizada na próxima consulta."
                    self._send_json(200, {"id": proposal["id"], "status": proposal["status"],
                                          "index_pending": proposal["index_pending"], "message": message})
                except KeyError:
                    self._send_json(404, {"error": "Essa sugestão não existe mais."})
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": str(exc) or "Pedido inválido."})
                return
            if urlsplit(self.path).path == "/api/sync":
                try:
                    result = sync_with_backup(
                        omm.root,
                        os.getenv("OMM_GIT_BACKUP_REMOTE", "origin"),
                        os.getenv("OMM_GIT_BACKUP_BRANCH", "main"),
                        os.getenv("OMM_GIT_BACKUP_REPOSITORY_URL", "").strip(),
                        os.getenv("OMM_GIT_BACKUP_USERNAME", "x-access-token"),
                        os.getenv("OMM_GIT_BACKUP_TOKEN", ""),
                        os.getenv("OMM_GIT_BACKUP_AUTHOR_NAME", "OMM Backup"),
                        os.getenv("OMM_GIT_BACKUP_AUTHOR_EMAIL", "omm@localhost"),
                    )
                    omm.rebuild()
                    self._send_json(200, {"message": result})
                except (SyncError, BackupError, OSError, ValueError) as exc:
                    self._send_json(409, {"error": str(exc)})
                return
            match = re.fullmatch(r"/api/records/([A-Za-z0-9-]+)/status", urlsplit(self.path).path)
            if not match:
                self._send_json(404, {"error": "Ação não encontrada."})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size < 1 or size > 2048:
                    raise ValueError("pedido inválido")
                payload = json.loads(self.rfile.read(size))
                status = payload.get("status")
                record = omm.set_record_status(unquote(match.group(1)), status)
                self._send_json(200, {"id": record.id, "status": record.status})
            except KeyError:
                self._send_json(404, {"error": "Essa anotação não existe mais."})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc) or "Pedido inválido."})

        def do_DELETE(self) -> None:  # noqa: N802 - stdlib handler API
            is_image = urlsplit(self.path).path == "/api/images"
            if not (self._authorized_image() if is_image else self._authorized()):
                return
            if not self._same_origin():
                self._send_json(403, {"error": "Pedido recusado: a página de origem não é a OMM."})
                return
            if is_image:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= size <= 4096:
                        raise ValueError("Pedido inválido.")
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        raise ValueError("Pedido inválido.")
                    self._send_json(200, omm.delete_image(payload.get("path", ""), payload.get("expected_sha256", "")))
                except (OSError, ValueError, TypeError) as exc:
                    self._image_error(exc)
                return
            if urlsplit(self.path).path == "/api/sources":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if size < 1 or size > 4096:
                        raise ValueError("pedido inválido")
                    payload = json.loads(self.rfile.read(size))
                    result = omm.delete_source(payload.get("path", ""), payload.get("expected_sha256", ""))
                    omm.rebuild()
                    result["message"] = "Fonte removida dos arquivos atuais. Cópias em commits antigos do Git podem continuar existindo."
                    self._send_json(200, result)
                except FileNotFoundError:
                    self._send_json(404, {"error": "Essa fonte não existe mais."})
                except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                    self._send_json(400, {"error": str(exc) or "Não foi possível remover a fonte."})
                return
            match = re.fullmatch(r"/api/records/([A-Za-z0-9-]+)", urlsplit(self.path).path)
            if not match:
                self._send_json(404, {"error": "Ação não encontrada."})
                return
            try:
                record = omm.delete_retracted_record(unquote(match.group(1)))
                self._send_json(200, {"id": record.id, "deleted": True})
            except KeyError:
                self._send_json(404, {"error": "Essa anotação não existe mais."})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            print("OMM web: " + format % args, flush=True)

    return Handler


def start_dashboard(omm: OMM, host: str = "127.0.0.1", port: int = 8001) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(omm))
    import threading
    thread = threading.Thread(target=server.serve_forever, name="omm-web", daemon=True)
    thread.start()
    return server


def main() -> None:
    from .service import OMM
    root = Path(os.getenv("OMM_DATA_ROOT", "/data"))
    host = os.getenv("OMM_WEB_HOST", "127.0.0.1")
    port = int(os.getenv("OMM_WEB_PORT", "8001"))
    omm = OMM(root)
    omm.init()
    server = ThreadingHTTPServer((host, port), make_handler(omm))
    print(f"Painel OMM disponível em http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
