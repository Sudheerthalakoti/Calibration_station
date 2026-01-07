#!/usr/bin/env python3
# pid_logger.py — Headless PID pressure control with CSV logging
# Actuator: Tinkerforge Industrial Analog Out 2.0 (4–20 mA)
# PV:       Tinkerforge Industrial Dual Analog In 2.0 (Keller 0–10 V → bar)
# Optional: Alicat RS-232 monitor (P,T, flow); Bronkhorst MFC via PROPAR (flow,%FS)
#
# Usage examples:
#   python pid_logger.py --sp 2.5 --kp 120 --ti 2.0 --sample-ms 50
#   python pid_logger.py --sp 1.2 --kp 200 --ti 3.0 --duration 300
#
# Ctrl+C to stop (AO is driven to 4.00 mA safely on exit).

import sys, time, csv, math, argparse, json
from pathlib import Path
from typing import Optional

# ---------------- USER CONFIG ----------------
TF_HOST = "localhost"
TF_PORT = 4223

UID_ANALOG_OUT = "29Tu"   # Industrial Analog Out 2.0  (AO to TEIP11)
UID_ANALOG_IN  = "28di"   # Industrial Dual Analog In 2.0 (pressure)

PRESSURE_MODE = "voltage"  # 'voltage' for Keller 0–10 V, else 'current'
PRESSURE_CHANNEL = 0       # 0 or 1

# Keller 0–10V → 0–16 bar mapping (adjust to your sensor)
V_ZERO        = 0.000  # V at 0 bar
V_FULL_SCALE  = 10.000 # V at full-scale
P_FULL_SCALE  = 16.000 # bar at full-scale

# Alicat serial (optional)
ALICAT_PORT  = "COM5"
ALICAT_ADDR  = "J"          # Often "A"
ALICAT_FIELD = "mass"       # 'mass' or 'vol'

# Bronkhorst MFC via PROPAR (optional)
MFC_PORT     = "COM8"
MFC_ADDRESS  = 4

# AO clamp
AO_MIN_MA = 4.0
AO_MAX_MA = 20.0

# Smoothing on PV (first-order LPF)
PV_TAU_S = 0.30
# ---------------------------------------------

# --------- SAFE IMPORTS ----------
try:
    from tinkerforge.ip_connection import IPConnection
    from tinkerforge.bricklet_industrial_analog_out_v2 import BrickletIndustrialAnalogOutV2 as AOv2
    from tinkerforge.bricklet_industrial_dual_analog_in_v2 import BrickletIndustrialDualAnalogInV2 as AINv2
except Exception:
    IPConnection = None
    AOv2 = None
    AINv2 = None

try:
    import serial
except Exception:
    serial = None

try:
    import propar
except Exception:
    propar = None
# ---------------------------------

def now_iso():
    return time.strftime("%Y-%m-%d %H:%M:%S")

def volts_to_bar(v: float) -> float:
    if V_FULL_SCALE == V_ZERO:
        return 0.0
    p = (v - V_ZERO) * (P_FULL_SCALE / (V_FULL_SCALE - V_ZERO))
    return max(0.0, min(P_FULL_SCALE, p))

# ---------------- Alicat reader ----------------
class AlicatReader:
    def __init__(self, port: str, addr: str, field: str):
        self.port = port
        self.addr = addr
        self.field = field if field in ("mass","vol") else "mass"
        self.ser = None
        self.unit = ""  # SLPM/SCCM/NLPM/LPM (best-effort)

    def start(self):
        if serial is None:
            return False
        try:
            self.ser = serial.Serial(self.port, 19200, bytesize=8, parity=serial.PARITY_NONE,
                                     stopbits=1, timeout=0.4)
            self.ser.setDTR(True); self.ser.setRTS(True)
            # best-effort unit sniff
            try:
                self._writeln(f"{self.addr}??M*\r")
                time.sleep(0.05)
                line = self._readline()
                # parse units token if present
                for tok in ("SCCM","SLPM","NLPM","LPM"):
                    if tok in line.upper():
                        self.unit = tok
                        break
            except Exception:
                pass
            return True
        except Exception as e:
            print(f"[Alicat] open error: {e}")
            return False

    def stop(self):
        try:
            if self.ser: self.ser.close()
        except Exception:
            pass

    def _writeln(self, s: str):
        self.ser.write(s.encode("ascii")); self.ser.flush()

    def _readline(self) -> str:
        raw = self.ser.readline()
        return raw.decode("ascii", errors="ignore").strip()

    def read(self):
        """Return dict: {P, T, flow, unit} (floats) or None on failure."""
        if not self.ser:
            return None
        try:
            self.ser.reset_input_buffer(); self.ser.reset_output_buffer()
            self._writeln(self.addr + "\r")
            line = self._readline()
            toks = line.split()
            if not toks or toks[0][0:1].upper() != self.addr.upper():
                return None
            P = T = None
            if len(toks) > 2:
                try:   P = float(toks[1])
                except: P = None
                try:   T = float(toks[2])
                except: T = None
            idx = 4 if self.field == "mass" else 3
            flow = None
            if len(toks) > idx:
                try: flow = float(toks[idx])
                except: flow = None
            return {"P": P, "T": T, "flow": flow, "unit": self.unit}
        except Exception:
            return None

