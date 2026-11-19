#!/usr/bin/env python3
"""Check the database and Python entry points inside an Athena container."""

import argparse
import math
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_database():
    import psycopg2

    path = os.environ.get("ATHENA_PLANS_FILE")
    if not path:
        raise SystemExit("ATHENA_PLANS_FILE is missing. Run this check in the Athena Compose client.")
    plans = Path(path)
    original_mtime = plans.stat().st_mtime_ns
    query = (ROOT / "workloads/JOB/1a.sql").read_text(encoding="utf-8")

    with psycopg2.connect(dbname="imdb", host="localhost") as connection, connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
        tables = cursor.fetchone()[0]
        cursor.execute("SELECT count(*) FROM public.title")
        titles = cursor.fetchone()[0]
        if (tables, titles) != (21, 2528312):
            raise SystemExit(f"Unexpected IMDb contents: {tables} tables, {titles} titles")
        cursor.execute("SHOW pg_hint_plan.enable_hint")
        if cursor.fetchone()[0] != "on":
            raise SystemExit("pg_hint_plan is disabled")
        cursor.execute("SET enable_join_order_plans = off")
        cursor.execute("SET geqo_threshold = 12")
        cursor.execute("EXPLAIN (FORMAT JSON) " + query)
        default_plan = cursor.fetchone()[0][0]
        cursor.execute("SET enable_join_order_plans = on")
        cursor.execute("SET geqo_threshold = 20")
        cursor.execute("EXPLAIN " + query)

    hints = [line for line in plans.read_text(encoding="utf-8").splitlines() if line.strip()]
    if plans.stat().st_mtime_ns == original_mtime or not hints:
        raise SystemExit("PostgreSQL did not update the shared candidate file")
    print(f"IMDb ready: {tables} tables, {titles:,} titles, and candidate plans are visible.", flush=True)
    return default_plan, hints


def check_entry_point(entry):
    subprocess.run([sys.executable, entry, "--help"], cwd=ROOT, stdout=subprocess.DEVNULL, check=True)


def check_router(default_plan, hints):
    import numpy as np

    from src.Athena.ridge_router import RidgeRouter, extract_features, normalize_hint

    hint = normalize_hint(hints[0])
    features = extract_features(default_plan, hint)
    router = RidgeRouter.fit([features], [0.75])
    restored = RidgeRouter.from_dict(router.to_dict())
    if not math.isclose(restored.predict_log_ratio(default_plan, hint), math.log(0.75)):
        raise SystemExit("Ridge router prediction failed")
    check_entry_point("scripts/run_ridge_router.py")
    print(f"NumPy {np.__version__} and the ridge router loaded successfully.")


def check_cuda():
    import torch

    if not torch.cuda.is_available():
        raise SystemExit("PyTorch cannot access CUDA in the training container")
    values = torch.ones((8, 8), device="cuda")
    if (values @ values)[0, 0].item() != 8:
        raise SystemExit("PyTorch CUDA calculation failed")
    for entry in ("src/Athena/train.py", "src/Athena/test.py"):
        check_entry_point(entry)
    print(f"PyTorch {torch.__version__}, CUDA {torch.version.cuda}, GPU {torch.cuda.get_device_name(0)}")
    print("Athena training and inference entry points loaded successfully.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("cpu", "gpu"))
    args = parser.parse_args()
    default_plan, hints = check_database()
    check_router(default_plan, hints)
    if args.mode == "gpu":
        check_cuda()


if __name__ == "__main__":
    main()
