#!/usr/bin/env python3
# testrig_ui.py — CLEAN (no simulated/demo signals) + Alicat P/T box + CSV P/T

import sys, csv, json, time, re
from pathlib import Path
from typing import Dict, Any, List, Optional

from PyQt6.QtCore import Qt, QTimer, QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QGroupBox, QDoubleSpinBox, QSpinBox, QSlider, QComboBox, QPushButton,
    QLineEdit, QMessageBox, QDialog, QFormLayout, QDialogButtonBox
)
import pyqtgraph as pg

# ----------------- USER CONFIG -----------------
# Bronkhorst (PROPAR)
MFC_COM     = "COM8"   # <-- set your COM port
MFC_ADDRESS = 4      # <-- set your PROPAR node address

# Alicat (RS-232 ASCII)
ALICAT_COM  = "COM5"   # <-- set your COM port
ALICAT_ADDR = "M"      # <-- likely "A" unless changed

# Choose which Alicat flow to display/log: 'mass' or 'vol'
ALICAT_FIELD = "mass"   # 'mass' -> MASS column; 'vol' -> VOL column

# Tinkerforge
TF_HOST = "localhost"
TF_PORT = 4223
UID_THERMOCOUPLE = "2eFZ"  # <-- set your UID
UID_ANALOG       = "28di"  # <-- set your UID

# Pressure input scaling (Industrial Analog In 2.0)
PRESSURE_MODE = "voltage"
PRESSURE_CHANNEL = 0   # 0 or 1

# --- Pressure sensor two-point calibration (ABSOLUTE pressure) ---
V_ZERO        = 0.000   # volts at 0 bar(abs)
V_FULL_SCALE  = 10.000  # volts at full-scale pressure
P_FULL_SCALE  = 16.000  # bar(abs) at full-scale
PRESSURE_SMOOTH_ALPHA = 0.10

MFCS_DB_PATH = Path("mfcs.json")
# -----------------------------------------------

# Detect units like "... M-50SLPM ..." or "... MC-100SCCM ..."
MODEL_RE = re.compile(r"\b(MC?|PC|BC|MB|MCRL)-?(\d+(?:\.\d+)?)(SCCM|SLPM|NLPM|LPM)\b", re.IGNORECASE)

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
    try:
        span_mA = (I_FULL_SCALE_mA - I_ZERO_mA)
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
        {"name": "MFC_10SLPM_Air", "full_scale_slpm": 10.0, "rated_gas": "Air", "spec_p_in_bar": 2.0, "spec_p_out_bar": 1.0},
    ]

def save_mfcs(mfcs: List[Dict[str, Any]]):
    MFCS_DB_PATH.write_text(json.dumps(mfcs, indent=2), encoding="utf-8")


class ManageMfcDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Manage MFCs — Add New")
        self.name = QLineEdit()
        self.full_scale = QDoubleSpinBox(); self.full_scale.setRange(0.1, 1_000.0); self.full_scale.setDecimals(2); self.full_scale.setValue(10.0)
        self.rated_gas = QComboBox(); self.rated_gas.addItems(["Air", "CH4", "Hydrogen", "Nitrogen"])
        self.p_in = QDoubleSpinBox(); self.p_in.setRange(0.0, 100.0); self.p_in.setDecimals(2); self.p_in.setValue(2.0)
        self.p_out = QDoubleSpinBox(); self.p_out.setRange(0.0, 100.0); self.p_out.setDecimals(2); self.p_out.setValue(1.0)

        form = QFormLayout()
        form.addRow("Name (unique):", self.name)
        form.addRow("Full Scale [SLPM]:", self.full_scale)
        form.addRow("Rated Gas:", self.rated_gas)
        form.addRow("Spec Pressure In [bar]:", self.p_in)
        form.addRow("Spec Pressure Out [bar]:", self.p_out)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject)

        root = QVBoxLayout(self); root.addLayout(form); root.addWidget(buttons)

    def get_record(self) -> Dict[str, Any]:
        return {
            "name": self.name.text().strip() or f"MFC_{int(time.time())}",
            "full_scale_slpm": float(self.full_scale.value()),
            "rated_gas": self.rated_gas.currentText(),
            "spec_p_in_bar": float(self.p_in.value()),
            "spec_p_out_bar": float(self.p_out.value()),
        }