# ---------------- MFC reader ----------------
class MfcReader:
    PAR_MEAS_PCT = 8
    PAR_MEAS_ENG = 205
    PAR_UNIT_STR = 129

    def __init__(self, port: str, address: int):
        self.port = port
        self.addr = address
        self.dev = None
        self.unit = ""

    def start(self):
        if propar is None:
            return False
        try:
            self.dev = propar.instrument(self.port, self.addr)
            try:
                u = self.dev.readParameter(self.PAR_UNIT_STR)
                self.unit = (u.decode("ascii", "ignore") if isinstance(u,(bytes,bytearray)) else str(u)).strip()
            except Exception:
                self.unit = ""
            return True
        except Exception as e:
            print(f"[MFC] open error: {e}")
            return False

    def stop(self):
        self.dev = None

    def read(self):
        """Return dict: {pct, flow, unit} or None on failure."""
        if not self.dev:
            return None
        def _to_int(x, default=None):
            try:
                if isinstance(x,(tuple,list)) and x:
                    return int(float(str(x[0]).strip()))
                return int(float(str(x).strip()))
            except Exception:
                return default
        def _to_float(x, default=None):
            try:
                if isinstance(x,(tuple,list)) and x:
                    return float(str(x[0]).strip())
                return float(str(x).strip())
            except Exception:
                return default
        try:
            counts = _to_int(self.dev.readParameter(self.PAR_MEAS_PCT), None)
            pct = (counts * 100.0 / 32000.0) if counts is not None else None
        except Exception:
            pct = None
        try:
            flow = _to_float(self.dev.readParameter(self.PAR_MEAS_ENG), None)
        except Exception:
            flow = None
        return {"pct": pct, "flow": flow, "unit": self.unit}

# ------------- Tinkerforge IO -------------
class TfIO:
    # constants
    _VR_0_5  = 0
    _VR_0_10 = 1
    _CR_4_20 = 0
    _CR_0_20 = 1
    _CR_0_24 = 2

    def __init__(self, host, port, uid_ao, uid_ain):
        self.host = host
        self.port = port
        self.uid_ao = uid_ao
        self.uid_ain = uid_ain
        self.ipcon = None
        self.ao = None
        self.ain = None

    def start(self):
        if IPConnection is None or AOv2 is None or AINv2 is None:
            print("[TF] tinkerforge libs not available.")
            return False
        try:
            self.ipcon = IPConnection()
            self.ipcon.connect(self.host, self.port)

            # AO
            if self.uid_ao:
                self.ao = AOv2(self.uid_ao, self.ipcon)
                try:
                    vr, cr = self.ao.get_configuration()
                except Exception:
                    vr, cr = (self._VR_0_10, self._CR_4_20)
                if cr != self._CR_4_20 or vr not in (self._VR_0_5, self._VR_0_10):
                    self.ao.set_configuration(self._VR_0_10, self._CR_4_20)
                    time.sleep(0.05)
                self.ao.set_enabled(True)
                self.set_current_ma(4.0)  # safe
                rb = self.get_current_ma()
                print(f"[TF] AO ready (readback {rb:.2f} mA)")
            # AIN
            if self.uid_ain:
                self.ain = AINv2(self.uid_ain, self.ipcon)
                print("[TF] AIN ready.")
            return True
        except Exception as e:
            print(f"[TF] connect/init error: {e}")
            return False

    def stop(self):
        # safe AO
        try:
            if self.ao:
                self.set_current_ma(4.0)
        except Exception:
            pass
        try:
            if self.ipcon:
                self.ipcon.disconnect()
        except Exception:
            pass

    def set_current_ma(self, mA: float):
        if not self.ao:
            return
        mA = max(AO_MIN_MA, min(AO_MAX_MA, float(mA)))
        self.ao.set_current(int(mA * 1000.0))

    def get_current_ma(self) -> Optional[float]:
        if not self.ao:
            return None
        try:
            return self.ao.get_current() / 1000.0
        except Exception:
            return None

    def read_pressure(self):
        """Return (p_bar, raw_value) where raw_value is V or mA depending on mode."""
        if not self.ain:
            return (None, None)
        try:
            ch = int(PRESSURE_CHANNEL)
            if PRESSURE_MODE.lower() == "voltage":
                mv = self.ain.get_voltage(ch)  # mV
                v = mv / 1000.0
                p = volts_to_bar(v)
                return (p, v)
            else:
                ua = self.ain.get_current(ch)  # µA
                ma = ua / 1000.0
                # map current to bar if your transmitter is 4–20 mA→range
                # here we just return mA as raw and clamp 0–range if needed
                return (ma, ma)
        except Exception:
            return (None, None)

