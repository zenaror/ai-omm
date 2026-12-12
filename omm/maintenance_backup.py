"""Validate durable maintenance records before backing up or importing a tree.

No archived program is executed and no recovery blob is copied here.  The
inspection and receipt identities bind the durable metadata; regular artifact
validation remains the responsibility of the source backup validator.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tempfile

from .errors import OMMError


STAGE_PREFIXES = (".omm-large-curation-", ".omm-copy-retire-", ".omm-copy-retirement-", ".omm-text-retirement-")
STATE_KEYS = {
    "schema", "job_id", "scope", "operation", "input_sha256", "plan_sha256", "revision", "generation",
    "status", "mode", "created_at", "updated_at", "pause_requested", "data_changes_possible",
    "transaction_pending", "results", "progress", "error", "validation", "current_batch", "batch_number",
    "batches_total", "batch_attempts", "accounting", "inspection", "result_available", "result_sha256",
}
REQUIRED_STATE_KEYS = {
    "schema", "job_id", "scope", "operation", "input_sha256", "plan_sha256", "revision", "generation",
    "status", "mode", "created_at", "updated_at", "pause_requested", "data_changes_possible",
    "results", "progress", "error",
}
STABLE = {"created", "ready", "paused", "needs_resume", "failed", "completed"}
INSPECTION_FILES = {"request.json", "inspection.json", "members.jsonl", "inspection.pending", "members.pending"}


class MaintenanceValidationError(ValueError):
    def __init__(self, message, path="sources"):
        super().__init__("Backup de manutenção: " + message)
        self.path = path


def _fail(message, path="sources"):
    raise MaintenanceValidationError(message, path)


def _at_path(path, check, *args):
    try:
        return check(*args)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        if isinstance(exc, MaintenanceValidationError):
            if exc.path == "sources":
                exc.path = path
            raise
        raise MaintenanceValidationError("falha na verificação do registro.", path) from exc


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _namespace(path):
    """Return the exact native job prefix; never grant a suffix-wide exception."""
    from . import maintenance as mt
    parts = PurePosixPath(path).parts
    if any(part.startswith(STAGE_PREFIXES) for part in parts):
        _fail("há uma área de transação pendente; retome sua operação antes do backup.")
    if ".omm-maintenance" not in parts:
        return None
    if (len(parts) < 5 or parts[0] != "sources" or parts[2:4] != ("artifacts", ".omm-maintenance")
            or not mt.HASH.fullmatch(parts[4]) or any(p in {".", ".."} for p in parts)):
        _fail("caminho de manutenção fora do formato conhecido.")
    from .image_evidence import scope_name
    scope_name(parts[1])
    return "/".join(parts[:5])


def _known_file(relative):
    from . import maintenance as mt
    prefix = _namespace(relative)
    if prefix is None:
        return None
    suffix = relative[len(prefix) + 1:]
    if suffix in {".input.json.pending", ".state.json.pending", ".result.json.pending"}:
        _fail("há um registro temporário da operação; retome-a pela ferramenta antes do backup.")
    if suffix == "input.json":
        return mt.MAX_PLAN_BYTES + 1
    if suffix in {"state.json", "result.json"}:
        return mt.MAX_STATE_BYTES + 1
    if suffix in {"control/.omm-write.lock", "worker/.omm-write.lock"}:
        return 1
    if suffix.startswith("inspection/") and suffix.split("/", 1)[1] in INSPECTION_FILES:
        from .artifact_inventory import _LIMITS
        name = suffix.split("/", 1)[1]
        return _LIMITS["manifest_bytes"] if name.startswith("members.") else mt.MAX_PLAN_BYTES + 1
    _fail("arquivo desconhecido na área de manutenção: " + relative)


def _check_job_files(root, folder):
    from . import maintenance as mt
    accepted = set()
    for current, directories, files in os.walk(folder, followlinks=False):
        current = Path(current)
        for name in directories:
            path = current / name
            suffix = path.relative_to(folder).as_posix()
            if path.is_symlink() or suffix not in {"control", "worker", "inspection"}:
                _fail("pasta ou link desconhecido em " + path.relative_to(root).as_posix())
        for name in files:
            path = current / name
            relative = path.relative_to(root).as_posix()
            maximum = _known_file(relative)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
                _fail("arquivo irregular, com vínculo ou grande demais em " + relative)
            if path.name == ".omm-write.lock" and mt._read(path, 1) not in {b"", b"\0"}:
                _fail("o arquivo de coordenação contém dados inesperados.")
            accepted.add(relative)
    return accepted


def _inert_rejected_inspection(folder, state, payload, error):
    """Preserve bounded legacy admission failures, never reuse their input.

    The old entry point persisted incomplete part dictionaries before the
    worker rejected them. Admit missing required fields or the known legacy
    bytes field beside complete part identities. This preserves a rejected
    declaration, not a measured size or a successful inspection. Other fields
    and malformed values stay blocked. Reproduce the pre-I/O rejection and
    require no output, worker or transaction. The caller has already checked
    the unchanged input and state identities.
    """
    from . import artifacts, artifact_inventory as inventory, maintenance as mt
    from .locking import data_lock_held
    from .redaction import find_credentials

    message = "Cada parte precisa de path, sha256 e, opcionalmente, descriptor_sha256."
    if error.code != "INVALID_ARGUMENT" or error.message != message:
        return False
    expected_error = {"type": "OMMError", "message": message, "blockers": [],
                      "blockers_count": 0, "write_outcome": "cleanup_not_started"}
    prefix = f"sources/{state['scope']}/artifacts/"
    for part in payload["parts"]:
        if not isinstance(part, dict) or set(part) - {"path", "sha256", "descriptor_sha256", "bytes"}:
            return False
        if "bytes" in part and (not {"path", "sha256"} <= set(part)
                or type(part["bytes"]) is not int or not 1 <= part["bytes"] <= artifacts.MAX_BYTES):
            return False
        if "path" in part:
            path = part["path"]
            if (not isinstance(path, str) or not path.startswith(prefix)
                    or not inventory._CARD.fullmatch(path[len(prefix):])):
                return False
        for key in ("sha256", "descriptor_sha256"):
            if key in part and (not isinstance(part[key], str) or not mt.HASH.fullmatch(part[key])):
                return False
    return (set(state) == REQUIRED_STATE_KEYS | {"transaction_pending"}
            and state["operation"] == "inspect" and state["mode"] == "inspect"
            and state["status"] == "failed" and state["data_changes_possible"] is False
            and state["transaction_pending"] is False and state["pause_requested"] is False
            and state["progress"] == {} and state["results"] == {}
            and state["error"] == expected_error and not (folder / "inspection").exists()
            and not data_lock_held(mt._worker_lock(folder))
            and not any(find_credentials(value) for part in payload["parts"]
                        for value in part.values() if isinstance(value, str)))


def _state_and_input(root, prefix):
    from . import maintenance as mt
    folder = root / prefix
    state = mt._json(folder / "state.json")
    if (not isinstance(state, dict) or state.get("schema") != mt.JOB_SCHEMA
            or state.get("job_id") != folder.name or not _integer(state.get("revision"), 1)):
        _fail("o estado não pertence a esta operação.")
    payload = mt._json(folder / "input.json", mt.MAX_PLAN_BYTES)
    scope, job_id = PurePosixPath(prefix).parts[1], folder.name
    operation = state.get("operation")
    identity = mt._sha(mt._bytes(payload))
    if (set(state) - STATE_KEYS or not REQUIRED_STATE_KEYS <= set(state)
            or state.get("scope") != scope or operation not in {"curation", "inspect", "read_member"}
            or state.get("input_sha256") != identity
            or mt._sha(mt._bytes({"operation": operation, "scope": scope, "identity": identity})) != job_id
            or not _integer(state.get("generation"))
            or any(type(state.get(k)) is not bool for k in ("pause_requested", "data_changes_possible"))
            or ("transaction_pending" in state and type(state["transaction_pending"]) is not bool)
            or not isinstance(state.get("results"), dict) or not isinstance(state.get("progress"), dict)
            or (state.get("error") is not None and not isinstance(state["error"], dict))
            or any(not isinstance(state.get(k), str) for k in ("created_at", "updated_at"))):
        _fail("estado, entrada ou identidade da operação não conferem.")
    if state.get("status") in mt.ACTIVE:
        _fail("a operação ainda está em execução ou aguarda retomada; tente o backup depois de uma parada estável.")
    if state.get("status") not in STABLE:
        _fail("fase desconhecida na operação.")
    if state.get("transaction_pending", state["data_changes_possible"] and state["status"] != "completed"):
        _fail("há uma transação aplicada parcialmente; retome-a antes do backup.")
    allowed_modes = {"curation": {None, "validate", "apply"}, "inspect": {None, "inspect"},
                     "read_member": {None, "read_member"}}
    if state.get("mode") not in allowed_modes[operation]:
        _fail("modo incompatível com a operação.")
    if operation == "curation":
        plan, checked = mt.validate_plan(payload, scope)
        if state.get("plan_sha256") != checked:
            _fail("o plano não corresponde ao estado.")
        batches = {b["name"]: b for b in plan["batches"]}
        validation = state.get("validation")
        if validation is not None:
            if (not isinstance(validation, dict) or validation.get("plan_sha256") != checked
                    or not isinstance(validation.get("batches"), dict)
                    or set(validation["batches"]) != set(batches)
                    or any(v not in mt.VALIDATED for v in validation["batches"].values())):
                _fail("a validação salva não corresponde aos lotes do plano.")
        if state["status"] in {"ready", "completed"} and validation is None:
            _fail("a operação não tem a validação exigida pela fase.")
        for name, result in state["results"].items():
            if (name not in batches or not isinstance(result, dict)
                    or result.get("manifest_sha256") != batches[name]["manifest_sha256"]
                    or result.get("scope") != scope or not isinstance(result.get("status"), str)):
                _fail("um resultado não corresponde ao lote do plano.")
        attempts = state.get("batch_attempts", {})
        if not isinstance(attempts, dict) or any(name not in batches or not isinstance(value, dict)
                or value.get("manifest_sha256") != batches[name]["manifest_sha256"] for name, value in attempts.items()):
            _fail("uma tentativa não corresponde ao lote do plano.")
        if state["status"] == "completed" and (set(state["results"]) != set(batches)
                or any(r["status"] not in mt.FINISHED for r in state["results"].values())):
            _fail("a conclusão não cobre todos os lotes.")
    else:
        if state.get("plan_sha256") is not None or state["data_changes_possible"] or state["results"]:
            _fail("uma operação de leitura contém estado de retirada de arquivos.")
        if operation == "inspect":
            from . import artifact_inventory as inventory
            if not isinstance(payload, dict) or set(payload) != {"scope", "parts", "archive_sha256", "archive_bytes", "format"} or payload["scope"] != scope:
                _fail("entrada de inspeção inválida.")
            try:
                inventory._request_bytes(scope, payload["parts"], payload["archive_sha256"], payload["archive_bytes"], payload["format"], inventory._limits(None))
            except OMMError as exc:
                if not _inert_rejected_inspection(folder, state, payload, exc):
                    raise
        else:
            keys = {"inspection_id", "inspection_input_sha256", "inspection_sha256", "member_index", "expected_sha256", "offset", "max_bytes"}
            if not isinstance(payload, dict) or set(payload) != keys:
                _fail("entrada de leitura de membro inválida.")
            for key in ("inspection_id", "inspection_input_sha256", "inspection_sha256", "expected_sha256"):
                mt._hash(payload[key])
            if (not _integer(payload["member_index"]) or not _integer(payload["offset"])
                    or not _integer(payload["max_bytes"], 1) or payload["max_bytes"] > 262144):
                _fail("a faixa de leitura do membro é inválida.")
    return {"state": state, "input": payload, "state_sha256": mt._sha(mt._bytes(state))}


def _inspection(root, prefix, record):
    from . import artifact_inventory as inventory, maintenance as mt
    state, payload = record["state"], record["input"]
    folder = root / prefix / "inspection"
    if not folder.exists():
        if state["status"] == "completed":
            _fail("a inspeção concluída perdeu seu inventário.")
        return
    names = {path.name for path in folder.iterdir()}
    if names != {"request.json", "inspection.json", "members.jsonl"}:
        _fail("a inspeção tem arquivos pendentes; retome-a antes de concluir o backup.")
    raw = mt._read(folder / "inspection.json", 65536)
    saved = state.get("inspection")
    if not isinstance(saved, dict) or saved.get("inspection_sha256") != mt._sha(raw):
        _fail("o resultado da inspeção não corresponde ao SHA salvo no estado.")
    summary = inventory._summary(raw)
    bounds = inventory._limits(summary.get("limits"))
    request = inventory._request_bytes(state["scope"], payload["parts"], payload["archive_sha256"], payload["archive_bytes"], payload["format"], bounds)
    if mt._read(folder / "request.json", mt.MAX_PLAN_BYTES + 1) != request or summary["request_sha256"] != mt._sha(request):
        _fail("o pedido de inspeção mudou de identidade.")
    if any(summary.get(k) != payload[k] for k in ("scope", "archive_sha256", "archive_bytes", "format")) or any(saved.get(k) != v for k, v in summary.items()):
        _fail("os dados da inspeção não correspondem ao pedido ou ao estado.")
    inventory._read_members_file(folder / "members.jsonl", summary, 0, 0)


def _member_result(root, prefix, record, jobs):
    from . import artifact_inventory as inventory, maintenance as mt
    state, request = record["state"], record["input"]
    source_prefix = f"sources/{state['scope']}/artifacts/.omm-maintenance/{request['inspection_id']}"
    source = jobs.get(source_prefix)
    if (source is None or source["state"]["operation"] != "inspect" or source["state"]["status"] != "completed"
            or source["state"]["input_sha256"] != request["inspection_input_sha256"]
            or source["state"].get("inspection", {}).get("inspection_sha256") != request["inspection_sha256"]):
        _fail("a leitura perdeu o vínculo com a inspeção concluída.")
    path = root / prefix / "result.json"
    if not path.exists():
        if state["status"] == "completed":
            _fail("a leitura concluída perdeu seu resultado.")
        return
    result = mt._json(path)
    if (state["status"] != "completed" or state.get("result_available") is not True
            or state.get("result_sha256") != mt._sha(mt._bytes(result))):
        _fail("o conteúdo lido não corresponde ao SHA salvo no estado.")
    try:
        raw = base64.b64decode(result["content_base64"], validate=True)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Backup de manutenção: conteúdo Base64 inválido.") from exc
    page = inventory.read_inspection_members(root / source_prefix / "inspection", request["member_index"], 1,
                                             expected_inspection_sha256=request["inspection_sha256"])
    member = page["items"][0] if page["items"] else {}
    end = request["offset"] + len(raw)
    if (member.get("kind") != "file" or member.get("sha256") != request["expected_sha256"]
            or result.get("archive_sha256") != source["input"]["archive_sha256"]
            or result.get("archive_verified") is not True or result.get("member_index") != request["member_index"]
            or result.get("sha256") != request["expected_sha256"] or result.get("path") != member.get("path")
            or result.get("total_bytes") != member.get("bytes") or result.get("offset") != request["offset"]
            or len(raw) != min(request["max_bytes"], member.get("bytes", -1) - request["offset"])
            or result.get("chunk_sha256") != mt._sha(raw)
            or result.get("next_offset") != (end if end < member["bytes"] else None)):
        _fail("o conteúdo retornado não corresponde ao membro e à faixa solicitados.")


def receipt_paths(jobs):
    """All closure paths are protected from automatic concurrent resolution."""
    paths = set()
    for record in jobs.values():
        if record["state"]["operation"] != "curation":
            continue
        for batch in record["input"]["batches"]:
            from . import maintenance as mt
            engine = mt._engines()[batch["engine"]]
            manifest = engine.normalize_manifest(batch["manifest"]) if hasattr(engine, "normalize_manifest") else batch["manifest"]
            paths.add(manifest.get("closure", {}).get("path") or manifest["closure_path"])
    return paths


def _receipts(root, jobs, file_verifier=None, retired_exists=None):
    from . import artifact_inventory as inventory, artifacts, maintenance as mt

    def local_file(relative, sha256, size, sink=None):
        mt._hash(sha256)
        if not _integer(size) or size > artifacts.MAX_BYTES:
            _fail("tamanho inválido de uma parte preservada.")
        raw = mt._read(inventory._path(root, relative), size)
        if len(raw) != size or mt._sha(raw) != sha256:
            _fail("uma parte preservada não corresponde ao recibo.")
        if sink is not None:
            sink(raw)

    verify = file_verifier or local_file
    receipts = {}
    for record in jobs.values():
        state = record["state"]
        if state["operation"] != "curation":
            continue
        for batch in record["input"]["batches"]:
            name = batch["name"]
            result = state["results"].get(name, {})
            done = result.get("status") in mt.FINISHED or (state.get("validation") or {}).get("batches", {}).get(name) == "already_completed"
            if not done:
                continue
            engine = mt._engines()[batch["engine"]]
            manifest = engine.normalize_manifest(batch["manifest"]) if hasattr(engine, "normalize_manifest") else batch["manifest"]
            relative = manifest.get("closure", {}).get("path") or manifest["closure_path"]
            raw = mt._read(engine.safe_path(root, relative), 32 * 1024 * 1024)
            parsed = (engine.parse_completed_receipt(raw, manifest, batch["manifest_sha256"])
                      if batch["engine"] == "large-v1" else engine.parse_receipt(raw, manifest, batch["manifest_sha256"]))
            if not parsed or parsed[0] != "purged":
                _fail("o lote declarado concluído ainda não tem recibo final de descarte.")
            retired = manifest.get("files", manifest.get("items", []))
            for item in retired:
                exists = retired_exists(item["path"]) if retired_exists is not None else inventory._path(root, item["path"]).exists()
                if exists:
                    _fail("a versão traria de volta um arquivo de um lote já finalizado.")
            if batch["engine"] == "large-v1":
                receipt = parsed[2]
                parts, offset, archive_digest = receipt["core_parts"], 0, hashlib.sha256()
                if not isinstance(parts, list) or not parts:
                    _fail("o recibo não contém as partes preservadas.")
                for index, part in enumerate(parts):
                    if (part.get("index") != index or part.get("offset") != offset
                            or not _integer(part.get("bytes"), 1) or part["bytes"] > artifacts.MAX_BYTES
                            or not _integer(part.get("descriptor_bytes"), 1) or part["descriptor_bytes"] > artifacts.MAX_CARD_BYTES):
                        _fail("a ordem ou o tamanho das partes do núcleo não confere.")
                    verify(part["path"], part["descriptor_sha256"], part["descriptor_bytes"])
                    card, _, _ = inventory._descriptor(root, state["scope"], part["path"], part["descriptor_sha256"])
                    blob = card["artifact"]
                    expected_path = f"sources/{state['scope']}/artifacts/{blob['filename']}"
                    if part["blob_path"] != expected_path or any(blob[k] != part[k] for k in ("sha256", "bytes")):
                        _fail("o descritor do núcleo não corresponde à parte do recibo.")
                    verify(part["blob_path"], part["sha256"], part["bytes"], archive_digest.update)
                    offset += part["bytes"]
                if offset != receipt["core"]["bytes"] or archive_digest.hexdigest() != receipt["core"]["sha256"]:
                    _fail("as partes preservadas não reconstituem o núcleo declarado no recibo.")
            receipts[relative] = mt._sha(raw)
    return receipts


def validate_maintenance(root, *, check_receipts=True, file_verifier=None, retired_exists=None):
    """Return the exact files accepted by this validator and immutable records."""
    from . import maintenance as mt
    root = Path(root)
    sources = root / "sources"
    files, jobs = set(), {}
    if not sources.exists():
        return {"files": files, "jobs": jobs, "receipts": {}}
    for current, directories, names in os.walk(sources, followlinks=False):
        current = Path(current)
        for name in [*directories, *names]:
            path = current / name
            if name.startswith(STAGE_PREFIXES):
                _fail("há uma área de transação pendente; retome sua operação antes do backup.",
                      path.relative_to(root).as_posix())
            if name != ".omm-maintenance":
                continue
            relative = path.relative_to(root).as_posix()
            parts = PurePosixPath(relative).parts
            if len(parts) != 4 or parts[0] != "sources" or parts[2] != "artifacts" or path.is_symlink() or not path.is_dir():
                _fail("a área de manutenção não é uma pasta nativa válida.")
            for folder in path.iterdir():
                if folder.is_symlink() or not folder.is_dir() or not mt.HASH.fullmatch(folder.name):
                    _fail("há um registro desconhecido na área de manutenção.")
                prefix = folder.relative_to(root).as_posix()
                _namespace(prefix)
                files.update(_at_path(prefix, _check_job_files, root, folder))
                jobs[prefix] = _at_path(prefix, _state_and_input, root, prefix)
            if name in directories:
                directories.remove(name)
    for prefix, record in jobs.items():
        operation = record["state"]["operation"]
        if operation == "inspect":
            _at_path(prefix, _inspection, root, prefix, record)
        elif (root / prefix / "inspection").exists():
            _fail("uma operação incompatível contém inventário de inspeção.")
        if operation != "read_member" and (root / prefix / "result.json").exists():
            _fail("uma operação incompatível contém resultado de leitura.")
    for prefix, record in jobs.items():
        if record["state"]["operation"] == "read_member":
            _at_path(prefix, _member_result, root, prefix, record, jobs)
    return {"files": files, "jobs": jobs,
            "receipts": _receipts(root, jobs, file_verifier, retired_exists) if check_receipts else {}}


def _nonregression(previous, candidate):
    """Compare explicit identities/phase evidence, never wall-clock timestamps."""
    from . import maintenance as mt
    for prefix, old in previous["jobs"].items():
        new = candidate["jobs"].get(prefix)
        if new is None:
            _fail("a versão recebida apagaria o registro de uma operação.")
        left, right = old["state"], new["state"]
        if old["input"] != new["input"] or any(left[k] != right[k] for k in ("operation", "scope", "input_sha256", "plan_sha256")):
            _fail("a versão recebida mudou a identidade da operação.")
        if (right["revision"] < left["revision"] or right["generation"] < left["generation"]
                or (right["revision"] == left["revision"] and old["state_sha256"] != new["state_sha256"])
                or (left["status"] == "completed" and old["state_sha256"] != new["state_sha256"])
                or (left["status"] != "created" and right["status"] == "created")
                or (left["data_changes_possible"] and not right["data_changes_possible"])
                or (left.get("validation") is not None and right.get("validation") != left["validation"])):
            _fail("a versão recebida recua ou conflita com uma fase já registrada.")
        for name, result in left["results"].items():
            if result.get("status") in mt.FINISHED and right["results"].get(name) != result:
                _fail("a versão recebida alteraria um resultado já finalizado.")
    if any(candidate["receipts"].get(path) != sha for path, sha in previous["receipts"].items()):
        _fail("a versão recebida alteraria um recibo já finalizado.")


def _tree(root, ref):
    if ref == "HEAD":
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True)
        if head.returncode:
            return {}  # A valid first backup may precede the first commit.
    result = subprocess.run(["git", "-C", str(root), "ls-tree", "-rlz", ref, "--", "sources"],
                            capture_output=True, check=True)
    entries = {}
    for line in result.stdout.split(b"\0"):
        if not line:
            continue
        head, raw_path = line.split(b"\t", 1)
        mode, kind, oid, size = head.decode("ascii").split()
        path = raw_path.decode("utf-8")
        if path != PurePosixPath(path).as_posix() or any(p in {".", ".."} for p in PurePosixPath(path).parts):
            _fail("um caminho Git não é canônico.")
        entries[path] = (mode, kind, oid, int(size) if size != "-" else -1)
    return entries


def _groups(entries):
    jobs = {}
    for path, entry in entries.items():
        prefix = _namespace(path)
        if prefix is not None:
            _known_file(path)
            jobs.setdefault(prefix, {})[path] = entry
    return jobs


def _choose(left, right, base):
    if left == right or right == base:
        return left
    if left == base:
        return right
    _fail("as duas versões alteraram a mesma operação ou recibo; nenhuma fase será escolhida automaticamente.")


def _materialize(root, destination, entries):
    for relative, (mode, kind, oid, size) in entries.items():
        maximum = _known_file(relative)
        if maximum is None:
            maximum = 32 * 1024 * 1024  # Only explicit closure Markdown is added.
        if mode != "100644" or kind != "blob" or not 0 <= size <= maximum:
            _fail("a árvore recebida contém arquivo de manutenção irregular ou grande demais.")
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            result = subprocess.run(["git", "-C", str(root), "cat-file", "blob", oid], stdout=stream, stderr=subprocess.PIPE)
        if result.returncode or path.stat().st_size != size:
            _fail("não foi possível conferir os objetos da árvore recebida.")


def validate_git_destination(root, remote_ref, *, fast_forward):
    """Validate the candidate maintenance tree before touching the working tree.

    Divergent branches merge each job as a unit.  A changed job on both branches
    is deliberately a conflict even when Git could merge its JSON lines.
    """
    root = Path(root)
    local_entries, remote_entries = _tree(root, "HEAD"), _tree(root, remote_ref)
    local_jobs, remote_jobs = _groups(local_entries), _groups(remote_entries)
    if fast_forward:
        selected = {path: value for group in remote_jobs.values() for path, value in group.items()}
        base_entries = local_entries
    else:
        proc = subprocess.run(["git", "-C", str(root), "merge-base", "--all", "HEAD", remote_ref], capture_output=True, text=True)
        bases = proc.stdout.splitlines()
        if proc.returncode or len(bases) != 1:
            _fail("as branches não têm uma origem única para comparar os registros de manutenção.")
        base_entries = _tree(root, bases[0])
        base_jobs = _groups(base_entries)
        selected = {}
        for prefix in set(local_jobs) | set(remote_jobs) | set(base_jobs):
            left, right, base = local_jobs.get(prefix), remote_jobs.get(prefix), base_jobs.get(prefix)
            if base is not None and (left is None or right is None):
                _fail("uma branch apagou registros de manutenção; a sincronização não pode descartá-los.")
            selected.update(_choose(left, right, base) or {})
    previous = validate_maintenance(root)
    with tempfile.TemporaryDirectory(prefix="omm-maintenance-preview-") as temporary:
        destination = Path(temporary)
        _materialize(root, destination, selected)
        # Read input/state identities to locate closures. The complete inspection
        # JSONL is verified once below, not copied or scanned a second time here.
        preview_jobs = {prefix: _state_and_input(destination, prefix) for prefix in _groups(selected)}
        extras = {}
        for path in receipt_paths(preview_jobs):
            entry = remote_entries.get(path) if fast_forward else _choose(local_entries.get(path), remote_entries.get(path), base_entries.get(path))
            if entry is not None:
                extras[path] = entry
        _materialize(root, destination, extras)

        def candidate_entry(relative):
            return remote_entries.get(relative) if fast_forward else _choose(local_entries.get(relative), remote_entries.get(relative), base_entries.get(relative))

        def verify_git_file(relative, sha256, size, sink=None):
            from . import artifacts, maintenance as mt
            mt._hash(sha256)
            if not _integer(size) or size > artifacts.MAX_BYTES:
                _fail("uma parte recebida tem tamanho inválido.")
            entry = candidate_entry(relative)
            if entry is None or entry[0:2] != ("100644", "blob") or entry[3] != size:
                _fail("a versão recebida perdeu ou alterou uma parte preservada.")
            digest, length, descriptor = hashlib.sha256(), 0, bytearray()
            is_descriptor = relative.endswith(artifacts.CARD_SUFFIX)
            if is_descriptor and size > artifacts.MAX_CARD_BYTES:
                _fail("o descritor recebido excede o limite de tamanho.")
            with subprocess.Popen(["git", "-C", str(root), "cat-file", "blob", entry[2]], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                while True:
                    raw = process.stdout.read(1024 * 1024)
                    if not raw:
                        break
                    length += len(raw)
                    if length > size:
                        process.kill()
                        _fail("o objeto Git excede o tamanho declarado.")
                    digest.update(raw)
                    if sink is not None:
                        sink(raw)
                    if is_descriptor:
                        descriptor.extend(raw)
                if process.wait() or length != size or digest.hexdigest() != sha256:
                    _fail("os bytes recebidos não correspondem ao SHA do recibo.")
            if is_descriptor:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.read_bytes() != descriptor:
                    _fail("o mesmo descritor recebeu conteúdos diferentes.")
                target.write_bytes(descriptor)

        candidate = validate_maintenance(destination, file_verifier=verify_git_file,
                                         retired_exists=lambda relative: candidate_entry(relative) is not None)
        _nonregression(previous, candidate)
    return {"jobs_checked": len(candidate["jobs"]), "receipts_checked": len(candidate["receipts"])}


def validate_staged_snapshot(root):
    """Inspect the exact index tree, including files captured during git add.

    Pause requests may update job control while a backup owns the data lock.
    An atomic-write temporary captured by Git must never enter the backup even
    if it disappeared from the working directory before validation finished.
    """
    result = subprocess.run(["git", "-C", str(root), "write-tree"], capture_output=True, text=True, check=True)
    return validate_git_destination(root, result.stdout.strip(), fast_forward=True)
