import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.update(BOT_PROFILE="mac", ALLOWED_USERS="@me:x", BRAIN="local", WORK_DIR="/tmp")