# ------------- PID Controller -------------
class PIController:
    """PI with LPF on PV and anti-windup via clamp-aware integration."""
    def __init__(self, kp_pct_per_bar: float, ti_s: float, pv_tau_s: float,
                 out_min: float, out_max: float):
        self.kp = float(kp_pct_per_bar)
        self.ti = float(ti_s)
        self.tau = float(pv_tau_s)
        self.out_min = float(out_min)
        self.out_max = float(out_max)
        self._pv_f = None
        self._i = 0.0
        self._last = None

    def reset(self):
        self._pv_f = None
        self._i = 0.0
        self._last = None

    def step(self, sp_bar: float, pv_bar: Optional[float], now: float, action: str = "reverse"):
        """Return output (mA) and filtered PV."""
        if pv_bar is None:
            return (self.out_min, self._pv_f if self._pv_f is not None else None)

        if self._last is None:
            self._last = now
        dt = max(1e-3, now - self._last)
        self._last = now

        # LPF on PV
        if self._pv_f is None:
            self._pv_f = float(pv_bar)
        a = 1.0 - math.exp(-dt / max(1e-3, self.tau))
        self._pv_f += a * (float(pv_bar) - self._pv_f)

        # error (reverse action: higher error → open valve → larger mA)
        err = float(sp_bar) - self._pv_f
        sgn = 1.0 if action.lower() == "reverse" else -1.0
        eff_err = sgn * err

        u_p = self.kp * eff_err      # [% FS]
        u = u_p + self._i            # [% FS] unclamped

        # clamp 0–100 % FS for AO scaling
        u_clamped = max(0.0, min(100.0, u))

        # anti-windup: integrate only if not saturated or if driving out of saturation
        if self.ti > 1e-6:
            if (0.0 < u < 100.0) or (u <= 0.0 and eff_err > 0.0) or (u >= 100.0 and eff_err < 0.0):
                self._i += (eff_err * dt) / self.ti
                self._i = max(-100.0, min(100.0, self._i))

        # map %FS → mA
        mA = AO_MIN_MA + (u_clamped/100.0) * (AO_MAX_MA - AO_MIN_MA)
        return (mA, self._pv_f)

