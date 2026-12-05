"""CLI for a fixed benchmark. Live work requires explicit operator approval."""

import argparse
import asyncio
import json
from pathlib import Path
from ledgerpilot.config import PROJECT_BOOK, Settings
from ledgerpilot.integrations.keyring import application_settings
from .billing import reconcile_costs
from .engine import create, stop, work
from .protocol import MODELS
from .results import csv_export, export, history


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=["start", "resume", "stop", "export", "list", "reconcile"]
    )
    parser.add_argument(
        "--phase", choices=["offline", "pilot", "live"], default="offline"
    )
    parser.add_argument("--id")
    parser.add_argument("--cap", default="0")
    parser.add_argument("--approved", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--strategies", nargs="+", choices=list(MODELS))
    args = parser.parse_args()
    path = Path("var/lp07/offline.db") if args.phase == "offline" else PROJECT_BOOK
    settings = (
        Settings(_env_file=None) if args.phase == "offline" else application_settings()
    )
    ident = args.id
    if args.command == "list":
        print(json.dumps(history(path)))
        return
    if args.command == "reconcile":
        from ledgerpilot.integrations.economics import Router

        print(asyncio.run(reconcile_costs(path, Router(settings))))
        return
    if args.command == "start":
        strategies = args.strategies or (
            ["Rules Only"]
            if args.phase == "offline"
            else ["Economy", "Balanced", "Premium"]
            if args.phase == "pilot"
            else list(MODELS)
        )
        ident = create(
            path,
            strategies,
            phase=args.phase,
            cap=args.cap,
            repeats=args.repeat,
            approved=args.approved,
        )
        print(ident, flush=True)
    if not ident:
        parser.error("--id required")
    if args.command in ("start", "resume"):
        asyncio.run(
            work(
                path,
                ident,
                settings,
                approved=args.approved,
                resume=args.command == "resume",
            )
        )
    if args.command == "stop":
        stop(path, ident)
        return
    report = export(path, ident)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        for suffix, body in [
            ("json", json.dumps(report, indent=2, ensure_ascii=False)),
            ("csv", csv_export(report)),
        ]:
            (args.out / (args.phase + "." + suffix)).write_text(body + "\n")
    print(json.dumps({s: m["states"] for s, m in report["metrics"].items()}))


if __name__ == "__main__":
    main()
