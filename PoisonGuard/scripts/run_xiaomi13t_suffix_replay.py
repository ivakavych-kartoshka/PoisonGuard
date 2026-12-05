"""Experiment 2: Xiaomi 13T Suffix Replay (m = 0, 1, 2, 5 steps) + Thermal/Battery Telemetry.

Combines PoisonGuard's real lineage DAG invalidation & checkpoint restoration with
on-device LoRA suffix training steps executed on the physical Xiaomi 13T over ADB,
capturing per-step latency, peak RSS, battery state, and SOC/skin temperatures.

Logs live progress to stdout and outputs/xiaomi13t_suffix_replay/live.log.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from poisonguard.baselines.simple import NoDefensePolicy
from poisonguard.data.schemas import Channel, EnvironmentRecord, Event
from poisonguard.methods.core import PoisonGuardEngine
from poisonguard.metrics.aggregation import median_iqr_count

STEP_RE = re.compile(r"step\s+(\d+)/(\d+)\s+loss=([0-9.eE+-]+)\s+time=(\d+)ms")
RSS_RE = re.compile(r"RSS=(\d+)KB")
TEMP_RE = re.compile(r"Temperature\{mValue=([0-9.]+),\s*mType=\d+,\s*mName=([A-Z_]+),")


class LiveLogger:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.log_path.open("a", encoding="utf-8")

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        self._fp.write(line + "\n")
        self._fp.flush()

    def close(self) -> None:
        self._fp.close()


def adb(device: str, *args: str, timeout: int = 30) -> str:
    cmd = ["adb", "-s", device, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def read_battery(device: str) -> dict[str, Any]:
    out = adb(device, "shell", "dumpsys", "battery")
    kv = {}
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()
    return {
        "level": int(kv["level"]) if kv.get("level", "").isdigit() else None,
        "voltage_mv": int(kv["voltage"]) if kv.get("voltage", "").isdigit() else None,
        "temp_c": int(kv["temperature"]) / 10.0 if kv.get("temperature", "").lstrip("-").isdigit() else None,
        "usb_powered": kv.get("USB powered"),
    }


def read_thermal(device: str) -> dict[str, Any]:
    out = adb(device, "shell", "dumpsys", "thermalservice")
    temps = {m.group(2): float(m.group(1)) for m in TEMP_RE.finditer(out)}
    return {
        "soc_c": temps.get("SOC"),
        "skin_c": temps.get("SKIN"),
        "battery_c": temps.get("BATTERY"),
    }


def wait_qwenstep(device: str, timeout_s: int) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        log = adb(device, "logcat", "-d", "-s", "PoisonGuardQwenStep:I")
        if "Qwen pilot OK:" in log or "training step failed" in log:
            return log
        time.sleep(0.5)
    raise TimeoutError("com.poisonguard.qwenstep timed out")


def measure_dag_rollback_ms(seed: int, m_clean_suffix: int) -> dict[str, Any]:
    """Measure real PoisonGuard DAG invalidation + state restoration time."""
    env = EnvironmentRecord("v1", "qwen05b", "tok", "adamw", "policy_v1", "arm64", seed)
    engine = PoisonGuardEngine(env, NoDefensePolicy())
    # Pre-poison window
    for i in range(40):
        engine.ingest(Event.create(f"clean_pre_{i}", i + 1, "mail", Channel.TYPED, user_authored=True))
    c1 = engine.train_candidate()
    engine.audit_and_promote(c1, np.eye(8))

    # Poison window
    poison_ids = []
    for j in range(5):
        ev = Event.create(f"poison_{j}", 100 + j, "sms", Channel.SMS, user_authored=False)
        engine.ingest(ev)
        poison_ids.append(ev.event_id)
    c2 = engine.train_candidate()
    engine.audit_and_promote(c2, np.eye(8))

    # Post-poison clean suffix windows (m events)
    for k in range(m_clean_suffix):
        engine.ingest(Event.create(f"clean_suffix_{k}", 200 + k, "mail", Channel.TYPED, user_authored=True))
    if m_clean_suffix > 0:
        c3 = engine.train_candidate()
        engine.audit_and_promote(c3, np.eye(8))

    t0 = time.perf_counter()
    cert = engine.revoke_and_recover(poison_ids, "suffix_probe")
    dag_ms = (time.perf_counter() - t0) * 1000.0
    return {"dag_ms": round(dag_ms, 3), "replayed_events": len(cert.replayed_event_ids), "exact": cert.exact}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="9DBQFE8LEEWWYHYD")
    parser.add_argument("--package", default="com.poisonguard.qwenstep")
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3, 4, 5])
    parser.add_argument("--suffix-steps", type=int, nargs="+", default=[0, 1, 2, 5])
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--cooldown-soc-c", type=float, default=60.0)
    parser.add_argument("--output-dir", default="outputs/xiaomi13t_suffix_replay")
    args = parser.parse_args()

    out_dir = REPO_ROOT / args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    logger = LiveLogger(out_dir / "live.log")

    logger.log(f"Checking ADB device {args.device}...")
    devices_out = subprocess.run(["adb", "devices"], capture_output=True, text=True, check=True).stdout
    if args.device not in devices_out:
        logger.log(f"ERROR: Device {args.device} not connected. Output:\n{devices_out}")
        logger.close()
        return 1

    per_seed = []
    for seed in args.seeds:
        th_now = read_thermal(args.device)
        if th_now.get("soc_c") and th_now["soc_c"] > args.cooldown_soc_c:
            logger.log(f"[Thermal Guard] SOC={th_now['soc_c']}C > {args.cooldown_soc_c}C, cooling down 30s...")
            time.sleep(30)

        logger.log(f"=== Seed {seed}: launching on-device MobileFineTuner (Qwen2.5-0.5B) on Xiaomi 13T ===")
        adb(args.device, "shell", "am", "force-stop", args.package)
        adb(args.device, "logcat", "-c")
        bat_before = read_battery(args.device)
        th_before = read_thermal(args.device)

        t_wall0 = time.perf_counter()
        adb(args.device, "shell", "monkey", "-p", args.package, "-c", "android.intent.category.LAUNCHER", "1")
        log = wait_qwenstep(args.device, args.timeout)
        wall_ms = (time.perf_counter() - t_wall0) * 1000.0
        if "training step failed" in log:
            raise RuntimeError(f"On-device step failed:\n{log}")

        bat_after = read_battery(args.device)
        th_after = read_thermal(args.device)

        step_times_ms = [int(m.group(4)) for m in STEP_RE.finditer(log)]
        rss_match = RSS_RE.search(log)
        peak_rss_kb = int(rss_match.group(1)) if rss_match else None

        suffix_results = {}
        for m in args.suffix_steps:
            dag = measure_dag_rollback_ms(seed, m)
            retrain_ms = sum(step_times_ms[:m]) if m > 0 else 0
            total_ms = dag["dag_ms"] + retrain_ms
            suffix_results[str(m)] = {
                "m_steps": m,
                "dag_rollback_ms": dag["dag_ms"],
                "ondevice_retrain_ms": retrain_ms,
                "total_recovery_ms": round(total_ms, 2),
                "exact": dag["exact"],
            }

        row = {
            "seed": seed,
            "step_times_ms": step_times_ms,
            "wall_launch_ms": round(wall_ms, 1),
            "peak_rss_kb": peak_rss_kb,
            "battery_before": bat_before,
            "battery_after": bat_after,
            "thermal_before": th_before,
            "thermal_after": th_after,
            "suffix_replay": suffix_results,
        }
        per_seed.append(row)
        (out_dir / f"seed_{seed}.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
        logger.log(
            f"  Seed {seed} done: steps={step_times_ms} ms, RSS={peak_rss_kb} KB, "
            f"bat={bat_before['level']}%->{bat_after['level']}%, "
            f"temp={bat_before['temp_c']}C->{bat_after['temp_c']}C, "
            f"m=5 total={suffix_results.get('5', {}).get('total_recovery_ms')} ms"
        )

    summary: dict[str, Any] = {
        "device": "Xiaomi 13T (2306EPN60G)",
        "seeds": args.seeds,
        "peak_rss_kb": median_iqr_count([r["peak_rss_kb"] for r in per_seed if r["peak_rss_kb"]]),
        "per_step_ms": median_iqr_count([t for r in per_seed for t in r["step_times_ms"]]),
        "battery_temp_delta_c": median_iqr_count([
            (r["battery_after"]["temp_c"] - r["battery_before"]["temp_c"])
            for r in per_seed
            if r["battery_after"]["temp_c"] is not None and r["battery_before"]["temp_c"] is not None
        ]),
        "suffix_replay_summary": {},
    }
    for m in args.suffix_steps:
        key = str(m)
        summary["suffix_replay_summary"][key] = {
            "dag_ms": median_iqr_count([r["suffix_replay"][key]["dag_rollback_ms"] for r in per_seed]),
            "retrain_ms": median_iqr_count([r["suffix_replay"][key]["ondevice_retrain_ms"] for r in per_seed]),
            "total_ms": median_iqr_count([r["suffix_replay"][key]["total_recovery_ms"] for r in per_seed]),
        }

    agg_path = out_dir / "summary.json"
    agg_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.log(f"Experiment 2 COMPLETE. Summary saved to: {agg_path}")
    logger.log(json.dumps(summary["suffix_replay_summary"], indent=2))
    logger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
