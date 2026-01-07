#!/usr/bin/env python3
# TEST_MFC_PID.py — TF + Bronkhorst + Alicat + Pressure PID (kept) + AO radio-mode with manual test + reliable AO readback

import sys, csv, json, time, re
from pathlib import Path
from typing import Dict, Any, List, Optional

from PyQt6.QtCore import Qt, QTimer, QObject, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QGroupBox, QDoubleSpinBox, QSpinBox, QSlider, QComboBox, QPushButton,
    QLineEdit, QMessageBox, QDialog, QFormLayout, QDialogButtonBox, QCheckBox,
    QRadioButton
)
import pyqtgraph as pg

# ----------------- USER CONFIG -----------------
# Bronkhorst (PROPAR)
MFC_COM     = "COM8"   # set your COM port
MFC_ADDRESS = 4        # PROPAR node address

# Alicat (RS-232 ASCII)
ALICAT_COM  = "COM5"   # set your COM port (optional)
ALICAT_ADDR = "M"      # likely "A" unless changed

# Alicat flow field: 'mass' or 'vol'
ALICAT_FIELD = "mass"

# Tinkerforge
TF_HOST = "localhost"
TF_PORT = 4223
UID_THERMOCOUPLE = "2eFZ"   # optional
UID_ANALOG       = "28di"   # Industrial Dual Analog In V2 (pressure input)
UID_ANALOG_OUT   = "29Tu"   # Industrial Analog Out V2 (4–20 mA to TEIP11)

# Pressure input scaling (Keller 0–10 V → 0–16 bar example)
PRESSURE_MODE = "voltage"       # 'voltage' or 'current'
PRESSURE_CHANNEL = 0            # 0 or 1
V_ZERO        = 0.000
V_FULL_SCALE  = 10.000
P_FULL_SCALE  = 16.000
PRESSURE_SMOOTH_ALPHA = 0.10

# PID defaults (kept; ignore until you want PID)
PID_SAMPLE_MS = 50
PID_KP_PCT_PER_BAR = 150.0
PID_TI_S = 3.0
PID_PV_FILTER_TAU_S = 0.30
PID_ACTION = "reverse"      # 'reverse' (back-pressure valve)
PID_OUT_MIN_MA = 4.0
PID_OUT_MAX_MA = 20.0

# AO readback polling
AO_READBACK_PERIOD_MS = 500

MFCS_DB_PATH = Path("mfcs.json")
# -----------------------------------------------

MODEL_RE = re.compile(r"\b(MC?|PC|BC|MB|MCRL)-?(\d+(?:\.\d+)?)(SCCM|SLPM|NLPM|LPM)\b", re.IGNORECASE)

# ---------------- SAFE IMPORTS -----------------
try:
    from tinkerforge.ip_connection import IPConnection
    from tinkerforge.bricklet_industrial_analog_out_v2 import BrickletIndustrialAnalogOutV2 as AnalogOutClass
    from tinkerforge.bricklet_industrial_dual_analog_in_v2 import BrickletIndustrialDualAnalogInV2 as DualAinClass
    try:
        from tinkerforge.bricklet_thermocouple_v2 import BrickletThermocoupleV2 as ThermoClass
    except Exception:
        try:
            from tinkerforge.bricklet_thermocouple import BrickletThermocouple as ThermoClass
        except Exception:
            ThermoClass = None
except Exception:
    IPConnection = None
    ThermoClass = None
    DualAinClass = None
    AnalogOutClass = None

try:
    import propar
except Exception:
    propar = None

try:
    import serial
except Exception:
    serial = None
# -----------------------------------------------

def volts_to_bar_abs(v: float) -> float:
    if V_FULL_SCALE == V_ZERO:
        return 0.0
    p = (v - V_ZERO) * (P_FULL_SCALE / (V_FULL_SCALE - V_ZERO))
    return max(0.0, min(P_FULL_SCALE, p))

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

