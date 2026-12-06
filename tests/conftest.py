"""pytest 共享配置：在任何 backend 模块导入前固定测试数据库环境变量。

gd_f07_* 用例各自通过 monkeypatch 把 ``backend.db.connection.DB_PATH``
重定向到 tmp_path 下的独立库，这里的默认值只保证未显式指定
GLASSDRAW_DB 时 test_smoke 的既有约定（data/test_glassdraw.db）不被
收集顺序改变。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

os.environ.setdefault("GLASSDRAW_DB", str(ROOT / "data" / "test_glassdraw.db"))
