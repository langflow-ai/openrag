"""Tests for validate_docling_result.py using the real docling-core.

Run in an environment that has docling-core (the OpenRAG Langflow image):
    cd scripts/docling && python -B -m unittest test_validate_docling_result
Offline and deterministic; no docling-serve needed. Live conversion is covered
by scripts/docling/run_compat_check.sh.
"""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from docling_core.types.doc.document import CURRENT_VERSION, DoclingDocument
from docling_core.types.doc.labels import DocItemLabel

sys.path.insert(0, str(Path(__file__).parent))
import validate_docling_result as v  # noqa: E402

SCRIPT = Path(__file__).parent / "validate_docling_result.py"


def make_result(version=None):
    doc = DoclingDocument(name="sample")
    doc.add_text(label=DocItemLabel.TEXT, text="UNIQUE TOKEN: DOCLING-CHECK-001")
    content = json.loads(doc.model_dump_json())
    if version:
        content["version"] = version
    return {"status": "success", "errors": [], "document": {"json_content": content}}


def newer_minor():
    major, minor, _ = CURRENT_VERSION.split(".")
    return f"{major}.{int(minor) + 2}.0"


class ValidateTests(unittest.TestCase):
    def test_valid_document_passes(self):
        ok, msg = v.validate(make_result())
        self.assertTrue(ok, msg)
        self.assertIn(CURRENT_VERSION, msg)

    def test_older_minor_passes(self):
        major, minor, _ = CURRENT_VERSION.split(".")
        if int(minor) == 0:
            self.skipTest("no older minor")
        ok, msg = v.validate(make_result(f"{major}.{int(minor) - 1}.0"))
        self.assertTrue(ok, msg)

    def test_newer_schema_fails_with_both_versions(self):
        newer = newer_minor()
        ok, msg = v.validate(make_result(newer))
        self.assertFalse(ok)
        self.assertIn(f"producer schema {newer}", msg)
        self.assertIn(f"schema {CURRENT_VERSION}", msg)

    def test_missing_or_null_content_fails(self):
        for result in (
            {"status": "success"},
            {"status": "success", "document": None},
            {"status": "success", "document": {"json_content": None}},
            {"status": "success", "document": {"json_content": {}}},
            {"status": "success", "document": {"json_content": "x"}},
            [],
        ):
            ok, msg = v.validate(result)
            self.assertFalse(ok, result)
            self.assertIn("unusable", msg)

    def test_conversion_failure_payloads_fail(self):
        good = make_result()
        failed = copy.deepcopy(good)
        failed["status"] = "failure"
        errored = copy.deepcopy(good)
        errored["errors"] = [{"error_message": "boom"}]
        for result in (failed, errored):
            ok, msg = v.validate(result)
            self.assertFalse(ok)
            self.assertIn("unusable", msg)

    def test_malformed_model_fields_fail(self):
        for mutate in (
            lambda c: c.pop("name"),
            lambda c: c.update(texts="not-a-list"),
            lambda c: c.update(body={}),
            lambda c: c.update(schema_name="Other"),
            lambda c: c.update(version=1.5),
        ):
            result = make_result()
            mutate(result["document"]["json_content"])
            ok, msg = v.validate(result)
            self.assertFalse(ok, msg)
            self.assertIn("model_validate rejected", msg)

    def test_cli_exit_codes(self):
        def run(payload):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                fh.write(payload)
            return subprocess.run(
                [sys.executable, str(SCRIPT), fh.name], capture_output=True, text=True
            )

        self.assertEqual(run(json.dumps(make_result())).returncode, 0)
        self.assertEqual(run(json.dumps(make_result(newer_minor()))).returncode, 1)
        self.assertEqual(run("not json").returncode, 2)
        self.assertEqual(
            subprocess.run([sys.executable, str(SCRIPT)], capture_output=True).returncode, 2
        )


if __name__ == "__main__":
    unittest.main()