class TinkerforgeWorker(QObject):
    temperature_updated = pyqtSignal(float)        # °C
    pressure_updated    = pyqtSignal(float, float) # (bar, raw V or mA)
    status              = pyqtSignal(str)
    error               = pyqtSignal(str)

    def __init__(self, poll_ms=200, parent=None):
        super().__init__(parent)
        self.poll_ms = poll_ms
        self._running = False
        self._ipcon: Optional["IPConnection"] = None
        self._tc = None
        self._dain = None

    def loop(self):
        if IPConnection is None:
            self.error.emit("Tinkerforge library not available.")
            return
        try:
            self._ipcon = IPConnection(); self._ipcon.connect(TF_HOST, TF_PORT)
            if ThermoClass is not None and UID_THERMOCOUPLE != "YOUR_TC_UID":
                self._tc = ThermoClass(UID_THERMOCOUPLE, self._ipcon)
            else:
                self.error.emit("Thermocouple UID not set.")
            if DualAinClass is not None and UID_ANALOG != "YOUR_AIN_UID":
                self._dain = DualAinClass(UID_ANALOG, self._ipcon)
            else:
                self.error.emit("Dual Analog In UID not set.")
            self.status.emit("Tinkerforge connected.")
        except Exception as e:
            self.error.emit(f"TF connect error: {e}")
            return

        self._running = True
        while self._running:
            t0 = time.time()
            # temperature
            try:
                if self._tc is None: raise RuntimeError("Thermocouple not configured.")
                tc_raw = self._tc.get_temperature()  # centi-°C
                temp_c = tc_raw / 100.0
                self.temperature_updated.emit(float(temp_c))
            except Exception as e:
                self.error.emit(f"Thermocouple read error: {e}")

            # ---- Pressure (Industrial Dual Analog In 2.0) ----
            try:
                if self._dain is None:
                    raise RuntimeError("Dual Analog In not configured.")

                ch = int(PRESSURE_CHANNEL)

                if PRESSURE_MODE.lower() == "voltage":
                    mv = self._dain.get_voltage(ch)  # mV
                    v = mv / 1000.0  # V
                    p_bar = volts_to_bar_abs(v)
                else:  # "current"
                    ua = self._dain.get_current(ch)  # µA
                    ma = ua / 1000.0  # mA
                    p_bar = milliamps_to_bar_abs(ma)
                    v = ma  # report raw as mA below

                # optional smoothing
                if PRESSURE_SMOOTH_ALPHA and hasattr(self, "_p_smooth"):
                    self._p_smooth = (
                        (1.0 - PRESSURE_SMOOTH_ALPHA) * getattr(self, "_p_smooth")
                        + PRESSURE_SMOOTH_ALPHA * p_bar
                    )
                else:
                    self._p_smooth = p_bar

                self.pressure_updated.emit(float(self._p_smooth), float(v))

            except Exception as e:
                self.error.emit(f"AnalogIn read error: {e}")

            time.sleep(max(0.0, (self.poll_ms/1000.0) - (time.time()-t0)))

        try:
            if self._ipcon: self._ipcon.disconnect()
        except Exception:
            pass
        self.status.emit("Tinkerforge disconnected.")

    def stop(self):
        self._running = False


