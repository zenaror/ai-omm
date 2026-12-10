"""Retire exact historical transport copies after verified recovery cores.

The exact-path/hash transaction helpers derive from the tested text-retirement
v1 engine. No product payload, restoration recipe, or source is executed.
"""
from __future__ import annotations

from . import curation_engine as engine
from datetime import datetime, timezone
import hashlib
import html
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
import re
import stat
import string

VERSION = "2026.12.08.text-core.2"
HASH = re.compile(r"[a-f0-9]{64}")
HEX_RUN = re.compile(rb"[0-9a-fA-F]{8,}")
MAX_TEXT_BYTES = 64 * 1024 * 1024
RECEIPT_TAG = "<!-- omm-text-core-receipt-v2 -->\n```json\n"

StopCleanup = engine.StopCleanup

def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def checked_root(value):
    raw = Path(value)
    if ".." in raw.parts:
        raise StopCleanup("Informe o caminho direto da pasta de dados, sem '..'.")
    root = raw.absolute()
    cursor = Path(root.anchor)
    for part in root.parts[1:]:
        cursor /= part
        if cursor.is_symlink():
            raise StopCleanup("A pasta de dados não pode atravessar um link simbólico.")
    if not root.is_dir() or not (root / "sources").is_dir() or not (root / "memory").is_dir():
        raise StopCleanup("A pasta indicada não parece ser a pasta de dados da OMM.")
    for rel in ("sources", "memory", ".git", ".omm", ".omm-write.lock", ".git/omm-write.lock"):
        safe_path(root, rel)
    return root


def safe_path(root, relative):
    if not isinstance(relative, str) or any(ord(c) < 32 for c in relative):
        raise StopCleanup("Caminho relativo inválido.")
    parts = relative.split("/")
    if not relative or relative.startswith("/") or "\\" in relative or any(p in {"", ".", ".."} for p in parts):
        raise StopCleanup("Caminho relativo inválido.")
    cursor = root
    for part in parts:
        cursor /= part
        if cursor.is_symlink():
            raise StopCleanup("Link simbólico não permitido: " + relative)
    return cursor


def read_regular(path, max_bytes=None):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise StopCleanup("O caminho não é arquivo comum: " + str(path))
        if max_bytes is not None and info.st_size > max_bytes:
            raise StopCleanup("Arquivo maior que o limite de verificação: " + str(path))
        data = stream.read()
        final = os.fstat(stream.fileno())
        if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            raise StopCleanup("Arquivo mudou durante a conferência: " + str(path))
    return data, info


def verify_file(root, rel, sha256, size):
    path = safe_path(root, rel)
    raw, info = read_regular(path, max_bytes=max(size, 1))
    if len(raw) != size or digest(raw) != sha256:
        raise StopCleanup("SHA/tamanho diferente do auditado: " + rel)
    if info.st_nlink != 1:
        raise StopCleanup("Há outro vínculo físico para o arquivo: " + rel)
    return raw, info


def planned_files(manifest):
    return [{key: item[key] for key in ("path", "sha256", "bytes")} for item in manifest["items"]]


def markdown_paths(root):
    for folder in ("sources", "memory", "skills"):
        base = safe_path(root, folder)
        if not base.exists() and folder == "skills":
            continue
        if not base.is_dir():
            raise StopCleanup("Diretório canônico inválido: " + folder)
        for parent, directories, names in os.walk(base, followlinks=False):
            for name in directories:
                path = Path(parent) / name
                if path.is_symlink():
                    raise StopCleanup("Diretório com link simbólico impede conferir consumidores: " + path.relative_to(root).as_posix())
            for name in names:
                if name.endswith(".md"):
                    path = Path(parent) / name
                    yield safe_path(root, path.relative_to(root).as_posix())


def jsonl_rows(root, relative):
    path = safe_path(root, relative)
    if not path.exists():
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise StopCleanup("Registro não é arquivo comum: " + relative)
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError()
            except (ValueError, TypeError) as exc:
                raise StopCleanup(f"JSON inválido em {relative}, linha {number}.") from exc
            yield row