# ---------------- Workers ----------------
class TinkerforgeWorker(QObject):
    temperature_updated = pyqtSignal(float)        # °C
    pressure_updated    = pyqtSignal(float, float) # (bar, raw V or mA)
    status              = pyqtSignal(str)
    error               = pyqtSignal(str)
    ao_readback         = pyqtSignal(float)        # mA

    # constants from docs
    _VR_0_5  = 0
    _VR_0_10 = 1
    _CR_4_20 = 0
    _CR_0_20 = 1
    _CR_0_24 = 2

    def __init__(self, poll_ms=200, parent=None):
        super().__init__(parent)
        self.poll_ms = poll_ms
        self._running = False
        self._ipcon: Optional["IPConnection"] = None
        self._tc = None
        self._dain = None
        self._aout = None

    def _cfg_current_range_4_20(self):
        try:
            if self._aout is None:
                return
            try:
                vr, cr = self._aout.get_configuration()
            except Exception:
                vr, cr = (self._VR_0_10, self._CR_4_20)
            if cr != self._CR_4_20 or vr not in (self._VR_0_5, self._VR_0_10):
                self._aout.set_configuration(self._VR_0_10, self._CR_4_20)
                time.sleep(0.05)
            self._aout.set_enabled(True)
            self._aout.set_current(int(PID_OUT_MIN_MA * 1000.0))
            time.sleep(0.02)
            rb = self._aout.get_current() / 1000.0
            self.ao_readback.emit(rb)
            self.status.emit(f"Analog Out locked to 4–20 mA, readback {rb:.2f} mA.")
        except Exception as e:
            self.error.emit(f"AO config error: {e}")

    @pyqtSlot(float)
    def on_set_ao_current(self, mA: float):
        """Write AO and emit readback."""
        try:
            if self._aout is None:
                raise RuntimeError("Analog Out not configured (click Start).")
            mA = max(PID_OUT_MIN_MA, min(PID_OUT_MAX_MA, float(mA)))
            self._aout.set_enabled(True)
            self._aout.set_current(int(mA * 1000.0))
            rb_mA = self._aout.get_current() / 1000.0
            self.ao_readback.emit(rb_mA)
        except Exception as e:
            self.error.emit(f"AO write error: {e}")

    @pyqtSlot()
    def poll_ao_readback(self):
        """Polled by UI timer so readback reflects external changes too."""
        try:
            if self._aout is None:
                return
            rb_mA = self._aout.get_current() / 1000.0
            self.ao_readback.emit(rb_mA)
        except Exception as e:
            self.error.emit(f"AO readback error: {e}")

    def loop(self):
        if IPConnection is None:
            self.error.emit("Tinkerforge library not available.")
            return
        try:
            self._ipcon = IPConnection()
            self._ipcon.connect(TF_HOST, TF_PORT)

            if ThermoClass is not None and UID_THERMOCOUPLE and UID_THERMOCOUPLE != "YOUR_TC_UID":
                try:
                    self._tc = ThermoClass(UID_THERMOCOUPLE, self._ipcon)
                except Exception as e:
                    self.error.emit(f"Thermocouple init error: {e}")

            if DualAinClass is not None and UID_ANALOG and UID_ANALOG != "YOUR_AIN_UID":
                try:
                    self._dain = DualAinClass(UID_ANALOG, self._ipcon)
                except Exception as e:
                    self.error.emit(f"Dual Analog In init error: {e}")

            if AnalogOutClass is not None and UID_ANALOG_OUT and UID_ANALOG_OUT != "YOUR_AO_UID":
                try:
                    self._aout = AnalogOutClass(UID_ANALOG_OUT, self._ipcon)
                    self._cfg_current_range_4_20()
                except Exception as e:
                    self.error.emit(f"Analog Out init error: {e}")

            self.status.emit("Tinkerforge connected.")
        except Exception as e:
            self.error.emit(f"TF connect error: {e}")
            return

        self._running = True
        _p_smooth = None

        while self._running:
            t0 = time.time()
            # temperature
            try:
                if self._tc is not None:
                    tc_raw = self._tc.get_temperature()
                    temp_c = tc_raw / 100.0
                    self.temperature_updated.emit(float(temp_c))
            except Exception as e:
                self.error.emit(f"Thermocouple read error: {e}")

            # pressure
            try:
                if self._dain is not None:
                    ch = int(PRESSURE_CHANNEL)
                    if PRESSURE_MODE.lower() == "voltage":
                        mv = self._dain.get_voltage(ch)  # mV
                        v = mv / 1000.0
                        p_bar = volts_to_bar_abs(v)
                    else:
                        ua = self._dain.get_current(ch)  # µA
                        ma = ua / 1000.0
                        p_bar = ma
                        v = ma
                    if PRESSURE_SMOOTH_ALPHA:
                        if _p_smooth is None:
                            _p_smooth = p_bar
                        else:
                            _p_smooth = (1.0 - PRESSURE_SMOOTH_ALPHA) * _p_smooth + PRESSURE_SMOOTH_ALPHA * p_bar
                    else:
                        _p_smooth = p_bar
                    self.pressure_updated.emit(float(_p_smooth), float(v))
            except Exception as e:
                self.error.emit(f"AnalogIn read error: {e}")

            time.sleep(max(0.0, (self.poll_ms/1000.0) - (time.time()-t0)))

        # safe AO = 4 mA on exit
        try:
            if self._aout:
                self._aout.set_current(int(PID_OUT_MIN_MA * 1000.0))
        except Exception:
            pass
        try:
            if self._ipcon:
                self._ipcon.disconnect()
        except Exception:
            pass
        self.status.emit("Tinkerforge disconnected.")

    def stop(self):
        self._running = False


