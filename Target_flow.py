#!/usr/bin/env python3
# testrig_ui.py — TF + Bronkhorst + Alicat + 2x pressure + 2x MFC + AO test + Auto PID

import sys, csv, json, time, re, math
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from PyQt6.QtCore import Qt, QTimer, QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QGroupBox, QDoubleSpinBox, QSpinBox, QSlider, QComboBox, QPushButton,
    QLineEdit, QMessageBox, QDialog, QFormLayout, QDialogButtonBox, QScrollArea
)
import pyqtgraph as pg

# ----------------- USER CONFIG -----------------
# Bronkhorst MFC #1 (main MFC feeding tank)
MFC_COM     = "COM6"    # <-- set your COM port
MFC_ADDRESS_MAIN = 11         # <-- set your PROPAR node address

# Bronkhorst MFC #2 (Target flow MFC)
MFC_ADDRESS_TARGET = 2        # <-- set your PROPAR node address for Target MFC

# Alicat (RS-232 ASCII)
ALICAT_COM  = "COM5"    # <-- set your COM port
ALICAT_ADDR = "L"       # <-- likely "A" unless changed

# Choose which Alicat flow to display/log: 'mass' or 'vol'
ALICAT_FIELD = "mass"   # 'mass' -> MASS column; 'vol' -> VOL column

# Tinkerforge
TF_HOST = "localhost"
TF_PORT = 4223
UID_THERMOCOUPLE = "2eFZ"  # <-- set your UID
UID_ANALOG_OUT   = "29Tu"  # <-- Industrial Analog Out 2.0
UID_ANALOG_MAIN          = "28di"
UID_ANALOG_BEFORE_ALICAT = "28rg"

# Pressure input scaling (Industrial Analog In 2.0)
PRESSURE_MODE = "voltage"
PRESSURE_CHANNEL_MAIN          = 0  # channel on UID_ANALOG_MAIN
PRESSURE_CHANNEL_BEFORE_ALICAT = 0  # channel on UID_ANALOG_BEFORE_ALICAT

# --- Pressure sensor two-point calibration (ABSOLUTE pressure) ---
V_ZERO        = 0.000   # volts at 0 bar(abs)
V_FULL_SCALE  = 10.000  # volts at full-scale pressure
P_FULL_SCALE  = 16.000  # bar(abs) at full-scale
PRESSURE_SMOOTH_ALPHA = 0.10

MFCS_DB_PATH = Path("mfcs.json")
# -----------------------------------------------

# Detect units like "... M-50SLPM ..." or more generic "... 50 M3N/HR ..."
MODEL_RE = re.compile(
    r"\b(MC?|PC|BC|MB|MCRL)-?(\d+(?:\.\d+)?)([A-Za-z0-9/]+)\b",
    re.IGNORECASE
)

# ---------------- SAFE IMPORTS -----------------
try:
    from tinkerforge.ip_connection import IPConnection
except Exception:
    IPConnection = None

ThermoClass = None
try:
    from tinkerforge.bricklet_thermocouple_v2 import BrickletThermocoupleV2 as ThermoClass
except Exception:
    try:
        from tinkerforge.bricklet_thermocouple import BrickletThermocouple as ThermoClass
    except Exception:
        ThermoClass = None

# Industrial Dual Analog In 2.0 (two channels)
DualAinClass = None
try:
    from tinkerforge.bricklet_industrial_dual_analog_in_v2 import (
        BrickletIndustrialDualAnalogInV2 as DualAinClass
    )
except Exception:
    DualAinClass = None

# Industrial Analog Out 2.0
AoClass = None
try:
    from tinkerforge.bricklet_industrial_analog_out_v2 import (
        BrickletIndustrialAnalogOutV2 as AoClass
    )
except Exception:
    AoClass = None

try:
    import propar
except Exception:
    propar = None

try:
    import serial
except Exception:
    serial = None
# -----------------------------------------------

# ---- precise two-point maps with clamping ----
def volts_to_bar_abs(v: float) -> float:
    if V_FULL_SCALE == V_ZERO:
        return 0.0
    p = (v - V_ZERO) * (P_FULL_SCALE / (V_FULL_SCALE - V_ZERO))
    return max(0.0, min(P_FULL_SCALE, p))


def milliamps_to_bar_abs(ma: float) -> float:
    """Optional current-input pressure scaling if you ever use mA sensors."""
    try:
        span_mA = (I_FULL_SCALE_mA - I_ZERO_mA)   # define if you need this path
        if span_mA == 0:
            return 0.0
        p = (ma - I_ZERO_mA) * (P_FULL_SCALE_mA / span_mA)
        return max(0.0, min(P_FULL_SCALE_mA, p))
    except NameError:
        return 0.0


# Bronkhorst %FS helpers (0..100% <-> 0..32000)
def pct_to_counts(pct: float) -> int:
    pct = max(0.0, min(100.0, float(pct)))
    return int(round(pct * 32000.0 / 100.0))


def counts_to_pct(counts: int) -> float:
    return float(counts) * 100.0 / 32000.0


