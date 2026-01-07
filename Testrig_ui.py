# testrig_ui.py
import sys, csv, json, math, time
from pathlib import Path
from typing import Dict, Any, List, Optional

from PyQt6.QtCore import Qt, QTimer, QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QGroupBox, QDoubleSpinBox, QSpinBox, QSlider, QComboBox, QPushButton,
    QLineEdit, QMessageBox, QDialog, QFormLayout, QDialogButtonBox
)
import pyqtgraph as pg

# ---------------- SAFE TINKERFORGE IMPORTS ----------------
try:
    from tinkerforge.ip_connection import IPConnection
except Exception:
    IPConnection = None

# Thermocouple: prefer v2, fallback to v1, else None
ThermoClass = None
try:
    from tinkerforge.bricklet_thermocouple_v2 import BrickletThermocoupleV2 as ThermoClass
except Exception:
    try:
        from tinkerforge.bricklet_thermocouple import BrickletThermocouple as ThermoClass
    except Exception:
        ThermoClass = None

# Industrial Analog In 2.0: else None
Ain2Class = None
try:
    from tinkerforge.bricklet_industrial_analog_in_v2 import BrickletIndustrialAnalogInV2 as Ain2Class
except Exception:
    Ain2Class = None
# ----------------------------------------------------------


# ===================== CONFIGURE THESE =====================
TF_HOST = "localhost"
TF_PORT = 4223

# Put your real UIDs from Brick Viewer here to use live data
UID_THERMOCOUPLE = "YOUR_TC_UID"
UID_ANALOG       = "YOUR_AIN_UID"

# Pressure input scaling
PRESSURE_MODE = "voltage"   # "voltage" (0–10 V) or "current" (4–20 mA)

# Voltage mapping (example: 0–10 V -> 0–10 bar)
PRESSURE_V_MIN = 0.0
PRESSURE_V_MAX = 10.0
PRESSURE_BAR_MIN = 0.0
PRESSURE_BAR_MAX = 10.0

# Current mapping (example: 4–20 mA -> 0–10 bar)
PRESSURE_mA_MIN = 4.0
PRESSURE_mA_MAX = 20.0
PRESSURE_BAR_MIN_mA = 0.0
PRESSURE_BAR_MAX_mA = 10.0

# If device/signal missing/zero, simulate values so UI still runs
SIMULATE_PRESSURE_WHEN_ZERO_OR_ERROR = True

MFCS_DB_PATH = Path("mfcs.json")
SNAPSHOT_CSV = Path("snapshots.csv")
# ===========================================================