class MfcWorker(QObject):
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
    flow_updated = pyqtSignal(float, str)    # (flow, unit)
    pt_updated   = pyqtSignal(float, float)  # (pressure, temperature)
    status       = pyqtSignal(str)
    error        = pyqtSignal(str)

    def __init__(self, port: str, address: str = "A", poll_ms: int = 200, field: str = "mass", parent=None):
        super().__init__(parent)
        self.port = port
        self.addr = address
        self.poll_ms = poll_ms
        self.field = field if field in ("mass", "vol") else "mass"
        self._running = False
        self.ser = None
        self._unit = ""
        self._t_unit = "°C"

    def _writeln(self, s: str):
        self.ser.write(s.encode("ascii"))
        self.ser.flush()

    def _readline(self) -> str:
        raw = self.ser.readline()
        return raw.decode("ascii", errors="ignore").strip()

    def _detect_unit_from_model(self):
        try:
            self._writeln(f"{self.addr}??M*\r")
            time.sleep(0.05)
            line = self._readline()
            m = MODEL_RE.search(line)
            if m:
                self._unit = m.group(3).upper()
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

        try:
            self._detect_unit_from_model()
        except Exception:
            pass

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

                p = t = None
                if len(tokens) > 2:
                    try:   p = float(tokens[1])
                    except: p = None
                    try:   t = float(tokens[2])
                    except: t = None
                if (p is not None) and (t is not None):
                    self.pt_updated.emit(p, t)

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


