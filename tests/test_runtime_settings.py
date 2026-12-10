import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omm import administration, runtime_settings
from omm.service import OMM


class RuntimeSettingsTests(unittest.TestCase):
    def test_cas_preview_effective_and_reject_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            omm = OMM(Path(tmp))
            omm.init()
            current = administration.read_settings(omm)
            values = {"artifact_quota_mib": 2, "image_quota_mib": 3, "backup_paused": True}
            result = administration.write_settings(omm, values, current["sha256"], True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(administration.read_settings(omm), current)
            with self.assertRaises(ValueError):
                administration.write_settings(omm, {"token": "not allowed"}, current["sha256"], False)
            saved = administration.write_settings(omm, values, current["sha256"], False)
            self.assertEqual(administration.read_settings(omm)["sha256"], saved["sha256"])
            self.assertEqual(runtime_settings.quota(omm.root, "artifact_quota_mib", "OMM_ARTIFACT_SCOPE_QUOTA_MIB"), 2)
            self.assertTrue(runtime_settings.backup_policy(omm.root)[2])
            with self.assertRaises(ValueError):
                administration.write_settings(omm, {}, current["sha256"], False)
            administration.write_settings(omm, {}, saved["sha256"], False)
            with patch.dict(os.environ, {"OMM_ARTIFACT_SCOPE_QUOTA_MIB": "5"}):
                self.assertEqual(runtime_settings.quota(omm.root, "artifact_quota_mib", "OMM_ARTIFACT_SCOPE_QUOTA_MIB"), 5)

    def test_invalid_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "memory").mkdir()
            target = root / "outside.json"
            target.write_text("{}")
            (root / runtime_settings.FILE).symlink_to(target)
            with self.assertRaises(ValueError):
                runtime_settings.read_overrides(root)
        for bad in ({"artifact_quota_mib": True}, {"image_quota_mib": -1}, {"backup_paused": "false"}):
            with self.assertRaises(ValueError):
                runtime_settings.validate(bad)


if __name__ == "__main__":
    unittest.main()
