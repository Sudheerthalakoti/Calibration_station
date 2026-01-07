# Pressure_sensor.py
# Standalone tester for KELLER PAA-21Y (0–16 bar abs, 0–10 V)
# via Tinkerforge Industrial Dual Analog In Bricklet 2.0.
#
# Prints Voltage, Absolute Pressure, and Gauge Pressure to the console.
# Optional ambient (one-point) calibration trims small offsets so room air ~ 1.013 bar(abs).
#
# Usage (default UID is used if you don't pass --uid):
# python Pressure_sensor.py
# Or override:
#   python Pressure_sensor.py --uid ABC     (replace ABC with your Bricklet UID)
#
# Install deps:
#   pip install tinkerforge

import time
import math
import argparse
import statistics
from datetime import datetime

from tinkerforge.ip_connection import IPConnection
from tinkerforge.bricklet_industrial_dual_analog_in_v2 import BrickletIndustrialDualAnalogInV2

# -------- Option C: Hardcoded default UID (change this!) --------
DEFAULT_UID = "28rg"   # <-- replace with your Bricklet UID (e.g., "ZyX")

# --- Sensor mapping (ABSOLUTE) ---
V_ZERO        = 0.000   # volts at 0 bar(abs)
V_FULL_SCALE  = 10.000  # volts at full-scale pressure
P_FULL_SCALE  = 16.000  # bar(abs) at full-scale
SLOPE         = P_FULL_SCALE / V_FULL_SCALE  # 1.6 bar per volt

def make_rate_enum(idai, sps):
    table = {
        976: idai.SAMPLE_RATE_976_SPS,
        488: idai.SAMPLE_RATE_488_SPS,
        244: idai.SAMPLE_RATE_244_SPS,
        122: idai.SAMPLE_RATE_122_SPS,
         61: idai.SAMPLE_RATE_61_SPS,
          4: idai.SAMPLE_RATE_4_SPS,
          2: idai.SAMPLE_RATE_2_SPS,
          1: idai.SAMPLE_RATE_1_SPS
    }
    if sps not in table:
        raise ValueError(f"Unsupported SPS {sps}. Choose from {sorted(table)}")
    return table[sps]

def clamp(val, lo, hi):
    return max(lo, min(hi, val))

def main():
    ap = argparse.ArgumentParser(description="Test Keller PAA-21Y (0–16 bar abs, 0–10 V) via Tinkerforge Dual Analog In 2.0")
    ap.add_argument("--host", default="localhost", help="Brick Daemon host (default: localhost)")
    ap.add_argument("--port", type=int, default=4223, help="Brick Daemon port (default: 4223)")
    # Not required; default comes from DEFAULT_UID (Option C)
    ap.add_argument("--uid", default=DEFAULT_UID, help=f"Bricklet UID (default: {DEFAULT_UID})")
    ap.add_argument("--channel", type=int, default=0, choices=[0, 1], help="Bricklet channel 0 or 1 (default: 0)")
    ap.add_argument("--sps", type=int, default=244, choices=[976, 488, 244, 122, 61, 4, 2, 1], help="ADC sample rate SPS (default: 244)")
    ap.add_argument("--period", type=float, default=0.10, help="Print period in seconds (default: 0.10 = 10 Hz)")
    ap.add_argument("--ambient", type=float, default=1.013, help="Assumed ambient pressure for gauge [bar] (default: 1.013)")
    ap.add_argument("--calibrate", action="store_true", help="Do one-point ambient calibration at start")
    ap.add_argument("--cal-samples", type=int, default=200, help="Samples for ambient calibration (default: 200)")
    ap.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = run until Ctrl+C)")
    args = ap.parse_args()

    if not args.uid or args.uid == "YOUR_UID_HERE":
        print("[WARN] No real UID provided. Set DEFAULT_UID in the script or pass --uid YOUR_UID.")
        # You can return here if you want to force setting UID:
        # ap.error("No UID provided. Edit DEFAULT_UID or pass --uid.")
        # For convenience, we'll continue; connection will fail if UID is incorrect.

    # Connect
    ipcon = IPConnection()
    idai = BrickletIndustrialDualAnalogInV2(args.uid, ipcon)
    ipcon.connect(args.host, args.port)

    # Configure sample rate (lower SPS => lower noise)
    idai.set_sample_rate(make_rate_enum(idai, args.sps))

    # Intercept for absolute pressure (p_abs = SLOPE * v + b)
    b_intercept = 0.0

    # Optional one-point ambient calibration
    if args.calibrate:
        vals = []
        time.sleep(0.2)  # brief stabilization
        for _ in range(max(1, args.cal_samples)):
            mv = idai.get_voltage(args.channel)   # mV (int)
            vals.append(mv / 1000.0)
            time.sleep(0.001)
        v_atm = statistics.mean(vals)
        b_intercept = args.ambient - SLOPE * v_atm
        print(f"[CAL] Ambient calibration: v_atm={v_atm:.4f} V -> b_intercept={b_intercept:+.4f} bar "
              f"(ambient={args.ambient:.3f} bar)")
    else:
        print("[CAL] Ambient calibration disabled.")

    print(f"[INFO] UID={args.uid} CH={args.channel} SPS={args.sps} "
          f"| map: p_abs = {SLOPE:.4f}*V + {b_intercept:+.4f}  (0..{P_FULL_SCALE} bar over 0..{V_FULL_SCALE} V)")
    print(f"[INFO] Showing ABS and GAUGE (ambient={args.ambient:.3f} bar). Press Ctrl+C to stop.\n")

    start = time.perf_counter()
    next_print = 0.0
    try:
        while True:
            mv = idai.get_voltage(args.channel)  # mV (int)
            v  = mv / 1000.0                     # V
            p_abs = clamp(SLOPE * v + b_intercept, 0.0, P_FULL_SCALE)
            p_gauge = max(0.0, p_abs - args.ambient)

            now = time.perf_counter() - start
            if now >= next_print:
                ts = datetime.now().isoformat(timespec="milliseconds")
                print(f"{ts}  V={v:6.3f} V  p_abs={p_abs:6.3f} bar  p_gauge={p_gauge:6.3f} bar")
                next_print = now + args.period

            if args.duration > 0 and now >= args.duration:
                break

            time.sleep(0.002)  # small sleep to avoid busy loop
    except KeyboardInterrupt:
        pass
    finally:
        ipcon.disconnect()
        print("\n[END] Disconnected.")

if __name__ == "__main__":
    main()