class _AoBus(QObject):
    """Signal bus for queued cross-thread calls to the TF worker."""
    set_current = pyqtSignal(float)
    poll_rb     = pyqtSignal()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Test Rig UI — PyQt6 (AO radio / manual test)")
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
        self.last_alicat_P: Optional[float] = None
        self.last_alicat_T: Optional[float] = None

        # PID state (kept)
        self.pid_enabled = False
        self.pid_i = 0.0
        self.pid_last_ts = None
        self.pid_pv_filt = None
        self.pid_action = PID_ACTION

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
        vroot.addWidget(self._build_pid_group())       # contains AO radio/manual
        vroot.addWidget(self._build_plots_group())
        vroot.addLayout(self._build_controls())

        # timers/threads
        self.timer = QTimer(self); self.timer.setInterval(PID_SAMPLE_MS); self.timer.timeout.connect(self._tick)

        self.tf_thread = QThread(self)
        self.tf_worker = TinkerforgeWorker(poll_ms=200)
        self.tf_worker.moveToThread(self.tf_thread)
        self.tf_thread.started.connect(self.tf_worker.loop)
        self.tf_worker.temperature_updated.connect(self._on_temp)
        self.tf_worker.pressure_updated.connect(self._on_pressure)
        self.tf_worker.status.connect(self._on_status)
        self.tf_worker.error.connect(self._on_error)
        self.tf_worker.ao_readback.connect(self._on_ao_readback)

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
        self.alicat_worker.pt_updated.connect(self._on_alicat_pt)
        self.alicat_worker.status.connect(self._on_status)
        self.alicat_worker.error.connect(self._on_error)

        # AO bus signals (UI -> worker)
        self._ao_bus = _AoBus()
        self._ao_bus.set_current.connect(self.tf_worker.on_set_ao_current)
        self._ao_bus.poll_rb.connect(self.tf_worker.poll_ao_readback)

        # AO readback timer (independent)
        self._ao_rb_timer = QTimer(self)
        self._ao_rb_timer.setInterval(AO_READBACK_PERIOD_MS)
        self._ao_rb_timer.timeout.connect(lambda: self._ao_bus.poll_rb.emit())

        self._populate_mfc_combo()
        self._on_mfc_changed(self.comboMfc.currentIndex())
        self._update_datetime()
        self.clock = QTimer(self); self.clock.setInterval(1000); self.clock.timeout.connect(self._update_datetime); self.clock.start()

        # Pending vs applied MFC setpoint
        self.applied_setpoint = self.spinSetpoint.value()
        self.lblAppliedSetpoint.setText(f"Applied: {self.applied_setpoint} %")
        self.lblPendingSetpoint.setText(f"Pending: {self.spinSetpoint.value()} %")
        self.spinSetpoint.valueChanged.connect(self._update_pending_style)
        self._update_pending_style(self.spinSetpoint.value())
        self.btnApplySetpoint.clicked.connect(self._apply_setpoint)

        # Disable AO controls until Start
        self._set_ao_controls_enabled(False)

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

    def _build_pid_group(self) -> QGroupBox:
        box = QGroupBox("Pressure Control + AO Mode")
        grid = QGridLayout(box)
        r = 0

        grid.addWidget(QLabel("pressure_setpoint [bar]:"), r, 0)
        self.spinPressureSp = QDoubleSpinBox()
        self.spinPressureSp.setRange(0.0, P_FULL_SCALE)
        self.spinPressureSp.setDecimals(3); self.spinPressureSp.setSingleStep(0.1)
        self.spinPressureSp.setValue(2.000)
        grid.addWidget(self.spinPressureSp, r, 1); r += 1

        grid.addWidget(QLabel("Action:"), r, 0)
        self.comboAction = QComboBox(); self.comboAction.addItems(["reverse","direct"])
        self.comboAction.setCurrentText(self.pid_action)
        self.comboAction.currentTextChanged.connect(lambda s: setattr(self, "pid_action", s))
        grid.addWidget(self.comboAction, r, 1); r += 1

        self.chkPidEnable = QCheckBox("Enable PID")
        self.chkPidEnable.stateChanged.connect(self._on_pid_toggle)
        grid.addWidget(self.chkPidEnable, r, 0, 1, 2); r += 1

        grid.addWidget(QLabel("AO Mode:"), r, 0)
        modes = QHBoxLayout()
        self.rbAoOff = QRadioButton("OFF (4.00 mA)")
        self.rbAoManual = QRadioButton("Manual AO test")
        self.rbAoPid = QRadioButton("PID")
        self.rbAoOff.setChecked(True)
        self.rbAoOff.toggled.connect(self._ao_mode_changed)
        self.rbAoManual.toggled.connect(self._ao_mode_changed)
        self.rbAoPid.toggled.connect(self._ao_mode_changed)
        for w in (self.rbAoOff, self.rbAoManual, self.rbAoPid):
            modes.addWidget(w)
        grid.addLayout(modes, r, 1); r += 1

        self.lblAo = QLabel("AO: — mA (readback)")
        grid.addWidget(self.lblAo, r, 0, 1, 2); r += 1

        grid.addWidget(QLabel("Manual AO [mA]:"), r, 0)
        self.spinAo = QDoubleSpinBox(); self.spinAo.setRange(PID_OUT_MIN_MA, PID_OUT_MAX_MA)
        self.spinAo.setDecimals(2); self.spinAo.setValue(4.00); self.spinAo.setSingleStep(0.10)
        grid.addWidget(self.spinAo, r, 1); r += 1

        self.sliderAo = QSlider(Qt.Orientation.Horizontal)
        self.sliderAo.setRange(int(PID_OUT_MIN_MA*100), int(PID_OUT_MAX_MA*100))
        self.sliderAo.setValue(int(4.00*100))
        grid.addWidget(self.sliderAo, r, 0, 1, 2); r += 1

        self.btnSendAo = QPushButton("Send AO")
        self.btnSendAo.clicked.connect(lambda: self._send_ao(float(self.spinAo.value())))
        grid.addWidget(self.btnSendAo, r, 0, 1, 2); r += 1

        self.sliderAo.valueChanged.connect(lambda v: self.spinAo.setValue(v/100.0))
        self.spinAo.valueChanged.connect(lambda x: self.sliderAo.setValue(int(round(x*100))))

        return box

    def _open_manage_mfcs(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Manage MFCs — Add New")
        name = QLineEdit()
        full_scale = QDoubleSpinBox(); full_scale.setRange(0.1, 1_000.0); full_scale.setDecimals(2); full_scale.setValue(10.0)
        rated_gas = QComboBox(); rated_gas.addItems(["Air", "CH4", "Hydrogen", "Nitrogen"])
        p_in = QDoubleSpinBox(); p_in.setRange(0.0, 100.0); p_in.setDecimals(2); p_in.setValue(2.0)
        p_out = QDoubleSpinBox(); p_out.setRange(0.0, 100.0); p_out.setDecimals(2); p_out.setValue(1.0)

        form = QFormLayout()
        form.addRow("Name (unique):", name)
        form.addRow("Full Scale [SLPM]:", full_scale)
        form.addRow("Rated Gas:", rated_gas)
        form.addRow("Spec Pressure In [bar]:", p_in)
        form.addRow("Spec Pressure Out [bar]:", p_out)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept); buttons.rejected.connect(dlg.reject)

        root = QVBoxLayout(dlg); root.addLayout(form); root.addWidget(buttons)

        if dlg.exec():
            rec = {
                "name": name.text().strip() or f"MFC_{int(time.time())}",
                "full_scale_slpm": float(full_scale.value()),
                "rated_gas": rated_gas.currentText(),
                "spec_p_in_bar": float(p_in.value()),
                "spec_p_out_bar": float(p_out.value()),
            }
            if any(m["name"] == rec["name"] for m in self.mfcs):
                QMessageBox.warning(self, "Duplicate name", f'An MFC named "{rec["name"]}" already exists.')
                return
            self.mfcs.append(rec); save_mfcs(self.mfcs)
            self._populate_mfc_combo(); self.comboMfc.setCurrentIndex(self.comboMfc.count() - 1)

    def _build_plots_group(self) -> QGroupBox:
        box = QGroupBox("Live Plots")
        grid = QGridLayout(box)

        self.plotPressure = pg.PlotWidget(title="Pressure [bar]")
        self.plotTemperature = pg.PlotWidget(title="Temperature [°C]")
        self.plotAlicatFlow = pg.PlotWidget(title="Alicat Flow")
        self.plotMfcFlow = pg.PlotWidget(title="MFC Flow")
        for p in (self.plotPressure, self.plotTemperature, self.plotAlicatFlow, self.plotMfcFlow):
            p.showGrid(x=True, y=True); p.setDownsampling(auto=True); p.setAntialiasing(True)

        self.cPressure = self.plotPressure.plot(pen=pg.mkPen('#e53935', width=2))
        self.cTemp     = self.plotTemperature.plot(pen=pg.mkPen('#fb8c00', width=2))
        self.cAlicat   = self.plotAlicatFlow.plot(pen=pg.mkPen('#1e88e5', width=2))
        self.cMfc      = self.plotMfcFlow.plot(pen=pg.mkPen('#8e24aa', width=2))

        self.valPressure = QLabel("—"); self.valTemperature = QLabel("—")
        self.valAlicatFlow = QLabel("—"); self.valMfcFlow = QLabel("—")

        grid.addWidget(self.plotPressure,   0, 0); grid.addWidget(self.plotTemperature,0, 1)
        grid.addWidget(self.plotAlicatFlow, 2, 0); grid.addWidget(self.plotMfcFlow,    2, 1)
        grid.addWidget(self.valPressure,    1, 0); grid.addWidget(self.valTemperature, 1, 1)
        grid.addWidget(self.valAlicatFlow,  3, 0); grid.addWidget(self.valMfcFlow,     3, 1)

        # ensure lblAlicatP / lblAlicatT exist
        self.alicatBox = QGroupBox("Alicat P/T (device units)")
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

    # ----- callbacks / helpers -----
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
        self.valAlicatFlow.setText(f"{flow_eng:.3f} {self.last_alicat_unit}".strip())
        if unit and unit != prev:
            self.plotAlicatFlow.setTitle(f"Alicat Flow [{unit}]")

    def _on_alicat_pt(self, p_val: float, t_val: float):
        self.last_alicat_P = float(p_val)
        self.last_alicat_T = float(t_val)
        self.lblAlicatP.setText(f"{p_val:.3f}")
        self.lblAlicatT.setText(f"{t_val:.2f} °C")

    def _on_status(self, msg: str): self.statusBar().showMessage(msg, 2000)
    def _on_error(self, msg: str):
        self.statusBar().showMessage(f"Error: {msg}", 4000)
        self.errorBanner.setText(msg[:80])

    def _on_ao_readback(self, mA: float):
        self.lblAo.setText(f"AO: {mA:.2f} mA (readback)")

    # PID enable/disable (this was missing before)
    def _on_pid_toggle(self, _state: int):
        self.pid_enabled = self.chkPidEnable.isChecked()
        if self.pid_enabled:
            self.pid_i = 0.0
            self.pid_last_ts = None
            self.pid_pv_filt = None

    # ----- plotting helper -----
    def _plot_xy(self, curve, x_list, y_list):
        n = min(len(x_list), len(y_list))
        if n > 0: curve.setData(x_list[-n:], y_list[-n:])
        else:     curve.setData([], [])

    # ----- GUI timer (PID runs here) -----
    def _tick(self):
        self._ensure_index_tick()

        if self.last_pressure is not None: self.hist_pressure.append(self.last_pressure)
        if self.last_temp is not None:     self.hist_temp.append(self.last_temp)
        if self.last_alicat_flow is not None: self.hist_alicat.append(self.last_alicat_flow)
        if self.last_mfc_flow_eng is not None: self.hist_mfc_flow.append(self.last_mfc_flow_eng)

        N = 2000
        for buf_name in ("history_t", "hist_pressure", "hist_temp", "hist_alicat", "hist_mfc_flow"):
            buf = getattr(self, buf_name)
            if len(buf) > N: setattr(self, buf_name, buf[-N:])

        self._plot_xy(self.cPressure,  self.history_t, self.hist_pressure)
        self._plot_xy(self.cTemp,      self.history_t, self.hist_temp)
        self._plot_xy(self.cAlicat,    self.history_t, self.hist_alicat)
        self._plot_xy(self.cMfc,       self.history_t, self.hist_mfc_flow)

        k = max(1, int(1.0 / (self.timer.interval()/1000.0)))
        if len(self.hist_pressure) > k:
            dp = self.hist_pressure[-1] - self.hist_pressure[-k]
            dt = (k * self.timer.interval()) / 1000.0
            self.valueRoc.setText(f"{(dp / dt):.4f}")

        # Only run PID if enabled and PID radio selected
        if self.pid_enabled and self.rbAoPid.isChecked() and (self.last_pressure is not None):
            now = time.time()
            if self.pid_last_ts is None:
                self.pid_last_ts = now
                self.pid_pv_filt = float(self.last_pressure)

            dt = max(1e-3, now - self.pid_last_ts)
            self.pid_last_ts = now

            tau = max(1e-3, float(PID_PV_FILTER_TAU_S))
            a = 1.0 - pow(2.718281828, -dt / tau)
            self.pid_pv_filt += a * (float(self.last_pressure) - self.pid_pv_filt)

            sp = float(self.spinPressureSp.value())
            err = sp - self.pid_pv_filt
            sign = 1.0 if (self.pid_action.lower() == "reverse") else -1.0
            eff_err = sign * err

            u_p = PID_KP_PCT_PER_BAR * eff_err
            u_unclamped = u_p + self.pid_i
            u = max(0.0, min(100.0, u_unclamped))

            integrate = (0.0 < u < 100.0) or (u == 0.0 and eff_err > 0.0) or (u == 100.0 and eff_err < 0.0)
            if integrate and PID_TI_S > 1e-3:
                self.pid_i += (eff_err * dt) / PID_TI_S
                self.pid_i = max(-100.0, min(100.0, self.pid_i))

            u_final = max(0.0, min(100.0, u_p + self.pid_i))
            mA = PID_OUT_MIN_MA + (u_final / 100.0) * (PID_OUT_MAX_MA - PID_OUT_MIN_MA)

            self._ao_bus.set_current.emit(mA)

    def _ensure_index_tick(self):
        self.t += 1
        if not self.history_t or self.history_t[-1] != self.t:
            self.history_t.append(self.t)

    # ----- AO helpers / mode handling -----
    def _set_ao_controls_enabled(self, enabled: bool):
        for w in (getattr(self, 'spinAo', None), getattr(self, 'sliderAo', None), getattr(self, 'btnSendAo', None),
                  getattr(self, 'rbAoOff', None), getattr(self, 'rbAoManual', None), getattr(self, 'rbAoPid', None)):
            if w is not None: w.setEnabled(enabled)

    def _ao_mode_changed(self):
        if not self.running:
            return
        if self.rbAoOff.isChecked():
            self._ao_bus.set_current.emit(PID_OUT_MIN_MA)        # 4.00 mA safe
        elif self.rbAoManual.isChecked():
            self._ao_bus.set_current.emit(float(self.spinAo.value()))
        # if PID selected, next _tick() will drive AO

    def _send_ao(self, mA: float):
        if not self.running:
            self.statusBar().showMessage("Click Start before sending AO current.", 3000)
            return
        if not self.rbAoManual.isChecked():
            self.rbAoManual.setChecked(True)
        self._ao_bus.set_current.emit(float(mA))

    # ----- lifecycle -----
    def _start(self):
        if self.running: return
        self.running = True; self.statusBar().showMessage("Acquisition started")
        if not self.tf_thread.isRunning():     self.tf_thread.start()
        if not self.mfc_thread.isRunning():    self.mfc_thread.start()
        if not self.alicat_thread.isRunning(): self.alicat_thread.start()
        self._set_ao_controls_enabled(True)
        self._ao_rb_timer.start()  # begin AO readback polling
        self.timer.start()

    def _stop(self):
        if not self.running: return
        self.running = False; self.statusBar().showMessage("Acquisition stopped")
        self.timer.stop()
        self._ao_rb_timer.stop()
        self._set_ao_controls_enabled(False)

        try: self.mfc_worker.set_setpoint_pct(0.0)
        except Exception: pass

        try: self._ao_bus.set_current.emit(PID_OUT_MIN_MA)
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
        try: self._ao_bus.set_current.emit(PID_OUT_MIN_MA)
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

    # ----- snapshot -----
    def _ensure_snapshot_path_and_header(self):
        if self._snapshot_path is not None and self._csv_fieldnames is not None:
            return
        mfc_name = self.comboMfc.currentText() or "MFC"
        fname = f"{_sanitize_filename(mfc_name)}_{_format_ts_for_filename()}.csv"
        self._snapshot_path = Path(fname)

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
            "alicat_pressure",
            "alicat_temperature_C",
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
        k = max(1, int(1.0 / (self.timer.interval()/1000.0)))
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
            "alicat_pressure": (None if self.last_alicat_P is None else float(f"{self.last_alicat_P:.5f}")),
            "alicat_temperature_C": (None if self.last_alicat_T is None else float(f"{self.last_alicat_T:.3f}")),
            self._hdr_alicat_flow: (None if self.last_alicat_flow is None else float(f"{self.last_alicat_flow:.6f}")),
            self._hdr_mfc_flow: (None if self.last_mfc_flow_eng is None else float(f"{self.last_mfc_flow_eng:.6f}")),
            "dpdt_bar_per_s": (None if dpdt == "" else float(dpdt)),
        }

        with self._snapshot_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self._csv_fieldnames)
            w.writerow(row)

        self.statusBar().showMessage(f"Snapshot saved → {self._snapshot_path.name}", 3000)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    pg.setConfigOption("background", "w"); pg.setConfigOption("foreground", "k")
    w = MainWindow(); w.show()
    sys.exit(app.exec())
