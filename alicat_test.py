#!/usr/bin/env python3
"""
Scan all serial ports for Alicat devices using only FlowController.
Print port, address, name/model, gas, units, and best-effort flow limits.

Usage:
  python alicat_scan.py
"""

import string
from serial.tools import list_ports

# pip install alicat pyserial
from alicat import FlowController

# Try these single-char RS-485 addresses (Alicat default is often 'A')
ADDRESS_CANDIDATES = (
    list(string.ascii_uppercase) +
    list(string.digits) +
    list(string.ascii_lowercase)
)

def possible_addresses():
    # Put the most common ones first to speed things up
    common_first = ['A', 'B', 'C', 'D', 'E', 'F', '0', '1', '2', '3']
    rest = [a for a in ADDRESS_CANDIDATES if a not in common_first]
    return common_first + rest

def extract_limits(state: dict):
    """Pull out model/serial and min/max flow if available (keys vary by FW)."""
    out = {}
    for k in ("max_flow", "range", "flow_range", "full_scale", "mass_flow_full_scale", "upper_flow_limit"):
        if k in state and state[k] not in (None, ""):
            out["max_flow"] = state[k]
            break
    for k in ("min_flow", "lower_flow_limit"):
        if k in state and state[k] not in (None, ""):
            out["min_flow"] = state[k]
            break
    if state.get("model"): out["model"] = state["model"]
    if state.get("serial_number"): out["serial"] = state["serial_number"]
    return out

def try_fc(port: str, address=None):
    """
    Try querying a device on 'port' with optional RS-485 'address'.
    Returns dict with info if successful, else None.
    """
    fc = None
    try:
        # Many builds of the library accept address=None (RS232) or address='A' (RS485)
        fc = FlowController(port, address=address)
        state = fc.get()  # should return a dict-like result
        if not isinstance(state, dict):
            return None

        name = (
            state.get("device_type")
            or state.get("type")
            or state.get("label")
            or state.get("model")
            or "Alicat"
        )

        info = {
            "port": port,
            "address": state.get("address") or address or "-",  # '-' when RS-232 has no address
            "name": name,
            "gas": state.get("gas"),
            "units": state.get("units") or state.get("unit"),
        }
        info.update(extract_limits(state))
        return info
    except Exception:
        return None
    finally:
        try:
            if fc is not None:
                fc.close()
        except Exception:
            pass

def scan_port(port: str):
    """
    First try RS-232 (no address). If nothing, sweep common RS-485 addresses.
    Returns a list of discovered devices on this port.
    """
    found = []

    # RS-232 style (one device, no address)
    rs232 = try_fc(port, address=None)
    if rs232:
        found.append(rs232)
        return found  # RS-232 ports typically have a single device

    # RS-485 bus sweep (multiple devices on same port)
    seen_addresses = set()
    for addr in possible_addresses():
        dev = try_fc(port, address=addr)
        if dev and dev["address"] not in seen_addresses:
            seen_addresses.add(dev["address"])
            found.append(dev)

    return found

def main():
    ports = [p.device for p in list_ports.comports()]
    if not ports:
        print("No serial ports found.")
        return

    all_found = []
    for port in ports:
        devices = scan_port(port)
        all_found.extend(devices)

    if not all_found:
        print("No Alicat devices responded on any port.")
        return

    print(f"Found {len(all_found)} Alicat device(s):")
    for d in all_found:
        lim = []
        if d.get("min_flow") is not None:
            lim.append(f"min {d['min_flow']}")
        if d.get("max_flow") is not None:
            lim.append(f"max {d['max_flow']}")
        lims = ", ".join(lim) if lim else "limits: n/a"

        extras = []
        if d.get("model"):
            extras.append(d["model"])
        if d.get("serial"):
            extras.append(f"SN {d['serial']}")
        extra_txt = f" ({', '.join(extras)})" if extras else ""

        print(
            f" - [{d['port']}] addr {d['address']}: {d['name']}{extra_txt} | "
            f"gas={d.get('gas')} | units={d.get('units')} | {lims}"
        )

if __name__ == "__main__":
    main()