class MfcWorker(QObject):
    """Bronkhorst MFC via PROPAR: emits %FS and engineering flow (with unit)."""
    flow_updated = pyqtSignal(float, str)   # (flow_eng, unit_str)
    pct_updated  = pyqtSignal(float)        # %FS
    status       = pyqtSignal(str)
    error        = pyqtSignal(str)

    PAR_SP_PCT   = 9
    PAR_MEAS_PCT = 8
    PAR_MEAS_ENG = 205
    PAR_UNIT_STR = 129

    def __init__(self, port: str, address: int, poll_ms: int = 200, parent=None):
        super().__init__(parent)
        self.port = port
        self.addr = address
        self.poll_ms = poll_ms
        self._running = False
        self._dev = None
        self._unit = ""

    def _to_str(self, x) -> str:
        if isinstance(x, (bytes, bytearray)):
            try: return x.decode("ascii", "ignore")
            except Exception: return repr(x)
        return str(x)

    def _to_float(self, x, default=None):
        try:
            if isinstance(x, (tuple, list)) and x:
                return float(self._to_str(x[0]).strip())
            return float(self._to_str(x).strip())
        except Exception:
            return default

    def _to_int(self, x, default=None):
        try:
            if isinstance(x, (tuple, list)) and x:
                return int(float(self._to_str(x[0]).strip()))
            return int(float(self._to_str(x).strip()))
        except Exception:
            return default

    def loop(self):
        if propar is None:
            self.error.emit("propar not installed.")
            return
        try:
            self._dev = propar.instrument(self.port, self.addr)
            self.status.emit(f"MFC connected on {self.port}, addr {self.addr}.")
            self.flow_updated.emit(0.0, self._unit)
            self.pct_updated.emit(0.0)
        except Exception as e:
            self.error.emit(f"MFC connect error: {e}")
            return

        try:
            u = self._dev.readParameter(self.PAR_UNIT_STR)
            u = self._to_str(u).strip()
            if u: self._unit = u
        except Exception:
            pass

        self._running = True
        while self._running:
            t0 = time.time()

            try:
                raw_pct = self._dev.readParameter(self.PAR_MEAS_PCT)
                counts = self._to_int(raw_pct, default=None)
                self.pct_updated.emit(counts_to_pct(counts) if counts is not None else 0.0)
            except Exception as e:
                self.error.emit(f"MFC read %FS error: {e}")
                self.pct_updated.emit(0.0)

            flow_val = 0.0
            try:
                raw_flow = self._dev.readParameter(self.PAR_MEAS_ENG)
                v = self._to_float(raw_flow, default=None)
                if v is not None:
                    flow_val = v
            except Exception as e:
                self.error.emit(f"MFC read flow error: {e}")

            try:
                u = self._dev.readParameter(self.PAR_UNIT_STR)
                u = self._to_str(u).strip()
                if u:
                    self._unit = u
            except Exception:
                pass

            self.flow_updated.emit(float(flow_val), self._unit)

            time.sleep(max(0.0, (self.poll_ms/1000.0) - (time.time()-t0)))

        self._safe_zero()

    def set_setpoint_pct(self, pct: float):
        if self._dev is None: return
        try:
            self._dev.writeParameter(self.PAR_SP_PCT, pct_to_counts(pct))
        except Exception as e:
            self.error.emit(f"MFC write % error: {e}")

    def stop(self): self._running = False

    def _safe_zero(self):
        try:
            if self._dev:
                self._dev.writeParameter(self.PAR_SP_PCT, pct_to_counts(0.0))
                self.status.emit("MFC setpoint → 0% (safety).")
        except Exception:
            pass


class AlicatWorker(QObject):
    """Alicat RS-232 ASCII reader (read-only)."""
    flow_updated = pyqtSignal(float, str)    # (flow, unit)
    pt_updated   = pyqtSignal(float, float)  # (pressure, temperature)
    status       = pyqtSignal(str)
    error        = pyqtSignal(str)

    # field: 'mass' uses index 4, 'vol' uses index 3 in the standard Alicat layout
    def __init__(self, port: str, address: str = "A", poll_ms: int = 200, field: str = "mass", parent=None):
        super().__init__(parent)
        self.port = port
        self.addr = address
        self.poll_ms = poll_ms
        self.field = field if field in ("mass", "vol") else "mass"
        self._running = False
        self.ser = None
        self._unit = ""   # SLPM/SCCM/NLPM/LPM (parsed from model string)
        self._p_unit = "" # (device units, not guaranteed available)
        self._t_unit = "°C"

    def _writeln(self, s: str):
        self.ser.write(s.encode("ascii"))
        self.ser.flush()

    def _readline(self) -> str:
        raw = self.ser.readline()
        return raw.decode("ascii", errors="ignore").strip()

    def _detect_unit_from_model(self):
        """Query manufacturer/info and try to infer flow unit from model (e.g., 'M-50SLPM')."""
        try:
            self._writeln(f"{self.addr}??M*\r")
            time.sleep(0.05)
            line = self._readline()
            m = MODEL_RE.search(line)
            if m:
                self._unit = m.group(3).upper()  # SCCM/SLPM/NLPM/LPM
                self.status.emit(f"Alicat model detected: {m.group(0)} → units={self._unit}")
        except Exception as e:
            self.error.emit(f"Alicat unit detect error: {e}")

    def loop(self):
        if serial is None:
            self.error.emit("pyserial not installed.")
            return
        try:
            self.ser = serial.Serial(self.port, 19200, bytesize=8, parity=serial.PARITY_NONE,
                                     stopbits=1, timeout=0.4)
            self.ser.setDTR(True); self.ser.setRTS(True)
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
                self.ser.reset_input_buffer(); self.ser.reset_output_buffer()
                self._writeln(self.addr + "\r")
                line = self._readline()
                tokens = line.split()

                if not tokens or tokens[0][0:1].upper() != self.addr.upper():
                    raise RuntimeError(f"Bad frame: '{line}'")

                # P and T (device units)
                p = None
                t = None
                if len(tokens) > 2:
                    try:   p = float(tokens[1])
                    except: p = None
                    try:   t = float(tokens[2])
                    except: t = None
                if (p is not None) and (t is not None):
                    self.pt_updated.emit(p, t)

                # Flow (vol or mass)
                flow = None
                if len(tokens) > idx:
                    try: flow = float(tokens[idx])
                    except Exception: pass
                if flow is not None:
                    self.flow_updated.emit(flow, self._unit or "")
                else:
                    self.flow_updated.emit(0.0, self._unit or "")

            except Exception as e:
                self.error.emit(f"Alicat read error: {e}")

            time.sleep(max(0.0, (self.poll_ms/1000.0) - (time.time()-t0)))

        try:
            if self.ser: self.ser.close()
        except Exception:
            pass
        self.status.emit("Alicat disconnected.")

    def stop(self):
        self._running = False


