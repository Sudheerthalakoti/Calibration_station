#!/usr/bin/env python3
"""
ao_test.py — Minimal tester for Tinkerforge Industrial Analog Out 2.0 (4–20 mA)

Examples:
  python ao_test.py --uid 29Tu --fixed 12.0
  python ao_test.py --uid 29Tu --ramp 4 20 --step 2 --dwell 0.7
  python ao_test.py --uid 29Tu --pulse 6 18 --period 1.5 --cycles 8
"""

import time
import argparse
import sys

try:
    from tinkerforge.ip_connection import IPConnection
    from tinkerforge.bricklet_industrial_analog_out_v2 import BrickletIndustrialAnalogOutV2 as AOut
except Exception as e:
    print("Failed to import Tinkerforge libraries. Install with:\n  pip install tinkerforge")
    raise

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 4223

MIN_MA = 4.0
MAX_MA = 20.0

def clamp_ma(ma: float) -> float:
    return max(MIN_MA, min(MAX_MA, float(ma)))

def set_and_read(aout: "AOut", ma: float) -> float:
    ma = clamp_ma(ma)
    aout.set_current(int(round(ma * 1000.0)))   # API expects µA
    time.sleep(0.10)                            # small settle
    rb = aout.get_current() / 1000.0            # µA → mA
    return rb

def main():
    p = argparse.ArgumentParser(description="Industrial Analog Out 2.0 current test")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--uid", required=True, help="UID of Industrial Analog Out 2.0 (e.g. 29Tu)")

    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--fixed", type=float, help="Send a single current in mA and hold")
    g.add_argument("--ramp", nargs=2, type=float, metavar=("START_mA","END_mA"),
                   help="Ramp from START to END")
    g.add_argument("--pulse", nargs=2, type=float, metavar=("LOW_mA","HIGH_mA"),
                   help="Pulse between LOW and HIGH")

    p.add_argument("--step", type=float, default=1.0, help="Ramp step in mA (for --ramp)")
    p.add_argument("--dwell", type=float, default=0.5, help="Dwell seconds per step (ramp)")
    p.add_argument("--period", type=float, default=1.0, help="Pulse period seconds (for --pulse)")
    p.add_argument("--cycles", type=int, default=10, help="Pulse cycles (for --pulse)")

    args = p.parse_args()

    ipcon = IPConnection()
    try:
        print(f"Connecting to {args.host}:{args.port} …")
        ipcon.connect(args.host, args.port)
        aout = AOut(args.uid, ipcon)

        # Enable and go to a known safe baseline (4 mA)
        aout.set_enabled(True)
        _ = set_and_read(aout, MIN_MA)
        print(f"AO enabled. Baseline set to {MIN_MA:.2f} mA.")

        if args.fixed is not None:
            target = clamp_ma(args.fixed)
            rb = set_and_read(aout, target)
            print(f"Commanded: {target:.2f} mA  |  Readback: {rb:.2f} mA")
            print("Holding. Press Ctrl+C to exit.")
            while True:
                time.sleep(1.0)

        elif args.ramp is not None:
            start, end = (clamp_ma(v) for v in args.ramp)
            step = abs(args.step) if start <= end else -abs(args.step)
            if step == 0:
                step = 1.0 if start <= end else -1.0

            ma = start
            print(f"Ramping {start:.2f} → {end:.2f} mA  (step {step:.2f} mA, dwell {args.dwell:.2f} s)")
            while (step > 0 and ma <= end + 1e-6) or (step < 0 and ma >= end - 1e-6):
                rb = set_and_read(aout, ma)
                print(f"Commanded: {ma:5.2f} mA  |  Readback: {rb:5.2f} mA")
                time.sleep(max(0.05, args.dwell))
                ma += step

        elif args.pulse is not None:
            low, high = (clamp_ma(v) for v in args.pulse)
            print(f"Pulsing {low:.2f} ↔ {high:.2f} mA  (period {args.period:.2f} s, cycles {args.cycles})")
            for i in range(args.cycles):
                rb = set_and_read(aout, high)
                print(f"[{i+1}/{args.cycles}] HIGH  → Commanded {high:.2f} mA | Readback {rb:.2f} mA")
                time.sleep(max(0.05, args.period/2))
                rb = set_and_read(aout, low)
                print (f"[{i+1}/{args.cycles}]  LOW  → Commanded {low:.2f} mA | Readback {rb:.2f} mA")
                time.sleep(max(0.05, args.period/2))

        else:
            # argparse ensures one mode is provided, so we shouldn't land here
            pass

    except KeyboardInterrupt:
        pass
    finally:
        try:
            # Fail-safe back to 4 mA
            aout.set_current(int(MIN_MA * 1000))
            print(f"\nAO returned to {MIN_MA:.2f} mA.")
        except Exception:
            pass
        try:
            ipcon.disconnect()
        except Exception:
            pass

if __name__ == "__main__":
    sys.exit(main())
