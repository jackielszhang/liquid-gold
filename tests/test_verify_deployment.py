import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from scripts.verify_deployment import verify_deployment


class DeploymentTests(TestCase):
    def test_retries_old_json_and_fails_if_it_never_updates(self):
        with TemporaryDirectory() as folder:
            public = Path(folder)
            for name in ("latest.json", "index.json", "months/current.json"):
                path = public / "v1" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"version": "new"}))
            old = (b'{"version":"old"}', "application/json", "url")
            new = (b'{"version":"new"}', "application/json", "url")
            with mock.patch("scripts.verify_deployment.fetch_bytes", side_effect=[old, new, new, new]), mock.patch("scripts.verify_deployment.time.sleep"):
                verify_deployment("https://example.test", public, attempts=2)
            with mock.patch("scripts.verify_deployment.fetch_bytes", return_value=old), mock.patch("scripts.verify_deployment.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    verify_deployment("https://example.test", public, attempts=2)
