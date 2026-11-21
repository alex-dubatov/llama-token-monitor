"""pytest bootstrap: make `backend/*.py` importable from `backend/tests`.

`LTM_DB` is redirected to a throwaway file *before* any backend module is
imported, so importing server.py in a test never creates tables in the real
`data/monitor.db`. Individual tests override `collector.CONFIG["db_path"]`
(shared with server.py) to get their own database.
"""
import os
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

os.environ.setdefault("LTM_DB", os.path.join(tempfile.mkdtemp(prefix="ltm-pytest-"),
                                             "monitor.db"))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
T0 = 1700000000.0     # base timestamp of tests/fixtures/events.jsonl
INSTANCE = "a1b2c3d4e5f60718"
