from __future__ import annotations

import sys
from pathlib import Path

# The tests import mock_redis.py as a sibling module. Pytest inserts the test
# directory in most configurations, but doing it explicitly keeps the suite
# runnable with `python3 -m pytest tests/python` from the repo root on every
# supported Python/pytest combination.
sys.path.insert(0, str(Path(__file__).resolve().parent))
