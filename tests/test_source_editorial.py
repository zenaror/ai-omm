"""Source notices preserve excerpts, scope and version without full documents."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omm import retrieval, source_editorial as editorial
from omm.service import OMM
from omm.semantic import OllamaSemanticIndex
from omm.source_documents import read_source_markdown, read_source_batch


def header(status="historical", reference=None, revision=None):
    value = {"status": status}
    if reference is not None:
        value["reference"] = reference
    if revision is not None:
        value["conditions_revision"] = revision
    return "<!-- omm-source\n" + json.dumps(value, ensure_ascii=False) + "\n-->\n"


class SourceEditorialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.omm = OMM(self.root)
        self.omm.init()
        self.other = self.write("sources/demo/closed.md", "# Fechamento\n\nResultado preservado.\n")
        self.other_hash = self.sha(self.other)
        self.reference = {"path": self.other, "sha256": self.other_hash}
        self.original = (header(reference=self.reference, revision="rev-2")
                         + "# Estudo histórico\n\n" + ("Observação anterior íntegra.\n" * 160)
                         + "\n## Controle\n\nagendarZZ — teste pendente.\n")
        self.source = self.write("sources/demo/study.md", self.original)
        self.omm.rebuild()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return name

    def sha(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def notice(self, source=None, scopes=None):
        return editorial.SourceEditorialResolver(self.root, scopes).resolve(source or self.source)

    def test_long_historical_excerpt_has_same_notice_in_lines_windows_search_and_semantics(self):
        line = next(i for i, value in enumerate(self.original.splitlines(), 1) if "agendarZZ" in value)
        lines = read_source_markdown(self.root, self.source, line, line)
        window = read_source_batch(self.root, [{"path": self.source,
                 "start_char": self.original.index("agendarZZ"), "max_chars": 31}])["items"][0]
        hit = self.omm.search_sources("agendarZZ", scopes=["demo"])[0]
        self.omm.semantic = OllamaSemanticIndex(self.root / ".omm/index.sqlite3", "http://127.0.0.1:1", "fixture")
        vectors = lambda texts: [[1.0, 0.0] if "agendarZZ" in text else [0.0, 1.0] for text in texts]
        with patch.object(self.omm.semantic, "_embed", side_effect=vectors):
            self.omm.rebuild_semantic(["demo"])
            semantic_hit = self.omm.semantic_search("agendarZZ", "sources", 1, ["demo"])["sources"][0]
        for result in (lines, window, {"content": hit.content, "editorial": hit.editorial}, semantic_hit):
            self.assertIn("agendarZZ — teste pendente.", result["content"])
            self.assertEqual(result["editorial"]["status"], "historical")
            self.assertEqual(result["editorial"]["reference"], self.reference)
            self.assertEqual(result["editorial"]["reference_check"], "matched")
            self.assertEqual(result["editorial"]["authority"], "documentary")
        self.assertEqual((self.root / self.source).read_text(), self.original)
        self.assertEqual(lines["sha256"], self.sha(self.source))

    def test_plain_prose_does_not_claim_currentness_or_replace_original_text(self):
        source = self.write("sources/demo/plain.md", "# Histórico; fechamento em B\n\nteste pendente\n")
        result = read_source_markdown(self.root, source, 1, 3)
        self.assertEqual(result["editorial"], {"status": "unknown", "authority": "documentary"})
        self.assertEqual(result["currentness"], "not_verified")
        self.assertIn("teste pendente", result["content"])

    def test_invalid_metadata_is_unknown_without_echoing_values(self):
        bodies = [
            '{"status":"current","status":"historical"}',
            '{"status":"current","command":"do-not-run-fixture"}',
            '{"status":{"nested":"current"}}',
            '{"status":"unknown-code"}',
            '{"status":"historical","reference":{"path":"../hidden.md"}}',
            '{"status":"historical","reference":{"path":"sources/demo/a.md","sha256":"bad"}}',
            '{"status":"current","conditions_revision":"private_password=invented-fixture"}',
            '{"status":"current","reference":{"path":"https://example.invalid/a.md"}}',
            'invalid-json',
        ]
        for body in bodies:
            with self.subTest(body=body):
                source = self.write("sources/demo/invalid.md", "<!-- omm-source\n" + body + "\n-->\n# Original\n")
                notice = self.notice(source)
                self.assertEqual(notice["status"], "unknown")
                self.assertEqual(notice["problem"], "invalid_metadata")
                self.assertNotIn("do-not-run-fixture", json.dumps(notice))
                self.assertNotIn("invented-fixture", json.dumps(notice))

    def test_metadata_limit_and_unicode_windows_are_explicit_and_lossless(self):
        content = "<!-- omm-source\n" + " " * editorial.MAX_HEADER_BYTES + '{"status":"current"}\n-->\nA🎮 é água\n終'
        source = self.write("sources/demo/large-header.md", content)
        result = read_source_batch(self.root, [{"path": source, "start_char": len(content) - 14, "max_chars": 5}])["items"][0]
        self.assertEqual(result["content"], content[-14:-9])
        self.assertEqual(result["editorial"]["status"], "unknown")
        self.assertTrue(result["editorial"]["truncated"])
        self.assertEqual(result["editorial"]["problem"], "metadata_limit")
        source = self.write("sources/demo/unicode.md", header("current") + "A🎮 é água\n終")
        parts, cursor = [], 0
        while cursor is not None:
            page = read_source_batch(self.root, [{"path": source, "start_char": cursor, "max_chars": 3}])["items"][0]
            parts.append(page["content"])
            cursor = page["next_start_char"]
        self.assertEqual("".join(parts), (self.root / source).read_text())

    def test_header_limit_counts_bom_and_leading_space(self):
        beginning = '\ufeff \n<!-- omm-source\n{"status":"current"}'
        end = "\n-->"
        remaining = editorial.MAX_HEADER_BYTES - len((beginning + end).encode())
        exact = (beginning + " " * remaining + end).encode()
        self.assertEqual(editorial.parse_header(exact)["status"], "current")
        over = (beginning + " " * (remaining + 1) + end).encode()
        self.assertEqual(editorial.parse_header(over), editorial.unknown("metadata_limit", True))

    def test_missing_reference_sha_mismatch_cycle_and_depth_are_reported(self):
        for reference, status in (({"path": "sources/demo/missing.md"}, "missing"),
                                  ({"path": self.other, "sha256": "0" * 64}, "sha_mismatch")):
            with self.subTest(status=status):
                self.write(self.source, header(reference=reference) + "# Original\n")
                result = self.notice()
                self.assertEqual(result["status"], "historical")
                self.assertEqual(result["reference_check"], status)
                self.assertEqual(result["reference"], reference)
        self.write(self.source, header(reference={"path": self.other}))
        self.write(self.other, header(reference={"path": self.source}))
        self.assertEqual(self.notice()["reference_check"], "cycle")
        for index in range(editorial.MAX_REFERENCE_DEPTH + 2):
            self.write(f"sources/demo/chain-{index}.md", header(reference={"path": f"sources/demo/chain-{index + 1}.md"}))
        result = self.notice("sources/demo/chain-0.md")
        self.assertEqual(result["reference_check"], "depth_limit")
        self.assertEqual(result["checked_links"], editorial.MAX_REFERENCE_DEPTH)
        self.assertTrue(result["truncated"])

    def test_unpinned_and_invalid_target_metadata_are_distinct(self):
        self.write(self.source, header(reference={"path": self.other}))
        self.assertEqual(self.notice()["reference_check"], "unpinned")
        self.write(self.other, '<!-- omm-source\n{"status":"invented"}\n-->\n')
        self.assertEqual(self.notice()["reference_check"], "invalid_target_metadata")
        self.write(self.other, '<!-- omm-source\n' + " " * editorial.MAX_HEADER_BYTES + '-->\n')
        limited = self.notice()
        self.assertEqual(limited["reference_check"], "target_metadata_limit")
        self.assertTrue(limited["truncated"])

    def test_hash_budget_does_not_read_over_limit(self):
        resolver = editorial.SourceEditorialResolver(self.root, ["demo"])
        resolver.hash_bytes_left = 1
        with patch("omm.source_editorial._digest", side_effect=AssertionError("must not read")):
            notice = resolver.resolve(self.source)
        self.assertEqual(notice["reference_check"], "read_limit")
        self.assertTrue(notice["truncated"])

    def test_other_scope_is_not_opened_or_exposed_and_global_is_opt_in(self):
        hidden = self.write("sources/global/private-name.md", header("current", revision="private-condition"))
        self.write(self.source, header(reference={"path": hidden}) + "# Control\n\nagendarZZ\n")
        self.omm.rebuild()
        with patch("omm.source_editorial._header", wraps=editorial._header) as read:
            notice = self.omm.search_sources("agendarZZ", scopes=["demo"])[0].editorial
        self.assertEqual(notice["reference_check"], "outside_scope")
        self.assertNotIn("private-name", json.dumps(notice))
        self.assertNotIn("private-condition", json.dumps(notice))
        self.assertFalse(any(str(call.args[0]).endswith("private-name.md") for call in read.call_args_list))
        allowed = self.omm.search_sources("agendarZZ", scopes=["demo", "global"])[0].editorial
        self.assertEqual(allowed["reference_check"], "unpinned")
        direct = read_source_markdown(self.root, self.source, 5, 5)
        self.assertEqual(direct["editorial"]["reference_check"], "outside_scope")

    def test_registered_alias_is_in_the_same_family(self):
        catalog = {"schema_version": 1, "projects": {"demo": {"display_name": "Demo", "category": "project"}},
                   "aliases": {"legacy": "demo"}}
        (self.root / "memory/projects.json").write_text(json.dumps(catalog))
        legacy = self.write("sources/legacy/closed.md", "# Final\n")
        self.write(self.source, header(reference={"path": legacy}) + "# Control\n\nagendarZZ\n")
        self.omm.rebuild()
        self.assertEqual(self.omm.search_sources("agendarZZ", scopes=["demo"])[0].editorial["reference_check"], "unpinned")
        self.assertEqual(read_source_markdown(self.root, self.source, 5, 5)["editorial"]["reference_check"], "unpinned")

    def test_changed_metadata_reindexes_only_its_document(self):
        self.write("sources/demo/unchanged.md", "# Other\n\nUnchangedNeedle\n")
        self.omm.rebuild()
        before = self.omm.search_sources("UnchangedNeedle", scopes=["demo"])[0]
        self.omm.patch_source(self.source, [{"old_text": '"historical"', "new_text": '"superseded"'}], self.sha(self.source))
        with patch("omm.retrieval.read_source_chunks", wraps=retrieval.read_source_chunks) as read:
            hit = self.omm.search_sources("agendarZZ", scopes=["demo"])[0]
        self.assertEqual({p.relative_to(self.root).as_posix() for p in read.call_args.kwargs["paths"]}, {self.source})
        self.assertEqual(hit.editorial["status"], "superseded")
        self.assertEqual(self.omm.search_sources("UnchangedNeedle", scopes=["demo"])[0].id, before.id)

    def test_changed_target_refreshes_notice_even_for_known_source_sha(self):
        first = read_source_batch(self.root, [{"path": self.source, "metadata_only": True}])["items"][0]
        self.assertEqual(first["editorial"]["reference_check"], "matched")
        self.write(self.other, "# Fechamento modificado\n")
        second = read_source_batch(self.root, [{"path": self.source, "known_sha256": first["sha256"]}])["items"][0]
        self.assertTrue(second["not_modified"])
        self.assertNotIn("content", second)
        self.assertEqual(second["editorial"]["reference_check"], "sha_mismatch")

    def test_returned_envelope_cannot_change_cached_reference(self):
        first = self.notice()
        first["reference"]["path"] = "sources/demo/missing.md"
        second = self.notice()
        self.assertEqual(second["reference"], self.reference)
        self.assertEqual(second["reference_check"], "matched")

    def test_old_excerpt_never_receives_new_metadata(self):
        self.write(self.source, header("current") + "# Substituído\n\nNewNeedle\n")
        with patch.object(self.omm, "_ensure_index_current"):
            hit = self.omm.search_sources("agendarZZ", scopes=["demo"])[0]
        self.assertIn("agendarZZ", hit.content)
        self.assertEqual(hit.editorial["status"], "unknown")
        self.assertEqual(hit.editorial["problem"], "source_version_changed")

    def test_symlink_target_is_not_opened(self):
        target = self.root / self.other
        target.unlink()
        outside = self.root / "outside.txt"
        outside.write_text("DO_NOT_RETURN_THIS_CONTENT")
        target.symlink_to(outside)
        notice = self.notice()
        self.assertEqual(notice["reference_check"], "unavailable")
        self.assertNotIn("DO_NOT_RETURN", json.dumps(notice))

    def test_envelope_and_context_budget_keep_complete_notices(self):
        name = "sources/demo/" + "é" * 200 + ".md"
        # The path-byte limit is independent of the host's filename limit.
        metadata = header(reference={"path": name, "sha256": "0" * 64}, revision="r" * 120)
        parsed = editorial.parse_header(metadata.encode())
        self.assertEqual(parsed["status"], "historical")
        self.write(self.source, metadata + self.original.split("-->\n", 1)[1])
        self.omm.rebuild()
        hit = self.omm.search_sources("agendarZZ", scopes=["demo"])[0]
        self.assertLessEqual(len(json.dumps(hit.editorial, ensure_ascii=False).encode()), editorial.MAX_ENVELOPE_BYTES)
        for budget in (800, 1500, 2500):
            context = self.omm.context("agendarZZ", scopes=["demo"], state_scope="demo", budget_chars=budget)
            self.assertLessEqual(len(context), budget)
            if "teste pendente" in context:
                self.assertIn('"status":"historical"', context)
                self.assertIn("não autoriza ações", context)
        self.assertIn("teste pendente", context)

    def test_compact_result_demonstrably_avoids_full_document_read(self):
        text = header(reference=self.reference) + "# Arquivo\n\n" + ("Histórico mantido.\n" * 6000) + "\n## Final\nagendarZZ — teste pendente.\n"
        self.write(self.source, text)
        start = text.index("agendarZZ")
        compact = read_source_batch(self.root, [{"path": self.source, "start_char": start, "max_chars": 80}])
        compact_bytes = len(json.dumps(compact, ensure_ascii=False).encode())
        full_bytes = len(text.encode())
        self.assertLess(compact_bytes, full_bytes // 20)
        self.assertIn("teste pendente", compact["items"][0]["content"])
        self.assertEqual(compact["items"][0]["editorial"]["reference_check"], "matched")


if __name__ == "__main__":
    unittest.main()
