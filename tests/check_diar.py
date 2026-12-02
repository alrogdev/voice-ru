"""Проверка диаризации по известной истине.

    python tests/check_diar.py --url http://host:8081 --key KEY --wav corpus/dialogue.wav --gt corpus/gt.json

Считает: purity (доля времени реплики, отданная доминирующему кластеру), coverage
(доля реплики, вообще размеченная), разбиения (один человек -> несколько кластеров)
и склейки (один кластер -> несколько человек). Плюс RTF.

С ключом --sweep перебирает пороги (когда число спикеров не задаём) и печатает сетку.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def post(url: str, key: str, wav: Path, speakers: int | None, threshold: float | None) -> dict:
    cmd = ["curl", "-s", "-X", "POST", f"{url}/v1/audio/transcriptions",
           "-H", f"Authorization: Bearer {key}", "-F", f"file=@{wav}", "-F", "response_format=verbose_json"]
    if speakers:
        cmd += ["-F", f"speakers={speakers}"]
    if threshold is not None:
        cmd += ["-F", f"threshold={threshold}"]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        sys.exit(f"не JSON: {out[:300]}")


def overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def evaluate(turns: list[dict], gt: list[dict]) -> dict:
    rows = []
    for g in gt:
        span = (g["start"], g["end"])
        votes: dict[str, float] = {}
        covered = 0.0
        for t in turns:
            o = overlap(span, (t["start"], t["end"]))
            if o > 0:
                votes[t["speaker"]] = votes.get(t["speaker"], 0.0) + o
                covered += o
        dom = max(votes, key=votes.get) if votes else None
        rows.append({"gt": g["speaker"], "cluster": dom,
                     "purity": round(votes[dom] / (g["end"] - g["start"]), 3) if dom else 0.0,
                     "coverage": round(min(covered, g["end"] - g["start"]) / (g["end"] - g["start"]), 3)})
    per_speaker: dict[str, set] = {}
    per_cluster: dict[str, set] = {}
    for r in rows:
        if r["cluster"]:
            per_speaker.setdefault(r["gt"], set()).add(r["cluster"])
            per_cluster.setdefault(r["cluster"], set()).add(r["gt"])
    return {
        "purity": round(sum(r["purity"] for r in rows) / len(rows), 3),
        "coverage": round(sum(r["coverage"] for r in rows) / len(rows), 3),
        "split": {k: sorted(v) for k, v in per_speaker.items() if len(v) > 1},
        "merged": {k: sorted(v) for k, v in per_cluster.items() if len(v) > 1},
        "clusters": len(per_cluster),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8081")
    ap.add_argument("--key", default="")
    ap.add_argument("--wav", required=True)
    ap.add_argument("--gt", required=True)
    ap.add_argument("--speakers", type=int)
    ap.add_argument("--threshold", type=float)
    ap.add_argument("--sweep", action="store_true")
    args = ap.parse_args()

    gt = json.loads(Path(args.gt).read_text(encoding="utf-8"))
    wav = Path(args.wav)

    if args.sweep:
        print(" thr  кластеров  purity  coverage  разбито  склеено")
        for i in range(15):
            thr = round(0.20 + 0.05 * i, 2)
            res = post(args.url, args.key, wav, None, thr)
            m = evaluate(res.get("segments") or [], gt)
            print(f" {thr:4.2f}  {m['clusters']:6d}   {m['purity']:6.3f}  {m['coverage']:8.3f}"
                  f"  {len(m['split']):7d}  {len(m['merged']):7d}")
        return

    res = post(args.url, args.key, wav, args.speakers, args.threshold)
    if "segments" not in res:
        sys.exit(f"неожиданный ответ: {list(res)}")
    m = evaluate(res["segments"], gt)
    print(json.dumps({
        "speakers_detected": res.get("speakers_detected"),
        "duration": res.get("duration"),
        "elapsed_s": (res.get("diarization") or {}).get("diar_elapsed_s"),
        **m,
    }, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
