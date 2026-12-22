"""Each zip must import on its own, exactly as Lambda loads it."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import package  # noqa: E402


class PackageTest(unittest.TestCase):
    def test_every_function_is_packaged_with_its_dependencies(self):
        handlers = {str(p.parent.relative_to(package.ROOT)) for p in package.ROOT.glob("**/index.py")}
        self.assertEqual(handlers, set(package.FUNCTIONS))
        env = {**os.environ, "AWS_DEFAULT_REGION": "us-east-1", "QUEUE_URL": "q", "CONFIG_BUCKET": "b", "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as folder:
            running = {
                name: subprocess.Popen(
                    [sys.executable, "-c", f"import sys; sys.path[0] = {str(path)!r}; import index; assert callable(index.handler)"],
                    cwd=folder, env=env, stderr=subprocess.PIPE, text=True)
                for name, path in package.build(Path(folder)).items()
            }
            for name, process in running.items():
                with self.subTest(function=name):
                    _, stderr = process.communicate()
                    self.assertEqual(process.returncode, 0, stderr)


if __name__ == "__main__":
    unittest.main()
