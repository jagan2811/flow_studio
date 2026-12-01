"""python -m flow_automator            -> open the window
python -m flow_automator parse FILE   -> list the prompts found in FILE
python -m flow_automator run [--prompts FILE] [--out DIR] [--only line_001,line_002] [--retry-failed]
                                      -> run without the window (uses config.json for everything else)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys


def _console_logging():
    try:
        sys.stdout.reconfigure(errors="replace")    # Flow labels contain emoji
    except Exception:
        pass
    log = logging.getLogger("flowauto")
    log.setLevel(logging.INFO)
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    log.handlers[:] = [h]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="flow_automator")
    sub = ap.add_subparsers(dest="cmd")
    p_parse = sub.add_parser("parse")
    p_parse.add_argument("file")
    p_run = sub.add_parser("run")
    p_run.add_argument("--prompts")
    p_run.add_argument("--out")
    p_run.add_argument("--only", help="comma-separated ids, e.g. line_001,line_002")
    p_run.add_argument("--retry-failed", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd is None:
        from .gui import main as gui_main
        gui_main()
        return 0

    from .config import Config
    from .prompts import load_prompts
    cfg = Config.load()

    if args.cmd == "parse":
        items, warnings = load_prompts(args.file, cfg.id_prefix, cfg.id_pad)
        for p in items:
            print(f"{p.id:10} {p.kind:8} {p.section[:24]:24} {(p.prompt or p.note)[:80]}")
        for w in warnings:
            print("WARNING:", w)
        print(f"{len(items)} lines, {sum(p.kind == 'video' for p in items)} Flow clips")
        return 0

    _console_logging()
    from . import state as st
    from .pipeline import Pipeline
    if args.prompts:
        cfg.prompts_file = args.prompts
    if args.out:
        cfg.output_dir = args.out
    if not cfg.prompts_file:
        ap.error("no prompts file (use --prompts or set it in the app)")
    items, warnings = load_prompts(cfg.prompts_file, cfg.id_prefix, cfg.id_pad)
    for w in warnings:
        logging.getLogger("flowauto").warning(w)
    out = cfg.resolved_output_dir()
    store = st.StateStore(out / st.STATE_FILENAME)
    store.sync(items, out, cfg.prompts_file)
    only = [s.strip() for s in args.only.split(",")] if args.only else None
    if args.retry_failed:
        store.reset_failed(only)
    asyncio.run(Pipeline(cfg, items, store, only_ids=only).run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
