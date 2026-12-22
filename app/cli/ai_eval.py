"""Evaluate Gemini models / settings on real sample calls before go-live.

    python -m app.cli.ai_eval --dir ./samples --configs call_analysis,call_analysis_deep \
        [--configs-extra "gemini-3.6-flash:0.1:2048"] [--language hinglish] [--out eval.csv]

``--configs`` takes purposes from ``ai_model_config`` (as currently set by the
super admin) and/or ad-hoc specs ``model:temperature:thinking_budget``.
Every audio file in ``--dir`` runs through every config; the CSV has one row
per (file, config): transcript quality notes (confidence, unclear segments),
summary, objections, next step, tokens, cost (INR), latency and errors.
Needs a real GEMINI_API_KEY (paid tier). Nothing is written to the database.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from typing import Any

from app.config import get_settings
from app.logging_config import configure_logging

AUDIO_EXT = {".m4a", ".mp3", ".aac", ".amr", ".wav", ".3gp", ".ogg", ".opus", ".mp4", ".flac", ".awb"}
DEFAULT_PRICES = {"input_price": 0.30, "audio_price": 1.00, "output_price": 2.50}


async def resolve_configs(specs: list[str]) -> list[dict[str, Any]]:
    from app.services.ai_config import get_config
    out = []
    for spec in specs:
        if ":" in spec:
            model, temp, think = (spec.split(":") + ["0.2", ""])[:3]
            out.append({"purpose": f"adhoc:{model}", "model": model, "temperature": float(temp or 0.2),
                        "max_tokens": 16384, "thinking_budget": int(think) if think else None, "enabled": True,
                        **DEFAULT_PRICES})
        else:
            cfg = await get_config(spec)
            if cfg is None:
                raise SystemExit(f"unknown purpose {spec}")
            out.append(cfg)
    return out


async def run(args: argparse.Namespace) -> int:
    if not get_settings().ai_enabled:
        print("GEMINI_API_KEY is not set; the eval needs a real paid-tier key", file=sys.stderr)
        return 2
    from app.integrations import gemini_client
    from app.services.ai_pipeline import CallAnalysis, build_prompt, parse_result
    from app.services.audio import prepare
    configs = await resolve_configs([c for c in args.configs.split(",") if c] +
                                    [c for c in (args.configs_extra or "").split(",") if c])
    names = await gemini_client.list_model_names()
    for cfg in configs:
        if cfg["model"] not in names:
            print(f"model {cfg['model']} not available for this key", file=sys.stderr)
            return 2
    files = sorted(os.path.join(args.dir, f) for f in os.listdir(args.dir)
                   if os.path.splitext(f)[1].lower() in AUDIO_EXT)
    if not files:
        print("no audio files found", file=sys.stderr)
        return 2
    rows = []
    for path in files:
        prepared = await prepare(path)
        try:
            for cfg in configs:
                instruction, prompt = build_prompt(direction=args.direction, channels=prepared.channels,
                                                   language=args.language, projects=args.projects.split(",")
                                                   if args.projects else [], duration=int(prepared.seconds))
                row: dict[str, Any] = {"file": os.path.basename(path), "config": cfg["purpose"],
                                       "model": cfg["model"], "audio_seconds": round(prepared.seconds, 1)}
                try:
                    res = await gemini_client.generate_json(cfg, instruction=instruction, prompt=prompt,
                                                            schema=CallAnalysis, audio_path=prepared.path,
                                                            audio_mime=prepared.mime)
                    a = parse_result(res.text)
                    row.update({
                        "transcript_quality_notes": f"confidence={a.confidence:.2f}; low={a.low_confidence}; "
                                                    f"unclear={len(a.unclear_segments)}; turns={len(a.transcript)}",
                        "summary": a.summary, "objections": json.dumps(a.objections, ensure_ascii=False),
                        "next_step": a.next_step, "script_score": a.script_score, "hot_lead": a.hot_lead,
                        "tokens_in": res.tokens_in, "audio_tokens": res.audio_tokens, "tokens_out": res.tokens_out,
                        "thinking_tokens": res.thinking_tokens, "cost_inr": res.cost_inr(),
                        "latency_ms": res.latency_ms, "transcript": json.dumps(
                            [t.model_dump() for t in a.transcript], ensure_ascii=False) if args.with_transcript else "",
                        "error": ""})
                except Exception as exc:  # noqa: BLE001
                    row["error"] = f"{type(exc).__name__}: {exc}"[:300]
                rows.append(row)
                print(f"{row['file']} [{row['config']}] {'ok' if not row['error'] else row['error']}")
        finally:
            prepared.cleanup()
    cols = ["file", "config", "model", "audio_seconds", "transcript_quality_notes", "summary", "objections",
            "next_step", "script_score", "hot_lead", "tokens_in", "audio_tokens", "tokens_out", "thinking_tokens",
            "cost_inr", "latency_ms", "error", "transcript"]
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    print(f"wrote {len(rows)} rows to {args.out}")
    return 0


def main(argv: list[str]) -> int:
    configure_logging("WARNING")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--configs", default="call_analysis,call_analysis_deep")
    ap.add_argument("--configs-extra", default="")
    ap.add_argument("--language", default="hinglish", choices=["hi", "hinglish", "en"])
    ap.add_argument("--direction", default="outgoing", choices=["outgoing", "incoming"])
    ap.add_argument("--projects", default="")
    ap.add_argument("--out", default="ai_eval.csv")
    ap.add_argument("--with-transcript", action="store_true")
    return asyncio.run(run(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
