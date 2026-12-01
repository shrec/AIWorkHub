import os, subprocess, sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'src' / 'aiworkhub' / 'worker_supervisor.py'


def test_direct_script_imports_siblings_under_safe_path():
    env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    env['PYTHONSAFEPATH'] = '1'
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), '--help'],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'usage' in proc.stdout
