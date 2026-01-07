#!/usr/bin/env python3
# Probe Alicat devices on COM5 using raw ASCII (no third-party Alicat lib).
# - Sweeps common Unit IDs (A..Z, 0..9)
# - Polls each device (ID<CR>) to confirm presence
# - Queries manufacturer info (ID??M*<CR>) to extract model/range hint
# - Prints a compact table

import time
import string
import serial

PORT = "COM9"
BAUDS = [19200, 38400, 9600, 57600, 115200]  # try defaults first
UNIT_IDS = list(string.ascii_uppercase) + list(string.digits)  # A..Z, 0..9


def open_port(baud):
    return serial.Serial(
        PORT,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.2,  # read timeout
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )


def write_line(ser, s: str):
    ser.write(s.encode("ascii"))
    ser.flush()


def read_line(ser):
    # Alicat uses CR; handle CR/LF gracefully
    line = ser.readline()
    try:
        return line.decode("ascii", errors="ignore").strip()
    except Exception:
        return ""


def poll_unit(ser, uid: str):
    # Send "<uid><CR>" and read one line
    write_line(ser, uid + "\r")
    time.sleep(0.03)
    resp = read_line(ser)
    # Valid frame starts with that UID (case-insensitive)
    if resp and resp[0:1].upper() == uid.upper():
        return resp
    return None


def query_manu(ser, uid: str):
    # Manufacturer/info block often includes model, SN, FW
    write_line(ser, f"{uid}??M*\r")
    time.sleep(0.03)
    resp = read_line(ser)
    return resp


def parse_model_from_manu(resp: str):
    # Very loose parse: look for tokens like M-, MC-, or slpm/sccm hints
    if not resp:
        return None
    # Commonly you’ll see “Alicat … Model: M-1SLPM … SN: … FW: …”
    hints = []
    for token in resp.replace(",", " ").split():
        t = token.strip()
        if any(prefix in t for prefix in ("M-", "MC-", "MCRL-", "MB-", "BC-", "PC-")):
            hints.append(t)
        if any(unit in t.lower() for unit in ("slpm", "sccm", "lpm")):
            hints.append(t)
    return " ".join(hints) or resp


def main():
    found = []
    for baud in BAUDS:
        try:
            with open_port(baud) as ser:
                # Try to nudge USB adapters awake
                try:
                    ser.reset_input_buffer()
                    ser.reset_output_buffer()
                    ser.dtr = False
                    ser.rts = False
                except Exception:
                    pass

                print(f"Scanning {PORT} @ {baud} baud ...")
                for uid in UNIT_IDS:
                    frame = poll_unit(ser, uid)
                    if not frame:
                        continue
                    manu = query_manu(ser, uid)
                    model_hint = parse_model_from_manu(manu)

                    # Data frame is space-separated; gas is usually near the end
                    parts = frame.split()
                    gas = None
                    if parts:
                        # Gas name is the first pure alphabetic word after numeric fields;
                        # this is heuristic but works well in practice.
                        for p in parts[1:]:
                            if p.isalpha() and p.upper() not in ("ADC", "EXH", "HLD", "LCK", "MOV", "OPL", "OVR", "POV",
                                                                 "TMF", "TOV", "VOV"):
                                gas = p
                                break

                    found.append({
                        "baud": baud,
                        "unit": uid,
                        "frame": frame,
                        "model_or_limits": model_hint or "",
                        "gas": gas or "",
                    })
        except serial.SerialException as e:
            # Access denied (port busy), nonexistent port, etc.
            print(f"  Skipped {PORT} @ {baud}: {e}")

    if not found:
        print("No Alicat replies on COM5. Tips:")
        print(" • Confirm COM5 and that no other program holds the port (e.g., vendor Serial Terminal).")
        print(" • Check device Unit IDs on front panel: MENU > ADV SETUP > COMM SETUP.")
        print(" • Ensure same baud on PC and device (default 19200).")
        return

    # De-duplicate by unit ID (keep first hit, usually the correct baud)
    seen = set()
    dedup = []
    for d in found:
        if d["unit"] in seen:
            continue
        seen.add(d["unit"])
        dedup.append(d)

    print(f"\nDiscovered {len(dedup)} device(s) on {PORT}:")
    for d in dedup:
        print(f" - Unit {d['unit']} @ {d['baud']} baud | Gas={d['gas'] or 'n/a'}")
        if d["model_or_limits"]:
            print(f"   Model/limits hint: {d['model_or_limits']}")
        print(f"   Sample frame: {d['frame']}")
    print("\nIf the 'Model/limits hint' shows something like M-1SLPM or MC-500SCCM, that's your full-scale range.")
    print("You can also log the raw frames to CSV once this is working.")


if __name__ == "__main__":
    main()