# -------- helpers for CSV naming/headers --------
def _sanitize_filename(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (s or "").strip()) or "MFC"

def _format_ts_for_filename() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Test Rig UI — PyQt6 (TF + Bronkhorst %FS + Alicat)")
        self.resize(1280, 900)

        # state
        self.mfcs = load_mfcs()
        self.running = False
        self.t = 0
        self.history_t = []
        self.hist_pressure = []
        self.hist_temp = []
        self.hist_alicat = []
        self.hist_mfc_flow = []

        # latest readings
        self.last_temp: Optional[float] = None
        self.last_pressure: Optional[float] = None
        self.last_mfc_flow_eng: Optional[float] = None
        self.last_mfc_unit: str = ""
        self.last_mfc_pct: Optional[float] = None
        self.last_alicat_flow: Optional[float] = None
        self.last_alicat_unit: str = ""
        self.last_alicat_P: Optional[float] = None   # NEW
        self.last_alicat_T: Optional[float] = None   # NEW

        # CSV runtime artifacts
        self._snapshot_path: Optional[Path] = None
        self._csv_fieldnames: Optional[List[str]] = None
        self._hdr_alicat_flow: Optional[str] = None
        self._hdr_mfc_flow: Optional[str] = None

        central = QWidget(self); self.setCentralWidget(central)

        # ---- error banner ----
        self.errorBanner = QLabel("")
        self.errorBanner.setStyleSheet("color: #b00020; font-weight: 600;")
        self.statusBar().addPermanentWidget(self.errorBanner)

        vroot = QVBoxLayout(central)
        vroot.addWidget(self._build_inputs_group())
        vroot.addWidget(self._build_plots_group())
        vroot.addLayout(self._build_controls())

        # timers/threads
        self.timer = QTimer(self); self.timer.setInterval(50); self.timer.timeout.connect(self._tick)

        self.tf_thread = QThread(self)
        self.tf_worker = TinkerforgeWorker(poll_ms=200)
        self.tf_worker.moveToThread(self.tf_thread)
        self.tf_thread.started.connect(self.tf_worker.loop)
        self.tf_worker.temperature_updated.connect(self._on_temp)
        self.tf_worker.pressure_updated.connect(self._on_pressure)
        self.tf_worker.status.connect(self._on_status)
        self.tf_worker.error.connect(self._on_error)

        self.mfc_thread = QThread(self)
        self.mfc_worker = MfcWorker(port=MFC_COM, address=MFC_ADDRESS, poll_ms=200)
        self.mfc_worker.moveToThread(self.mfc_thread)
        self.mfc_thread.started.connect(self.mfc_worker.loop)
        self.mfc_worker.flow_updated.connect(self._on_mfc_flow)
        self.mfc_worker.pct_updated.connect(self._on_mfc_pct)
        self.mfc_worker.status.connect(self._on_status)
        self.mfc_worker.error.connect(self._on_error)

        self.alicat_thread = QThread(self)
        self.alicat_worker = AlicatWorker(port=ALICAT_COM, address=ALICAT_ADDR, poll_ms=200, field=ALICAT_FIELD)
        self.alicat_worker.moveToThread(self.alicat_thread)
        self.alicat_thread.started.connect(self.alicat_worker.loop)
        self.alicat_worker.flow_updated.connect(self._on_alicat_flow)
        self.alicat_worker.pt_updated.connect(self._on_alicat_pt)  # NEW
        self.alicat_worker.status.connect(self._on_status)
        self.alicat_worker.error.connect(self._on_error)

        self._populate_mfc_combo()
        self._on_mfc_changed(self.comboMfc.currentIndex())
        self._update_datetime()
        self.clock = QTimer(self); self.clock.setInterval(1000); self.clock.timeout.connect(self._update_datetime); self.clock.start()

        # Pending vs applied setpoint
        self.applied_setpoint = self.spinSetpoint.value()
        self.lblAppliedSetpoint.setText(f"Applied: {self.applied_setpoint} %")
        self.lblPendingSetpoint.setText(f"Pending: {self.spinSetpoint.value()} %")
        self.spinSetpoint.valueChanged.connect(self._update_pending_style)
        self._update_pending_style(self.spinSetpoint.value())
        self.btnApplySetpoint.clicked.connect(self._apply_setpoint)

        if propar is None:
            QMessageBox.critical(self, "Bronkhorst driver missing",
                                 "Python module 'propar' is not installed in this environment.\n"
                                 "Install it and restart the app.")
        self.statusBar().showMessage(f"Bronkhorst: port={MFC_COM} addr={MFC_ADDRESS}", 4000)

    # ----- UI builders -----
    def _build_inputs_group(self) -> QGroupBox:
        box = QGroupBox("Inputs & Setup")
        grid = QGridLayout(box)
        r = 0

        grid.addWidget(QLabel("Date/Time:"), r, 0)
        self.valueDateTime = QLabel("--/--/---- --:--:--"); grid.addWidget(self.valueDateTime, r, 1, 1, 2); r += 1

        grid.addWidget(QLabel("MFC Inlet Pressure [bar]:"), r, 0)
        self.spinMfcInletP = QDoubleSpinBox(); self.spinMfcInletP.setRange(0, 100); self.spinMfcInletP.setDecimals(2); self.spinMfcInletP.setSingleStep(0.1)
        grid.addWidget(self.spinMfcInletP, r, 1); r += 1

        grid.addWidget(QLabel("Select MFC:"), r, 0)
        self.comboMfc = QComboBox()
        self.btnManageMfcs = QPushButton("Manage MFCs…")
        self.comboMfc.currentIndexChanged.connect(self._on_mfc_changed)
        self.btnManageMfcs.clicked.connect(self._open_manage_mfcs)
        grid.addWidget(self.comboMfc, r, 1); grid.addWidget(self.btnManageMfcs, r, 2); r += 1

        grid.addWidget(QLabel("Working Fluid:"), r, 0)
        self.comboFluid = QComboBox(); self.comboFluid.addItems(["Air", "CH4", "Hydrogen", "Nitrogen"])
        grid.addWidget(self.comboFluid, r, 1); r += 1

        grid.addWidget(QLabel("MFC Setpoint [%]:"), r, 0)
        self.sliderSetpoint = QSlider(Qt.Orientation.Horizontal); self.sliderSetpoint.setRange(0, 100); self.sliderSetpoint.setValue(0)
        self.spinSetpoint = QSpinBox(); self.spinSetpoint.setRange(0, 100); self.spinSetpoint.setValue(0)
        self.sliderSetpoint.valueChanged.connect(self.spinSetpoint.setValue)
        self.spinSetpoint.valueChanged.connect(self.sliderSetpoint.setValue)
        grid.addWidget(self.sliderSetpoint, r, 1); grid.addWidget(self.spinSetpoint, r, 2); r += 1

        self.btnApplySetpoint = QPushButton("Apply Setpoint")
        self.lblAppliedSetpoint = QLabel("Applied: 0 %")
        self.lblPendingSetpoint = QLabel("Pending: 0 %")
        self.spinSetpoint.valueChanged.connect(lambda v: self.lblPendingSetpoint.setText(f"Pending: {v} %"))
        grid.addWidget(self.btnApplySetpoint, r, 1); grid.addWidget(self.lblAppliedSetpoint, r, 2); r += 1
        grid.addWidget(self.lblPendingSetpoint, r, 1, 1, 2); r += 1

        self.valueMfcFs = QLabel("—"); self.valueMfcGasRated = QLabel("—"); self.valueMfcSpecP = QLabel("—")
        grid.addWidget(QLabel("MFC Full Scale [SLPM]:"), r, 0); grid.addWidget(self.valueMfcFs, r, 1, 1, 2); r += 1
        grid.addWidget(QLabel("MFC Gas (Rated):"), r, 0); grid.addWidget(self.valueMfcGasRated, r, 1, 1, 2); r += 1
        grid.addWidget(QLabel("MFC Spec Pressure [in→out bar]:"), r, 0); grid.addWidget(self.valueMfcSpecP, r, 1, 1, 2); r += 1

        return box

    def _build_plots_group(self) -> QGroupBox:
        box = QGroupBox("Live Plots")
        grid = QGridLayout(box)

        self.plotPressure = pg.PlotWidget(title="Pressure [bar]")
        self.plotTemperature = pg.PlotWidget(title="Temperature [°C]")
        self.plotAlicatFlow = pg.PlotWidget(title="Alicat Flow")
        self.plotMfcFlow = pg.PlotWidget(title="MFC Flow")
        for p in (self.plotPressure, self.plotTemperature, self.plotAlicatFlow, self.plotMfcFlow):
            p.showGrid(x=True, y=True); p.setDownsampling(auto=True)

        self.cPressure = self.plotPressure.plot([]); self.cTemp = self.plotTemperature.plot([])
        self.cAlicat  = self.plotAlicatFlow.plot([]); self.cMfc = self.plotMfcFlow.plot([])

        self.valPressure = QLabel("—"); self.valTemperature = QLabel("—")
        self.valAlicatFlow = QLabel("—"); self.valMfcFlow = QLabel("—")

        grid.addWidget(self.plotPressure,   0, 0); grid.addWidget(self.plotTemperature,0, 1)
        grid.addWidget(self.plotAlicatFlow, 2, 0); grid.addWidget(self.plotMfcFlow,    2, 1)
        grid.addWidget(self.valPressure,    1, 0); grid.addWidget(self.valTemperature, 1, 1)
        grid.addWidget(self.valAlicatFlow,  3, 0); grid.addWidget(self.valMfcFlow,     3, 1)

        # --- Small Alicat P/T info box (no plot) ---
        self.alicatBox = QGroupBox("Alicat P/T (device units)")
        self.alicatBox.setStyleSheet("QGroupBox { font-weight: 600; } QLabel { font-weight: 500; }")
        gb = QGridLayout(self.alicatBox)
        gb.addWidget(QLabel("P:"), 0, 0)
        gb.addWidget(QLabel("T:"), 1, 0)
        self.lblAlicatP = QLabel("—")
        self.lblAlicatT = QLabel("—")
        gb.addWidget(self.lblAlicatP, 0, 1)
        gb.addWidget(self.lblAlicatT, 1, 1)
        grid.addWidget(self.alicatBox, 4, 0)

        grid.addWidget(QLabel("dP/dt [bar/s]:"), 5, 0)
        self.valueRoc = QLineEdit("0.0000"); self.valueRoc.setReadOnly(True)
        grid.addWidget(self.valueRoc, 5, 1)
        return box

    def _build_controls(self) -> QHBoxLayout:
        h = QHBoxLayout()
        self.btnStart = QPushButton("Start"); self.btnStop = QPushButton("Stop"); self.btnSnapshot = QPushButton("Capture Snapshot")
        self.btnStart.clicked.connect(self._start); self.btnStop.clicked.connect(self._stop); self.btnSnapshot.clicked.connect(self._snapshot)
        h.addWidget(self.btnStart); h.addWidget(self.btnStop); h.addWidget(self.btnSnapshot); h.addStretch(1)
        return h

    # ----- callbacks from workers -----
    def _update_datetime(self): self.valueDateTime.setText(time.strftime("%Y-%m-%d %H:%M:%S"))

    def _populate_mfc_combo(self):
        self.comboMfc.blockSignals(True); self.comboMfc.clear()
        for rec in self.mfcs: self.comboMfc.addItem(rec["name"])
        self.comboMfc.blockSignals(False)

    def _on_mfc_changed(self, idx: int):
        if 0 <= idx < len(self.mfcs):
            rec = self.mfcs[idx]
            self.valueMfcFs.setText(f'{rec["full_scale_slpm"]:.3f}')
            self.valueMfcGasRated.setText(rec["rated_gas"])
            self.valueMfcSpecP.setText(f'{rec["spec_p_in_bar"]:.2f} → {rec["spec_p_out_bar"]:.2f} bar')

    def _apply_setpoint(self):
        self.applied_setpoint = self.spinSetpoint.value()
        self.lblAppliedSetpoint.setText(f"Applied: {self.applied_setpoint} %")
        self._update_pending_style(self.spinSetpoint.value())
        try:
            self.mfc_worker.set_setpoint_pct(self.applied_setpoint)
        except Exception:
            pass
        self.statusBar().showMessage(f"Setpoint applied: {self.applied_setpoint} %", 2000)

    def _update_pending_style(self, pending_val: int):
        self.lblPendingSetpoint.setStyleSheet("" if pending_val == self.applied_setpoint else "color: orange; font-weight: 600;")

    def _on_temp(self, temp_c: float):
        self.last_temp = float(temp_c)
        self.valTemperature.setText(f"{temp_c:.2f} °C")

    def _on_pressure(self, pressure_bar: float, raw_val: float):
        self.last_pressure = float(pressure_bar)
        self.valPressure.setText(f"{pressure_bar:.3f} bar")

    def _on_mfc_flow(self, flow_eng: float, unit: str):
        prev = self.last_mfc_unit
        self.last_mfc_flow_eng = float(flow_eng)
        if unit:
            self.last_mfc_unit = unit
        self.valMfcFlow.setText(f"{flow_eng:.3f} {self.last_mfc_unit or ''}".strip())
        if unit and unit != prev:
            self.plotMfcFlow.setTitle(f"MFC Flow [{unit}]")

    def _on_mfc_pct(self, pct: float):
        self.last_mfc_pct = float(pct)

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
        """Update the little P/T box and save for CSV."""
        self.last_alicat_P = float(p_val)
        self.last_alicat_T = float(t_val)
        # Units are device-defined; keep it generic here.
        self.lblAlicatP.setText(f"{p_val:.3f}")
        self.lblAlicatT.setText(f"{t_val:.2f} °C")

    def _on_status(self, msg: str): self.statusBar().showMessage(msg, 2000)

    def _on_error(self, msg: str):
        self.statusBar().showMessage(f"Error: {msg}", 4000)
        self.errorBanner.setText(msg[:80])

    # ----- plotting helper -----
    def _plot_xy(self, curve, x_list, y_list):
        n = min(len(x_list), len(y_list))
        if n > 0: curve.setData(x_list[-n:], y_list[-n:])
        else:     curve.setData([], [])

    # ----- GUI timer -----
    def _tick(self):
        self._ensure_index_tick()

        # pressure/temperature
        if self.last_pressure is not None: self.hist_pressure.append(self.last_pressure)
        if self.last_temp is not None:     self.hist_temp.append(self.last_temp)

        # flows
        if self.last_alicat_flow is not None: self.hist_alicat.append(self.last_alicat_flow)
        if self.last_mfc_flow_eng is not None: self.hist_mfc_flow.append(self.last_mfc_flow_eng)

        # Trim buffers
        N = 2000
        for buf_name in ("history_t", "hist_pressure", "hist_temp", "hist_alicat", "hist_mfc_flow"):
            buf = getattr(self, buf_name)
            if len(buf) > N: setattr(self, buf_name, buf[-N:])

        # Plot with matched lengths
        self._plot_xy(self.cPressure,  self.history_t, self.hist_pressure)
        self._plot_xy(self.cTemp,      self.history_t, self.hist_temp)
        self._plot_xy(self.cAlicat,    self.history_t, self.hist_alicat)
        self._plot_xy(self.cMfc,       self.history_t, self.hist_mfc_flow)

        # dP/dt over ~1s (20 ticks at 50 ms) if we have enough samples
        k = 20
        if len(self.hist_pressure) > k:
            dp = self.hist_pressure[-1] - self.hist_pressure[-k]
            dt = (k * self.timer.interval()) / 1000.0
            self.valueRoc.setText(f"{dp / dt:.4f}")

    def _ensure_index_tick(self):
        self.t += 1
        if not self.history_t or self.history_t[-1] != self.t:
            self.history_t.append(self.t)

    def _open_manage_mfcs(self):
        dlg = ManageMfcDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            rec = dlg.get_record()
            if any(m["name"] == rec["name"] for m in self.mfcs):
                QMessageBox.warning(self, "Duplicate name", f'An MFC named "{rec["name"]}" already exists.')
                return
            self.mfcs.append(rec); save_mfcs(self.mfcs)
            self._populate_mfc_combo(); self.comboMfc.setCurrentIndex(self.comboMfc.count() - 1)

    def _ensure_snapshot_path_and_header(self):
        """Create per-run CSV path with MFC name + timestamp and headers with units."""
        if self._snapshot_path is not None and self._csv_fieldnames is not None:
            return
        mfc_name = self.comboMfc.currentText() or "MFC"
        fname = f"{_sanitize_filename(mfc_name)}_{_format_ts_for_filename()}.csv"
        self._snapshot_path = Path(fname)

        # Flow headers carry device units
        self._hdr_alicat_flow = f"alicat_flow ({self.last_alicat_unit or 'unknown'})"
        self._hdr_mfc_flow    = f"mfc_flow ({self.last_mfc_unit or 'unknown'})"

        self._csv_fieldnames = [
            "timestamp",
            "mfc_inlet_bar",
            "mfc_selected",
            "working_fluid",
            "setpoint_pending_percent",
            "setpoint_applied_percent",
            "pressure_bar",
            "temperature_C",
            "alicat_pressure",         # NEW (device units)
            "alicat_temperature_C",    # NEW
            self._hdr_alicat_flow,
            self._hdr_mfc_flow,
            "dpdt_bar_per_s",
        ]

        with self._snapshot_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self._csv_fieldnames)
            w.writeheader()

    def _snapshot(self):
        self._ensure_snapshot_path_and_header()

        dpdt = ""
        k = 20
        if len(self.hist_pressure) > k:
            dp = self.hist_pressure[-1] - self.hist_pressure[-k]
            dt = (k * self.timer.interval()) / 1000.0
            dpdt = f"{dp / dt:.4f}"

        row = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mfc_inlet_bar": float(f"{self.spinMfcInletP.value():.2f}"),
            "mfc_selected": self.comboMfc.currentText(),
            "working_fluid": self.comboFluid.currentText(),
            "setpoint_pending_percent": int(self.spinSetpoint.value()),
            "setpoint_applied_percent": int(self.applied_setpoint),
            "pressure_bar": (None if self.last_pressure is None else float(f"{self.last_pressure:.5f}")),
            "temperature_C": (None if self.last_temp is None else float(f"{self.last_temp:.3f}")),
            "alicat_pressure": (None if self.last_alicat_P is None else float(f"{self.last_alicat_P:.5f}")),     # NEW
            "alicat_temperature_C": (None if self.last_alicat_T is None else float(f"{self.last_alicat_T:.3f}")), # NEW
            self._hdr_alicat_flow: (None if self.last_alicat_flow is None else float(f"{self.last_alicat_flow:.6f}")),
            self._hdr_mfc_flow: (None if self.last_mfc_flow_eng is None else float(f"{self.last_mfc_flow_eng:.6f}")),
            "dpdt_bar_per_s": (None if dpdt == "" else float(dpdt)),
        }

        with self._snapshot_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self._csv_fieldnames)
            w.writerow(row)

        self.statusBar().showMessage(f"Snapshot saved → {self._snapshot_path.name}", 3000)

    def _start(self):
        if self.running: return
        self.running = True; self.statusBar().showMessage("Acquisition started")
        if not self.tf_thread.isRunning():    self.tf_thread.start()
        if not self.mfc_thread.isRunning():   self.mfc_thread.start()
        if not self.alicat_thread.isRunning(): self.alicat_thread.start()
        self.timer.start()

    def _stop(self):
        if not self.running: return
        self.running = False; self.statusBar().showMessage("Acquisition stopped")
        self.timer.stop()

        # safety zero MFC
        try: self.mfc_worker.set_setpoint_pct(0.0)
        except Exception: pass

        # stop workers/threads
        if self.tf_thread.isRunning():
            self.tf_worker.stop()
            self.tf_thread.quit(); self.tf_thread.wait(2000)
        if self.mfc_thread.isRunning():
            self.mfc_worker.stop()
            self.mfc_thread.quit(); self.mfc_thread.wait(2000)
        if self.alicat_thread.isRunning():
            self.alicat_worker.stop()
            self.alicat_thread.quit(); self.alicat_thread.wait(2000)

    def closeEvent(self, event):
        try: self.mfc_worker.set_setpoint_pct(0.0)
        except Exception: pass
        for th, wk_stop in (
            (self.alicat_thread, self.alicat_worker.stop),
            (self.mfc_thread, self.mfc_worker.stop),
            (self.tf_thread, self.tf_worker.stop),
        ):
            try:
                wk_stop()
                if th.isRunning():
                    th.quit(); th.wait(2000)
            except Exception:
                pass
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    pg.setConfigOption("background", "w"); pg.setConfigOption("foreground", "k")
    w = MainWindow(); w.show()
    sys.exit(app.exec())
