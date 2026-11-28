"""pytest 配置：确保测试运行目录在 backend/ 下，Python 路径包含当前目录。

过闸队号 SQLite 库在任何 app.* 模块导入前就指向临时目录，
保证测试绝不污染本地 data/ 下的库（settings 在导入时定型）。
"""
import os
import sys
import tempfile
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_BACKEND_ROOT))

_TEST_DB_DIR = Path(tempfile.mkdtemp(prefix="lock_queue_test_"))
os.environ.setdefault("LOCK_QUEUE_DB", str(_TEST_DB_DIR / "test_lock_queue.sqlite3"))
