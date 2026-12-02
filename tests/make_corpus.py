"""Собрать тестовый корпус: 4 русских голоса piper, реплики по кругу + паузы.

Нужны: piper (pip install piper-tts), голоса ru_RU-{irina,denis,dmitri,ruslan}-medium
(https://huggingface.co/rhasspy/piper-voices), ffmpeg.

    python tests/make_corpus.py --out ./corpus --voices ./voices --rounds 2

Результат: corpus/dialogue.wav (16 кГц моно) и corpus/gt.json с истинными границами
реплик — по нему tests/check_diar.py считает purity/coverage.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

TURNS = [
    ("irina", "Коллеги, начнём с итогов недели. Мы закрыли три задачи по интеграции и одну по документации."),
    ("denis", "По инфраструктуре всё стабильно. Я обновил резервное копирование, проверка восстановления прошла успешно."),
    ("dmitri", "Клиенты жалуются на задержки в отчётах. Нужно посмотреть, где узкое место в запросах к базе."),
    ("ruslan", "Предлагаю вынести тяжёлые отчёты в отдельную очередь, чтобы они не мешали интерактивным запросам."),
]
PAUSE_S = 0.7
SR = 16000


def run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        sys.exit(f"{cmd[0]} упал: {proc.stderr.strip()[:300]}")


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout
    return float(out.strip())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="./corpus")
    ap.add_argument("--voices", default="./voices", help="каталог с <voice>.onnx и <voice>.onnx.json")
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    voices = Path(args.voices)

    parts, gt, t = [], [], 0.0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for r in range(args.rounds):
            for voice, text in TURNS:
                model = voices / f"{voice}.onnx"
                if not model.exists():
                    sys.exit(f"нет голоса {model}")
                txt = tmp / f"{voice}_{r}.txt"
                txt.write_text(text, encoding="utf-8")
                raw = tmp / f"{voice}_{r}.wav"
                run([sys.executable, "-m", "piper", "-m", str(model), "-c", f"{model}.json",
                     "-i", str(txt), "-f", str(raw)])
                res = tmp / f"{voice}_{r}_16k.wav"
                run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-ar", str(SR), "-ac", "1", str(res)])
                d = duration(res)
                gt.append({"start": round(t, 3), "end": round(t + d, 3), "speaker": voice})
                parts.append(res)
                t += d + PAUSE_S

        silence = tmp / "sil.wav"
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             f"anullsrc=r={SR}:cl=mono", "-t", str(PAUSE_S), str(silence)])
        listing = tmp / "list.txt"
        lines = []
        for p in parts:
            lines.append(f"file {p}")
            lines.append(f"file {silence}")
        listing.write_text("\n".join(lines), encoding="utf-8")
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
             "-ar", str(SR), "-ac", "1", str(out / "dialogue.wav")])

    (out / "gt.json").write_text(json.dumps(gt, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"готово: {out/'dialogue.wav'} ({duration(out/'dialogue.wav'):.1f} с), {len(gt)} реплик")


if __name__ == "__main__":
    main()
