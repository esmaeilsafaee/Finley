import sys
from pathlib import Path

# Ensure the repo root is on sys.path so tests can import `src` directly
# without requiring a `pip install -e .` first.
sys.path.insert(0, str(Path(__file__).parent.parent))
