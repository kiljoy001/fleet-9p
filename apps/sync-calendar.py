#!/usr/bin/env python3
"""Render Radicale into apps/calendar/data using radicale-9p."""
import argparse
import datetime as dt
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from radicale_9p import CalendarSource, load_config

HERE = Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.environ.get("RADICALE_CONFIG"))
    ap.add_argument("--user", default=os.environ.get("WADA_USER", "scott"))
    ap.add_argument("--tz", default=os.environ.get("WADA_TZ", "UTC"))
    ap.add_argument("--past-days", type=int, default=365)
    ap.add_argument("--future-days", type=int, default=365)
    args = ap.parse_args()
    if not args.config:
        ap.error("set RADICALE_CONFIG or --config")
    source = CalendarSource(load_config(args.config), args.user,
                            ZoneInfo(args.tz), args.past_days, args.future_days)
    out = HERE / "calendar" / "data"
    total, days = source.snapshot(out, args.user)
    print(f"calendar: {total} events across {days} days -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
