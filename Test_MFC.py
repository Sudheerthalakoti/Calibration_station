import time, csv
import propar

PORT    = "COM6"   # your MOXA port (or COM7 etc. if you changed it)
ADDRESS = 2 # choose one from your scan: 1, 4, 7, 10, 20, 51

mfc = propar.instrument(PORT, ADDRESS)  # connect to that node  :contentReference[oaicite:1]{index=1}

# Read current flow + unit
flow_now   = mfc.readParameter(205)             # fMeasure (eng units)  :contentReference[oaicite:2]{index=2}
unit_label = mfc.readParameter(129)             # Capacity Unit         :contentReference[oaicite:3]{index=3}
print(f"Current flow: {flow_now} {unit_label}")

# GENTLE ramp to a low setpoint in engineering units
target_sp = 0.5   # example: 0.5 (same unit as 205/129, e.g. NL/min or SLPM)
steps = 10
for k in range(steps + 1):
    sp = target_sp * k/steps
    mfc.writeParameter(206, sp)                 # fSetpoint (eng units)  :contentReference[oaicite:4]{index=4}
    time.sleep(0.2)

# Log 10 s at ~5 Hz
with open("bronkhorst_log.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["t","setpoint","flow","unit"])
    w.writeheader()
    t0 = time.time()
    while time.time() - t0 < 10:
        flow = mfc.readParameter(205)           # eng units
        w.writerow({"t": time.time(), "setpoint": target_sp, "flow": flow, "unit": unit_label})
        print(f"{flow} {unit_label}")
        time.sleep(0.2)

# Fail-safe: close setpoint on exit
mfc.writeParameter(206, 0.0)
print("Setpoint set to 0.0 for safety.")