def load_mfcs() -> List[Dict[str, Any]]:
    if MFCS_DB_PATH.exists():
        try:
            return json.loads(MFCS_DB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return [
        {
            "name": "MFC_10SLPM_Air",
            "full_scale_slpm": 10.0,
            "rated_gas": "Air",
            "spec_p_in_bar": 2.0,
            "spec_p_out_bar": 1.0,
        },
    ]


def save_mfcs(mfcs: List[Dict[str, Any]]):
    MFCS_DB_PATH.write_text(json.dumps(mfcs, indent=2), encoding="utf-8")


class ManageMfcDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Manage MFCs — Add New")
        self.name = QLineEdit()
        self.full_scale = QDoubleSpinBox()
        self.full_scale.setRange(0.1, 1_000.0)
        self.full_scale.setDecimals(2)
        self.full_scale.setValue(10.0)
        self.rated_gas = QComboBox()
        self.rated_gas.addItems(["Air", "CH4", "Hydrogen", "Nitrogen"])
        self.p_in = QDoubleSpinBox()
        self.p_in.setRange(0.0, 100.0)
        self.p_in.setDecimals(2)
        self.p_in.setValue(2.0)
        self.p_out = QDoubleSpinBox()
        self.p_out.setRange(0.0, 100.0)
        self.p_out.setDecimals(2)
        self.p_out.setValue(1.0)

        form = QFormLayout()
        form.addRow("Name (unique):", self.name)
        form.addRow("Full Scale [SLPM]:", self.full_scale)
        form.addRow("Rated Gas:", self.rated_gas)
        form.addRow("Spec Pressure In [bar]:", self.p_in)
        form.addRow("Spec Pressure Out [bar]:", self.p_out)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        root = QVBoxLayout(self)
        root.addLayout(form)
        root.addWidget(buttons)

    def get_record(self) -> Dict[str, Any]:
        return {
            "name": self.name.text().strip() or f"MFC_{int(time.time())}",
            "full_scale_slpm": float(self.full_scale.value()),
            "rated_gas": self.rated_gas.currentText(),
            "spec_p_in_bar": float(self.p_in.value()),
            "spec_p_out_bar": float(self.p_out.value()),
        }


class TinkerforgeWorker(QObject):
    temperature_updated = pyqtSignal(float)          # °C
    pressure_updated    = pyqtSignal(float, float)   # (bar, raw V or mA) main
    pressure2_updated   = pyqtSignal(float, float)   # (bar, raw V or mA) "before Alicat"
    status              = pyqtSignal(str)
    error               = pyqtSignal(str)

    def __init__(self, poll_ms=200, parent=None):
        super().__init__(parent)
        self.poll_ms = poll_ms
        self._running = False
        self._ipcon: Optional["IPConnection"] = None
        self._tc = None
        self._dain_main = None
        self._dain_before = None

    def loop(self):
        if IPConnection is None:
            self.error.emit("Tinkerforge library not available.")
            return
        try:
            self._ipcon = IPConnection()
            self._ipcon.connect(TF_HOST, TF_PORT)

            if ThermoClass is not None and UID_THERMOCOUPLE != "YOUR_TC_UID":
                self._tc = ThermoClass(UID_THERMOCOUPLE, self._ipcon)
            else:
                self.error.emit("Thermocouple UID not set.")

            if DualAinClass is not None and UID_ANALOG_MAIN != "YOUR_AIN_UID":
                self._dain_main = DualAinClass(UID_ANALOG_MAIN, self._ipcon)
            else:
                self.error.emit("Dual Analog In MAIN UID not set.")

            if DualAinClass is not None and UID_ANALOG_BEFORE_ALICAT != "YOUR_AIN_UID":
                self._dain_before = DualAinClass(UID_ANALOG_BEFORE_ALICAT, self._ipcon)
            else:
                self.error.emit("Dual Analog In BEFORE-ALICAT UID not set.")

            self.status.emit("Tinkerforge connected.")
        except Exception as e:
            self.error.emit(f"TF connect error: {e}")
            return

        self._running = True
        while self._running:
            t0 = time.time()
            # temperature
            try:
                if self._tc is None:
                    raise RuntimeError("Thermocouple not configured.")
                tc_raw = self._tc.get_temperature()  # centi-°C
                temp_c = tc_raw / 100.0
                self.temperature_updated.emit(float(temp_c))
            except Exception as e:
                self.error.emit(f"Thermocouple read error: {e}")

            # main pressure
            try:
                if self._dain_main is None:
                    raise RuntimeError("Dual Analog In MAIN not configured.")
                ch = int(PRESSURE_CHANNEL_MAIN)
                if PRESSURE_MODE.lower() == "voltage":
                    mv = self._dain_main.get_voltage(ch)  # mV
                    v = mv / 1000.0  # V
                    p_bar = volts_to_bar_abs(v)
                else:
                    ua = self._dain_main.get_current(ch)
                    ma = ua / 1000.0
                    p_bar = milliamps_to_bar_abs(ma)
                    v = ma

                if PRESSURE_SMOOTH_ALPHA and hasattr(self, "_p_smooth"):
                    self._p_smooth = (
                        (1.0 - PRESSURE_SMOOTH_ALPHA) * getattr(self, "_p_smooth")
                        + PRESSURE_SMOOTH_ALPHA * p_bar
                    )
                else:
                    self._p_smooth = p_bar

                self.pressure_updated.emit(float(self._p_smooth), float(v))
            except Exception as e:
                self.error.emit(f"AnalogIn read error (main): {e}")

            # pressure before Alicat
            try:
                if self._dain_before is None:
                    raise RuntimeError("Dual Analog In BEFORE-ALICAT not configured.")
                ch2 = int(PRESSURE_CHANNEL_BEFORE_ALICAT)
                if PRESSURE_MODE.lower() == "voltage":
                    mv2 = self._dain_before.get_voltage(ch2)
                    v2 = mv2 / 1000.0
                    p2_bar = volts_to_bar_abs(v2)
                else:
                    ua2 = self._dain_before.get_current(ch2)
                    ma2 = ua2 / 1000.0
                    p2_bar = milliamps_to_bar_abs(ma2)
                    v2 = ma2

                if PRESSURE_SMOOTH_ALPHA and hasattr(self, "_p2_smooth"):
                    self._p2_smooth = (
                        (1.0 - PRESSURE_SMOOTH_ALPHA) * getattr(self, "_p2_smooth")
                        + PRESSURE_SMOOTH_ALPHA * p2_bar
                    )
                else:
                    self._p2_smooth = p2_bar

                self.pressure2_updated.emit(float(self._p2_smooth), float(v2))
            except Exception as e:
                self.error.emit(f"AnalogIn read error (before Alicat): {e}")

            time.sleep(max(0.0, (self.poll_ms / 1000.0) - (time.time() - t0)))

        try:
            if self._ipcon:
                self._ipcon.disconnect()
        except Exception:
            pass
        self.status.emit("Tinkerforge disconnected.")

    def stop(self):
        self._running = False


class MultiMfcWorker(QObject):
    flow_updated = pyqtSignal(int, float, str)  # addr, flow, unit
    pct_updated  = pyqtSignal(int, float)       # addr, %FS
    status       = pyqtSignal(str)
    error        = pyqtSignal(str)

    PAR_SP_PCT   = 9
    PAR_MEAS_PCT = 8
    PAR_MEAS_ENG = 205
    PAR_UNIT_STR = 129

    def __init__(self, port: str, addresses: list[int],
                 poll_ms: int = 200, parent=None):
        super().__init__(parent)
        self.port = port
        self.addresses = addresses
        self.poll_ms = poll_ms
        self._running = False
        self._devs = {}

    def loop(self):
        if propar is None:
            self.error.emit("propar not installed.")
            return

        try:
            for addr in self.addresses:
                self._devs[addr] = propar.instrument(self.port, addr)
            self.status.emit(
                f"MFC bus connected on {self.port}, nodes={self.addresses}"
            )
        except Exception as e:
            self.error.emit(f"MFC bus connect error: {e}")
            return

        self._running = True
        while self._running:
            t0 = time.time()

            for addr, dev in self._devs.items():
                try:
                    pct = dev.readParameter(self.PAR_MEAS_PCT)
                    pct = float(pct) * 100.0 / 32000.0
                    self.pct_updated.emit(addr, pct)
                except Exception as e:
                    self.error.emit(f"MFC {addr} % read error: {e}")

                try:
                    flow = float(dev.readParameter(self.PAR_MEAS_ENG))
                    unit = str(dev.readParameter(self.PAR_UNIT_STR)).strip()
                    self.flow_updated.emit(addr, flow, unit)
                except Exception as e:
                    self.error.emit(f"MFC {addr} flow read error: {e}")

            time.sleep(max(0, self.poll_ms/1000 - (time.time() - t0)))

    def set_setpoint_pct(self, addr: int, pct: float):
        try:
            self._devs[addr].writeParameter(
                self.PAR_SP_PCT, int(pct * 32000 / 100)
            )
        except Exception as e:
            self.error.emit(f"MFC {addr} setpoint error: {e}")

    def stop(self):
        self._running = False



class AlicatWorker(QObject):
    """Alicat RS-232 ASCII reader (read-only)."""
    flow_updated = pyqtSignal(float, str)    # (flow, unit)
    pt_updated   = pyqtSignal(float, float)  # (pressure, temperature)
    status       = pyqtSignal(str)
    error        = pyqtSignal(str)

    # field: 'mass' uses index 4, 'vol' uses index 3 in the standard Alicat layout
    def __init__(self, port: str, address: str = "A", poll_ms: int = 200,
                 field: str = "mass", parent=None):
        super().__init__(parent)
        self.port = port
        self.addr = address
        self.poll_ms = poll_ms
        self.field = field if field in ("mass", "vol") else "mass"
        self._running = False
        self.ser = None
        self._unit = ""   # flow units (as reported by device/model)
        self._p_unit = "" # (device units, not guaranteed available)
        self._t_unit = "°C"

    def _writeln(self, s: str):
        self.ser.write(s.encode("ascii"))
        self.ser.flush()

    def _readline(self) -> str:
        raw = self.ser.readline()
        return raw.decode("ascii", errors="ignore").strip()

    def _detect_unit_from_model(self):
        """
        Query manufacturer/info and try to infer flow unit from model string.
        Example model fragments: 'M-50SLPM', 'MC-20SCCM', 'M-50M3N/HR', etc.
        We try:
          1) a generic MODEL_RE (prefix, number, unit token)
          2) a generic "number + word" pattern
        """
        try:
            self._writeln(f"{self.addr}??M*\r")
            time.sleep(0.05)
            line = self._readline()
            if not line:
                return

            # First try the generic model regex
            m = MODEL_RE.search(line)
            if m:
                self._unit = m.group(3).upper()
                self.status.emit(
                    f"Alicat model detected: {m.group(0)} → units={self._unit}"
                )
                return

            # Fallback: look for "<number><optional space><UNITSTRING>"
            m2 = re.search(r"\b\d+(?:\.\d+)?\s*([A-Za-z0-9/]+)", line)
            if m2:
                self._unit = m2.group(1).upper()
                self.status.emit(
                    f"Alicat units inferred from model: {self._unit}"
                )

        except Exception as e:
            self.error.emit(f"Alicat unit detect error: {e}")

    def loop(self):
        if serial is None:
            self.error.emit("pyserial not installed.")
            return
        try:
            self.ser = serial.Serial(
                self.port,
                19200,
                bytesize=8,
                parity=serial.PARITY_NONE,
                stopbits=1,
                timeout=0.4,
            )
            self.ser.setDTR(True)
            self.ser.setRTS(True)
            self.status.emit(f"Alicat connected on {self.port}, addr {self.addr}.")
        except Exception as e:
            self.error.emit(f"Alicat open error: {e}")
            return

        self._detect_unit_from_model()

        idx = 4 if self.field == "mass" else 3  # frame: addr P T VOL MASS SP GAS
        self._running = True
        while self._running:
            t0 = time.time()
            try:
                self.ser.reset_input_buffer()
                self.ser.reset_output_buffer()
                self._writeln(self.addr + "\r")
                line = self._readline()
                tokens = line.split()

                if (not tokens) or (tokens[0][0:1].upper() != self.addr.upper()):
                    raise RuntimeError(f"Bad frame: '{line}'")

                # P and T (device units)
                p = None
                t = None
                if len(tokens) > 2:
                    try:
                        p = float(tokens[1])
                    except Exception:
                        p = None
                    try:
                        t = float(tokens[2])
                    except Exception:
                        t = None
                if (p is not None) and (t is not None):
                    self.pt_updated.emit(p, t)

                # Flow (vol or mass)
                flow = None
                if len(tokens) > idx:
                    try:
                        flow = float(tokens[idx])
                    except Exception:
                        flow = None
                if flow is not None:
                    self.flow_updated.emit(flow, self._unit or "")
                else:
                    self.flow_updated.emit(0.0, self._unit or "")

            except Exception as e:
                self.error.emit(f"Alicat read error: {e}")

            time.sleep(max(0.0, (self.poll_ms / 1000.0) - (time.time() - t0)))

        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.status.emit("Alicat disconnected.")

    def stop(self):
        self._running = False


class PidController:
    def __init__(self, kp=0.0, ki=0.0, kd=0.0, out_min=0.0, out_max=100.0):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        self.out_min = out_min
        self.out_max = out_max
        self._integral = 0.0
        self._last_pv = None

    def reset(self):
        self._integral = 0.0
        self._last_pv = None

    def compute(self, sp: float, pv: float, dt: float) -> float:
        """
        Reverse-acting relief valve:
        PV > SP -> error positive -> more mA -> valve opens (relieves).
        """
        if dt <= 0.0:
            dt = 1e-3

        error = pv - sp

        if self._last_pv is None:
            d_pv = 0.0
        else:
            d_pv = (pv - self._last_pv) / dt
        self._last_pv = pv

        self._integral += error * dt

        p_term = self.kp * error
        i_term = self.ki * self._integral
        d_term = self.kd * d_pv + 7.5   # preserve your old offset

        out = p_term + i_term + d_term

        if out > self.out_max:
            out = self.out_max
        if out < self.out_min:
            out = self.out_min

        return out


# ---------- Auto PID: relay autotuner helper -----------
class RelayAutoTuneState:
    def __init__(self, center_ma: float, amp_ma: float, sp_bar: float):
        self.center_ma = center_ma
        self.amp_ma = abs(amp_ma)
        self.sp_bar = sp_bar
        self.start_time: Optional[float] = None
        self.data: List[Tuple[float, float, float]] = []  # (t_rel, P, u_ma)


def analyze_relay_data(
    data: List[Tuple[float, float, float]],
    d: float,
    conservative: bool = True
) -> Tuple[float, float, Tuple[float, float, float]]:
    """
    Relay test analysis:
      data: list of (t, P, u) with u toggling between center±d
      d: relay amplitude (mA)
    Returns Ku, Pu, (Kp, Ki, Kd).
    """
    if not data or len(data) < 20:
        raise ValueError("Auto-tune: not enough samples collected.")

    times = [row[0] for row in data]
    P_vals = [row[1] for row in data]
    u_vals = [row[2] for row in data]

    # AO toggle times
    switch_times: List[float] = []
    last_u = u_vals[0]
    for t, u in zip(times[1:], u_vals[1:]):
        if u != last_u:
            switch_times.append(t)
            last_u = u

    if len(switch_times) < 4:
        raise ValueError(
            f"Auto-tune: not enough AO toggles detected (found {len(switch_times)})."
        )

    half_periods = [
        switch_times[i + 1] - switch_times[i]
        for i in range(len(switch_times) - 1)
        if switch_times[i + 1] > switch_times[i]
    ]
    if not half_periods:
        raise ValueError("Auto-tune: could not determine half-period from switches.")

    avg_half = sum(half_periods) / len(half_periods)
    Pu = 2.0 * avg_half

    P_max = max(P_vals)
    P_min = min(P_vals)
    a = (P_max - P_min) / 2.0
    if a <= 0.0:
        raise ValueError(
            f"Auto-tune: pressure amplitude too small (P_max={P_max:.4f}, P_min={P_min:.4f})."
        )

    Ku = (4.0 * d) / (math.pi * a)

    if conservative:
        # Slightly aggressive PI (no derivative)
        Kp = 0.4 * Ku
        Ti = 0.7 * Pu
        Ki = Kp / Ti
        Kd = 0.0
    else:
        # Classical Z-N PID (with D, quite aggressive)
        Kp = 0.6 * Ku
        Ti = 0.5 * Pu
        Td = 0.125 * Pu
        Ki = Kp / Ti
        Kd = Kp * Td

    return Ku, Pu, (Kp, Ki, Kd)


class AoDiagWorker(QObject):
    status   = pyqtSignal(str)
    error    = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, host: str, port: int, uid: str, parent=None):
        super().__init__(parent)
        self.host = host
        self.port = port
        self.uid  = uid

    @staticmethod
    def _microamp(ma: float) -> int:
        return int(round(ma * 1000.0))

    def run(self):
        if IPConnection is None or AoClass is None:
            self.error.emit("AO bricklet bindings not available.")
            self.finished.emit()
            return

        ipcon = IPConnection()
        try:
            self.status.emit(f"AO: connecting to {self.host}:{self.port} …")
            ipcon.connect(self.host, self.port)
            ao = AoClass(self.uid, ipcon)
            self.status.emit(f"AO: connected (UID={self.uid}).")

            try:
                ao.set_enabled(True)
            except Exception as e:
                self.error.emit(f"AO enable error: {e}")

            steps = [4.0, 8.0, 12.0, 16.0, 20.0]
            self.status.emit("AO: starting 4 → 20 mA ramp test.")
            for ma in steps:
                try:
                    ao.set_current(self._microamp(ma))
                    time.sleep(0.3)
                    rb = ao.get_current() / 1000.0
                    self.status.emit(f"AO: set {ma:.2f} mA → readback {rb:.2f} mA")
                    time.sleep(0.7)
                except Exception as e:
                    self.error.emit(f"AO step error at {ma:.2f} mA: {e}")
                    break

            try:
                ao.set_current(self._microamp(4.0))
                time.sleep(0.1)
                rb = ao.get_current() / 1000.0
                self.status.emit(f"AO: parked at {rb:.2f} mA")
            except Exception as e:
                self.error.emit(f"AO park error: {e}")

        except Exception as e:
            self.error.emit(f"AO connection error: {e}")
        finally:
            try:
                ipcon.disconnect()
            except Exception:
                pass
            self.finished.emit()


