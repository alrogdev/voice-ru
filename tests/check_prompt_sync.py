"""Проверка, что страница /prompt не разъехалась с docs/AGENT-BRIEF.md.

    python3 tests/check_prompt_sync.py

Берёт admin/prompt_template.py, подставляет боевой адрес сервиса и сравнивает
результат с брифом (без строки-ссылки на админку). При расхождении печатает
unified diff и выходит с кодом 1 — этого достаточно, чтобы поймать дрейф в CI.

Сеть и FastAPI не нужны: сравниваются только тексты.
"""
from __future__ import annotations

import difflib
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_FILE = ROOT / "admin" / "prompt_template.py"

sys.path.insert(0, str(ROOT / "tools"))
import sync_prompt as sp  # noqa: E402  # type: ignore[import-not-found]


def load_template() -> str:
    if not TEMPLATE_FILE.exists():
        sys.exit(f"нет шаблона: {TEMPLATE_FILE.relative_to(ROOT)} — запустите tools/sync_prompt.py")
    spec = importlib.util.spec_from_file_location("prompt_template", TEMPLATE_FILE)
    if spec is None or spec.loader is None:
        sys.exit(f"не удалось загрузить {TEMPLATE_FILE.relative_to(ROOT)}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TEMPLATE


def main() -> int:
    template = load_template()
    problems: list[str] = []
    if "{base}" not in template:
        problems.append("в шаблоне нет плейсхолдера {base} — адрес не подставится")
    if sp.BASE_URL in template:
        problems.append(f"в шаблоне зашит боевой адрес {sp.BASE_URL}")

    rendered = template.replace("{base}", sp.BASE_URL).strip("\n")
    expected = sp.template_text(sp.brief_text()).replace("{base}", sp.BASE_URL).strip("\n")
    if rendered != expected:
        diff = difflib.unified_diff(expected.splitlines(), rendered.splitlines(),
                                    "docs/AGENT-BRIEF.md", "admin/prompt_template.py",
                                    lineterm="")
        problems.append("текст страницы расходится с брифом:\n" + "\n".join(diff))

    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        print("починить: python3 tools/sync_prompt.py", file=sys.stderr)
        return 1
    print(f"ok: /prompt совпадает с брифом ({len(rendered)} символов)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
