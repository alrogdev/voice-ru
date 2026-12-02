"""Выгрузить OpenAPI-спецификацию из кода без загрузки весов.

    python tools/export_openapi.py docs/openapi.json

Нужны только fastapi/pydantic — модели не грузятся (DIAR_NO_MODELS=1), поэтому
скрипт работает и на ноутбуке, и в CI.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("DIAR_NO_MODELS", "1")
os.environ.setdefault("DIAR_ROLE", "all")          # схема со всеми маршрутами

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:                                               # в репозитории: diar/gigaam_diar.py
    from diar.gigaam_diar import app  # noqa: E402
except ModuleNotFoundError:                        # на хосте файл лежит плоско: /srv/gigaam-diar/
    import gigaam_diar  # noqa: E402

    app = gigaam_diar.app

out = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/openapi.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"записано: {out} ({len(app.openapi()['paths'])} маршрутов)")
