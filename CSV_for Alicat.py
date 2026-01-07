#!/usr/bin/env python3
# List Alicat devices on COM5, with address, gas, and full-scale limits.
# Saves results to alicat_inventory.csv. Works without the 'alicat' pip package.

import re
import csv
import time
import string
import argparse
import serial
from datetime import datetime
from pathlib import Path

# --- customize here ---
DEFAULT_PORT = "COM5"
BAUDS = [19200, 38400, 9600]  # try these in order
UNIT_IDS = list(string.ascii_uppercase) + list(string.digits)  # A..Z,0..9

# Optional friendly names per Unit ID (edit to taste)
FRIENDLY_NAME = {
    # example:
    # "I": "N2 10 NLPM meter",
    # "J": "Air 20 NLPM meter",
    # "K": "Air 50 NLPM meter",
    # "N": "Air 500 NLPM meter",
    # "O": "Air 1000 NLPM meter",
}

# ----------------------

MODEL_RE = re.compile(
    r"\b(MC?|PC|BC|MB|MCRL)-?(\d+(?:\.\d+)?)(SCCM|SLPM|NLPM|LPM)\b",
    re.IGNORECASE,
)

def open_port(port, baud):
    return serial.Serial(
        port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.25,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )

def writeln(ser, s):
    ser.write(s.encode("ascii"))
    ser.flush()

def readline(ser):
    raw = ser.readline()
    return raw.decode("ascii", errors="ignore").strip()

def poll_frame(ser, uid):
    # Data poll: "<UID><CR>"
    writeln(ser, uid + "\r")
    time.sleep(0.03)
    resp = readline(ser)
    if resp and resp[0:1].upper() == uid.upper():
        return resp
    return None

def manu_info(ser, uid):
    # Manufacturer/info block (often contains model / SN)
    writeln(ser, f"{uid}??M*\r")
    time.sleep(0.03)
    return readline(ser)

def parse_gas_from_frame(frame):
    # Gas is usually the last token (e.g., "...    Air")
    parts = frame.split()
    if not parts:
        return ""
    tail = parts[-1]
    # Sometimes gas is all letters; otherwise return empty
    return tail if tail.isalpha() else ""

def parse_model_and_fs(info_line):
    """
    Return (model_string, fs_value, fs_unit) if found, else (info_line, None, None)
    """
    if not info_line:
        return ("", None, None)
    m = MODEL_RE.search(info_line)
    if not m:
        # No canonical model token found; still return the line as 'model'
        return (info_line.strip(), None, None)
    prefix, num, unit = m.groups()
    model = f"{prefix.upper()}-{num}{unit.upper()}"
    try:
        fs_value = float(num)
    except ValueError:
        fs_value = None
    fs_unit = unit.upper()
    return (model, fs_value, fs_unit)

def scan_once(port):
    found = []
    for baud in BAUDS:
        try:
            with open_port(port, baud) as ser:
                try:
                    ser.reset_input_buffer(); ser.reset_output_buffer()
                    ser.dtr = False; ser.rts = False
                except Exception:
                    pass

                for uid in UNIT_IDS:
                    frame = poll_frame(ser, uid)
                    if not frame:
                        continue
                    info = manu_info(ser, uid)
                    model_str, fs_val, fs_unit = parse_model_and_fs(info)
                    gas = parse_gas_from_frame(frame)
                    found.append({
                        "unit": uid,
                        "baud": baud,
                        "gas": gas or "",
                        "model_raw": info or "",
                        "model": model_str or "",
                        "fs_value": fs_val,
                        "fs_unit": fs_unit or "",
                        "frame": frame,
                    })
        except serial.SerialException:
            # port busy or wrong; keep trying others (or next baud)
            continue
    # Dedup by unit (keep first = likely correct baud)
    dedup = {}
    for d in found:
        dedup.setdefault(d["unit"], d)
    return list(dedup.values())

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=DEFAULT_PORT, help="COM port (default: COM5)")
    ap.add_argument("--csv", default="alicat_inventory.csv", help="CSV output filename")
    args = ap.parse_args()

    devices = scan_once(args.port)
    if not devices:
        print(f"No Alicat replies on {args.port}.")
        print("Tips: close any serial terminal, confirm baud/unit IDs, verify RS-485 vs RS-232 wiring.")
        return

    # Print a clean table
    print(f"\nDiscovered {len(devices)} device(s) on {args.port}:\n")
    hdr = f"{'Addr':<5} {'Name':<22} {'Gas':<6} {'Model':<16} {'Full-Scale':<14} {'Baud':<6}"
    print(hdr)
    print("-" * len(hdr))
    for d in sorted(devices, key=lambda x: x['unit']):
        uid = d["unit"]
        name = FRIENDLY_NAME.get(uid, "")
        fs_txt = f"{d['fs_value']} {d['fs_unit']}" if d["fs_value"] is not None else "n/a"
        model = d["model"] or "n/a"
        print(f"{uid:<5} {name[:22]:<22} {d['gas'][:6]:<6} {model:<16} {fs_txt:<14} {d['baud']:<6}")

    # Save CSV
    out_path = Path(args.csv)
    with out_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "port", "unit", "name", "gas", "model", "full_scale_value", "full_scale_unit", "baud", "sample_frame"])
        ts = datetime.now().isoformat(timespec="seconds")
        for d in sorted(devices, key=lambda x: x['unit']):
            w.writerow([
                ts, args.port, d["unit"], FRIENDLY_NAME.get(d["unit"], ""),
                d["gas"], d["model"], d["fs_value"], d["fs_unit"],
                d["baud"], d["frame"]
            ])
    print(f"\nSaved inventory to: {out_path.resolve()}")

if __name__ == "__main__":
    main()
