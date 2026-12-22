import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.update(BOT_PROFILE="mac", ALLOWED_USERS="@me:x", BRAIN="local", WORK_DIR="/tmp",
                  STATE_DIR=tempfile.mkdtemp(prefix="bot-test-"))