def current_records(root):
    for filename in ("records", "policies"):
        for row in jsonl_rows(root, f"memory/{filename}.jsonl"):
            if row.get("status", "active") in {"active", "unverified"}:
                yield filename, str(row.get("id", "")), row
    workstreams = {}
    for row in jsonl_rows(root, "memory/workstreams.jsonl"):
        workstreams[str(row.get("id", ""))] = row
    for key, row in workstreams.items():
        if row.get("status") in {"active", "paused"}:
            yield "workstreams", key, row
    for row in jsonl_rows(root, "memory/proposals.jsonl"):
        if row.get("status") == "pending":
            yield "proposals", str(row.get("id", "")), row
    latest, latest_scope = {}, {}
    for row in jsonl_rows(root, "memory/handoffs.jsonl"):
        scope = row.get("scope", "default")
        key = (scope, row.get("workstream_id"))
        latest[key] = row
        latest_scope[scope] = row
    for key, row in latest.items():
        yield "handoffs", json.dumps(key, separators=(",", ":")), row
    for scope, row in latest_scope.items():
        yield "handoff_scope", str(scope), row
    state = safe_path(root, "memory/state.json")
    if state.exists():
        raw, _ = read_regular(state, MAX_TEXT_BYTES)
        row = json.loads(raw)
        yield "state", "state", row
    # Catalog/topology and any other current JSON are canonical data as well.
    for path in safe_path(root, "memory").rglob("*.json"):
        rel = path.relative_to(root).as_posix()
        if rel == "memory/state.json":
            continue
        raw, _ = read_regular(safe_path(root, rel), MAX_TEXT_BYTES)
        yield "current_json", rel, json.loads(raw)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    if temporary.exists() or temporary.is_symlink():
        raise StopCleanup("Arquivo temporário inesperado: " + str(temporary))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json_bytes(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_dir(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def verify_same_filesystem(artifacts, stage, observations):
    """Check real devices, including individually mounted source/held files."""
    artifact_info = directory_stat(artifacts)
    parent_info = directory_stat(stage.parent)
    stage_info = directory_stat(stage) if stage.exists() else None
    devices = {"sources_device": artifact_info.st_dev,
               "staging_parent_device": parent_info.st_dev,
               "staging_device": stage_info.st_dev if stage_info else None}
    mismatches = []
    if parent_info.st_dev != artifact_info.st_dev:
        mismatches.append({"path": str(stage.parent), "device": parent_info.st_dev})
    if stage_info is not None and stage_info.st_dev != artifact_info.st_dev:
        mismatches.append({"path": str(stage), "device": stage_info.st_dev})
    for path, info in observations.items():
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StopCleanup("Arquivo do lote não é comum ou possui outro vínculo físico: " + str(path))
        if info.st_dev != artifact_info.st_dev:
            mismatches.append({"path": str(path), "device": info.st_dev})
    if mismatches:
        raise StopCleanup("A área temporária ou arquivos do lote estão em sistemas de arquivos diferentes; operação bloqueada.",
                          [{"reason": "staging_filesystem_mismatch", "staging_path": str(stage),
                            **devices, "mismatches": mismatches}])
    return {**devices, "same_filesystem": True,
            "file_devices_verified": len(observations), "write_probe_performed": False}


def verify_staged(path, item):
    raw, meta = read_regular(path, item["bytes"])
    if len(raw) != item["bytes"] or digest(raw) != item["sha256"] or meta.st_nlink != 1:
        raise StopCleanup("Arquivo temporário divergiu: " + path.name)


def reference_matcher(manifest):
    hashes = {item["sha256"].encode("ascii") for item in manifest["items"]}
    # Native card IDs identify the metadata object, not the Markdown-content SHA.
    # Relative links and abbreviated card IDs must therefore be tracked too.
    hashes.update(stem.encode('ascii') for item in manifest['items']
                  if HASH.fullmatch(stem:=PurePosixPath(item['path']).name.split('.')[0]))
    hashes.update(x.encode("ascii") for x in manifest["original_archive_hashes"])
    prefixes = {}
    for value in hashes:
        prefixes.setdefault(value[:8], []).append(value)
    tokens = tuple(t.encode("utf-8").lower() for t in
                   manifest["reference_tokens"]+[x['path'] for x in manifest['items']])
    selected_paths = {i["path"] for i in manifest["items"]}
    relative_names = re.compile(rb"(?:part-[0-9]{3}|VERIFICATION)\.md")
    markdown_escape = re.compile(rb"\\([" + re.escape(string.punctuation.encode("ascii")) + rb"])")
    separators = frozenset(b" \t\r\n`\"'()<>[]{}")

    def matches(raw, source=None):
        # Percent-encoded URLs remain references. Do not resolve/follow any URL.
        from urllib.parse import unquote_to_bytes
        # Markdown may spell a punctuation character as an entity or escape.
        # Normalize conservatively for detection only; never follow the link.
        decoded = unquote_to_bytes(raw)
        decoded = html.unescape(decoded.decode("utf-8", errors="replace")).encode("utf-8")
        decoded = markdown_escape.sub(rb"\1", decoded)
        lower = raw.lower() + b"\n" + decoded.lower()
        if any(t in lower for t in tokens):
            return True
        # Resolve candidate Markdown/reference paths against the consumer's own
        # directory. A common basename in an unrelated case is not this source.
        if source:
            import posixpath
            for found in relative_names.finditer(decoded):
                start = found.start()
                while start and decoded[start - 1] not in separators:
                    start -= 1
                try:
                    target = decoded[start:found.end()].decode("utf-8")
                except UnicodeError:
                    continue
                resolved = posixpath.normpath(posixpath.join(str(PurePosixPath(source).parent), target))
                if resolved in selected_paths or target.lstrip("/") in selected_paths:
                    return True
        for match in HEX_RUN.finditer(lower):
            token = match.group().lower()
            if len(token) >= 64:
                if any(token[i:i + 64] in hashes for i in range(len(token) - 63)):
                    return True
            else:
                for i in range(len(token) - 7):
                    if any(value.startswith(token[i:]) for value in prefixes.get(token[i:i + 8], [])):
                        return True
        return False
    return matches


def core_verifier():
    """Only installed code verifies cores; plan data can never supply Python."""
    return {name: getattr(engine, name) for name in (
        "native_api", "phase_of", "stage_path", "parse_completed_receipt",
        "verify_published_core", "validate_core_binding", "verify_guards")}


def prepare_manifest(value):
    if not isinstance(value, dict):
        raise StopCleanup("O plano precisa ser um objeto JSON.")
    try:
        raw = json_bytes(value)
        copied = json.loads(raw)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise StopCleanup("O plano precisa conter somente dados JSON válidos.") from exc
    if len(raw) > engine.MAX_MANIFEST_BYTES:
        raise StopCleanup("O plano excede o limite de tamanho.")
    try:
        validate_manifest(copied)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise StopCleanup("O plano está incompleto ou contém campos inválidos.") from exc
    return copied, digest(raw)


def validate_manifest(m, production=False):
    if m.get('schema') != 'omm-text-core-retirement-v2' or not engine.valid_scope(m.get('scope')):
        raise StopCleanup('Esquema/escopo textual inválido.')
    mode=m.get('batch_kind','text_transport')
    if mode not in {'text_transport','native_exact_duplicates'}:
        raise StopCleanup('Tipo de lote inválido.')
    seen = set()
    for item in m['items']:
        p = PurePosixPath(item['path'])
        if mode=='text_transport':
            # This operation retires numbered transport parts, not arbitrary
            # Markdown. Keep its accepted paths within the domain understood
            # by reference_matcher, including relative and encoded links.
            permitted=(item['path'].startswith(f"sources/{m['scope']}/")
                       and re.fullmatch(r'part-[0-9]{3}\.md', p.name)
                       and all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', part)
                               for part in p.parts[:-1]))
        else:
            permitted=((p.parent.as_posix()==f"sources/{m['scope']}/artifacts" and
                        re.fullmatch(r'[a-f0-9]{64}\.(?:artifact\.md|blob)',p.name)) or
                       (p.parent.as_posix()==f"sources/{m['scope']}/evidence" and
                        re.fullmatch(r'[a-f0-9]{64}\.(?:image-evidence\.md|png|jpg|jpeg|webp)',p.name)))
        if (str(p) != item['path'] or not permitted or item['path'] in seen
                or not HASH.fullmatch(item['sha256']) or type(item['bytes']) is not int
                or not 1 <= item['bytes'] <= MAX_TEXT_BYTES):
            raise StopCleanup('Arquivo fora do lote exato.')
        seen.add(item['path'])
    closure=PurePosixPath(m['closure_path'])
    if (not seen or m['closure_path'] in seen or str(closure)!=m['closure_path']
            or not m['closure_path'].startswith(f"sources/{m['scope']}/")
            or closure.suffix!='.md' or any(part.startswith('.') for part in closure.parts)
            or closure.name.endswith(('.artifact.md', '.image-evidence.md'))):
        raise StopCleanup('Localizador sobrevivente inválido.')
    if (not HASH.fullmatch(m['closure_sha256']) or type(m['closure_bytes']) is not int
            or not 1 <= m['closure_bytes'] <= MAX_TEXT_BYTES
            or digest(m['replacement_markdown'].encode()) != m['closure_sha256']
            or len(m['replacement_markdown'].encode()) != m['closure_bytes']):
        raise StopCleanup('Texto canônico inicial não confere.')
    script_names = set()
    for item in [m['nucleus_script']] + m.get('other_batch_scripts',[]):
        p = PurePosixPath(item['name'])
        if (str(p)!=item['name'] or len(p.parts)!=1 or not p.name.endswith('.py')
                or item['name'] in script_names or not HASH.fullmatch(item['sha256'])):
            raise StopCleanup('Script binário associado inválido.')
        script_names.add(item['name'])
    for g in m['guards']:
        if (g['path'] in seen or not HASH.fullmatch(g['sha256'])
                or type(g['bytes']) is not int or not 0 <= g['bytes'] <= MAX_TEXT_BYTES):
            raise StopCleanup('Guarda inválida ou selecionada para retirada.')
    if not isinstance(m.get('state_guards'),list):
        raise StopCleanup('Guardas de estado ausentes.')
    for g in m['state_guards']:
        if not isinstance(g.get('kind'),str) or not isinstance(g.get('id'),str) or not HASH.fullmatch(g.get('sha256','')):
            raise StopCleanup('Guarda de estado inválida.')
    for h in m['original_archive_hashes']:
        if not HASH.fullmatch(h): raise StopCleanup('Identidade histórica inválida.')
    for obj in m['required_objects']:
        if (not HASH.fullmatch(obj['sha256']) or type(obj['bytes']) is not int or obj['bytes']<0
                or obj.get('nucleus_script',m['nucleus_script']['name']) not in script_names):
            raise StopCleanup('Objeto obrigatório inválido.')
    if mode=='native_exact_duplicates':
        by_path={x['path']:x for x in m['items']};paired=set();payloads=set();descriptors=set()
        for pair in m.get('native_pairs',[]):
            kind=pair['kind'];descriptor=pair['descriptor'];payload=pair['payload']
            if kind not in {'artifact','image'} or descriptor in descriptors:
                raise StopCleanup('Par nativo inválido ou repetido.')
            descriptors.add(descriptor)
            suffix='.artifact.md' if kind=='artifact' else '.image-evidence.md'
            folder=f"sources/{m['scope']}/"+('artifacts' if kind=='artifact' else 'evidence')
            if (PurePosixPath(descriptor).parent.as_posix()!=folder or not descriptor.endswith(suffix)
                    or PurePosixPath(payload).parent.as_posix()!=folder):
                raise StopCleanup('Par nativo atravessa sua pasta autorizada.')
            for path,sha,size in [(descriptor,pair['card_sha256'],pair['card_bytes']),
                                  (payload,pair['payload_sha256'],pair['payload_bytes'])]:
                if by_path.get(path)!={'path':path,'sha256':sha,'bytes':size}:
                    raise StopCleanup('Par nativo não corresponde à união exata do lote.')
                paired.add(path)
            payloads.add(payload)
        if paired!=seen or not descriptors:
            raise StopCleanup('União nativa contém arquivo sem par qualificado.')
        objects={(x.get('nucleus_script',m['nucleus_script']['name']),x['sha256']):x['bytes'] for x in m['required_objects']};covered=set()
        for group in m.get('preserved_groups',[]):
            key=(group.get('nucleus_script',m['nucleus_script']['name']),group['object_sha256'])
            if objects.get(key)!=group['bytes'] or not group['parts']:
                raise StopCleanup('Grupo de cópias não aponta para um objeto obrigatório.')
            offset=0
            for part in group['parts']:
                if (part['path'] not in payloads or part['offset']!=offset or
                        by_path[part['path']]!={k:part[k] for k in ('path','sha256','bytes')}):
                    raise StopCleanup('Parte ou ordem de reconstrução inválida.')
                offset+=part['bytes'];covered.add(part['path'])
            if offset!=group['bytes']:
                raise StopCleanup('Tamanho das partes não corresponde ao objeto preservado.')
        if covered!=payloads:
            raise StopCleanup('Payload nativo sem prova de preservação integral.')
    if not m['required_objects']:
        raise StopCleanup('A retirada exige objetos preservados explícitos.')
    engine.canonical_read_path(m['closure_path'])
    for item in m['items']:
        engine.canonical_read_path(item['path'])
    for guard in m['guards']:
        engine.canonical_read_path(guard['path'])
    for path, rule in m['allow_sources'].items():
        engine.canonical_read_path(path)
        if (not path.endswith('.md') or not engine.valid_hash(rule.get('sha256'))
                or type(rule.get('bytes')) is not int or rule['bytes'] < 0):
            raise StopCleanup('Referência documental sem identidade exata.')
    if any(not isinstance(x, str) or not x for x in m['reference_tokens']):
        raise StopCleanup('Referência textual vazia ou inválida.')


def native_api(progress=None, dependency_manifests=None):
    api = engine.native_api(progress)
    from omm.source_documents import _editable_source, _managed_source_path
    from omm.image_evidence import _read_card, read_image
    api.update(editable_source=_editable_source, managed_source_path=_managed_source_path,
               read_image_card=_read_card, read_image=read_image)
    if dependency_manifests is not None:
        api['dependency_manifests'] = dependency_manifests
    return api


def event(api, name, **detail):
    if api.get('event'): api['event'](name, detail)


def batch_manifest(spec, api, scope):
    """Resolve a legacy script identity to frozen JSON, never to a file."""
    bindings = api.get('dependency_manifests')
    if not isinstance(bindings, dict):
        raise StopCleanup('Os planos de preservação associados não foram fornecidos.')
    binding = bindings.get(spec['name'])
    if (not isinstance(binding, dict)
            or set(binding) != {'script_sha256', 'manifest_sha256', 'manifest'}
            or not engine.valid_hash(binding['script_sha256'])
            or binding['script_sha256'] != spec['sha256']):
        raise StopCleanup('A identidade do plano associado não confere: ' + spec['name'])
    value, sha = engine.prepare_manifest(binding['manifest'])
    if (not engine.valid_hash(binding['manifest_sha256'])
            or sha != binding['manifest_sha256'] or value['scope'] != scope):
        raise StopCleanup('O plano associado mudou ou pertence a outro projeto: ' + spec['name'])
    return engine.normalize_manifest(value), sha


def dependency_state(root,m,api):
    cv=core_verifier(); automatic={};pending=[];cores=[]
    specs = [m['nucleus_script']] + m.get('other_batch_scripts', [])
    bindings = api.get('dependency_manifests')
    if not isinstance(bindings, dict):
        raise StopCleanup('Os planos de preservação associados não foram fornecidos.')
    batches = {}
    # A closure is part of the preservation proof, even when another batch in
    # the supplied operation owns it. Protect all supplied dependency closures
    # before opening their receipts or moving any original.
    protected = {m['closure_path']}
    for name, binding in bindings.items():
        if not isinstance(binding, dict):
            raise StopCleanup('Vínculo de preservação inválido.')
        spec = {'name': name, 'sha256': binding.get('script_sha256')}
        batch, batch_sha = batch_manifest(spec, api, m['scope'])
        batches[name] = (batch, batch_sha)
        protected.add(batch['closure']['path'])
    for spec in specs:
        # Also confirm each requested historical identity against its binding.
        if (spec['name'] not in batches
                or bindings[spec['name']]['script_sha256'] != spec['sha256']):
            raise StopCleanup('A identidade do plano associado não confere: ' + spec['name'])
    selected = {item['path'] for item in m['items']}
    overlap = sorted(selected & protected)
    if overlap:
        raise StopCleanup('O lote seleciona um fechamento necessário à preservação; nada será retirado.',
                          [{'reason': 'preservation_closure_selected', 'path': path} for path in overlap])
    for position,spec in enumerate(specs):
        batch,batch_sha=batches[spec['name']]
        raw,_=read_regular(safe_path(root,batch['closure']['path']),MAX_TEXT_BYTES)
        phase=cv['phase_of'](raw,batch_sha)
        if phase is None:
            if digest(raw)!=batch['closure']['sha256'] or len(raw)!=batch['closure']['bytes']:
                raise StopCleanup('Fechamento binário mudou antes do recibo: '+batch['closure']['path'])
            automatic[batch['closure']['path']]={'sha256':digest(raw),'bytes':len(raw)}
            pending.append({'script':spec['name'],'reason':'binary_batch_not_applied'})
            continue
        if phase!='purged' or cv['stage_path'](root,batch_sha,batch['scope']).exists():
            pending.append({'script':spec['name'],'reason':'binary_batch_not_fully_completed'})
            continue
        _,_,receipt=cv['parse_completed_receipt'](raw,batch,batch_sha)
        if any(safe_path(root,x['path']).exists() for x in batch['files']):
            raise StopCleanup('Original de lote binário concluído reapareceu.')
        automatic[batch['closure']['path']]={'sha256':digest(raw),'bytes':len(raw)}
        required=[x for x in m['required_objects'] if x.get('nucleus_script',m['nucleus_script']['name'])==spec['name']]
        if position==0 or required:
            core_manifest=cv['verify_published_core'](root,receipt['core'],receipt['core_parts'],api)
            cv['validate_core_binding'](batch,batch_sha,{**receipt['core'],'manifest':core_manifest})
            objects={x['sha256']:x['bytes'] for x in core_manifest['objects']}
            if any(objects.get(x['sha256'])!=x['bytes'] for x in required):
                raise StopCleanup('Objeto de reprodução obrigatório falta no núcleo verificado.')
            cores.append({'script':spec['name'],'batch_manifest_sha256':batch_sha,'closure_path':batch['closure']['path'],
                     'core_sha256':receipt['core']['sha256'],'core_bytes':receipt['core']['bytes'],
                     'core_manifest_sha256':receipt['core']['manifest_sha256'],
                     'core_parts_verified':len(receipt['core_parts']),'core_objects_verified':len(objects)})
    return {'pending':pending,'automatic':automatic,'nucleus':{'cores':cores} if not pending else None}


def verify_guards(root,m,skip_closure=False,automatic=None):
    for g in m['guards']:
        if skip_closure and g['path']==m['closure_path']:continue
        expected=(automatic or {}).get(g['path'],g)
        verify_file(root,g['path'],expected['sha256'],expected['bytes'])
    core_verifier()['verify_guards'](root,{'guards':[],'state_guards':m['state_guards']},closure=False)


def check_references(root,m,automatic=None):
    selected={x['path'] for x in m['items']};match=reference_matcher(m)
    allowed={**m['allow_sources'],**(automatic or {})};blockers=[];scanned=0
    payloads={x['payload'] for x in m.get('native_pairs',[])}
    for path in markdown_paths(root):
        relative=path.relative_to(root).as_posix()
        if relative in selected:continue
        raw,_=read_regular(path,MAX_TEXT_BYTES);scanned+=1
        if payloads and (relative.endswith('.artifact.md') or relative.endswith('.image-evidence.md')):
            field,tag=('artifact',b'<!-- omm-artifact-v1 -->\n```json\n') if relative.endswith('.artifact.md') else ('image',b'<!-- omm-image-evidence-v1 -->\n```json\n')
            try:
                _,found,encoded=raw.rpartition(tag)
                if not found or not encoded.endswith(b'\n```\n'):raise ValueError()
                card=json.loads(encoded[:-5]);filename=card[field]['filename']
                if not isinstance(filename,str) or '/' in filename or '\\' in filename:raise ValueError()
                target=(PurePosixPath(relative).parent/filename).as_posix()
            except (ValueError,KeyError,TypeError) as exc:
                raise StopCleanup('Cartão externo não pôde ser conferido: '+relative) from exc
            if target in payloads:
                blockers.append({'reason':'shared_blob_outside_batch','path':relative,'payload_path':target})
        if match(raw,relative):
            rule=allowed.get(relative)
            if rule is None or digest(raw)!=rule['sha256'] or len(raw)!=rule['bytes']:
                blockers.append({'reason':'new_or_changed_source_reference','path':relative,'sha256':digest(raw),'bytes':len(raw)})
    count=0
    for kind,key,row in current_records(root):
        count+=1;raw=json_bytes(row)
        if match(raw) and m.get('allow_records',{}).get(kind+':'+key)!=digest(raw):
            blockers.append({'reason':'current_record_reference','kind':kind,'id':key,'sha256':digest(raw)})
    if blockers:raise StopCleanup('Consumidor novo ou alterado; retirada textual bloqueada.',blockers)
    return {'markdown_scanned':scanned,'current_records_scanned':count}


def directory_stat(path):
    info=path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise StopCleanup('A área de trabalho não é um diretório comum: '+str(path))
    return info


def stage_path(root,m,manifest_sha):
    if not HASH.fullmatch(manifest_sha):raise StopCleanup('Identidade do estágio inválida.')
    if m.get('batch_kind', 'text_transport') == 'text_transport':
        parents = [str(PurePosixPath(x['path']).parent) for x in m['items']]
        parents.append(str(PurePosixPath(m['closure_path']).parent))
        parent = posixpath.commonpath(parents)
    else:
        parent = f"sources/{m['scope']}/artifacts"
    boundary = f"sources/{m['scope']}"
    if parent != boundary and not parent.startswith(boundary + '/'):
        raise StopCleanup('Área de trabalho fora do projeto.')
    safe_path(root, parent)
    return safe_path(root,parent+'/.omm-copy-retire-'+manifest_sha[:24])


def held_path(stage,item):
    return stage/(digest(item['path'].encode('utf-8'))+'.held')


def staging_readiness(root,stage,files,observations=None):
    observed={};active=held=0
    for item in files:
        source=safe_path(root,item['path']);target=held_path(stage,item)
        if observations is not None:
            observed[item['path']]=observations[item['path']];active+=1
        elif source.exists():
            observed[item['path']]=source.stat(follow_symlinks=False);active+=1
        if target.exists() or target.is_symlink():
            observed[target.relative_to(root).as_posix()]=target.stat(follow_symlinks=False);held+=1
    return {'path':stage.relative_to(root).as_posix(),'layout':'source_local_path_hash_held',
            'directory_present_at_check':stage.exists(),'active_files_present_at_check':active,
            'held_files_present_at_check':held,**verify_same_filesystem(stage.parent,stage,observed)}


def verify_stage_members(stage,files,allow_journal_tmp=False):
    directory_stat(stage)
    allowed={held_path(stage,x).name for x in files}|{'journal.json'}
    if allow_journal_tmp:allowed.add('journal.json.tmp')
    for path in stage.iterdir():
        info=path.stat(follow_symlinks=False)
        if path.name not in allowed or not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise StopCleanup('Arquivo inesperado no estágio; nada será removido: '+path.name)


def source_parents(root,files):
    return sorted({safe_path(root,x['path']).parent for x in files},key=str)


def verify_native_pairs(root,m,api):
    for pair in m['native_pairs']:
        descriptor=pair['descriptor'];payload=pair['payload']
        if api['safe_path'](root,descriptor)!=safe_path(root,descriptor):
            raise StopCleanup('Cartão nativo resolveu para caminho diferente.')
        if pair['kind']=='artifact':
            card,data=api['read_artifact'](root,descriptor)
            metadata=card['artifact']
        else:
            card,raw,target=api['read_image_card'](root,descriptor)
            if target!=safe_path(root,descriptor) or digest(raw)!=pair['card_sha256']:
                raise StopCleanup('Cartão de imagem não confere com o par qualificado.')
            data,_,described=api['read_image'](root,descriptor,'original')
            metadata=card['image']
            if described['original_path']!=payload:
                raise StopCleanup('Imagem nativa aponta para caminho não selecionado.')
        if ((PurePosixPath(descriptor).parent/metadata['filename']).as_posix()!=payload
                or metadata['sha256']!=pair['payload_sha256'] or metadata['bytes']!=pair['payload_bytes']
                or len(data)!=pair['payload_bytes'] or digest(data)!=pair['payload_sha256']):
            raise StopCleanup('Par nativo diverge do conjunto aprovado: '+descriptor)
        verify_file(root,descriptor,pair['card_sha256'],pair['card_bytes'])
        verify_file(root,payload,pair['payload_sha256'],pair['payload_bytes'])
    for group in m['preserved_groups']:
        sha=hashlib.sha256();size=0
        for part in group['parts']:
            if size!=part['offset']:raise StopCleanup('Offset da cópia preservada divergiu.')
            raw,_=verify_file(root,part['path'],part['sha256'],part['bytes'])
            sha.update(raw);size+=len(raw)
        if size!=group['bytes'] or sha.hexdigest()!=group['object_sha256']:
            raise StopCleanup('As partes não reconstruíram o objeto preservado integral.')


def preflight(root,m,api,stage):
    dependencies=dependency_state(root,m,api)
    verify_file(root,m['closure_path'],m['closure_sha256'],m['closure_bytes'])
    api['editable_source'](m['closure_path'])
    if api['managed_source_path'](root,m['closure_path'])!=safe_path(root,m['closure_path']):
        raise StopCleanup('O localizador canônico resolveu para caminho diferente.')
    verify_guards(root,m,automatic=dependencies['automatic'])
    observed={};inodes=set();allocated=0
    for item in m['items']:
        _,info=verify_file(root,item['path'],item['sha256'],item['bytes'])
        native=api['safe_path'](root,item['path'])
        if m.get('batch_kind','text_transport')=='text_transport':
            api['editable_source'](item['path'])
            native=api['managed_source_path'](root,item['path'])
        if native!=safe_path(root,item['path']):
            raise StopCleanup('Arquivo nativo resolveu para outro caminho.')
        inode=(info.st_dev,info.st_ino)
        if inode in inodes:raise StopCleanup('Dois arquivos do lote possuem o mesmo inode.')
        inodes.add(inode);observed[item['path']]=info
        allocated+=getattr(info,'st_blocks',0)*512
    if m.get('batch_kind')=='native_exact_duplicates':verify_native_pairs(root,m,api)
    automatic={**dependencies['automatic'],m['closure_path']:{'sha256':m['closure_sha256'],'bytes':m['closure_bytes']}}
    refs=check_references(root,m,automatic)
    report={**refs,'staging':staging_readiness(root,stage,planned_files(m),observed),
            'files_verified':len(m['items']),'logical_sources_bytes':sum(x['bytes'] for x in m['items']),
            'allocated_blocks_bytes_observed_before':allocated,'core_dependencies':dependencies['pending'],
            'verified_preservation':dependencies['nucleus']}
    return report,dependencies


def marker(manifest_sha,phase):
    return f'<!-- omm-copy-retirement-v2 manifest={manifest_sha} phase={phase} -->\n'


def receipt_phase(raw,manifest_sha):
    for phase in ('committed','purged'):
        if raw.startswith(marker(manifest_sha,phase).encode()):return phase
    return None


def receipt_text(m,manifest_sha,timestamp,nucleus,phase):
    if phase not in {'committed','purged'}:raise StopCleanup('Fase de recibo inválida.')
    data={'schema':'omm-copy-retirement-receipt-v2','manifest_sha256':manifest_sha,
          'batch_kind':m.get('batch_kind','text_transport'),'created_at':timestamp,
          'files_removed':len(m['items']),'logical_bytes_removed':sum(x['bytes'] for x in m['items']),
          'physical_space_freed_measured':False,'git_history_changed':False,'preservation':nucleus}
    status='concluído' if phase=='purged' else 'pendente; repetir o mesmo script com --apply para finalizar'
    section=('\n\n## Recibo da consolidação das cópias\n\n'
             f'[Certo] Lote `{manifest_sha}` conferido em {timestamp}: **{len(m["items"])} arquivos**, '
             f'**{data["logical_bytes_removed"]} bytes lógicos**. O conteúdo necessário foi verificado nos núcleos abaixo antes do descarte.\n\n'
             f'- Descarte do estágio: **{status}**.\n'
             '- O saldo lógico desconta o crescimento deste recibo. Espaço físico livre não foi medido; o histórico Git não foi alterado.\n'
             '- As fontes técnicas apontadas no texto principal explicam o conteúdo preservado e as evidências deliberadamente aposentadas.\n\n'
             '| Núcleo | Fechamento com partes e receita | SHA do TAR.GZ verificado | Bytes |\n'
             '|---|---|---|---:|\n')
    for core in nucleus['cores']:
        section+=f'| `{core["script"]}` | `{core["closure_path"]}` | `{core["core_sha256"]}` | {core["core_bytes"]} |\n'
    section+='\n'+RECEIPT_TAG+json_bytes(data).decode('utf-8')+'\n```\n'
    return (marker(manifest_sha,phase)+m['replacement_markdown']+section).encode('utf-8')


def validate_receipt_data(m,manifest_sha,data):
    if (data.get('schema')!='omm-copy-retirement-receipt-v2' or data.get('manifest_sha256')!=manifest_sha
            or data.get('batch_kind')!=m.get('batch_kind','text_transport')):
        raise StopCleanup('O recibo não corresponde ao lote.')
    try:
        timestamp=datetime.fromisoformat(data['created_at'])
        if timestamp.tzinfo is None:raise ValueError()
        cores=data['preservation']['cores']
        expected_names={m['nucleus_script']['name']}|{x.get('nucleus_script',m['nucleus_script']['name']) for x in m['required_objects']}
        if {x['script'] for x in cores}!=expected_names or len(cores)!=len(expected_names):raise ValueError()
        for core in cores:
            for key in ('core_sha256','core_manifest_sha256','batch_manifest_sha256'):
                if not HASH.fullmatch(core[key]):raise ValueError()
            if any(type(core[k]) is not int or core[k]<1 for k in ('core_bytes','core_parts_verified','core_objects_verified')):
                raise ValueError()
    except (ValueError,TypeError,KeyError) as exc:
        raise StopCleanup('Prova do núcleo ou data do recibo inválida.') from exc


def parse_receipt(raw,m,manifest_sha):
    phase=receipt_phase(raw,manifest_sha)
    if phase is None:raise StopCleanup('Não há recibo correspondente ao lote.')
    _,tag,encoded=raw.rpartition(RECEIPT_TAG.encode())
    if not tag or not encoded.endswith(b'\n```\n'):raise StopCleanup('Recibo incompleto.')
    data=json.loads(encoded[:-5]);validate_receipt_data(m,manifest_sha,data)
    if receipt_text(m,manifest_sha,data['created_at'],data['preservation'],phase)!=raw:
        raise StopCleanup('O texto canônico ou recibo foi alterado depois da consolidação.')
    return phase,data


def validate_journal(root,m,manifest_sha,journal):
    keys={'schema','manifest_sha256','root','closure_before_sha256','created_at','preservation',
          'closure_committed_sha256','closure_purged_sha256','index_updated'}
    if (not isinstance(journal,dict) or set(journal)!=keys
            or journal['schema']!='omm-copy-retirement-journal-v2' or journal['manifest_sha256']!=manifest_sha
            or journal['root']!=str(root) or journal['closure_before_sha256']!=m['closure_sha256']
            or type(journal['index_updated']) is not bool):
        raise StopCleanup('O diário não corresponde a este lote e à pasta de dados.')
    data={'schema':'omm-copy-retirement-receipt-v2','manifest_sha256':manifest_sha,
          'batch_kind':m.get('batch_kind','text_transport'),'created_at':journal['created_at'],
          'preservation':journal['preservation']}
    validate_receipt_data(m,manifest_sha,data)
    for phase in ('committed','purged'):
        if digest(receipt_text(m,manifest_sha,journal['created_at'],journal['preservation'],phase))!=journal['closure_'+phase+'_sha256']:
            raise StopCleanup('O diário não confere com os recibos esperados.')


def remove_empty_stage(stage):
    if set(x.name for x in stage.iterdir())!={'journal.json'}:
        raise StopCleanup('O estágio ainda contém dados; limpeza administrativa bloqueada.')
    (stage/'journal.json').unlink();fsync_dir(stage)
    stage.rmdir();fsync_dir(stage.parent)


def rollback_stage(root,stage,files):
    verify_stage_members(stage,files);staging_readiness(root,stage,files)
    for item in files:
        source=safe_path(root,item['path']);held=held_path(stage,item)
        if source.exists()==held.exists():
            raise StopCleanup('Original e temporário coexistem ou estão ambos ausentes; restauração bloqueada: '+item['path'])
        if held.exists():verify_staged(held,item)
        else:verify_file(root,item['path'],item['sha256'],item['bytes'])
    for item in reversed(files):
        source=safe_path(root,item['path']);held=held_path(stage,item)
        if held.exists():
            if source.exists():raise StopCleanup('Um original reapareceu durante a restauração.')
            os.rename(held,source)
    for parent in source_parents(root,files):fsync_dir(parent)
    fsync_dir(stage);remove_empty_stage(stage)


def check_completed_originals(root,m):
    for item in m['items']:
        if safe_path(root,item['path']).exists():
            raise StopCleanup('Um arquivo retirado reapareceu: '+item['path'])


def final_report(root,m,report,status):
    raw,_=read_regular(safe_path(root,m['closure_path']),MAX_TEXT_BYTES)
    gross=sum(x['bytes'] for x in m['items'])
    report.update(status=status,files_removed=len(m['items']),logical_bytes_removed=gross,
                  closure_path=m['closure_path'],manifest_bytes_after=len(raw),
                  logical_net_source_reduction=gross+m['closure_bytes']-len(raw))
    return report


def finish_committed(root,m,manifest_sha,api,stage,files,journal,report):
    verify_stage_members(stage,files);staging_readiness(root,stage,files)
    closure=safe_path(root,m['closure_path']);raw,_=read_regular(closure,MAX_TEXT_BYTES)
    phase,data=parse_receipt(raw,m,manifest_sha)
    if digest(raw)!=journal['closure_'+phase+'_sha256']:
        raise StopCleanup('O recibo atual não confere com o diário.')
    check_completed_originals(root,m)
    deps=dependency_state(root,m,api)
    if deps['pending'] or deps['nucleus']!=journal['preservation']:
        raise StopCleanup('A cópia preservada ou dependência não está íntegra/concluída.',deps['pending'])
    held=[(held_path(stage,x),x) for x in files if held_path(stage,x).exists()]
    if phase=='purged' and held:
        raise StopCleanup('O recibo final contradiz dados ainda presentes no estágio.')
    if phase=='committed':
        automatic={**deps['automatic'],m['closure_path']:{'sha256':digest(raw),'bytes':len(raw)}}
        verify_guards(root,m,skip_closure=True,automatic=automatic)
        report.update(check_references(root,m,automatic))
        for path,item in held:verify_staged(path,item)
        event(api,'before_purge',held=len(held))
        for index,(path,item) in enumerate(held):
            if safe_path(root,item['path']).exists():raise StopCleanup('Original reapareceu antes do descarte.')
            verify_staged(path,item);path.unlink();event(api,'after_purge_file',index=index,path=item['path'])
        fsync_dir(stage)
        updated=receipt_text(m,manifest_sha,journal['created_at'],journal['preservation'],'purged')
        api['replace_source'](root,m['closure_path'],updated.decode('utf-8'),digest(raw))
        fsync_dir(closure.parent)
        check,_=read_regular(closure,MAX_TEXT_BYTES)
        if check!=updated:raise StopCleanup('O recibo final não conferiu no readback.')
        event(api,'after_purge_receipt')
    if not journal['index_updated']:
        try:
            report['indexed_records']=api['rebuild'](root)
        except Exception as exc:
            report.update(index_status='pending',index_error_type=type(exc).__name__,
                          message='Os arquivos foram retirados; retome esta operação para concluir a busca.')
            return final_report(root,m,report,'completed_index_pending')
        event(api,'after_index_rebuild')
        journal={**journal,'index_updated':True}
        atomic_json(stage/'journal.json',journal)
    report['index_status']='updated'
    event(api,'before_stage_cleanup')
    remove_empty_stage(stage)
    return final_report(root,m,report,'completed_after_resume' if report.get('resuming') else 'completed')


def recover_journal_temporary(root,m,manifest_sha,stage,files,raw_closure,apply):
    """Recover only an interrupted final index-flag update of our own journal."""
    temporary=stage/'journal.json.tmp'
    if not temporary.exists():return
    raw,_=read_regular(stage/'journal.json',MAX_TEXT_BYTES);journal=json.loads(raw)
    validate_journal(root,m,manifest_sha,journal)
    phase,_=parse_receipt(raw_closure,m,manifest_sha)
    if phase!='purged' or digest(raw_closure)!=journal['closure_purged_sha256']:
        raise StopCleanup('Temporário de diário fora da janela final reconhecida.')
    check_completed_originals(root,m)
    if any(held_path(stage,x).exists() for x in files):raise StopCleanup('Temporário de índice com arquivos ainda retidos.')
    pending,info=read_regular(temporary,MAX_TEXT_BYTES)
    expected=json_bytes({**journal,'index_updated':True})+b'\n'
    if info.st_nlink!=1 or not expected.startswith(pending):
        raise StopCleanup('Temporário de diário não corresponde à atualização final esperada.')
    if apply:temporary.unlink();fsync_dir(stage)


def run_cleanup(root,m,manifest_sha,api,apply=False):
    root = checked_root(root)
    m, actual_sha = prepare_manifest(m)
    if not engine.valid_hash(manifest_sha) or actual_sha != manifest_sha:
        raise StopCleanup('Manifesto não corresponde à identidade informada.')
    files=planned_files(m);stage=stage_path(root,m,manifest_sha);closure_path=safe_path(root,m['closure_path'])
    report={'script_version':VERSION,'manifest_sha256':manifest_sha,'scope':m['scope'],
            'batch_kind':m.get('batch_kind','text_transport'),'mode':'apply' if apply else 'simulation',
            'physical_space_freed_measured':False,'git_history_changed':False}
    with api['lock'](root):
        if not api['lock_held'](root):raise StopCleanup('Lock nativo da OMM não foi confirmado.')
        report['staging']=staging_readiness(root,stage,files)
        raw_closure,_=read_regular(closure_path,MAX_TEXT_BYTES)
        phase=receipt_phase(raw_closure,manifest_sha)
        if stage.exists() and not (stage/'journal.json').exists():
            directory_stat(stage);entries=list(stage.iterdir())
            initial_tmp=stage/'journal.json.tmp'
            if entries:
                if entries!=[initial_tmp]:raise StopCleanup('Estágio sem diário contém dados; mantido para revisão.')
                temporary,info=read_regular(initial_tmp,MAX_TEXT_BYTES)
                try:
                    initial_journal=json.loads(temporary)
                    validate_journal(root,m,manifest_sha,initial_journal)
                except (ValueError,TypeError,KeyError,StopCleanup) as exc:
                    raise StopCleanup('Diário inicial incompleto ou desconhecido; originais preservados para revisão.') from exc
                if info.st_nlink!=1 or phase is not None or initial_journal['index_updated']:
                    raise StopCleanup('Diário inicial fora da janela reconhecida.')
                deps=dependency_state(root,m,api)
                if deps['pending'] or deps['nucleus']!=initial_journal['preservation']:
                    raise StopCleanup('A prova do diário inicial divergiu dos núcleos concluídos.')
            if phase=='purged':
                _,data=parse_receipt(raw_closure,m,manifest_sha);check_completed_originals(root,m)
                deps=dependency_state(root,m,api)
                if deps['pending'] or deps['nucleus']!=data['preservation']:
                    raise StopCleanup('Núcleo final não confere; estágio vazio preservado.')
            elif phase is None and digest(raw_closure)==m['closure_sha256']:
                for item in files:verify_file(root,item['path'],item['sha256'],item['bytes'])
            else:raise StopCleanup('Estágio vazio fora de uma janela reconhecida.')
            if not apply:return {**report,'status':'recovery_pending','message':'Há uma execução interrompida; retome esta operação após conferir seu estado.'}
            if initial_tmp.exists():initial_tmp.unlink();fsync_dir(stage)
            stage.rmdir();fsync_dir(stage.parent);report['recovered_empty_stage_window']=True
        if stage.exists():
            verify_stage_members(stage,files,allow_journal_tmp=True)
            recover_journal_temporary(root,m,manifest_sha,stage,files,raw_closure,apply)
            raw,_=read_regular(stage/'journal.json',MAX_TEXT_BYTES);journal=json.loads(raw)
            validate_journal(root,m,manifest_sha,journal)
            if not apply:return {**report,'status':'recovery_pending','message':'Há execução interrompida; retome esta operação para restaurar ou concluir conforme o recibo.'}
            if phase in {'committed','purged'}:
                report['resuming']=True
                return finish_committed(root,m,manifest_sha,api,stage,files,journal,report)
            if digest(raw_closure)!=journal['closure_before_sha256']:
                raise StopCleanup('O fechamento mudou antes do commit; estágio preservado para revisão.')
            rollback_stage(root,stage,files);report['recovered_precommit_interruption']=True
        elif phase in {'committed','purged'}:
            if phase!='purged':raise StopCleanup('Recibo não finalizado sem diário; nenhuma exclusão será presumida.')
            _,data=parse_receipt(raw_closure,m,manifest_sha);check_completed_originals(root,m)
            deps=dependency_state(root,m,api)
            if deps['pending'] or deps['nucleus']!=data['preservation']:
                raise StopCleanup('A preservação final não confere com o recibo.',deps['pending'])
            report['index_status']='previously_updated'
            return final_report(root,m,report,'already_completed')

        checked,deps=preflight(root,m,api,stage);report.update(checked)
        if deps['pending']:
            if apply:raise StopCleanup('Núcleos predecessores ainda não foram integralmente publicados/concluídos.',deps['pending'])
            return {**report,'status':'dependency_pending','message':'Caminhos e hashes locais conferidos; a simulação completa depende dos núcleos anteriores aplicados e verificados.'}
        if not apply:
            return {**report,'status':'simulation_ok','message':'Fontes, núcleos preservados, consumidores e dispositivos conferidos. Nenhuma fonte foi alterada; não houve teste de escrita.'}

        original,_=verify_file(root,m['closure_path'],m['closure_sha256'],m['closure_bytes'])
        stage.mkdir(mode=0o700);fsync_dir(stage.parent)
        timestamp=datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        updated=receipt_text(m,manifest_sha,timestamp,deps['nucleus'],'committed')
        final=receipt_text(m,manifest_sha,timestamp,deps['nucleus'],'purged')
        journal={'schema':'omm-copy-retirement-journal-v2','manifest_sha256':manifest_sha,'root':str(root),
                 'closure_before_sha256':digest(original),'created_at':timestamp,'preservation':deps['nucleus'],
                 'closure_committed_sha256':digest(updated),'closure_purged_sha256':digest(final),'index_updated':False}
        atomic_json(stage/'journal.json',journal)
        try:
            event(api,'after_journal_created')
            for index,item in enumerate(files):
                source=safe_path(root,item['path']);held=held_path(stage,item)
                _,info=verify_file(root,item['path'],item['sha256'],item['bytes'])
                verify_same_filesystem(stage.parent,stage,{item['path']:info})
                if held.exists() or held.is_symlink():raise StopCleanup('Destino temporário já existe.')
                os.rename(source,held);event(api,'after_stage_file',index=index,path=item['path'])
            for parent in source_parents(root,files):fsync_dir(parent)
            fsync_dir(stage)
            for item in files:
                verify_staged(held_path(stage,item),item)
                if safe_path(root,item['path']).exists():raise StopCleanup('Um arquivo reapareceu antes do commit.')
            automatic={**deps['automatic'],m['closure_path']:{'sha256':m['closure_sha256'],'bytes':m['closure_bytes']}}
            verify_guards(root,m,automatic=automatic);check_references(root,m,automatic)
            event(api,'before_commit')
            api['replace_source'](root,m['closure_path'],updated.decode('utf-8'),digest(original))
            fsync_dir(closure_path.parent)
            current,_=read_regular(closure_path,MAX_TEXT_BYTES)
            if current!=updated:raise StopCleanup('O recibo de commit não conferiu no readback.')
            event(api,'after_commit')
            return finish_committed(root,m,manifest_sha,api,stage,files,journal,report)
        except BaseException:
            current,_=read_regular(closure_path,MAX_TEXT_BYTES)
            if digest(current)==m['closure_sha256']:
                rollback_stage(root,stage,files)
            # A successful native CAS remains committed even if its caller failed
            # afterwards. Unknown closure content also retains the held originals.
            raise


def interrupted_outcome(root,m,manifest_sha):
    stage=stage_path(root,m,manifest_sha)
    raw,_=read_regular(safe_path(root,m['closure_path']),MAX_TEXT_BYTES)
    phase=receipt_phase(raw,manifest_sha)
    active=sum(safe_path(root,x['path']).exists() for x in m['items'])
    return {'status':'stopped_with_committed_receipt' if phase else 'stopped_without_commit',
            'active_paths_present':active,'recovery_directory_present':stage.exists(),
            'receipt_phase':phase,'physical_space_freed_measured':False,'git_history_changed':False}
