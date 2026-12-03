"""Пересобрать admin/prompt_template.py из docs/AGENT-BRIEF.md.

    python3 tools/sync_prompt.py           # записать шаблон страницы /prompt
    python3 tools/sync_prompt.py --check   # только сравнить, код 1 при расхождении

Бриф — единственный источник текста страницы. Скрипт заменяет боевой адрес сервиса
на плейсхолдер {base} (его подставляет админка из API_BASE) и убирает строку-ссылку
на саму админку: на странице она лишняя.

Анкеров в app.py больше нет: шаблон живёт отдельным модулем, поэтому скрипт ничего
не ищет в исходнике и не может «упасть на пустом месте».
"""
from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIEF = ROOT / "docs" / "AGENT-BRIEF.md"
TARGET = ROOT / "admin" / "prompt_template.py"
BASE_URL = "https://voice.clawtech.ru:8443"
ADMIN_LINE = "Та же страница доступна в админке: `/prompt`."

HEADER = (
    '"""Текст страницы /prompt.\n\n'
    "Сгенерирован tools/sync_prompt.py из docs/AGENT-BRIEF.md — правьте бриф,\n"
    'а не этот файл; затем `python3 tools/sync_prompt.py`."""\n'
)


def brief_text() -> str:
    if not BRIEF.exists():
        sys.exit(f"нет файла брифа: {BRIEF.relative_to(ROOT)}")
    return BRIEF.read_text(encoding="utf-8")


def template_text(brief: str) -> str:
    """Бриф → текст страницы: без ссылки на админку, с {base} вместо адреса."""
    text = brief
    if ADMIN_LINE in text:
        text = text.replace(ADMIN_LINE + "\n", "").replace(ADMIN_LINE, "")
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
    text = text.replace(BASE_URL, "{base}")
    if "{base}" not in text:
        sys.exit(f"в брифе нет адреса {BASE_URL} — подставлять в шаблон нечего")
    if '"""' in text:
        sys.exit("в брифе есть тройные кавычки — они сломают литерал шаблона")
    return text.strip("\n")


def render_file(brief: str) -> str:
    return HEADER + '\nTEMPLATE = """' + template_text(brief) + '\n"""\n'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="не писать файл, только сравнить")
    args = parser.parse_args()

    content = render_file(brief_text())
    current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
    if current == content:
        print(f"синхронно: {TARGET.relative_to(ROOT)}")
        return 0
    if args.check:
        diff = difflib.unified_diff(current.splitlines(), content.splitlines(),
                                    "admin/prompt_template.py", "из docs/AGENT-BRIEF.md",
                                    lineterm="")
        print("\n".join(diff))
        print("расхождение: запустите python3 tools/sync_prompt.py", file=sys.stderr)
        return 1
    TARGET.write_text(content, encoding="utf-8")
    print(f"записано: {TARGET.relative_to(ROOT)} ({len(content)} символов)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
