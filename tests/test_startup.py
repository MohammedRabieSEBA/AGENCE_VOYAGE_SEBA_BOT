"""Safe subprocess checks of the real batch script; no bot process is started."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.name == "nt", "Windows batch validation")
class WindowsStartupTests(unittest.TestCase):
    def test_batch_checks_and_exit_code(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="volz startup test ") as temp:
            root = Path(temp) / "project with spaces"
            root.mkdir()
            shutil.copy2(project / "run.bat", root)
            env = os.environ.copy()
            env["USER_BOT_TOKEN"] = ""

            def run():
                return subprocess.run(
                    ["cmd.exe", "/d", "/c", str(root / "run.bat")],
                    cwd=temp, input="\n", text=True, capture_output=True, env=env, timeout=30)

            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertIn("Missing .venv", result.stdout)
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")],
                           check=True, capture_output=True, timeout=90)
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertIn("Missing .env", result.stdout)

            (root / ".env").write_text("", encoding="utf-8")
            backend = root / "backend"
            backend.mkdir()
            for name in ("__init__.py", "main.py", "config.py"):
                shutil.copy2(project / "backend" / name, backend)
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertIn("missing Python dependencies", result.stderr)

            # Use installed test dependencies only to exercise missing configuration.
            env["PYTHONPATH"] = str(root)
            result = subprocess.run([sys.executable, "-m", "backend.main"], cwd=temp,
                                    capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("USER_BOT_TOKEN is required", result.stderr)

            # A local stub proves the batch entry point and process status without polling.
            (backend / "main.py").write_text(
                "from pathlib import Path\nimport sys\n"
                "with Path('called.txt').open('a', encoding='utf-8') as f: f.write('called\\n')\n"
                "sys.exit(7)\n", encoding="utf-8")
            env["USER_BOT_TOKEN"] = "private-value"
            result = run()
            self.assertEqual(result.returncode, 7)
            self.assertIn("Startup failed", result.stdout)
            self.assertNotIn("private-value", result.stdout + result.stderr)
            self.assertEqual((root / "called.txt").read_text(encoding="utf-8").splitlines(), ["called"])

    def test_compatibility_entry_points_import_without_starting_bot(self):
        project = Path(__file__).resolve().parents[1]
        code = (
            "import runpy, sys; from unittest.mock import patch; "
            "import bot_telegram, db_manager, volz_api; "
            "from backend.database import db_manager as db; "
            "from backend.services import volz_api as api; "
            "assert db_manager.get_profile is db.get_profile; "
            "assert volz_api.search_flights is api.search_flights; "
            "p=patch('backend.main.main', return_value=0); p.start(); "
            "runpy.run_module('bot_telegram', run_name='__main__')"
        )
        with tempfile.TemporaryDirectory(prefix="volz import ") as temp:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(project)
            result = subprocess.run([sys.executable, "-c", code], cwd=temp,
                                    capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