# ---------------- Main runner ----------------
def main():
    ap = argparse.ArgumentParser(description="Headless PID pressure logger (TF AO+AIN, Alicat, MFC).")
    ap.add_argument("--sp", type=float, default=2.0, help="Pressure setpoint [bar]")
    ap.add_argument("--kp", type=float, default=150.0, help="Kp in %%/bar")
    ap.add_argument("--ti", type=float, default=3.0, help="Integral time [s] (0 to disable I)")
    ap.add_argument("--action", choices=["reverse","direct"], default="reverse", help="PID action")
    ap.add_argument("--sample-ms", type=int, default=50, help="Loop period [ms]")
    ap.add_argument("--duration", type=float, default=0.0, help="Run seconds (0 = until Ctrl+C)")
    ap.add_argument("--outfile", type=str, default="", help="CSV filename (default auto)")
    ap.add_argument("--no-alicat", action="store_true", help="Disable Alicat reader")
    ap.add_argument("--no-mfc", action="store_true", help="Disable Bronkhorst reader")
    args = ap.parse_args()

    sample_s = max(0.01, args.sample_ms/1000.0)

    # Init IO
    tf = TfIO(TF_HOST, TF_PORT, UID_ANALOG_OUT, UID_ANALOG_IN)
    if not tf.start():
        print("ERROR: could not init Tinkerforge IO.")
        sys.exit(1)

    alicat = None
    if not args.no_alicat:
        alicat = AlicatReader(ALICAT_PORT, ALICAT_ADDR, ALICAT_FIELD)
        if not alicat.start():
            print("[Alicat] disabled.")
            alicat = None
        else:
            print("[Alicat] started.")

    mfc = None
    if not args.no_mfc:
        mfc = MfcReader(MFC_PORT, MFC_ADDRESS)
        if not mfc.start():
            print("[MFC] disabled.")
            mfc = None
        else:
            print("[MFC] started.")

    # PID
    pid = PIController(args.kp, args.ti if args.ti > 0 else 1e9, PV_TAU_S, AO_MIN_MA, AO_MAX_MA)
    pid.reset()

    # CSV setup
    if args.outfile:
        csv_path = Path(args.outfile)
    else:
        ts = time.strftime("%Y%m%d_%H%M%S")
        csv_path = Path(f"pid_log_{ts}.csv")

    fieldnames = [
        "timestamp",
        "sp_bar",
        "pv_bar",
        "pv_f_bar",
        "ao_cmd_mA",
        "ao_rb_mA",
        "dpdt_bar_per_s",
        "alicat_P",
        "alicat_T_C",
        "alicat_flow",
        "alicat_unit",
        "mfc_pct",
        "mfc_flow",
        "mfc_unit",
        "raw_pressure_inp",  # V or mA, depending on PRESSURE_MODE
    ]
    f = csv_path.open("w", newline="", encoding="utf-8")
    w = csv.DictWriter(f, fieldnames=fieldnames)
    w.writeheader()

    print(f"[RUN] Logging to {csv_path.resolve()}")
    print(f"[RUN] Setpoint={args.sp:.3f} bar, Kp={args.kp:.1f} %/bar, Ti={args.ti:.2f} s, action={args.action}, Ts={sample_s*1000:.0f} ms")

    # loop
    t0 = time.monotonic()
    last_pv = None
    try:
        while True:
            t_loop = time.monotonic()
            # stop on duration
            if args.duration > 0 and (t_loop - t0) >= args.duration:
                break

            # read PV
            pv_bar, raw_inp = tf.read_pressure()

            # dp/dt ~ over one sample
            dpdt = None
            if (pv_bar is not None) and (last_pv is not None):
                dpdt = (pv_bar - last_pv) / sample_s
            last_pv = pv_bar if pv_bar is not None else last_pv

            # PID step → AO
            mA_cmd, pv_f = pid.step(args.sp, pv_bar, t_loop, action=args.action)
            tf.set_current_ma(mA_cmd)
            ao_rb = tf.get_current_ma()

            # Alicat & MFC reads (best-effort)
            ali = alicat.read() if alicat else None
            mfcv = mfc.read() if mfc else None

            # write CSV row
            row = {
                "timestamp": now_iso(),
                "sp_bar": float(f"{args.sp:.6f}"),
                "pv_bar": None if pv_bar is None else float(f"{pv_bar:.6f}"),
                "pv_f_bar": None if pv_f is None else float(f"{pv_f:.6f}"),
                "ao_cmd_mA": float(f"{mA_cmd:.4f}"),
                "ao_rb_mA": None if ao_rb is None else float(f"{ao_rb:.4f}"),
                "dpdt_bar_per_s": None if dpdt is None else float(f"{dpdt:.6f}"),
                "alicat_P": None if not ali or ali["P"] is None else float(f"{ali['P']:.6f}"),
                "alicat_T_C": None if not ali or ali["T"] is None else float(f"{ali['T']:.3f}"),
                "alicat_flow": None if not ali or ali["flow"] is None else float(f"{ali['flow']:.6f}"),
                "alicat_unit": "" if not ali else (ali["unit"] or ""),
                "mfc_pct": None if not mfcv or mfcv["pct"] is None else float(f"{mfcv['pct']:.3f}"),
                "mfc_flow": None if not mfcv or mfcv["flow"] is None else float(f"{mfcv['flow']:.6f}"),
                "mfc_unit": "" if not mfcv else (mfcv["unit"] or ""),
                "raw_pressure_inp": None if raw_inp is None else float(f"{raw_inp:.6f}"),
            }
            w.writerow(row)

            # console status every ~1s
            if int((t_loop - t0) / 1.0) != int((t_loop - t0 - sample_s) / 1.0):
                pv_txt = "—" if pv_bar is None else f"{pv_bar:.3f}"
                rb_txt = "—" if ao_rb is None else f"{ao_rb:.2f}"
                print(f"[{row['timestamp']}] SP={args.sp:.3f} bar  PV={pv_txt}  AO={mA_cmd:.2f} mA (rb {rb_txt})")

            # sleep to next tick
            t_elapsed = time.monotonic() - t_loop
            to_sleep = sample_s - t_elapsed
            if to_sleep > 0:
                time.sleep(to_sleep)
    except KeyboardInterrupt:
        print("\n[RUN] Ctrl+C received, stopping…")
    finally:
        try: f.close()
        except Exception: pass
        tf.stop()
        if alicat: alicat.stop()
        if mfc: mfc.stop()
        print("[RUN] Done. AO set to 4.00 mA and connections closed.")

if __name__ == "__main__":
    main()
