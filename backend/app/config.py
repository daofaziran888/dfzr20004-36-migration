"""运行配置：端口、跨域、运行环境、过闸队号 SQLite 库路径。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parent.parent


def _env_path(env_key: str, default: Path) -> Path:
    raw = os.environ.get(env_key, "").strip()
    return Path(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    app_name: str = "内河航运调度中心"
    env: str = "local"
    port: int = 8000
    allowed_origins: list[str] = field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    page_size_default: int = 20
    page_size_max: int = 200

    # 过闸队号 SQLite 库：默认落在 backend/data 下，测试可用 LOCK_QUEUE_DB 指向临时库。
    lock_queue_db_path: Path = field(
        default_factory=lambda: _env_path("LOCK_QUEUE_DB", _BACKEND_ROOT / "data" / "lock_queue.sqlite3")
    )
    # 旧内存队列导出文件，作为一次性迁移的数据源。
    legacy_queue_path: Path = field(
        default_factory=lambda: _env_path("LOCK_QUEUE_LEGACY", _BACKEND_ROOT / "data" / "legacy_lock_queue.json")
    )


settings = Settings()
