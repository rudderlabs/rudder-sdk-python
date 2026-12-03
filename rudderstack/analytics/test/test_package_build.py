"""Keep package metadata readable before SDK dependencies are installed."""
import runpy
import subprocess
import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def test_setup_version_does_not_import_sdk():
    script = '''
import importlib.abc
import runpy
import sys
import types

# Capture metadata without requiring setuptools in the test environment.
setuptools = types.ModuleType("setuptools")
setuptools.setup = lambda **metadata: print(metadata["version"])
sys.modules["setuptools"] = setuptools

class BlockSDKImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "rudderstack" or fullname.startswith("rudderstack."):
            raise AssertionError("Package metadata must not import the SDK")

sys.meta_path.insert(0, BlockSDKImports())
sys.argv = ["setup.py", "--version"]
runpy.run_path("setup.py", run_name="__main__")
'''
    result = subprocess.run(
        [sys.executable, '-c', script], cwd=REPOSITORY_ROOT,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        runpy.run_path(
            str(REPOSITORY_ROOT / 'rudderstack/analytics/version.py')
        )['VERSION']
    )


def test_setup_declares_python_3_11_floor_and_classifiers():
    script = '''
import json
import runpy
import sys
import types

captured = {}
setuptools = types.ModuleType("setuptools")
setuptools.setup = lambda **metadata: captured.update(metadata)
sys.modules["setuptools"] = setuptools
runpy.run_path("setup.py", run_name="__main__")
print(json.dumps({
    "python_requires": captured["python_requires"],
    "classifiers": captured["classifiers"],
    "install_requires": captured["install_requires"],
}))
'''
    result = subprocess.run(
        [sys.executable, '-c', script], cwd=REPOSITORY_ROOT,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    import json
    metadata = json.loads(result.stdout)
    assert metadata['python_requires'] == '>=3.11'
    for supported in ('3.11', '3.12', '3.13', '3.14'):
        assert f'Programming Language :: Python :: {supported}' in metadata['classifiers']
    for dropped in ('3.8', '3.9', '3.10'):
        assert f'Programming Language :: Python :: {dropped}' not in metadata['classifiers']
    joined_reqs = ' '.join(metadata['install_requires'])
    for removed_dep in ('python-dotenv', 'deprecation', 'python-dateutil', 'backoff'):
        assert removed_dep not in joined_reqs
