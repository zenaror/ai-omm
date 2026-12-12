"""Deterministic client operations: file transport and JSONL comparison.

Run on the computer that holds the files, not in an LLM's text context.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from urllib.parse import urlsplit

from .artifacts import MAX_BYTES, _metadata
from .image_evidence import scope_name

PAGE_BYTES = 262144
MAX_LOG_BYTES = 64 * 1024 * 1024


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_bounded(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError("Informe um arquivo local comum.")
    with path.open("rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Informe um arquivo local comum.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Arquivo acima do limite; divida em partes e preserve o manifesto.")
    return data


def publish_new(path: Path, raw: bytes) -> None:
    """Never overwrite a pre-existing destination, including symlinks."""
    path = Path(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".omm-", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def tool_call(session, name, arguments):
    result = await session.call_tool(name, arguments)
    if result.is_error:
        raise ValueError("Operação MCP recusada; confira parâmetros, acesso e recibos antes de repetir.")
    # Use the existing JSON-text wire contract; structured responses can be
    # used when the server does not include text.
    raw_text = next((item.text for item in result.content if item.type == "text"), None)
    structured = json.loads(raw_text) if raw_text is not None else getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        raise ValueError("Resposta MCP inválida.")
    return structured


async def upload(session, scope, raw, title, description, origin):
    scope_name(scope)
    _metadata(title, description, origin)
    if not 1 <= len(raw) <= MAX_BYTES:
        raise ValueError("Cada parte deve ter entre 1 byte e 8 MiB.")
    sha = digest(raw)
    receipt = await tool_call(session, "upload_artifact", {
        "scope": scope, "content_base64": base64.b64encode(raw).decode("ascii"),
        "sha256": sha, "title": title, "description": description, "origin": origin})
    path = receipt.get("path")
    if (receipt.get("sha256") != sha or receipt.get("bytes") != len(raw)
            or receipt.get("status") not in {"imported", "already_present"}
            or not isinstance(path, str) or not path.endswith(".artifact.md")):
        raise ValueError("Recibo não confirma o arquivo; confira a listagem antes de repetir.")
    return {"status": receipt["status"], "path": path, "sha256": sha, "bytes": len(raw)}


async def download(session, path, sha, destination):
    if (not isinstance(sha, str) or len(sha) != 64
            or any(c not in "0123456789abcdef" for c in sha)):
        raise ValueError("Informe o SHA-256 completo em minúsculas.")
    if os.path.lexists(destination):
        raise ValueError("O destino já existe; escolha outro nome.")
    offset, total = 0, None
    data = bytearray()
    while True:
        page = await tool_call(session, "read_artifact", {
            "path": path, "expected_sha256": sha, "offset": offset, "max_bytes": PAGE_BYTES})
        size = page.get("total_bytes")
        if (page.get("path") != path or page.get("sha256") != sha
                or page.get("offset") != offset or type(size) is not int
                or not 1 <= size <= MAX_BYTES or (total is not None and total != size)):
            raise ValueError("Identidade ou tamanho do arquivo mudou durante a leitura.")
        total = size
        encoded = page.get("content_base64")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((PAGE_BYTES + 2) // 3):
            raise ValueError("Página inválida.")
        raw = base64.b64decode(encoded, validate=True)
        end = offset + len(raw)
        if (not raw or len(raw) > PAGE_BYTES or end > total
                or page.get("chunk_sha256") != digest(raw)):
            raise ValueError("Página incompleta ou divergente.")
        expected_next = end if end < total else None
        if page.get("next_offset") != expected_next:
            raise ValueError("Cursor de recuperação inválido.")
        data.extend(raw)
        if expected_next is None:
            break
        offset = expected_next
    if len(data) != total or digest(data) != sha:
        raise ValueError("O arquivo completo não confere.")
    publish_new(Path(destination), data)
    return {"status": "verified", "path": path, "sha256": sha, "bytes": total}


async def remote(args):
    url = urlsplit(args.mcp_url)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username
            or url.password or url.query or url.fragment):
        raise ValueError("Informe uma URL MCP sem credenciais, query ou fragmento.")
    token = os.getenv(args.token_env, "")
    if not token or any(c in token for c in "\r\n"):
        raise ValueError("Configure o token MCP na variável de ambiente indicada.")
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from .usage_context import mechanical_headers
    headers = {"Authorization": "Bearer " + token, **mechanical_headers()}
    async with httpx2.AsyncClient(headers=headers,
                                 timeout=60, follow_redirects=False) as http:
        async with streamable_http_client(args.mcp_url, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                if args.command == "artifact-upload":
                    raw = read_bounded(args.file, MAX_BYTES)
                    return await upload(session, args.scope, raw, args.title, args.description, args.origin)
                if args.command == "artifact-download":
                    return await download(session, args.path, args.sha256, args.destination)
                from .package_tools import publish_package, recover_package
                if args.command == "package-upload":
                    return await publish_package(session, args.scope, args.label, args.files)
                return await recover_package(session, args.scope, args.sha256, args.destination)


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Chave JSON repetida.")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError("JSONL contém número não finito.")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _exact_value(value):
    # Preserve decimal precision and JSON types; Python would otherwise equate
    # True with 1, and binary floats may round different decimal values equally.
    if isinstance(value, dict):
        return ("object", tuple((key, _exact_value(item)) for key, item in sorted(value.items())))
    if isinstance(value, list):
        return ("array", tuple(_exact_value(item) for item in value))
    return (type(value).__name__, value)


def load_records(raw, id_field, fields):
    rows = {}
    for line in raw.decode("utf-8").split("\n"):
        if not line.strip():
            continue
        obj = json.loads(line, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant, parse_float=Decimal)
        if not isinstance(obj, dict) or id_field not in obj:
            raise ValueError("Cada linha precisa ser um objeto JSON com ID.")
        ident = obj[id_field]
        if type(ident) not in {str, int} or len(str(ident)) > 200 or not str(ident):
            raise ValueError("Use IDs de texto ou inteiros de até 200 caracteres.")
        key = canonical(ident)
        if key in rows:
            raise ValueError("ID repetido; comparação ambígua.")
        if any(field not in obj for field in fields):
            raise ValueError("Campo selecionado ausente; não confunda ausência com null.")
        rows[key] = (ident, _exact_value({field: obj[field] for field in fields} if fields else obj))
    if not rows:
        raise ValueError("JSONL sem registros; não serve como prova de equivalência.")
    return rows


def compare_jsonl(left_raw, right_raw, id_field="id", fields=(), sample_limit=10):
    if not id_field or len(set(fields)) != len(fields) or not 0 <= sample_limit <= 50:
        raise ValueError("Seleção de campos ou limite de amostra inválidos.")
    left, right = load_records(left_raw, id_field, fields), load_records(right_raw, id_field, fields)
    counts = {"equal": 0, "different": 0, "missing": 0, "extra": 0}
    differences = []
    for key in sorted(left.keys() | right.keys()):
        if key not in right:
            status = "missing"
        elif key not in left:
            status = "extra"
        else:
            status = "equal" if left[key][1] == right[key][1] else "different"
        counts[status] += 1
        if status != "equal":
            differences.append({"id": (left.get(key) or right[key])[0], "status": status})
    receipt = {"left_sha256": digest(left_raw), "right_sha256": digest(right_raw),
               "id_field": id_field, "fields": list(fields), "counts": counts,
               "equivalent": not differences, "sample": differences[:sample_limit],
               "sample_truncated": len(differences) > sample_limit}
    return receipt, differences


def parser():
    p = argparse.ArgumentParser(description="Transferência e comparação de evidências sem transcrever arquivos na IA.")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("artifact-upload", "artifact-download"):
        command = sub.add_parser(name)
        command.add_argument("--mcp-url", required=True)
        command.add_argument("--token-env", default="OMM_MCP_TOKEN")
        if name == "artifact-upload":
            command.add_argument("--scope", required=True)
            command.add_argument("--file", type=Path, required=True)
            for key in ("title", "description", "origin"):
                command.add_argument("--" + key, required=True)
        else:
            command.add_argument("--path", required=True)
            command.add_argument("--sha256", required=True)
            command.add_argument("--destination", type=Path, required=True)
    for name in ("package-upload", "package-download"):
        command = sub.add_parser(name)
        command.add_argument("--mcp-url", required=True)
        command.add_argument("--token-env", default="OMM_MCP_TOKEN")
        command.add_argument("--scope", required=True)
        if name == "package-upload":
            command.add_argument("--label", required=True)
            command.add_argument("files", nargs="+", type=Path)
        else:
            command.add_argument("--sha256", required=True)
            command.add_argument("--destination", type=Path, required=True)
    compare = sub.add_parser("compare-jsonl")
    compare.add_argument("--left", type=Path, required=True)
    compare.add_argument("--right", type=Path, required=True)
    compare.add_argument("--id-field", default="id")
    compare.add_argument("--field", action="append", default=[])
    compare.add_argument("--sample-limit", type=int, default=10)
    compare.add_argument("--report", type=Path, help="Novo arquivo JSON com todos os IDs divergentes")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "compare-jsonl":
            receipt, differences = compare_jsonl(read_bounded(args.left, MAX_LOG_BYTES),
                                                 read_bounded(args.right, MAX_LOG_BYTES),
                                                 args.id_field, args.field, args.sample_limit)
            if args.report:
                publish_new(args.report, (canonical({"receipt": receipt, "differences": differences}) + "\n").encode())
            code = 0 if receipt["equivalent"] else 1
        else:
            timeout = 3600 if args.command.startswith("package-") else 180
            receipt = asyncio.run(asyncio.wait_for(remote(args), timeout=timeout))
            code = 0
        print(canonical(receipt))
        return code
    except Exception:
        # Network/JSON exceptions can contain tokens, URLs, or evidence.
        print('{"status":"unconfirmed","message":"Confira arquivos, limites, credenciais e recibos; nenhum sucesso foi declarado."}', file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
