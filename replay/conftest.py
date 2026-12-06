import sys
from pathlib import Path

REPLAY_DIR = Path(__file__).resolve().parent
if str(REPLAY_DIR) not in sys.path:
    sys.path.insert(0, str(REPLAY_DIR))