def load_mfcs() -> List[Dict[str, Any]]:
    if MFCS_DB_PATH.exists():
        try:
            return json.loads(MFCS_DB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return [
        {"name": "MFC_10SLPM_Air", "full_scale_slpm": 10.0, "rated_gas": "Air", "spec_p_in_bar": 2.0, "spec_p_out_bar": 1.0},
        {"name": "MFC_50SLPM_N2",  "full_scale_slpm": 50.0, "rated_gas": "Nitrogen", "spec_p_in_bar": 3.0, "spec_p_out_bar": 1.1},
    ]

def save_mfcs(mfcs: List[Dict[str, Any]]):
    MFCS_DB_PATH.write_text(json.dumps(mfcs, indent=2), encoding="utf-8")


class ManageMfcDialog(QDialog):
    """Dialog to add a new MFC entry."""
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
    """Background worker for Tinkerforge devices (or simulation)."""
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
        self._ain = None

    def start(self):
        if IPConnection is None:
            self.status.emit("Tinkerforge library not found — simulating sensors.")
            self._running = True
            return

        try:
            self._ipcon = IPConnection()
            self._ipcon.connect(TF_HOST, TF_PORT)

            if ThermoClass is not None and UID_THERMOCOUPLE != "YOUR_TC_UID":
                self._tc = ThermoClass(UID_THERMOCOUPLE, self._ipcon)

            if Ain2Class is not None and UID_ANALOG != "YOUR_AIN_UID":
                self._ain = Ain2Class(UID_ANALOG, self._ipcon)

            if self._tc is None and self._ain is None:
                self.status.emit("No TF devices configured — simulating sensors.")
            else:
                self.status.emit("Connected to Tinkerforge.")

            self._running = True

        except Exception as e:
            self.error.emit(f"TF connect error: {e}")
            self._running = True  # keep loop alive to simulate

    def stop(self):
        self._running = False
        try:
            if self._ipcon:
                self._ipcon.disconnect()
        except Exception:
            pass
        self.status.emit("Disconnected.")

    def loop(self):
        self.start()
        while self._running:
            t0 = time.time()

            # ---- Temperature ----
            try:
                if self._tc is not None:
                    tc_raw = self._tc.get_temperature()  # centi-°C
                    temp_c = tc_raw / 100.0
                else:
                    temp_c = 25.0 + 5.0 * math.sin(time.time()*0.2)
                self.temperature_updated.emit(float(temp_c))
            except Exception as e:
                self.error.emit(f"Thermocouple read error: {e}")
                self.temperature_updated.emit(25.0 + 5.0 * math.sin(time.time()*0.2))

            # ---- Pressure (Analog In 2.0) ----
            try:
                bar_val = None
                raw_val = None
                if self._ain is not None:
                    if PRESSURE_MODE.lower() == "voltage":
                        mv = self._ain.get_voltage()  # mV
                        v = mv / 1000.0
                        raw_val = v
                        v_clamped = max(min(v, PRESSURE_V_MAX), PRESSURE_V_MIN)
                        span_v = (PRESSURE_V_MAX - PRESSURE_V_MIN) or 1.0
                        span_bar = (PRESSURE_BAR_MAX - PRESSURE_BAR_MIN)
                        bar_val = PRESSURE_BAR_MIN + ((v_clamped - PRESSURE_V_MIN) / span_v) * span_bar
                        if SIMULATE_PRESSURE_WHEN_ZERO_OR_ERROR and v < 0.01:
                            bar_val = 1.2 + 0.2 * math.sin(time.time()*0.3)
                            raw_val = 0.0
                    else:
                        ua = self._ain.get_current()  # µA
                        ma = ua / 1000.0
                        raw_val = ma
                        ma_clamped = max(min(ma, PRESSURE_mA_MAX), PRESSURE_mA_MIN)
                        span_ma = (PRESSURE_mA_MAX - PRESSURE_mA_MIN) or 1.0
                        span_bar = (PRESSURE_BAR_MAX_mA - PRESSURE_BAR_MIN_mA)
                        bar_val = PRESSURE_BAR_MIN_mA + ((ma_clamped - PRESSURE_mA_MIN) / span_ma) * span_bar
                        if SIMULATE_PRESSURE_WHEN_ZERO_OR_ERROR and ma < 0.1:
                            bar_val = 1.2 + 0.2 * math.sin(time.time()*0.3)
                            raw_val = 0.0
                else:
                    bar_val = 1.2 + 0.2 * math.sin(time.time()*0.3)
                    raw_val = 0.0

                if bar_val is not None:
                    self.pressure_updated.emit(float(bar_val), float(raw_val if raw_val is not None else 0.0))
            except Exception as e:
                self.error.emit(f"AnalogIn read error: {e}")
                if SIMULATE_PRESSURE_WHEN_ZERO_OR_ERROR:
                    self.pressure_updated.emit(1.2 + 0.2 * math.sin(time.time()*0.3), 0.0)

            elapsed = time.time() - t0
            time.sleep(max(0.0, (self.poll_ms/1000.0) - elapsed))

        self.stop()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Test Rig UI — PyQt6 (Tinkerforge-safe)")
        self.resize(1280, 860)

        # state
        self.mfcs = load_mfcs()
        self.running = False
        self.t = 0
        self.history_t = []
        self.hist_pressure = []
        self.hist_temp = []
        self.hist_alicat = []
        self.hist_mfc_flow = []

        # hold latest sensor values from worker (callbacks do NOT append)
        self.last_temp: Optional[float] = None
        self.last_pressure: Optional[float] = None

        central = QWidget(self); self.setCentralWidget(central)
        vroot = QVBoxLayout(central)
        vroot.addWidget(self._build_inputs_group())
        vroot.addWidget(self._build_plots_group())
        vroot.addLayout(self._build_controls())

        # GUI timer (Alicat + MFC demo + dP/dt). Only _tick() appends to buffers.
        self.timer = QTimer(self); self.timer.setInterval(50); self.timer.timeout.connect(self._tick)

        # Tinkerforge worker thread
        self.tf_thread = QThread(self)
        self.tf_worker = TinkerforgeWorker(poll_ms=200)
        self.tf_worker.moveToThread(self.tf_thread)
        self.tf_thread.started.connect(self.tf_worker.loop)
        self.tf_worker.temperature_updated.connect(self._on_temp)
        self.tf_worker.pressure_updated.connect(self._on_pressure)
        self.tf_worker.status.connect(self._on_status)
        self.tf_worker.error.connect(self._on_error)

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
        self.sliderSetpoint = QSlider(Qt.Orientation.Horizontal); self.sliderSetpoint.setRange(1, 100); self.sliderSetpoint.setValue(10)
        self.spinSetpoint = QSpinBox(); self.spinSetpoint.setRange(1, 100); self.spinSetpoint.setValue(10)
        self.sliderSetpoint.valueChanged.connect(self.spinSetpoint.setValue)
        self.spinSetpoint.valueChanged.connect(self.sliderSetpoint.setValue)
        grid.addWidget(self.sliderSetpoint, r, 1); grid.addWidget(self.spinSetpoint, r, 2); r += 1

        self.btnApplySetpoint = QPushButton("Apply Setpoint")
        self.lblAppliedSetpoint = QLabel("Applied: 10 %")
        self.lblPendingSetpoint = QLabel("Pending: 10 %")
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
        self.plotAlicatFlow = pg.PlotWidget(title="Alicat Flow [SLPM]")
        self.plotMfcFlow = pg.PlotWidget(title="MFC Flow [SLPM]")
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

        grid.addWidget(QLabel("dP/dt [bar/s]:"), 4, 0)
        self.valueRoc = QLineEdit("0.0000"); self.valueRoc.setReadOnly(True)
        grid.addWidget(self.valueRoc, 4, 1)
        return box

    def _build_controls(self) -> QHBoxLayout:
        h = QHBoxLayout()
        self.btnStart = QPushButton("Start"); self.btnStop = QPushButton("Stop"); self.btnSnapshot = QPushButton("Capture Snapshot")
        self.btnStart.clicked.connect(self._start); self.btnStop.clicked.connect(self._stop); self.btnSnapshot.clicked.connect(self._snapshot)
        h.addWidget(self.btnStart); h.addWidget(self.btnStop); h.addWidget(self.btnSnapshot); h.addStretch(1)
        return h

    # ----- Manage MFCs handler -----
    def _open_manage_mfcs(self):
        dlg = ManageMfcDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            rec = dlg.get_record()
            if any(m["name"] == rec["name"] for m in self.mfcs):
                QMessageBox.warning(self, "Duplicate name", f'An MFC named "{rec["name"]}" already exists.')
                return
            self.mfcs.append(rec)
            save_mfcs(self.mfcs)
            self._populate_mfc_combo()
            self.comboMfc.setCurrentIndex(self.comboMfc.count() - 1)

    # ----- callbacks from UI / worker -----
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
        self.statusBar().showMessage(f"Setpoint applied: {self.applied_setpoint} %", 2000)

    def _update_pending_style(self, pending_val: int):
        self.lblPendingSetpoint.setStyleSheet("" if pending_val == self.applied_setpoint else "color: orange; font-weight: 600;")

    def _on_temp(self, temp_c: float):
        # store latest only; appending happens in _tick()
        self.last_temp = float(temp_c)
        self.valTemperature.setText(f"{temp_c:.2f} °C")

    def _on_pressure(self, pressure_bar: float, raw_val: float):
        # store latest only; appending happens in _tick()
        self.last_pressure = float(pressure_bar)
        self.valPressure.setText(f"{pressure_bar:.3f} bar")

    def _on_status(self, msg: str): self.statusBar().showMessage(msg, 2000)
    def _on_error(self, msg: str):  self.statusBar().showMessage(f"Error: {msg}", 4000)

    # ----- plotting helper: always match x/y lengths -----
    def _plot_xy(self, curve, x_list, y_list):
        n = min(len(x_list), len(y_list))
        if n > 0:
            curve.setData(x_list[-n:], y_list[-n:])
        else:
            curve.setData([], [])

    # ----- GUI timer: single source of time/index and appends -----
    def _tick(self):
        # advance time/index ONCE per frame
        self._ensure_index_tick()

        # pressure
        if self.last_pressure is None:
            p = self.hist_pressure[-1] if self.hist_pressure else 0.0
        else:
            p = self.last_pressure
        self.hist_pressure.append(p)

        # temperature
        if self.last_temp is None:
            T = self.hist_temp[-1] if self.hist_temp else 25.0
        else:
            T = self.last_temp
        self.hist_temp.append(T)

        # Alicat (demo)
        a = 10 + 2 * math.cos(self.t * 0.015)
        self.hist_alicat.append(a)

        # MFC flow (demo, uses applied setpoint)
        mfc = (self.applied_setpoint / 100.0) * 20 + 0.5 * math.sin(self.t * 0.04)
        self.hist_mfc_flow.append(mfc)

        # Trim all histories to same maximum length
        N = 2000
        for buf_name in ("history_t", "hist_pressure", "hist_temp", "hist_alicat", "hist_mfc_flow"):
            buf = getattr(self, buf_name)
            if len(buf) > N:
                setattr(self, buf_name, buf[-N:])

        # Plot with matched lengths
        self._plot_xy(self.cPressure,  self.history_t, self.hist_pressure)
        self._plot_xy(self.cTemp,      self.history_t, self.hist_temp)
        self._plot_xy(self.cAlicat,    self.history_t, self.hist_alicat)
        self._plot_xy(self.cMfc,       self.history_t, self.hist_mfc_flow)

        # numeric readouts
        self.valAlicatFlow.setText(f"{a:.3f} SLPM")
        self.valMfcFlow.setText(f"{mfc:.3f} SLPM")

        # dP/dt over last ~1s (20 ticks at 50 ms)
        k = 20
        if len(self.hist_pressure) > k:
            dp = self.hist_pressure[-1] - self.hist_pressure[-k]
            dt = (k * self.timer.interval()) / 1000.0
            self.valueRoc.setText(f"{dp / dt:.4f}")
        else:
            self.valueRoc.setText("0.0000")

    def _ensure_index_tick(self):
        self.t += 1
        if len(self.history_t) == 0 or self.history_t[-1] != self.t:
            self.history_t.append(self.t)

    def _open_manage_mfcs(self):
        dlg = ManageMfcDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            rec = dlg.get_record()
            if any(m["name"] == rec["name"] for m in self.mfcs):
                QMessageBox.warning(self, "Duplicate name", f'An MFC named "{rec["name"]}" already exists.')
                return
            self.mfcs.append(rec)
            save_mfcs(self.mfcs)
            self._populate_mfc_combo()
            self.comboMfc.setCurrentIndex(self.comboMfc.count() - 1)

    def _snapshot(self):
        row = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mfc_inlet_bar": f"{self.spinMfcInletP.value():.2f}",
            "mfc_selected": self.comboMfc.currentText(),
            "working_fluid": self.comboFluid.currentText(),
            "setpoint_pending_percent": f"{self.spinSetpoint.value()}",
            "setpoint_applied_percent": f"{self.applied_setpoint}",
            "pressure_bar": self.valPressure.text(),
            "temperature_C": self.valTemperature.text(),
            "alicat_slpm": self.valAlicatFlow.text(),
            "mfc_flow_slpm": self.valMfcFlow.text(),
            "dpdt_bar_per_s": self.valueRoc.text(),
        }
        write_header = not SNAPSHOT_CSV.exists()
        with SNAPSHOT_CSV.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row.keys()))
            if write_header: w.writeheader()
            w.writerow(row)
        self.statusBar().showMessage(f"Snapshot saved → {SNAPSHOT_CSV.name}", 3000)

    def _start(self):
        if self.running: return
        self.running = True; self.statusBar().showMessage("Acquisition started")
        if not self.tf_thread.isRunning(): self.tf_thread.start()
        self.timer.start()

    def _stop(self):
        if not self.running: return
        self.running = False; self.statusBar().showMessage("Acquisition stopped")
        self.timer.stop()
        if self.tf_thread.isRunning():
            self.tf_worker._running = False
            self.tf_thread.quit(); self.tf_thread.wait(2000)

    def closeEvent(self, event):
        try:
            if self.tf_thread.isRunning():
                self.tf_worker._running = False
                self.tf_thread.quit()
                self.tf_thread.wait(2000)
        except Exception:
            pass
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    pg.setConfigOption("background", "w"); pg.setConfigOption("foreground", "k")
    w = MainWindow(); w.show()
    sys.exit(app.exec())
