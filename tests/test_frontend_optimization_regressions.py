"""Run the deterministic frontend optimization regressions in normal pytest."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize('script', [
    'optimization_frontend.browser.py',
    'pagination_frontend.browser.py',
    'optimization_lifecycle.node.mjs',
])
def test_frontend_optimization_regression(script, tmp_path):
    root = Path(__file__).resolve().parents[1]
    if script.endswith('.mjs'):
        node = shutil.which('node')
        assert node, 'Node.js is required for the frontend lifecycle regression'
        command = [node]
    else:
        command = [sys.executable, '-B']
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    environment.setdefault('TMPDIR', str(tmp_path))
    result = subprocess.run(command + [str(root / 'tests' / script)], cwd=root,
                            env=environment, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