# -------- helpers for CSV naming/headers --------
def _sanitize_filename(s: str) -> str:
    return "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (s or "").strip()
    ) or "MFC"


def _format_ts_for_filename() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(
            "Test Rig UI — TF + 2xMFC + Alicat + PID (Auto-tune)"
        )
        self.resize(1400, 900)

        # ---------- state ----------
        self.mfcs = load_mfcs()
        self.running = False

        self.t_ms: float = 0.0
        self.history_t: List[float] = []

        self.hist_pressure: List[float] = []
        self.hist_pressure2: List[float] = []
        self.hist_temp: List[float] = []
        self.hist_alicat: List[float] = []
        self.hist_mfc_flow: List[float] = []         # main MFC
        self.hist_mfc_pct: List[float] = []          # main MFC valve position
        self.hist_target_mfc_flow: List[float] = []  # target MFC
        self.hist_target_mfc_pct: List[float] = []   # target MFC valve position

        # latest readings
        self.last_temp: Optional[float] = None
        self.last_pressure: Optional[float] = None
        self.last_pressure2: Optional[float] = None

        self.last_mfc_flow_eng: Optional[float] = None
        self.last_mfc_unit: str = ""
        self.last_mfc_pct: Optional[float] = None

        self.last_target_mfc_flow_eng: Optional[float] = None
        self.last_target_mfc_unit: str = ""
        self.last_target_mfc_pct: Optional[float] = None

        self.last_alicat_flow: Optional[float] = None
        self.last_alicat_unit: str = ""
        self.last_alicat_P: Optional[float] = None
        self.last_alicat_T: Optional[float] = None

        # CSV runtime
        self._snapshot_path: Optional[Path] = None
        self._csv_fieldnames: Optional[List[str]] = None
        self._hdr_alicat_flow: Optional[str] = None
        self._hdr_mfc_flow: Optional[str] = None
        self._hdr_target_mfc_flow: Optional[str] = None

        self.recording = False

        # AO diag
        self.ao_thread: Optional[QThread] = None
        self.ao_worker: Optional[AoDiagWorker] = None
        self.ao_ipcon = None
        self.ao = None
        self._ao_available = False

        # auto-tune
        self.autotune_active: bool = False
        self.autotune_state: Optional[RelayAutoTuneState] = None

        # PID
        self.pid = PidController(kp=1.0, ki=0.0, kd=0.0, out_min=4.0, out_max=20.0)
        self.pid_enabled = False
        self.pid_last_time = None

        # ---------- central widget with scroll + fixed bottom controls ----------
        root = QWidget(self)
        self.setCentralWidget(root)
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(5, 5, 5, 5)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        root_layout.addWidget(scroll, 1)

        content = QWidget()
        scroll.setWidget(content)
        vroot = QVBoxLayout(content)
        vroot.setContentsMargins(0, 0, 0, 0)

        vroot.addWidget(self._build_inputs_group())
        vroot.addWidget(self._build_pid_group())
        vroot.addWidget(self._build_plots_group())

        # controls (always visible at bottom)
        root_layout.addLayout(self._build_controls())

        # error banner in statusbar
        self.errorBanner = QLabel("")
        self.errorBanner.setStyleSheet("color: #b00020; font-weight: 600;")
        self.statusBar().addPermanentWidget(self.errorBanner)

        # timers
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._tick)

        self.tf_thread = QThread(self)
        self.tf_worker = TinkerforgeWorker(poll_ms=200)
        self.tf_worker.moveToThread(self.tf_thread)
        self.tf_thread.started.connect(self.tf_worker.loop)
        self.tf_worker.temperature_updated.connect(self._on_temp)
        self.tf_worker.pressure_updated.connect(self._on_pressure)
        self.tf_worker.pressure2_updated.connect(self._on_pressure2)
        self.tf_worker.status.connect(self._on_status)
        self.tf_worker.error.connect(self._on_error)

        # MFC #1 (main)
        self.mfc_thread = QThread(self)
        self.mfc_worker = MultiMfcWorker(
            port=MFC_COM,
            addresses=[MFC_ADDRESS_MAIN, MFC_ADDRESS_TARGET],
            poll_ms=200,
        )
        self.mfc_worker.moveToThread(self.mfc_thread)
        self.mfc_thread.started.connect(self.mfc_worker.loop)
        self.mfc_worker.flow_updated.connect(self._on_mfc_flow_multi)
        self.mfc_worker.pct_updated.connect(self._on_mfc_pct_multi)
        self.mfc_worker.status.connect(self._on_status)
        self.mfc_worker.error.connect(self._on_error)


        # Alicat
        self.alicat_thread = QThread(self)
        self.alicat_worker = AlicatWorker(
            port=ALICAT_COM,
            address=ALICAT_ADDR,
            poll_ms=200,
            field=ALICAT_FIELD,
        )
        self.alicat_worker.moveToThread(self.alicat_thread)
        self.alicat_thread.started.connect(self.alicat_worker.loop)
        self.alicat_worker.flow_updated.connect(self._on_alicat_flow)
        self.alicat_worker.pt_updated.connect(self._on_alicat_pt)
        self.alicat_worker.status.connect(self._on_status)
        self.alicat_worker.error.connect(self._on_error)

        # MFC DB drop-down
        self._populate_mfc_combo()
        self._on_mfc_changed(self.comboMfc.currentIndex())

        # clock
        self._update_datetime()
        self.clock = QTimer(self)
        self.clock.setInterval(1000)
        self.clock.timeout.connect(self._update_datetime)
        self.clock.start()

        # connect main MFC buttons
        self.applied_setpoint = self.spinSetpoint.value()
        self.lblAppliedSetpoint.setText(f"Applied: {self.applied_setpoint} %")
        self.lblPendingSetpoint.setText(f"Pending: {self.spinSetpoint.value()} %")
        self.spinSetpoint.valueChanged.connect(self._update_pending_style)
        self._update_pending_style(self.spinSetpoint.value())
        self.btnApplySetpoint.clicked.connect(self._apply_setpoint)
        self.btnZeroMfc.clicked.connect(self._zero_mfc)

        # connect Target MFC buttons
        self.btnApplyTargetMfcSetpoint.clicked.connect(self._apply_target_mfc_setpoint)
        self.btnZeroTargetMfc.clicked.connect(self._zero_target_mfc)

        if propar is None:
            QMessageBox.critical(
                self,
                "Bronkhorst driver missing",
                "Python module 'propar' is not installed.\nInstall it and restart the app.",
            )
        self.statusBar().showMessage(
            f"MFC #1: port={MFC_COM} addr={MFC_ADDRESS_MAIN}; Target MFC: port={MFC_COM} addr={MFC_ADDRESS_TARGET}", 4000
        )

        # AO for PID
        self._init_ao()

    def _on_mfc_flow_multi(self, addr: int, flow: float, unit: str):
        if addr == MFC_ADDRESS_MAIN:
            self._on_mfc_flow(flow, unit)
        elif addr == MFC_ADDRESS_TARGET:
            self._on_target_mfc_flow(flow, unit)

    def _on_mfc_pct_multi(self, addr: int, pct: float):
        if addr == MFC_ADDRESS_MAIN:
            self._on_mfc_pct(pct)
        elif addr == MFC_ADDRESS_TARGET:
            self._on_target_mfc_pct(pct)
    # ----- Input group (with dropdown) -----
    def _build_inputs_group(self) -> QGroupBox:
        box = QGroupBox("Inputs & Setup")
        vbox = QVBoxLayout(box)

        # ALWAYS VISIBLE: main MFC setpoint controls
        top = QGridLayout()
        r = 0

        top.addWidget(QLabel("Main MFC Setpoint [%]:"), r, 0)
        self.sliderSetpoint = QSlider(Qt.Orientation.Horizontal)
        self.sliderSetpoint.setRange(0, 100)
        self.sliderSetpoint.setValue(0)
        self.spinSetpoint = QSpinBox()
        self.spinSetpoint.setRange(0, 100)
        self.spinSetpoint.setValue(0)
        self.sliderSetpoint.valueChanged.connect(self.spinSetpoint.setValue)
        self.spinSetpoint.valueChanged.connect(self.sliderSetpoint.setValue)
        top.addWidget(self.sliderSetpoint, r, 1)
        top.addWidget(self.spinSetpoint, r, 2)
        r += 1

        self.btnApplySetpoint = QPushButton("Apply Setpoint")
        self.btnZeroMfc = QPushButton("MFC 0%")
        self.lblAppliedSetpoint = QLabel("Applied: 0 %")
        self.lblPendingSetpoint = QLabel("Pending: 0 %")

        self.spinSetpoint.valueChanged.connect(
            lambda v: self.lblPendingSetpoint.setText(f"Pending: {v} %")
        )

        top.addWidget(self.btnApplySetpoint, r, 1)
        top.addWidget(self.btnZeroMfc, r, 2)
        r += 1
        top.addWidget(self.lblAppliedSetpoint, r, 1)
        top.addWidget(self.lblPendingSetpoint, r, 2)
        r += 1

        vbox.addLayout(top)

        # toggle button for full input details
        header = QHBoxLayout()
        header.addStretch(1)
        self.btnInputsToggle = QPushButton("▶ Setup details")
        self.btnInputsToggle.setFlat(True)
        self.btnInputsToggle.setMaximumWidth(140)
        self.btnInputsToggle.clicked.connect(self._toggle_inputs_details)
        header.addWidget(self.btnInputsToggle)
        vbox.addLayout(header)

        # collapsible details
        self.inputsDetails = QWidget()
        grid = QGridLayout(self.inputsDetails)
        r = 0

        grid.addWidget(QLabel("Date/Time:"), r, 0)
        self.valueDateTime = QLabel("--/--/---- --:--:--")
        grid.addWidget(self.valueDateTime, r, 1, 1, 2)
        r += 1

        grid.addWidget(QLabel("MFC Inlet Pressure [bar]:"), r, 0)
        self.spinMfcInletP = QDoubleSpinBox()
        self.spinMfcInletP.setRange(0, 100)
        self.spinMfcInletP.setDecimals(2)
        self.spinMfcInletP.setSingleStep(0.1)
        grid.addWidget(self.spinMfcInletP, r, 1)
        r += 1

        grid.addWidget(QLabel("Select MFC config:"), r, 0)
        self.comboMfc = QComboBox()
        self.btnManageMfcs = QPushButton("Manage MFCs…")
        self.comboMfc.currentIndexChanged.connect(self._on_mfc_changed)
        self.btnManageMfcs.clicked.connect(self._open_manage_mfcs)
        grid.addWidget(self.comboMfc, r, 1)
        grid.addWidget(self.btnManageMfcs, r, 2)
        r += 1

        grid.addWidget(QLabel("Working Fluid:"), r, 0)
        self.comboFluid = QComboBox()
        self.comboFluid.addItems(["Air", "CH4", "Hydrogen", "Nitrogen"])
        grid.addWidget(self.comboFluid, r, 1)
        r += 1

        self.valueMfcFs = QLabel("—")
        self.valueMfcGasRated = QLabel("—")
        self.valueMfcSpecP = QLabel("—")
        grid.addWidget(QLabel("MFC Full Scale [SLPM]:"), r, 0)
        grid.addWidget(self.valueMfcFs, r, 1, 1, 2)
        r += 1
        grid.addWidget(QLabel("MFC Gas (Rated):"), r, 0)
        grid.addWidget(self.valueMfcGasRated, r, 1, 1, 2)
        r += 1
        grid.addWidget(QLabel("MFC Spec Pressure [in→out bar]:"), r, 0)
        grid.addWidget(self.valueMfcSpecP, r, 1, 1, 2)
        r += 1

        # Target MFC controls (in dropdown)
        grid.addWidget(QLabel("Target MFC Setpoint [%]:"), r, 0)
        self.spinTargetMfcSetpoint = QSpinBox()
        self.spinTargetMfcSetpoint.setRange(0, 100)
        self.spinTargetMfcSetpoint.setValue(0)
        grid.addWidget(self.spinTargetMfcSetpoint, r, 1)
        self.btnApplyTargetMfcSetpoint = QPushButton("Apply Target MFC SP")
        grid.addWidget(self.btnApplyTargetMfcSetpoint, r, 2)
        r += 1

        self.btnZeroTargetMfc = QPushButton("Target MFC 0%")
        grid.addWidget(self.btnZeroTargetMfc, r, 1, 1, 2)
        r += 1

        vbox.addWidget(self.inputsDetails)
        self.inputsDetails.setVisible(False)
        return box

    def _toggle_inputs_details(self):
        visible = not self.inputsDetails.isVisible()
        self.inputsDetails.setVisible(visible)
        self.btnInputsToggle.setText(
            "▼ Setup details" if visible else "▶ Setup details"
        )

    # ----- PID group (collapsible) -----
    def _build_pid_group(self) -> QGroupBox:
        box = QGroupBox("PID Chamber Pressure Control")
        vbox = QVBoxLayout(box)

        header = QHBoxLayout()
        header.addWidget(QLabel("Setpoint [bar]:"), 0)
        self.spinPidSetpoint = QDoubleSpinBox()
        self.spinPidSetpoint.setRange(0.0, P_FULL_SCALE)
        self.spinPidSetpoint.setDecimals(3)
        self.spinPidSetpoint.setSingleStep(0.1)
        self.spinPidSetpoint.setValue(1.0)
        header.addWidget(self.spinPidSetpoint, 0)
        header.addStretch(1)
        self.btnPidToggle = QPushButton("▶")
        self.btnPidToggle.setFlat(True)
        self.btnPidToggle.setMaximumWidth(30)
        self.btnPidToggle.clicked.connect(self._toggle_pid_details)
        header.addWidget(self.btnPidToggle, 0)
        vbox.addLayout(header)

        self.pidDetails = QWidget()
        grid = QGridLayout(self.pidDetails)
        r = 0

        grid.addWidget(QLabel("Kp:"), r, 0)
        self.spinKp = QDoubleSpinBox()
        self.spinKp.setRange(0.0, 1000.0)
        self.spinKp.setDecimals(3)
        self.spinKp.setSingleStep(0.1)
        self.spinKp.setValue(1.0)
        grid.addWidget(self.spinKp, r, 1)
        r += 1

        grid.addWidget(QLabel("Ki [1/s]:"), r, 0)
        self.spinKi = QDoubleSpinBox()
        self.spinKi.setRange(0.0, 1000.0)
        self.spinKi.setDecimals(3)
        self.spinKi.setSingleStep(0.1)
        self.spinKi.setValue(0.0)
        grid.addWidget(self.spinKi, r, 1)
        r += 1

        grid.addWidget(QLabel("Kd [s]:"), r, 0)
        self.spinKd = QDoubleSpinBox()
        self.spinKd.setRange(0.0, 1000.0)
        self.spinKd.setDecimals(3)
        self.spinKd.setSingleStep(0.1)
        self.spinKd.setValue(0.0)
        grid.addWidget(self.spinKd, r, 1)
        r += 1

        grid.addWidget(QLabel("AO min [mA]:"), r, 0)
        self.spinPidMinMa = QDoubleSpinBox()
        self.spinPidMinMa.setRange(0.0, 20.0)
        self.spinPidMinMa.setDecimals(3)
        self.spinPidMinMa.setSingleStep(0.1)
        self.spinPidMinMa.setValue(4.0)
        grid.addWidget(self.spinPidMinMa, r, 1)
        r += 1

        grid.addWidget(QLabel("AO max [mA]:"), r, 0)
        self.spinPidMaxMa = QDoubleSpinBox()
        self.spinPidMaxMa.setRange(0.0, 20.0)
        self.spinPidMaxMa.setDecimals(3)
        self.spinPidMaxMa.setSingleStep(0.1)
        self.spinPidMaxMa.setValue(20.0)
        grid.addWidget(self.spinPidMaxMa, r, 1)
        r += 1

        grid.addWidget(QLabel("Auto-tune center [mA]:"), r, 0)
        self.spinAutoCenter = QDoubleSpinBox()
        self.spinAutoCenter.setRange(0.0, 20.0)
        self.spinAutoCenter.setDecimals(3)
        self.spinAutoCenter.setSingleStep(0.1)
        self.spinAutoCenter.setValue(12.0)
        grid.addWidget(self.spinAutoCenter, r, 1)
        r += 1

        grid.addWidget(QLabel("Auto-tune amp [mA]:"), r, 0)
        self.spinAutoAmp = QDoubleSpinBox()
        self.spinAutoAmp.setRange(0.0, 10.0)
        self.spinAutoAmp.setDecimals(3)
        self.spinAutoAmp.setSingleStep(0.1)
        self.spinAutoAmp.setValue(1.0)
        grid.addWidget(self.spinAutoAmp, r, 1)
        r += 1

        self.btnPidStart = QPushButton("PID Start")
        self.btnPidStop = QPushButton("PID Stop")
        self.btnPidAutotune = QPushButton("Start Auto-Tune")

        self.btnPidStart.clicked.connect(self._pid_start)
        self.btnPidStop.clicked.connect(self._pid_stop)
        self.btnPidAutotune.clicked.connect(self._pid_autotune_clicked)

        grid.addWidget(self.btnPidStart, r, 0)
        grid.addWidget(self.btnPidStop, r, 1)
        r += 1
        grid.addWidget(self.btnPidAutotune, r, 0, 1, 2)
        r += 1

        grid.addWidget(QLabel("PID output [mA]:"), r, 0)
        self.valuePidOutputMa = QLineEdit("4.000")
        self.valuePidOutputMa.setReadOnly(True)
        grid.addWidget(self.valuePidOutputMa, r, 1)
        r += 1

        vbox.addWidget(self.pidDetails)
        self.pidDetails.setVisible(False)
        return box

    def _toggle_pid_details(self):
        visible = not self.pidDetails.isVisible()
        self.pidDetails.setVisible(visible)
        self.btnPidToggle.setText("▼" if visible else "▶")

    # ----- AO init / PID control -----
    def _init_ao(self):
        if IPConnection is None or AoClass is None:
            self._on_error("AO bricklet bindings not available (no PID).")
            self._ao_available = False
            return
        try:
            self.ao_ipcon = IPConnection()
            self.ao_ipcon.connect(TF_HOST, TF_PORT)
            self.ao = AoClass(UID_ANALOG_OUT, self.ao_ipcon)
            self.ao.set_enabled(True)
            self._ao_available = True
            self._set_ao_current_ma(self.spinPidMinMa.value())
            self._on_status("AO for PID initialized.")
        except Exception as e:
            self._ao_available = False
            self._on_error(f"AO init error: {e}")

    def _set_ao_current_ma(self, ma: float):
        if not self._ao_available or self.ao is None:
            return
        try:
            min_ma = self.spinPidMinMa.value()
            max_ma = self.spinPidMaxMa.value()
            ma = max(min_ma, min(max_ma, ma))
            microamp = int(round(ma * 1000.0))
            self.ao.set_current(microamp)
            self.valuePidOutputMa.setText(f"{ma:.3f}")
        except Exception as e:
            self._on_error(f"AO set_current error: {e}")

    def _pid_start(self):
        if not self._ao_available or self.ao is None:
            QMessageBox.warning(
                self,
                "PID not available",
                "Analog Output (AO) not initialized.",
            )
            return
        if self.ao_thread is not None and self.ao_thread.isRunning():
            QMessageBox.warning(
                self,
                "AO busy",
                "AO ramp test is running. Stop it before enabling PID.",
            )
            return
        if self.autotune_active:
            QMessageBox.warning(
                self,
                "Autotune active",
                "Stop Auto-Tune before starting PID.",
            )
            return

        self.pid.kp = self.spinKp.value()
        self.pid.ki = self.spinKi.value()
        self.pid.kd = self.spinKd.value()
        self.pid.out_min = self.spinPidMinMa.value()
        self.pid.out_max = self.spinPidMaxMa.value()
        self.pid.reset()
        self.pid_last_time = None
        self.pid_enabled = True
        self.statusBar().showMessage("PID pressure control enabled.", 3000)

    def _pid_stop(self):
        self.pid_enabled = False
        if self._ao_available and self.ao is not None:
            self._set_ao_current_ma(self.spinPidMinMa.value())
        self.statusBar().showMessage("PID pressure control disabled.", 3000)

    def _pid_autotune_clicked(self):
        if not self.autotune_active:
            self._pid_autotune_start()
        else:
            self._pid_autotune_finish()

    def _pid_autotune_start(self):
        if not self._ao_available or self.ao is None:
            QMessageBox.warning(self, "Auto-Tune not available", "AO not initialized.")
            return
        if self.pid_enabled:
            QMessageBox.warning(
                self,
                "PID active",
                "Stop PID before starting Auto-Tune.",
            )
            return
        if self.ao_thread is not None and self.ao_thread.isRunning():
            QMessageBox.warning(
                self,
                "AO busy",
                "AO ramp test is running. Stop it before auto-tune.",
            )
            return

        center = self.spinAutoCenter.value()
        amp = self.spinAutoAmp.value()
        min_ma = self.spinPidMinMa.value()
        max_ma = self.spinPidMaxMa.value()

        max_amp = (max_ma - min_ma) / 2.0
        if amp > max_amp:
            amp = max_amp
            self.spinAutoAmp.setValue(amp)
        if amp <= 0.0:
            QMessageBox.warning(
                self,
                "Auto-Tune",
                "Auto-tune amplitude must be > 0 mA.",
            )
            return

        sp_bar = self.spinPidSetpoint.value()
        self.autotune_state = RelayAutoTuneState(center, amp, sp_bar)
        self.autotune_state.start_time = time.monotonic()
        self.autotune_active = True
        self.btnPidAutotune.setText("Stop Auto-Tune")

        self.statusBar().showMessage(
            f"Auto-Tune started (center={center:.2f} mA, amp={amp:.2f} mA, SP={sp_bar:.3f} bar)",
            5000,
        )

    def _pid_autotune_finish(self):
        if not self.autotune_active:
            return

        self.autotune_active = False
        self.btnPidAutotune.setText("Start Auto-Tune")

        if self.autotune_state is None or not self.autotune_state.data:
            QMessageBox.information(
                self, "Auto-Tune", "No data collected for auto-tune."
            )
            return

        try:
            Ku, Pu, (Kp, Ki, Kd) = analyze_relay_data(
                self.autotune_state.data,
                d=self.autotune_state.amp_ma,
                conservative=True,
            )
            self.spinKp.setValue(Kp)
            self.spinKi.setValue(Ki)
            self.spinKd.setValue(Kd)
            msg = (
                f"Auto-Tune finished.\n"
                f"Ku = {Ku:.3f}, Pu = {Pu:.3f} s\n"
                f"Kp = {Kp:.3f}, Ki = {Ki:.3f}, Kd = {Kd:.3f}"
            )
            QMessageBox.information(self, "Auto-Tune results", msg)
            self.statusBar().showMessage(msg.replace("\n", "  "), 8000)
        except Exception as e:
            QMessageBox.warning(
                self, "Auto-Tune error", f"Failed to analyze auto-tune data:\n{e}"
            )
            self._on_error(f"Auto-Tune error: {e}")

        if self._ao_available and self.ao is not None:
            self._set_ao_current_ma(self.spinPidMinMa.value())
        self.autotune_state = None

    # ----- plots group -----
    def _build_plots_group(self) -> QGroupBox:
        box = QGroupBox("Live Plots")
        grid = QGridLayout(box)

        self.plotPressure = pg.PlotWidget(title="Pressure [bar]")
        self.plotPressure.addLegend()
        self.plotTemperature = pg.PlotWidget(title="Temperature [°C]")
        self.plotAlicatFlow = pg.PlotWidget(title="Alicat Flow")
        self.plotMfcFlow = pg.PlotWidget(title="Main MFC Flow")
        self.plotMfcPct = pg.PlotWidget(title="Main MFC Valve Position [%FS]")

        for p in (
            self.plotPressure,
            self.plotTemperature,
            self.plotAlicatFlow,
            self.plotMfcFlow,
            self.plotMfcPct,
        ):
            p.showGrid(x=True, y=True)
            p.setDownsampling(auto=True)
            p.setLabel("bottom", "Time", units="ms")

        self.cPressure = self.plotPressure.plot(
            [], pen=pg.mkPen("r", width=2), name="Pressure"
        )
        self.cPressure2 = self.plotPressure.plot(
            [],
            pen=pg.mkPen("m", width=2, style=Qt.PenStyle.DashLine),
            name="P before Alicat",
        )
        self.cTemp = self.plotTemperature.plot([], pen=pg.mkPen("g", width=2))
        self.cAlicat = self.plotAlicatFlow.plot([], pen=pg.mkPen("b", width=2))
        self.cMfc = self.plotMfcFlow.plot([], pen=pg.mkPen("r", width=2))
        self.cMfcPct = self.plotMfcPct.plot([], pen=pg.mkPen("k", width=2))

        self.valPressure = QLabel("—")
        self.valPressure2 = QLabel("—")
        self.valTemperature = QLabel("—")
        self.valAlicatFlow = QLabel("—")
        self.valMfcFlow = QLabel("—")
        self.valMfcPct = QLabel("—")

        grid.addWidget(self.plotPressure, 0, 0)
        grid.addWidget(self.plotTemperature, 0, 1)
        grid.addWidget(self.valPressure, 1, 0)
        grid.addWidget(self.valTemperature, 1, 1)

        grid.addWidget(QLabel("Pressure before Alicat [bar]:"), 2, 0)
        grid.addWidget(self.valPressure2, 2, 1)

        grid.addWidget(self.plotAlicatFlow, 3, 0)
        grid.addWidget(self.plotMfcFlow, 3, 1)
        grid.addWidget(self.valAlicatFlow, 4, 0)
        grid.addWidget(self.valMfcFlow, 4, 1)

        grid.addWidget(self.plotMfcPct, 5, 0, 1, 2)
        grid.addWidget(QLabel("Main MFC valve [%FS]:"), 6, 0)
        grid.addWidget(self.valMfcPct, 6, 1)

        # Alicat small PT box
        self.alicatBox = QGroupBox("Alicat P/T (device units)")
        self.alicatBox.setStyleSheet(
            "QGroupBox { font-weight: 600; } QLabel { font-weight: 500; }"
        )
        gb = QGridLayout(self.alicatBox)
        gb.addWidget(QLabel("P:"), 0, 0)
        gb.addWidget(QLabel("T:"), 1, 0)
        self.lblAlicatP = QLabel("—")
        self.lblAlicatT = QLabel("—")
        gb.addWidget(self.lblAlicatP, 0, 1)
        gb.addWidget(self.lblAlicatT, 1, 1)
        grid.addWidget(self.alicatBox, 7, 0, 1, 2)

        grid.addWidget(QLabel("dP/dt [bar/s]:"), 8, 0)
        self.valueRoc = QLineEdit("0.0000")
        self.valueRoc.setReadOnly(True)
        grid.addWidget(self.valueRoc, 8, 1)

        # ---- Target MFC plot as dropdown ----
        targetHeader = QHBoxLayout()
        targetHeader.addWidget(QLabel("Target flow MFC:"), 0)
        targetHeader.addStretch(1)
        self.btnTargetMfcToggle = QPushButton("▶ Show Target MFC plot")
        self.btnTargetMfcToggle.setFlat(True)
        self.btnTargetMfcToggle.setMaximumWidth(200)
        self.btnTargetMfcToggle.clicked.connect(self._toggle_target_mfc_plot)
        targetHeader.addWidget(self.btnTargetMfcToggle)
        grid.addLayout(targetHeader, 9, 0, 1, 2)

        self.targetMfcDetails = QWidget()
        tg = QGridLayout(self.targetMfcDetails)

        self.plotTargetMfcFlow = pg.PlotWidget(title="Target MFC Flow")
        self.plotTargetMfcFlow.showGrid(x=True, y=True)
        self.plotTargetMfcFlow.setDownsampling(auto=True)
        self.plotTargetMfcFlow.setLabel("bottom", "Time", units="ms")
        self.cTargetMfc = self.plotTargetMfcFlow.plot([], pen=pg.mkPen("c", width=2))

        self.valTargetMfcFlow = QLabel("—")
        self.valTargetMfcPct = QLabel("—")

        tg.addWidget(self.plotTargetMfcFlow, 0, 0, 1, 2)
        tg.addWidget(QLabel("Target MFC Flow:"), 1, 0)
        tg.addWidget(self.valTargetMfcFlow, 1, 1)
        tg.addWidget(QLabel("Target MFC valve [%FS]:"), 2, 0)
        tg.addWidget(self.valTargetMfcPct, 2, 1)

        grid.addWidget(self.targetMfcDetails, 10, 0, 1, 2)
        self.targetMfcDetails.setVisible(False)

        return box

    def _toggle_target_mfc_plot(self):
        visible = not self.targetMfcDetails.isVisible()
        self.targetMfcDetails.setVisible(visible)
        self.btnTargetMfcToggle.setText(
            "▼ Hide Target MFC plot" if visible else "▶ Show Target MFC plot"
        )

    # ----- bottom controls (fixed) -----
    def _build_controls(self) -> QHBoxLayout:
        h = QHBoxLayout()
        self.btnStart = QPushButton("Start")
        self.btnStop = QPushButton("Stop")
        self.btnSnapshot = QPushButton("Capture Snapshot")
        self.btnRecord = QPushButton("Start Record")
        self.btnAoTest = QPushButton("AO Ramp Test 4→20 mA")

        self.btnStart.clicked.connect(self._start)
        self.btnStop.clicked.connect(self._stop)
        self.btnSnapshot.clicked.connect(self._snapshot)
        self.btnRecord.clicked.connect(self._toggle_record)
        self.btnAoTest.clicked.connect(self._start_ao_ramp)

        h.addWidget(self.btnStart)
        h.addWidget(self.btnStop)
        h.addWidget(self.btnSnapshot)
        h.addWidget(self.btnRecord)
        h.addWidget(self.btnAoTest)
        h.addStretch(1)
        return h

    def _update_datetime(self):
        self.valueDateTime.setText(time.strftime("%Y-%m-%d %H:%M:%S"))

    def _populate_mfc_combo(self):
        self.comboMfc.blockSignals(True)
        self.comboMfc.clear()
        for rec in self.mfcs:
            self.comboMfc.addItem(rec["name"])
        self.comboMfc.blockSignals(False)

    def _on_mfc_changed(self, idx: int):
        if 0 <= idx < len(self.mfcs):
            rec = self.mfcs[idx]
            self.valueMfcFs.setText(f'{rec["full_scale_slpm"]:.3f}')
            self.valueMfcGasRated.setText(rec["rated_gas"])
            self.valueMfcSpecP.setText(
                f'{rec["spec_p_in_bar"]:.2f} → {rec["spec_p_out_bar"]:.2f} bar'
            )

    def _apply_setpoint(self):
        self.applied_setpoint = self.spinSetpoint.value()
        self.lblAppliedSetpoint.setText(f"Applied: {self.applied_setpoint} %")
        self._update_pending_style(self.spinSetpoint.value())
        try:
            self.mfc_worker.set_setpoint_pct(
                MFC_ADDRESS_MAIN, self.applied_setpoint
            )
        except Exception:
            pass
        self.statusBar().showMessage(
            f"Main MFC setpoint applied: {self.applied_setpoint} %", 2000
        )

    def _zero_mfc(self):
        self.applied_setpoint = 0
        self.spinSetpoint.setValue(0)
        self.lblAppliedSetpoint.setText("Applied: 0 %")
        self.lblPendingSetpoint.setText("Pending: 0 %")
        self._update_pending_style(0)
        try:
            self.mfc_worker.set_setpoint_pct(
                MFC_ADDRESS_MAIN, 0.0
            )
        except Exception:
            pass
        self.statusBar().showMessage("Main MFC setpoint forced to 0 %", 2000)

    def _apply_target_mfc_setpoint(self):
        sp = self.spinTargetMfcSetpoint.value()
        try:
            self.mfc_worker.set_setpoint_pct(MFC_ADDRESS_TARGET, sp)
        except Exception:
            pass
        self.statusBar().showMessage(
            f"Target MFC setpoint applied: {sp} %", 2000
        )

    def _zero_target_mfc(self):
        self.spinTargetMfcSetpoint.setValue(0)
        try:
            self.mfc_worker.set_setpoint_pct(MFC_ADDRESS_TARGET, 0.0)
        except Exception:
            pass
        self.statusBar().showMessage("Target MFC setpoint forced to 0 %", 2000)

    def _update_pending_style(self, pending_val: int):
        self.lblPendingSetpoint.setStyleSheet(
            "" if pending_val == self.applied_setpoint
            else "color: orange; font-weight: 600;"
        )

    def _on_temp(self, temp_c: float):
        self.last_temp = float(temp_c)
        self.valTemperature.setText(f"{temp_c:.2f} °C")

    def _on_pressure(self, pressure_bar: float, raw_val: float):
        self.last_pressure = float(pressure_bar)
        self.valPressure.setText(f"{pressure_bar:.3f} bar")

    def _on_pressure2(self, pressure_bar: float, raw_val: float):
        self.last_pressure2 = float(pressure_bar)
        self.valPressure2.setText(f"{pressure_bar:.3f} bar")

    def _on_mfc_flow(self, flow_eng: float, unit: str):
        prev = self.last_mfc_unit
        self.last_mfc_flow_eng = float(flow_eng)
        if unit:
            self.last_mfc_unit = unit
        self.valMfcFlow.setText(
            f"{flow_eng:.3f} {self.last_mfc_unit or ''}".strip()
        )
        if unit and unit != prev:
            self.plotMfcFlow.setTitle(f"Main MFC Flow [{unit}]")

    def _on_mfc_pct(self, pct: float):
        self.last_mfc_pct = float(pct)
        self.valMfcPct.setText(f"{pct:.2f} %FS")

    def _on_target_mfc_flow(self, flow_eng: float, unit: str):
        prev = self.last_target_mfc_unit
        self.last_target_mfc_flow_eng = float(flow_eng)
        if unit:
            self.last_target_mfc_unit = unit
        self.valTargetMfcFlow.setText(
            f"{flow_eng:.3f} {self.last_target_mfc_unit or ''}".strip()
        )
        if unit and unit != prev:
            self.plotTargetMfcFlow.setTitle(f"Target MFC Flow [{unit}]")

    def _on_target_mfc_pct(self, pct: float):
        self.last_target_mfc_pct = float(pct)
        self.valTargetMfcPct.setText(f"{pct:.2f} %FS")

    def _on_alicat_flow(self, flow_eng: float, unit: str):
        prev = self.last_alicat_unit
        self.last_alicat_flow = float(flow_eng)
        if unit:
            self.last_alicat_unit = unit
        label = f"{flow_eng:.3f} {self.last_alicat_unit}".strip()
        self.valAlicatFlow.setText(label)
        if unit and unit != prev:
            self.plotAlicatFlow.setTitle(f"Alicat Flow [{unit}]")

    def _on_alicat_pt(self, p_val: float, t_val: float):
        self.last_alicat_P = float(p_val)
        self.last_alicat_T = float(t_val)
        self.lblAlicatP.setText(f"{p_val:.3f}")
        self.lblAlicatT.setText(f"{t_val:.2f} °C")

    def _on_status(self, msg: str):
        self.statusBar().showMessage(msg, 2000)

    def _on_error(self, msg: str):
        self.statusBar().showMessage(f"Error: {msg}", 4000)
        self.errorBanner.setText(msg[:80])

    def _plot_xy(self, curve, x_list, y_list):
        n = min(len(x_list), len(y_list))
        if n > 0:
            curve.setData(x_list[-n:], y_list[-n:])
        else:
            curve.setData([], [])

    def _control_mode_str(self) -> str:
        if self.autotune_active:
            return "AUTOTUNE"
        if self.pid_enabled:
            return "PID"
        return "MANUAL"

    def _compute_dpdt(self) -> Optional[float]:
        k = 20
        if len(self.hist_pressure) > k and len(self.history_t) > k:
            dp = self.hist_pressure[-1] - self.hist_pressure[-k]
            dt_ms = self.history_t[-1] - self.history_t[-k]
            if dt_ms > 0:
                dt_s = dt_ms / 1000.0
                return dp / dt_s
        return None

    # ----- GUI timer -----
    def _tick(self):
        self._ensure_index_tick()

        if self.last_pressure is not None:
            self.hist_pressure.append(self.last_pressure)
        if self.last_pressure2 is not None:
            self.hist_pressure2.append(self.last_pressure2)
        if self.last_temp is not None:
            self.hist_temp.append(self.last_temp)

        if self.last_alicat_flow is not None:
            self.hist_alicat.append(self.last_alicat_flow)
        if self.last_mfc_flow_eng is not None:
            self.hist_mfc_flow.append(self.last_mfc_flow_eng)
        if self.last_mfc_pct is not None:
            self.hist_mfc_pct.append(self.last_mfc_pct)
        if self.last_target_mfc_flow_eng is not None:
            self.hist_target_mfc_flow.append(self.last_target_mfc_flow_eng)
        if self.last_target_mfc_pct is not None:
            self.hist_target_mfc_pct.append(self.last_target_mfc_pct)

        N = 2000
        for buf_name in (
            "history_t",
            "hist_pressure",
            "hist_pressure2",
            "hist_temp",
            "hist_alicat",
            "hist_mfc_flow",
            "hist_mfc_pct",
            "hist_target_mfc_flow",
            "hist_target_mfc_pct",
        ):
            buf = getattr(self, buf_name)
            if len(buf) > N:
                setattr(self, buf_name, buf[-N:])

        self._plot_xy(self.cPressure, self.history_t, self.hist_pressure)
        self._plot_xy(self.cPressure2, self.history_t, self.hist_pressure2)
        self._plot_xy(self.cTemp, self.history_t, self.hist_temp)
        self._plot_xy(self.cAlicat, self.history_t, self.hist_alicat)
        self._plot_xy(self.cMfc, self.history_t, self.hist_mfc_flow)
        self._plot_xy(self.cMfcPct, self.history_t, self.hist_mfc_pct)
        self._plot_xy(self.cTargetMfc, self.history_t, self.hist_target_mfc_flow)

        dpdt_val = self._compute_dpdt()
        if dpdt_val is not None:
            self.valueRoc.setText(f"{dpdt_val:.4f}")
        else:
            self.valueRoc.setText("0.0000")

        # Auto-tune relay
        if self.autotune_active and self.last_pressure is not None and self._ao_available:
            now = time.monotonic()
            if self.autotune_state and self.autotune_state.start_time is not None:
                t_rel = now - self.autotune_state.start_time
            else:
                t_rel = 0.0

            sp = (
                self.autotune_state.sp_bar
                if self.autotune_state is not None
                else self.spinPidSetpoint.value()
            )
            center = self.autotune_state.center_ma
            amp = self.autotune_state.amp_ma

            if self.last_pressure > sp:
                u_ma = center + amp
            else:
                u_ma = center - amp

            self._set_ao_current_ma(u_ma)
            if self.autotune_state is not None:
                self.autotune_state.data.append((t_rel, self.last_pressure, u_ma))

        elif self.pid_enabled and self.last_pressure is not None and self._ao_available:
            now = time.monotonic()
            if self.pid_last_time is None:
                dt = self.timer.interval() / 1000.0
            else:
                dt = now - self.pid_last_time
            self.pid_last_time = now

            self.pid.kp = self.spinKp.value()
            self.pid.ki = self.spinKi.value()
            self.pid.kd = self.spinKd.value()
            self.pid.out_min = self.spinPidMinMa.value()
            self.pid.out_max = self.spinPidMaxMa.value()

            sp_bar = self.spinPidSetpoint.value()
            pv_bar = self.last_pressure

            out_ma = self.pid.compute(sp_bar, pv_bar, dt)
            self._set_ao_current_ma(out_ma)

        if self.recording:
            self._record_current_row(dpdt_val)

    def _ensure_index_tick(self):
        self.t_ms += self.timer.interval()
        if (not self.history_t) or (self.history_t[-1] != self.t_ms):
            self.history_t.append(self.t_ms)

    # ----- CSV logging -----
    def _ensure_snapshot_path_and_header(self):
        if self._snapshot_path is not None and self._csv_fieldnames is not None:
            return
        mfc_name = self.comboMfc.currentText() or "MFC"
        fname = f"{_sanitize_filename(mfc_name)}_{_format_ts_for_filename()}.csv"
        self._snapshot_path = Path(fname)

        self._hdr_alicat_flow = (
            f"alicat_flow ({self.last_alicat_unit or 'unknown'})"
        )
        self._hdr_mfc_flow = f"mfc_flow ({self.last_mfc_unit or 'unknown'})"
        self._hdr_target_mfc_flow = (
            f"target_mfc_flow ({self.last_target_mfc_unit or 'unknown'})"
        )

        self._csv_fieldnames = [
            "timestamp",
            "mfc_inlet_bar",
            "mfc_selected",
            "working_fluid",
            "setpoint_pending_percent",
            "setpoint_applied_percent",
            "mfc_valve_pct",
            "target_mfc_valve_pct",
            "pressure_bar",
            "pressure_before_alicat_bar",
            "temperature_C",
            "alicat_pressure",
            "alicat_temperature_C",
            self._hdr_alicat_flow,
            self._hdr_mfc_flow,
            self._hdr_target_mfc_flow,
            "dpdt_bar_per_s",
            "pid_enabled",
            "pid_setpoint_bar",
            "pid_kp",
            "pid_ki",
            "pid_kd",
            "pid_output_ma",
            "control_mode",
        ]

        with self._snapshot_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self._csv_fieldnames)
            w.writeheader()

    def _build_log_row(self, dpdt_val: Optional[float]) -> Dict[str, Any]:
        return {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mfc_inlet_bar": float(f"{self.spinMfcInletP.value():.2f}"),
            "mfc_selected": self.comboMfc.currentText(),
            "working_fluid": self.comboFluid.currentText(),
            "setpoint_pending_percent": int(self.spinSetpoint.value()),
            "setpoint_applied_percent": int(self.applied_setpoint),
            "mfc_valve_pct": (
                None if self.last_mfc_pct is None
                else float(f"{self.last_mfc_pct:.3f}")
            ),
            "target_mfc_valve_pct": (
                None if self.last_target_mfc_pct is None
                else float(f"{self.last_target_mfc_pct:.3f}")
            ),
            "pressure_bar": (
                None if self.last_pressure is None
                else float(f"{self.last_pressure:.5f}")
            ),
            "pressure_before_alicat_bar": (
                None if self.last_pressure2 is None
                else float(f"{self.last_pressure2:.5f}")
            ),
            "temperature_C": (
                None if self.last_temp is None
                else float(f"{self.last_temp:.3f}")
            ),
            "alicat_pressure": (
                None if self.last_alicat_P is None
                else float(f"{self.last_alicat_P:.5f}")
            ),
            "alicat_temperature_C": (
                None if self.last_alicat_T is None
                else float(f"{self.last_alicat_T:.3f}")
            ),
            self._hdr_alicat_flow: (
                None if self.last_alicat_flow is None
                else float(f"{self.last_alicat_flow:.6f}")
            ),
            self._hdr_mfc_flow: (
                None if self.last_mfc_flow_eng is None
                else float(f"{self.last_mfc_flow_eng:.6f}")
            ),
            self._hdr_target_mfc_flow: (
                None if self.last_target_mfc_flow_eng is None
                else float(f"{self.last_target_mfc_flow_eng:.6f}")
            ),
            "dpdt_bar_per_s": (
                None if dpdt_val is None else float(f"{dpdt_val:.4f}")
            ),
            "pid_enabled": int(self.pid_enabled),
            "pid_setpoint_bar": float(f"{self.spinPidSetpoint.value():.5f}"),
            "pid_kp": float(f"{self.spinKp.value():.5f}"),
            "pid_ki": float(f"{self.spinKi.value():.5f}"),
            "pid_kd": float(f"{self.spinKd.value():.5f}"),
            "pid_output_ma": (
                None if not self.valuePidOutputMa.text()
                else float(self.valuePidOutputMa.text())
            ),
            "control_mode": self._control_mode_str(),
        }

    def _write_log_row(self, row: Dict[str, Any]):
        if self._snapshot_path is None or self._csv_fieldnames is None:
            return
        with self._snapshot_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self._csv_fieldnames)
            w.writerow(row)

    def _snapshot(self):
        self._ensure_snapshot_path_and_header()
        dpdt_val = self._compute_dpdt()
        row = self._build_log_row(dpdt_val)
        self._write_log_row(row)
        self.statusBar().showMessage(
            f"Snapshot saved → {self._snapshot_path.name}", 3000
        )

    def _record_current_row(self, dpdt_val: Optional[float]):
        self._ensure_snapshot_path_and_header()
        row = self._build_log_row(dpdt_val)
        self._write_log_row(row)

    def _toggle_record(self):
        if not self.recording:
            self._start_record()
        else:
            self._stop_record()

    def _start_record(self):
        self._ensure_snapshot_path_and_header()
        self.recording = True
        self.btnRecord.setText("Stop Record")
        self.statusBar().showMessage(
            f"Recording to {self._snapshot_path.name}", 3000
        )

    def _stop_record(self):
        self.recording = False
        self.btnRecord.setText("Start Record")
        self.statusBar().showMessage("Recording stopped", 3000)

    # ----- start/stop / AO test -----
    def _start(self):
        if self.running:
            return
        self.running = True
        self.statusBar().showMessage("Acquisition started")
        if not self.tf_thread.isRunning():
            self.tf_thread.start()
        if not self.mfc_thread.isRunning():
            self.mfc_thread.start()
        if not self.alicat_thread.isRunning():
            self.alicat_thread.start()
        self.timer.start()

    def _stop(self):
        if not self.running:
            return
        self.running = False
        self.pid_enabled = False
        self.autotune_active = False
        self.recording = False
        self.btnRecord.setText("Start Record")
        self.statusBar().showMessage("Acquisition stopped")
        self.timer.stop()

        # safety zero MFCs
        try:
            self.mfc_worker.set_setpoint_pct(0.0)
        except Exception:
            pass
        try:
            self.target_mfc_worker.set_setpoint_pct(0.0)
        except Exception:
            pass

        if self.tf_thread.isRunning():
            self.tf_worker.stop()
            self.tf_thread.quit()
            self.tf_thread.wait(2000)
        if self.mfc_thread.isRunning():
            self.mfc_worker.stop()
            self.mfc_thread.quit()
            self.mfc_thread.wait(2000)
        if self.alicat_thread.isRunning():
            self.alicat_worker.stop()
            self.alicat_thread.quit()
            self.alicat_thread.wait(2000)

    def _start_ao_ramp(self):
        if self.pid_enabled or self.autotune_active:
            QMessageBox.warning(
                self,
                "Control active",
                "Disable PID and Auto-Tune before running the AO ramp test.",
            )
            return
        if AoClass is None or IPConnection is None:
            QMessageBox.warning(
                self,
                "AO not available",
                "Tinkerforge Industrial Analog Out 2.0 bindings not available.",
            )
            return
        if not UID_ANALOG_OUT or UID_ANALOG_OUT in ("YOUR_AO_UID",):
            QMessageBox.warning(
                self,
                "AO UID not set",
                "Set UID_ANALOG_OUT in the config section.",
            )
            return
        if self.ao_thread is not None and self.ao_thread.isRunning():
            QMessageBox.information(
                self, "AO test", "AO ramp test is already running."
            )
            return

        self.ao_thread = QThread(self)
        self.ao_worker = AoDiagWorker(TF_HOST, TF_PORT, UID_ANALOG_OUT)
        self.ao_worker.moveToThread(self.ao_thread)
        self.ao_thread.started.connect(self.ao_worker.run)
        self.ao_worker.status.connect(self._on_status)
        self.ao_worker.error.connect(self._on_error)
        self.ao_worker.finished.connect(self._ao_finished)
        self.ao_thread.start()
        self.statusBar().showMessage(
            "AO ramp test started (4 → 20 mA)…", 3000
        )

    def _ao_finished(self):
        if self.ao_thread is not None:
            try:
                if self.ao_thread.isRunning():
                    self.ao_thread.quit()
                    self.ao_thread.wait(2000)
            except Exception:
                pass
        self.statusBar().showMessage("AO ramp test finished.", 3000)

    def _open_manage_mfcs(self):
        dlg = ManageMfcDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            rec = dlg.get_record()
            if any(m["name"] == rec["name"] for m in self.mfcs):
                QMessageBox.warning(
                    self,
                    "Duplicate name",
                    f'An MFC named "{rec["name"]}" already exists.',
                )
                return
            self.mfcs.append(rec)
            save_mfcs(self.mfcs)
            self._populate_mfc_combo()
            self.comboMfc.setCurrentIndex(self.comboMfc.count() - 1)

    def closeEvent(self, event):
        try:
            self.mfc_worker.set_setpoint_pct(0.0)
        except Exception:
            pass
        try:
            self.target_mfc_worker.set_setpoint_pct(0.0)
        except Exception:
            pass
        for th, wk_stop in (
            (self.alicat_thread, self.alicat_worker.stop),
            (self.mfc_thread, self.mfc_worker.stop),
            (self.tf_thread, self.tf_worker.stop),
        ):
            try:
                wk_stop()
                if th.isRunning():
                    th.quit()
                    th.wait(2000)
            except Exception:
                pass

        try:
            if self.ao_thread is not None and self.ao_thread.isRunning():
                self.ao_thread.quit()
                self.ao_thread.wait(2000)
        except Exception:
            pass
        try:
            if self.ao_ipcon is not None:
                self.ao_ipcon.disconnect()
        except Exception:
            pass

        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    pg.setConfigOption("background", "w")
    pg.setConfigOption("foreground", "k")
    w = MainWindow()
    w.show()
    sys.exit(app.exec())
