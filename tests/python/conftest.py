from __future__ import annotations

import sys
from pathlib import Path

# Pytest inserts the test directory in most configurations, but doing it
# explicitly keeps the suite runnable from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parent))
