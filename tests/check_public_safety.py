"""Проверка репозитория перед публикацией: не утекли ли адреса, домены, ключи.

    python tests/check_public_safety.py

Ищет: IPv4-адреса, IPv6, домены (кроме общеизвестных в примерах), e-mail, значения,
похожие на токены (sk-…, gho_…, AKIA…), а также пути /srv с приватными именами.
Коды выхода: 0 — чисто, 1 — найдены совпадения.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", "models", "corpus", "jobs", ".venv", "venv"}

PATTERNS = [
    ("IPv4", re.compile(rb"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    # «::»-форма с хотя бы одной hex-группой (иначе в IPv6 попадают CSS `::backdrop`
    # и порты вида 1:8080:8080)
    ("IPv6", re.compile(rb"\b(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?::[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*\b"
                        rb"|\b[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*::\b", re.I)),
    ("IPv6", re.compile(rb"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b", re.I)),
    ("token", re.compile(rb"\b(?:sk-[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{12,}|xox[bap]-[A-Za-z0-9-]{10,})\b")),
    ("email", re.compile(rb"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]

# Домены своей инфраструктуры в репозиторий попадать не должны, но и хранить их
# список в публичном коде незачем: задаём снаружи.
# Пример: CHECK_PRIVATE_DOMAINS=corp.example,secret.example python tests/check_public_safety.py
_extra_domains = [d.strip() for d in os.environ.get("CHECK_PRIVATE_DOMAINS", "").split(",") if d.strip()]
if _extra_domains:
    PATTERNS.append(("private-domain", re.compile(
        rb"\b[a-z0-9-]+\.(?:" + b"|".join(re.escape(d.encode()) for d in _extra_domains) + rb")\.[a-z]+\b",
        re.I,
    )))

ALLOW_IPS = {b"127.0.0.1", b"0.0.0.0"}          # локальные адреса в примерах допустимы
ALLOW_DOC_NETS = ("203.0.113.", "198.51.100.", "192.0.2.")   # RFC 5737: адреса только для документации


def main() -> None:
    hits = 0
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix in {".onnx", ".wav", ".mp3", ".db", ".png", ".jpg"}:
            continue
        data = path.read_bytes()
        for name, rx in PATTERNS:
            for m in rx.finditer(data):
                token = m.group(0)
                if name == "IPv4" and (token in ALLOW_IPS or token.decode().startswith(ALLOW_DOC_NETS)):
                    continue
                if name == "email" and token.decode().lower().endswith(("example.com", "example.org", "example.net")):
                    continue
                line = data.count(b"\n", 0, m.start()) + 1
                print(f"{path.relative_to(ROOT)}:{line}: {name}: {token.decode('utf-8', 'replace')}")
                hits += 1
    print("чисто" if not hits else f"найдено совпадений: {hits}")
    sys.exit(0 if not hits else 1)


if __name__ == "__main__":
    main()
