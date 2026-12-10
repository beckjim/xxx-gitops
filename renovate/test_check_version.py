import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from check_version import check_version


class CheckVersionTests(unittest.TestCase):
    def run_check(self, image, release=None, error=None):
        output = io.StringIO()
        errors = io.StringIO()
        response = io.StringIO(json.dumps(release))
        with patch("check_version.urlopen", return_value=response, side_effect=error) as request:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                status = check_version(image)
        return status, output.getvalue(), errors.getvalue(), request

    def test_numeric_version_comparison(self):
        for latest, message in (
            ("45.15.2", "update available"),
            ("v45.16.0", "update available"),
            ("46.0.0", "update available"),
            ("45.15.1", "is up to date"),
            ("45.9.9", "is newer than the latest stable release"),
        ):
            with self.subTest(latest=latest):
                status, output, errors, request = self.run_check(
                    "docker.io/renovate/renovate:45.15.1", {"tag_name": latest}
                )
                self.assertEqual(status, 0)
                self.assertIn(message, output)
                self.assertEqual(errors, "")
                self.assertEqual(request.call_args.kwargs["timeout"], 10)

    def test_custom_image_and_token(self):
        with patch.dict(os.environ, {"RENOVATE_GITHUB_COM_TOKEN": "test-token"}):
            status, output, errors, request = self.run_check(
                "registry.example:5000/renovate:v45.15.1", {"tag_name": "46.0.0"}
            )
        self.assertEqual(status, 0)
        self.assertIn("v45.15.1 -> 46.0.0", output)
        self.assertIn("/releases/tag/46.0.0", output)
        self.assertEqual(request.call_args.args[0].get_header("Authorization"), "Bearer test-token")
        self.assertNotIn("test-token", output + errors)

    def test_non_version_tags_skip_without_request(self):
        for image in (
            "renovate/renovate:latest",
            "renovate/renovate",
            "registry.example:5000/renovate",
            "renovate/renovate:45.15.1@sha256:abc",
            "renovate/renovate:46.0.0-beta.1",
        ):
            with self.subTest(image=image):
                status, output, errors, request = self.run_check(image)
                self.assertEqual(status, 0)
                self.assertIn("skipped", output)
                self.assertEqual(errors, "")
                request.assert_not_called()

    def test_failed_lookups_are_not_reported_as_up_to_date(self):
        for error in (
            HTTPError("https://api.github.com", 403, "rate limited", {}, None),
            URLError("unavailable"),
            TimeoutError("timed out"),
            json.JSONDecodeError("invalid response", "", 0),
        ):
            with self.subTest(error=error):
                status, output, errors, _ = self.run_check(
                    "renovate/renovate:45.15.1", error=error
                )
                self.assertEqual(status, 1)
                self.assertIn("WARNING:", errors)
                self.assertNotIn("up to date", output + errors)

    def test_invalid_or_unstable_release_is_reported(self):
        for release in (
            [], {}, {"tag_name": "invalid"}, {"tag_name": "46.0.0-beta.1"},
            {"tag_name": "46.0.0", "prerelease": True},
            {"tag_name": "46.0.0", "draft": True},
        ):
            with self.subTest(release=release):
                status, output, errors, _ = self.run_check(
                    "renovate/renovate:45.15.1", release
                )
                self.assertEqual(status, 1)
                self.assertIn("WARNING:", errors)
                self.assertNotIn("up to date", output + errors)


class ScanVersionCheckTests(unittest.TestCase):
    def test_scan_completes_after_lookup_failure_or_script_edit(self):
        source = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script_dir = root / "renovate"
            script_dir.mkdir()
            for name in ("scan.sh", "config.json", "summarize.py", "apply.py"):
                shutil.copyfile(source / name, script_dir / name)
            (script_dir / "check_version.py").write_text(
                "import os, sys\n"
                "print('Checked image: ' + sys.argv[1])\n"
                "sys.exit(int(os.environ['MOCK_CHECK_STATUS']))\n"
            )
            engine = root / "engine"
            engine.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, sys\n"
                "if os.environ['MOCK_REWRITE_SCRIPT'] == '1':\n"
                "    script = pathlib.Path(os.environ['MOCK_SCRIPT'])\n"
                "    script.write_text('# Edited during the scan\\n' + script.read_text())\n"
                "output = next(arg[:-8] for arg in sys.argv if arg.endswith(':/output'))\n"
                "pathlib.Path(output, 'report.json').write_text(json.dumps({'repositories': {}}))\n"
                "print('Mock scan completed')\n"
            )
            engine.chmod(0o755)
            for check_status, rewrite_script in ((0, False), (1, False), (0, True)):
                for apply in (False, True):
                    with self.subTest(check_status=check_status, apply=apply, rewrite_script=rewrite_script):
                        shutil.copyfile(source / "scan.sh", script_dir / "scan.sh")
                        output = root / f"output-{check_status}-{apply}-{rewrite_script}"
                        env = {
                            **os.environ,
                            "CONTAINER_ENGINE": str(engine),
                            "RENOVATE_IMAGE": "renovate/renovate:45.9.0",
                            "OUTPUT_DIR": str(output),
                            "MOCK_CHECK_STATUS": str(check_status),
                            "MOCK_REWRITE_SCRIPT": str(int(rewrite_script)),
                            "MOCK_SCRIPT": str(script_dir / "scan.sh"),
                            "PYTHONDONTWRITEBYTECODE": "1",
                        }
                        result = subprocess.run(
                            ["bash", str(script_dir / "scan.sh"), *(["--apply"] if apply else [])],
                            env=env, capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn("Mock scan completed", result.stdout)
                        self.assertEqual("Continuing the scan" in result.stderr, check_status == 1)
                        run = next(output.iterdir())
                        self.assertIn(
                            "Checked image: renovate/renovate:45.9.0",
                            (run / "renovate-version.txt").read_text(),
                        )
                        self.assertTrue((run / "summary.txt").is_file())
                        self.assertEqual((run / "apply.txt").is_file(), apply)


if __name__ == "__main__":
    unittest.main()
