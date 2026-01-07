# ao_diag.py — Industrial Analog Out 2.0 quick diagnostic
# Usage: python ao_diag.py

import time

TF_HOST = "localhost"
TF_PORT = 4223
UID_AO  = "29Tu"   # <-- set your Industrial Analog Out 2.0 UID

# ---------------------- TF imports ----------------------
try:
    from tinkerforge.ip_connection import IPConnection
    from tinkerforge.bricklet_industrial_analog_out_v2 import BrickletIndustrialAnalogOutV2
except Exception as e:
    print("Tinkerforge Python bindings not installed:", e)
    raise

# ------------------- helper functions -------------------
def microamp(ma: float) -> int:
    return int(round(ma * 1000.0))

def try_config_4_20(ao) -> bool:
    """
    Try to put the bricklet in 4–20 mA mode.
    Different binding versions use the same API, but enum ints can vary.
    We try official constants when present, otherwise probe raw ints.
    """
    # Build candidate lists
    vr_candidates = []
    for name in ("VOLTAGE_RANGE_0_TO_10V", "VOLTAGE_RANGE_0_TO_5V", "VOLTAGE_RANGE_0_TO_10V_SLOW"):
        if hasattr(BrickletIndustrialAnalogOutV2, name):
            vr_candidates.append(getattr(BrickletIndustrialAnalogOutV2, name))
    if not vr_candidates:
        vr_candidates = [1, 0]  # guesses: 1≈0..10V, 0≈0..5V

    cr_candidates = []
    if hasattr(BrickletIndustrialAnalogOutV2, "CURRENT_RANGE_4_TO_20MA"):
        cr_candidates.append(getattr(BrickletIndustrialAnalogOutV2, "CURRENT_RANGE_4_TO_20MA"))
    # add raw guesses as fallbacks
    for guess in (2, 1, 0, 3):
        if guess not in cr_candidates:
            cr_candidates.append(guess)

    last_err = None
    for vr in vr_candidates:
        for cr in cr_candidates:
            try:
                ao.set_configuration(vr, cr)  # two args (voltage_range, current_range)
                ao.set_enabled(True)
                ao.set_current(microamp(12.0))
                time.sleep(0.05)
                rb = ao.get_current() / 1000.0
                print(f"  Probe vr={vr}, cr={cr} → readback ~{rb:.2f} mA")
                if 10.0 <= rb <= 14.0:
                    # park safely at 4 mA
                    ao.set_current(microamp(4.0))
                    time.sleep(0.05)
                    print("  ✓ Locked 4–20 mA mode.")
                    return True
            except TypeError as te:
                # Some users saw "takes 3 positional arguments but 4 were given".
                # If bindings are odd, skip config and rely on existing mode.
                print("  set_configuration TypeError:", te, "→ will rely on existing AO mode.")
                return False
            except Exception as e:
                last_err = e
                continue
    if last_err:
        print("  Last config error:", last_err)
    return False

def step_test(ao):
    print("\nStepping 4 → 8 → 12 → 16 → 20 mA")
    for ma in (4.0, 8.0, 12.0, 16.0, 20.0):
        ao.set_current(microamp(ma))
        time.sleep(0.20)
        rb = ao.get_current() / 1000.0
        print(f"  Set {ma:>5.2f} mA  | readback {rb:>5.2f} mA")
        time.sleep(0.80)

def interactive(ao):
    print("\nInteractive mode. Type a current in mA (4–20). Empty line to quit.")
    while True:
        try:
            s = input("mA> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not s:
            break
        try:
            ma = float(s.replace(",", "."))
        except ValueError:
            print("  Not a number.")
            continue
        if not (4.0 <= ma <= 20.0):
            print("  Enter a value between 4.0 and 20.0")
            continue
        ao.set_current(microamp(ma))
        time.sleep(0.1)
        rb = ao.get_current() / 1000.0
        print(f"  Set {ma:.2f} mA → readback {rb:.2f} mA")

def main():
    ipcon = IPConnection()
    print(f"Connecting to {TF_HOST}:{TF_PORT} …")
    ipcon.connect(TF_HOST, TF_PORT)

    ao = BrickletIndustrialAnalogOutV2(UID_AO, ipcon)

    # Identity (sanity check)
    try:
        ident = ao.get_identity()
        uid, connected_uid, position, hw, fw, dev_id = ident[0], ident[1], ident[2], ident[3], ident[4], ident[5]
        print(f"AO UID={uid} (connected to {connected_uid}, pos {position}), HW {hw}, FW {fw}, dev_id {dev_id}")
    except Exception as e:
        print("Could not read identity:", e)

    # Ensure enabled
    try:
        ao.set_enabled(True)
    except Exception as e:
        print("Enable error:", e)

    # Try to force 4–20 mA mode (but continue even if config is skipped)
    print("\nConfiguring 4–20 mA mode (auto)…")
    configured = try_config_4_20(ao)
    if not configured:
        print("Proceeding with existing AO configuration (make sure Brick Viewer is NOT forcing another mode).")

    # Do the step test
    step_test(ao)

    # Interactive manual test
    interactive(ao)

    # Park at 4 mA and exit
    print("\nParking at 4.00 mA and disabling…")
    try:
        ao.set_current(microamp(4.0))
        time.sleep(0.05)
        ao.set_enabled(True)   # keep enabled so 4 mA stays on the loop
        rb = ao.get_current() / 1000.0
        print(f"  Final readback {rb:.2f} mA")
    except Exception as e:
        print("Final write/readback error:", e)

    ipcon.disconnect()
    print("Done.")

if __name__ == "__main__":
    main()
