"""Oscilloscope display + acquisition control widget."""
from __future__ import annotations
import csv
import multiprocessing
import time
from collections import deque
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox,
    QLabel, QPushButton, QDoubleSpinBox, QSpinBox, QComboBox,
    QFileDialog, QSizePolicy, QCheckBox,
)
from PyQt6.QtCore import Qt, QThread, QObject, pyqtSignal, pyqtSlot

from pa_hardware.oscilloscope import OscilloscopeController
from gui import metadata, scope_process

# Number of captures averaged: default for the GUI's "N" box, and its
# maximum (each buffered trace is up to 16384 samples x 8 bytes = 131 kB,
# so 5000 traces can take ~650 MB at full record length).
_AVERAGE_N_DEFAULT = 50
_AVERAGE_N_MAX = 5000
# Subfolder (next to the averaged CSV) for "Save Avg + Singles".
_SINGLES_SUBFOLDER = "single_traces"
_RATE_WINDOW_N = 20  # frames averaged over for the live acquisition-rate readout
# Minimum time between plot redraws. Redrawing every frame at the laser's
# 100 Hz kept the GUI thread busy holding Python's GIL, which delayed the
# acquisition thread enough to miss every other shot (headless, the same
# capture loop caught all 100 Hz). Frames still all reach the average
# buffer, Save and the rate readout — only redrawing is throttled.
_REDRAW_INTERVAL_S = 1 / 30


class _AcquisitionWorker(QObject):
    # time_us, voltage_mv (np.ndarray), captured_at (time.monotonic())
    data_ready = pyqtSignal(object, object, float)
    error = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, scope, params: dict):
        super().__init__()
        self._scope = scope
        self._params = params
        self._running = False

    @pyqtSlot()
    def run(self):
        self._running = True
        while self._running:
            try:
                t, v = self._scope.capture_block(**self._params)
                if len(v) == 0:
                    # No genuine trigger this cycle (Normal-mode semantics —
                    # see OscilloscopeController.capture_block); skip so the
                    # plot holds the last real trace instead of going blank.
                    continue
                self.data_ready.emit(t, v, time.monotonic())
            except Exception as exc:
                self.error.emit(str(exc))
                break
        self.finished.emit()

    def stop(self):
        self._running = False

    @pyqtSlot()
    def run_once(self):
        """Single-shot capture, executed in the worker thread.

        A plain function connected to QThread.started (the previous
        approach) has no QObject to give Qt a thread affinity for, so it
        actually runs on whichever thread emits the signal — in this case
        the GUI thread itself, freezing the UI for up to 5s if a trigger is
        slow to arrive. A real method on this QObject (already moved to the
        worker thread) runs there instead, like run() already does.
        """
        try:
            t, v = self._scope.capture_block(**self._params)
            if len(v) == 0:
                self.error.emit("No trigger within timeout")
            else:
                self.data_ready.emit(t, v, time.monotonic())
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class _ProcessAcquisitionWorker(QObject):
    """Continuous Red Pitaya acquisition in a child process (see
    gui/scope_process.py for why); this QObject only relays its frames.

    The Red Pitaya takes one SCPI client at a time, so the GUI's own
    controller is disconnected while the child runs and reconnected after.
    Same signals and stop() as _AcquisitionWorker.
    """
    data_ready = pyqtSignal(object, object, float)
    error = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, scope: OscilloscopeController, params: dict):
        super().__init__()
        self._scope = scope
        self._params = params
        self._running = False

    def stop(self):
        self._running = False

    @pyqtSlot()
    def run(self):
        self._running = True
        # spawn, not fork: forking a process that already runs Qt and
        # several threads can deadlock the child.
        ctx = multiprocessing.get_context("spawn")
        frames = ctx.Queue()
        stop = ctx.Event()
        config = self._scope.connection_config()
        self._scope.disconnect()
        proc = ctx.Process(
            target=scope_process.acquisition_main,
            args=(config, self._params, frames, stop),
            daemon=True,
        )
        proc.start()
        try:
            done = False
            while not done:
                if not self._running:
                    stop.set()
                done = self._relay(scope_process.drain(frames, 0.05))
                if not done and not proc.is_alive():
                    # It may have just exited after queueing "done".
                    if not self._relay(scope_process.drain(frames, 0.5)):
                        self.error.emit(
                            f"acquisition process exited unexpectedly (code {proc.exitcode})"
                        )
                    done = True
        finally:
            stop.set()
            proc.join(timeout=10)
            if proc.is_alive():
                proc.terminate()
                proc.join()
            try:
                self._scope.connect()
            except Exception as exc:
                self.error.emit(f"Reconnecting to the scope failed: {exc}")
            self.finished.emit()

    def _relay(self, messages) -> bool:
        """Emit queued child messages as signals; True once "done" is seen."""
        for msg in messages:
            if msg[0] == "frame":
                self.data_ready.emit(msg[1], msg[2], msg[3])
            elif msg[0] == "error":
                self.error.emit(msg[1])
            elif msg[0] == "done":
                return True
        return False


class OscilloscopeWidget(QWidget):
    """Waveform display and acquisition controls — adapts to any scope backend."""

    log_message = pyqtSignal(str)

    def __init__(self, scope, parent=None):
        super().__init__(parent)
        self._scope = scope
        self._last_time: np.ndarray | None = None
        self._last_voltage: np.ndarray | None = None
        # Rolling buffer of the last N captures as (captured_at, voltage_mv),
        # N set in the GUI, for the averaged display and Save Average — never
        # touches _last_time / _last_voltage (Save Trace stays on raw data).
        # _avg_sum is their running sum, so the 30 Hz redraw costs one
        # trace-length division rather than a mean over N traces;
        # _avg_time is the time axis they all share.
        self._avg_buffer: deque[tuple[float, np.ndarray]] = deque(maxlen=_AVERAGE_N_DEFAULT)
        self._avg_sum: np.ndarray | None = None
        self._avg_time: np.ndarray | None = None
        # Background: a snapshot of the average taken with "Set Background".
        # While "Subtract BG" is on it's subtracted from the display, and
        # saves get an extra subtracted column — raw data is never altered.
        self._bg_voltage: np.ndarray | None = None
        self._bg_time: np.ndarray | None = None
        self._bg_info: dict | None = None
        # Timestamps of the last _RATE_WINDOW_N received frames, for the
        # live "Acq. rate" readout — measures actual achieved throughput,
        # not a theoretical one.
        self._frame_times: deque[float] = deque(maxlen=_RATE_WINDOW_N)
        self._last_redraw = 0.0
        # Scope settings snapshotted when the current/last acquisition was
        # started, for the metadata saved with a trace — the controls may
        # have been changed since, without affecting the data on screen.
        self._acq_settings: dict | None = None
        self._acq_started_at: str | None = None
        # Set by MainWindow; returns the laser's settings for metadata.
        self._laser_metadata_provider = None
        self._thread: QThread | None = None
        self._worker: _AcquisitionWorker | None = None
        self._setup_ui()
        self._populate_combos()

    def set_scope(self, scope) -> None:
        """Replace the scope backend and refresh controls to match its capabilities."""
        self._stop_acquisition()
        self._scope = scope
        self._populate_combos()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        layout.addWidget(self._build_plot())
        layout.addWidget(self._build_controls())
        # Axis controls are built here (they wire up to self._plot) but not
        # added to this widget's own layout — the GUI is packed enough that
        # they're placed in MainWindow's left panel instead, where there's
        # more room. See the axis_controls attribute.
        self.axis_controls = self._build_axis_controls()

    def _build_plot(self) -> pg.PlotWidget:
        pg.setConfigOptions(antialias=False, background="k", foreground="w")
        self._plot = pg.PlotWidget()
        self._plot.setLabel("bottom", "Time", units="µs")
        self._plot.setLabel("left", "Voltage", units="mV")
        self._plot.showGrid(x=True, y=True, alpha=0.3)
        self._plot.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        pen = pg.mkPen(color=(0, 200, 255), width=1)
        self._curve = self._plot.plot(pen=pen)
        return self._plot

    def _build_controls(self) -> QGroupBox:
        group = QGroupBox("Acquisition")
        outer = QVBoxLayout(group)

        # --- Settings row ---
        settings = QHBoxLayout()

        settings.addWidget(QLabel("Sample rate:"))
        self._cb_rate = QComboBox()
        self._cb_rate.setFixedWidth(110)
        self._cb_rate.currentTextChanged.connect(self._update_duration_tooltip)
        settings.addWidget(self._cb_rate)

        settings.addWidget(QLabel("Duration:"))
        self._spin_duration = QDoubleSpinBox()
        self._spin_duration.setRange(1.0, 100000.0)
        self._spin_duration.setDecimals(1)
        self._spin_duration.setValue(10.0)
        self._spin_duration.setSingleStep(1.0)
        self._spin_duration.setSuffix(" µs")
        self._spin_duration.setFixedWidth(90)
        self._spin_duration.valueChanged.connect(self._on_duration_changed)
        settings.addWidget(self._spin_duration)

        settings.addWidget(QLabel("Pre-trig:"))
        self._spin_pretrigger = QDoubleSpinBox()
        self._spin_pretrigger.setRange(0.0, self._spin_duration.value())
        self._spin_pretrigger.setDecimals(1)
        self._spin_pretrigger.setValue(0.0)
        self._spin_pretrigger.setSingleStep(1.0)
        self._spin_pretrigger.setSuffix(" µs")
        self._spin_pretrigger.setFixedWidth(90)
        self._spin_pretrigger.setToolTip(
            "How much of Duration is recorded *before* the trigger event,\n"
            "rather than after it. 0 (default) records only post-trigger,\n"
            "same as before. Capped at Duration — the rest is post-trigger."
        )
        settings.addWidget(self._spin_pretrigger)

        settings.addWidget(QLabel("Trigger:"))
        self._spin_trigger = QDoubleSpinBox()
        self._spin_trigger.setRange(-5000.0, 5000.0)
        self._spin_trigger.setValue(220.0)
        self._spin_trigger.setSuffix(" mV")
        self._spin_trigger.setFixedWidth(90)
        settings.addWidget(self._spin_trigger)

        settings.addStretch()
        outer.addLayout(settings)

        # --- Settings row 2: channel / trigger-source / range config ---
        settings2 = QHBoxLayout()

        settings2.addWidget(QLabel("Ch:"))
        self._cb_channel = QComboBox()
        self._cb_channel.setFixedWidth(55)
        settings2.addWidget(self._cb_channel)

        settings2.addWidget(QLabel("Trig src:"))
        self._cb_trig_source = QComboBox()
        self._cb_trig_source.setFixedWidth(90)
        self._cb_trig_source.setToolTip(
            "Which channel the trigger fires on.\n"
            "\"Same as Ch\" triggers on the recorded channel itself.\n"
            "Pick a different channel if the trigger source is wired in\n"
            "separately — e.g. a laser sync pulse on CH2 triggering a\n"
            "capture of the transducer signal on CH1."
        )
        self._cb_trig_source.currentTextChanged.connect(self._on_trig_source_changed)
        settings2.addWidget(self._cb_trig_source)

        settings2.addWidget(QLabel("Trig range:"))
        self._cb_trig_range = QComboBox()
        self._cb_trig_range.setFixedWidth(80)
        self._cb_trig_range.setToolTip(
            "Input range for the trigger channel, when it's different from\n"
            "the recorded channel. Set wide enough to avoid clipping the\n"
            "trigger source (e.g. a several-volt TTL sync pulse)."
        )
        settings2.addWidget(self._cb_trig_range)

        settings2.addWidget(QLabel("Trig edge:"))
        self._cb_trig_edge = QComboBox()
        self._cb_trig_edge.addItems(["Rising", "Falling"])
        self._cb_trig_edge.setFixedWidth(70)
        self._cb_trig_edge.setToolTip(
            "Which edge of the trigger source fires the capture.\n"
            "Use \"Falling\" for sources that dip low on the actual event\n"
            "and recover afterward (e.g. some lasers' Signal Out) — \"Rising\"\n"
            "there would trigger on the recovery, not the event itself."
        )
        settings2.addWidget(self._cb_trig_edge)

        settings2.addWidget(QLabel("Coupling:"))
        self._cb_coupling = QComboBox()
        self._cb_coupling.setFixedWidth(55)
        settings2.addWidget(self._cb_coupling)

        settings2.addWidget(QLabel("Range:"))
        self._cb_range = QComboBox()
        self._cb_range.setFixedWidth(80)
        settings2.addWidget(self._cb_range)

        settings2.addStretch()
        outer.addLayout(settings2)

        # --- Button row ---
        buttons = QHBoxLayout()
        self._btn_single = QPushButton("Single Capture")
        self._btn_single.setFixedHeight(30)
        self._btn_single.clicked.connect(self._start_single)

        self._btn_continuous = QPushButton("Continuous")
        self._btn_continuous.setFixedHeight(30)
        self._btn_continuous.setCheckable(True)
        self._btn_continuous.toggled.connect(self._on_continuous_toggled)

        self._btn_stop = QPushButton("Stop")
        self._btn_stop.setFixedHeight(30)
        self._btn_stop.setEnabled(False)
        self._btn_stop.clicked.connect(self._stop_acquisition)

        self._btn_save = QPushButton("Save Trace…")
        self._btn_save.setFixedHeight(30)
        self._btn_save.setEnabled(False)
        self._btn_save.clicked.connect(self._save_trace)

        self._btn_average = QPushButton("Average")
        self._btn_average.setFixedHeight(30)
        self._btn_average.setCheckable(True)
        self._btn_average.setToolTip(
            "Display the running average of the last N captures (N box)\n"
            "instead of the raw single-shot trace. Display only — acquisition,\n"
            "Save Trace, and everything else still use the raw data."
        )
        self._btn_average.toggled.connect(self._on_average_toggled)

        self._spin_avg_n = QSpinBox()
        self._spin_avg_n.setRange(1, _AVERAGE_N_MAX)
        self._spin_avg_n.setValue(_AVERAGE_N_DEFAULT)
        self._spin_avg_n.setPrefix("N = ")
        self._spin_avg_n.setFixedHeight(30)
        self._spin_avg_n.setFixedWidth(95)
        # Apply only on Enter / focus loss / arrows: typing "200" would
        # otherwise shrink the buffer to 2 on the way, discarding traces.
        self._spin_avg_n.setKeyboardTracking(False)
        self._spin_avg_n.setToolTip(
            "Number of most recent captures averaged (display and saves).\n"
            "Changing it keeps the most recent traces already collected."
        )
        self._spin_avg_n.valueChanged.connect(self._on_avg_n_changed)

        self._btn_save_average = QPushButton("Save Average…")
        self._btn_save_average.setFixedHeight(30)
        self._btn_save_average.setEnabled(False)
        self._btn_save_average.setToolTip(
            "Save the running average of the last N captures to CSV,\n"
            "regardless of whether the Average display is currently toggled on."
        )
        self._btn_save_average.clicked.connect(lambda: self._save_average_trace(False))

        self._btn_save_avg_singles = QPushButton("Save Avg + Singles…")
        self._btn_save_avg_singles.setFixedHeight(30)
        self._btn_save_avg_singles.setEnabled(False)
        self._btn_save_avg_singles.setToolTip(
            "Save the average of the last N captures, plus each of those N\n"
            f"captures as its own CSV in a '{_SINGLES_SUBFOLDER}' subfolder next\n"
            "to it (name_000.csv = oldest … in capture order)."
        )
        self._btn_save_avg_singles.clicked.connect(lambda: self._save_average_trace(True))

        for btn in (self._btn_single, self._btn_continuous,
                    self._btn_stop, self._btn_save, self._btn_average,
                    self._spin_avg_n, self._btn_save_average,
                    self._btn_save_avg_singles):
            buttons.addWidget(btn)
        buttons.addStretch()

        buttons.addWidget(QLabel("Acq. rate:"))
        self._lbl_acq_rate = QLabel("-- Hz")
        self._lbl_acq_rate.setStyleSheet("font-weight: bold;")
        self._lbl_acq_rate.setToolTip(
            "Actual achieved capture rate, measured from real inter-frame\n"
            f"timing over the last {_RATE_WINDOW_N} frames received — not a\n"
            "theoretical figure. Continuous mode only; a genuine miss (no\n"
            "trigger that cycle) doesn't count as a frame, so this reflects\n"
            "real throughput, not the underlying trigger source's rate."
        )
        buttons.addWidget(self._lbl_acq_rate)

        outer.addLayout(buttons)

        # --- Background row ---
        bg_row = QHBoxLayout()
        self._btn_set_bg = QPushButton("Set Background")
        self._btn_set_bg.setFixedHeight(30)
        self._btn_set_bg.setEnabled(False)
        self._btn_set_bg.setToolTip(
            "Store the current average of the last N captures as the background\n"
            "(whether or not the Average display is on). Replaces any previous one."
        )
        self._btn_set_bg.clicked.connect(self._set_background)

        self._btn_subtract_bg = QPushButton("Subtract BG")
        self._btn_subtract_bg.setFixedHeight(30)
        self._btn_subtract_bg.setCheckable(True)
        self._btn_subtract_bg.setEnabled(False)
        self._btn_subtract_bg.setStyleSheet(
            "QPushButton:checked { background-color: #1E88E5; color: white; font-weight: bold; }"
        )
        self._btn_subtract_bg.setToolTip(
            "Subtract the stored background from the displayed trace (raw or\n"
            "averaged). Saved files keep the raw voltage_mv column and get an\n"
            "extra voltage_minus_bg_mv column, plus <name>_background.csv."
        )
        self._btn_subtract_bg.toggled.connect(self._on_subtract_bg_toggled)

        self._lbl_bg = QLabel("Background: none")
        self._lbl_bg.setStyleSheet("color: gray;")

        bg_row.addWidget(self._btn_set_bg)
        bg_row.addWidget(self._btn_subtract_bg)
        bg_row.addWidget(self._lbl_bg)
        bg_row.addStretch()
        outer.addLayout(bg_row)

        return group

    def _build_axis_controls(self) -> QGroupBox:
        group = QGroupBox("Axes")
        outer = QVBoxLayout(group)

        x_row = QHBoxLayout()
        x_row.addWidget(QLabel("X:"))
        self._chk_x_auto = QCheckBox("Auto")
        self._chk_x_auto.setChecked(True)
        self._chk_x_auto.toggled.connect(self._on_x_auto_toggled)
        x_row.addWidget(self._chk_x_auto)

        self._spin_x_min = QDoubleSpinBox()
        self._spin_x_min.setRange(-1e6, 1e6)
        self._spin_x_min.setDecimals(2)
        self._spin_x_min.setValue(0.0)
        self._spin_x_min.setSuffix(" µs")
        self._spin_x_min.setFixedWidth(100)
        self._spin_x_min.setEnabled(False)
        self._spin_x_min.valueChanged.connect(self._on_x_range_changed)
        x_row.addWidget(self._spin_x_min)

        x_row.addWidget(QLabel("to"))

        self._spin_x_max = QDoubleSpinBox()
        self._spin_x_max.setRange(-1e6, 1e6)
        self._spin_x_max.setDecimals(2)
        self._spin_x_max.setValue(1000.0)
        self._spin_x_max.setSuffix(" µs")
        self._spin_x_max.setFixedWidth(100)
        self._spin_x_max.setEnabled(False)
        self._spin_x_max.valueChanged.connect(self._on_x_range_changed)
        x_row.addWidget(self._spin_x_max)

        x_row.addStretch()
        outer.addLayout(x_row)

        y_row = QHBoxLayout()
        y_row.addWidget(QLabel("Y:"))
        self._chk_y_auto = QCheckBox("Auto")
        self._chk_y_auto.setChecked(True)
        self._chk_y_auto.toggled.connect(self._on_y_auto_toggled)
        y_row.addWidget(self._chk_y_auto)

        self._spin_y_min = QDoubleSpinBox()
        self._spin_y_min.setRange(-1e5, 1e5)
        self._spin_y_min.setDecimals(1)
        self._spin_y_min.setValue(-1000.0)
        self._spin_y_min.setSuffix(" mV")
        self._spin_y_min.setFixedWidth(100)
        self._spin_y_min.setEnabled(False)
        self._spin_y_min.valueChanged.connect(self._on_y_range_changed)
        y_row.addWidget(self._spin_y_min)

        y_row.addWidget(QLabel("to"))

        self._spin_y_max = QDoubleSpinBox()
        self._spin_y_max.setRange(-1e5, 1e5)
        self._spin_y_max.setDecimals(1)
        self._spin_y_max.setValue(1000.0)
        self._spin_y_max.setSuffix(" mV")
        self._spin_y_max.setFixedWidth(100)
        self._spin_y_max.setEnabled(False)
        self._spin_y_max.valueChanged.connect(self._on_y_range_changed)
        y_row.addWidget(self._spin_y_max)

        y_row.addStretch()
        outer.addLayout(y_row)

        return group

    def _on_x_auto_toggled(self, checked: bool) -> None:
        self._spin_x_min.setEnabled(not checked)
        self._spin_x_max.setEnabled(not checked)
        if checked:
            self._plot.enableAutoRange(axis="x", enable=True)
        else:
            self._plot.setXRange(
                self._spin_x_min.value(), self._spin_x_max.value(), padding=0
            )

    def _on_x_range_changed(self, _value: float) -> None:
        if not self._chk_x_auto.isChecked():
            self._plot.setXRange(
                self._spin_x_min.value(), self._spin_x_max.value(), padding=0
            )

    def _on_y_auto_toggled(self, checked: bool) -> None:
        self._spin_y_min.setEnabled(not checked)
        self._spin_y_max.setEnabled(not checked)
        if checked:
            self._plot.enableAutoRange(axis="y", enable=True)
        else:
            self._plot.setYRange(
                self._spin_y_min.value(), self._spin_y_max.value(), padding=0
            )

    def _on_y_range_changed(self, _value: float) -> None:
        if not self._chk_y_auto.isChecked():
            self._plot.setYRange(
                self._spin_y_min.value(), self._spin_y_max.value(), padding=0
            )

    def _populate_combos(self) -> None:
        """Fill combo boxes with options exposed by the current scope class."""
        cls = type(self._scope)

        self._cb_rate.clear()
        self._cb_rate.addItems(list(cls.SAMPLE_RATES.keys()))

        self._cb_channel.clear()
        self._cb_channel.addItems(cls.CHANNEL_LABELS)

        self._cb_coupling.clear()
        self._cb_coupling.addItems(cls.COUPLING_LABELS)
        if "DC" in cls.COUPLING_LABELS:
            self._cb_coupling.setCurrentText("DC")

        self._cb_range.clear()
        self._cb_range.addItems(cls.RANGE_LABELS)
        if "1 V" in cls.RANGE_LABELS:
            self._cb_range.setCurrentText("1 V")

        self._cb_trig_source.clear()
        self._cb_trig_source.addItems(["Same as Ch"] + list(cls.CHANNEL_LABELS))

        self._cb_trig_range.clear()
        self._cb_trig_range.addItems(cls.RANGE_LABELS)
        # 1 V: matches the Red Pitaya's LV jumpers. On the Red Pitaya the
        # range must match the physical jumper (it only selects the
        # calibration), and a 20 V setting on an LV input puts the trigger
        # threshold ~20x too low (220 mV → ~11 mV) → false triggers.
        if "1 V" in cls.RANGE_LABELS:
            self._cb_trig_range.setCurrentText("1 V")
        elif cls.RANGE_LABELS:
            self._cb_trig_range.setCurrentIndex(len(cls.RANGE_LABELS) - 1)
        self._cb_trig_range.setEnabled(False)

        self._update_duration_tooltip()

    def _on_trig_source_changed(self, text: str) -> None:
        self._cb_trig_range.setEnabled(text != "Same as Ch")

    def _on_duration_changed(self, duration_us: float) -> None:
        """Keep Pre-trig capped at the current Duration (it can't exceed it)."""
        self._spin_pretrigger.setMaximum(duration_us)

    def _update_duration_tooltip(self) -> None:
        """Explain the duration field's hardware-buffer clamp for the current rate."""
        cls = type(self._scope)
        max_samples = getattr(cls, "MAX_SAMPLES", None)
        rate_label = self._cb_rate.currentText()

        if not max_samples or not rate_label:
            self._spin_duration.setToolTip(
                "Total length of the captured window (pre-trigger + post-trigger).\n"
                "The scope's onboard buffer holds a fixed number of samples, so\n"
                "past a certain point raising the duration has no effect — it\n"
                "silently clamps to whatever that buffer holds at the current\n"
                "sample rate. Lower the sample rate for a longer capture window."
            )
            return

        rate_hz = cls.SAMPLE_RATES[rate_label]
        max_us = max_samples / rate_hz * 1e6
        self._spin_duration.setToolTip(
            "Total length of the captured window (pre-trigger + post-trigger).\n"
            f"The scope's buffer holds {max_samples:,} samples, so at {rate_label}\n"
            f"the longest possible capture is ~{max_us:.3g} µs — requesting more\n"
            "just clamps to that limit. Lower the sample rate for a longer window."
        )

    # ------------------------------------------------------------------
    # Acquisition
    # ------------------------------------------------------------------

    def _get_acq_params(self) -> dict:
        cls = type(self._scope)
        self._scope.configure_channel(
            channel=self._cb_channel.currentText(),
            coupling=self._cb_coupling.currentText(),
            range_label=self._cb_range.currentText(),
        )
        trig_source = self._cb_trig_source.currentText()
        self._scope.configure_trigger_channel(
            channel=None if trig_source == "Same as Ch" else trig_source,
            range_label=self._cb_trig_range.currentText(),
            edge=self._cb_trig_edge.currentText().lower(),
        )
        return {
            "sample_rate_hz": cls.SAMPLE_RATES[self._cb_rate.currentText()],
            # The scope API is in milliseconds; the UI displays microseconds
            # for finer control at short durations, so convert at this
            # boundary — the only place unit conversion should happen.
            "duration_ms": self._spin_duration.value() / 1e3,
            "trigger_mv": self._spin_trigger.value(),
            "pretrigger_ms": self._spin_pretrigger.value() / 1e3,
        }

    def get_acq_params(self) -> dict:
        """Public accessor for external callers (e.g. the Scan tab) that need
        the scope's current acquisition settings without duplicating the
        UI's own config logic. Also applies the channel/trigger config to
        the scope, same as starting a capture from this widget would."""
        return self._get_acq_params()

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    def _scope_settings(self) -> dict:
        """The acquisition controls as currently set, for metadata files."""
        cls = type(self._scope)
        rate_label = self._cb_rate.currentText()
        trig_source = self._cb_trig_source.currentText()
        settings = {
            "model": cls.__name__,
            "channel": self._cb_channel.currentText(),
            "coupling": self._cb_coupling.currentText(),
            "range": self._cb_range.currentText(),
            "sample_rate": rate_label,
            "sample_rate_hz": cls.SAMPLE_RATES.get(rate_label),
            "duration_us": self._spin_duration.value(),
            "pretrigger_us": self._spin_pretrigger.value(),
            "trigger_level_mv": self._spin_trigger.value(),
            "trigger_source": trig_source,
            "trigger_range": None if trig_source == "Same as Ch" else self._cb_trig_range.currentText(),
            "trigger_edge": self._cb_trig_edge.currentText().lower(),
        }
        if isinstance(self._scope, OscilloscopeController):
            settings["ip"] = self._scope.connection_config()["ip"]
        return settings

    def set_laser_metadata_provider(self, provider) -> None:
        """provider() -> dict of laser settings, recorded in metadata files."""
        self._laser_metadata_provider = provider

    def laser_metadata(self) -> dict | None:
        if self._laser_metadata_provider is None:
            return None
        try:
            return self._laser_metadata_provider()
        except Exception as exc:
            return {"error": f"could not read laser settings: {exc}"}

    def acquisition_metadata(self) -> dict:
        """Current scope + laser settings, for callers saving their own data
        with these settings (e.g. the Scan tab)."""
        return {"scope": self._scope_settings(), "laser": self.laser_metadata()}

    def _write_trace_metadata(
        self,
        csv_path: str,
        t: np.ndarray | None = None,
        averaged: int | None = None,
        singles: dict | None = None,
        background: dict | None = None,
    ) -> Path:
        if t is None:
            t = self._last_time
        columns = ["time_us", "voltage_mv"]
        if background is not None:
            columns.append("voltage_minus_bg_mv")
        trace = {
            "file": Path(csv_path).name,
            "columns": columns,
            "n_samples": len(t),
            "sample_interval_us": float(t[1] - t[0]) if len(t) > 1 else None,
            "time_zero": "trigger event (negative times are pre-trigger)",
        }
        if averaged is not None:
            trace["averaged_captures"] = averaged
            trace["average_n_setting"] = self._avg_buffer.maxlen
        if singles is not None:
            trace["single_traces"] = singles
        data = {
            "saved_at": metadata.now_iso(),
            "acquisition_started_at": self._acq_started_at,
            "trace": trace,
            "scope": self._acq_settings,
            "laser": self.laser_metadata(),
            "background": background,
        }
        path = metadata.sidecar_path(csv_path)
        metadata.write_json(path, data)
        return path

    def set_scan_active(self, active: bool) -> None:
        """Lock out manual capture while an external scan owns the scope."""
        if active:
            self._stop_acquisition()
        self._btn_single.setEnabled(not active)
        self._btn_continuous.setEnabled(not active)

    def _start_acquisition(self, continuous: bool) -> None:
        self._stop_acquisition()
        self._avg_clear()
        self._frame_times.clear()
        self._lbl_acq_rate.setText("-- Hz")

        params = self._get_acq_params()
        self._acq_settings = self._scope_settings()
        self._acq_settings["mode"] = "continuous" if continuous else "single"
        self._acq_started_at = metadata.now_iso()
        if continuous and isinstance(self._scope, OscilloscopeController):
            self._worker = _ProcessAcquisitionWorker(self._scope, params)
        else:
            self._worker = _AcquisitionWorker(self._scope, params)

        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        if continuous:
            self._thread.started.connect(self._worker.run)
        else:
            self._thread.started.connect(self._worker.run_once)
        self._worker.data_ready.connect(self._on_data)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.finished.connect(self._thread.quit)

        self._btn_stop.setEnabled(True)
        self._btn_single.setEnabled(False)
        self._thread.start()

    def _start_single(self) -> None:
        self._btn_continuous.blockSignals(True)
        self._btn_continuous.setChecked(False)
        self._btn_continuous.blockSignals(False)
        self._start_acquisition(continuous=False)

    def _on_continuous_toggled(self, checked: bool) -> None:
        if checked:
            self._btn_continuous.setStyleSheet(
                "background-color: #E65100; color: white; font-weight: bold;"
            )
            self._btn_continuous.setText("● Continuous")
            self._start_acquisition(continuous=True)
        else:
            self._btn_continuous.setStyleSheet("")
            self._btn_continuous.setText("Continuous")
            self._stop_acquisition()

    def stop_acquisition(self) -> None:
        """Stop any running acquisition, for callers outside this widget
        that need the scope connection itself: Continuous runs in a child
        process holding the Red Pitaya's only connection, and this returns
        once it has been handed back to the GUI's controller."""
        self._stop_acquisition()
        self._reset_buttons()

    def _stop_acquisition(self) -> None:
        if self._worker:
            self._worker.stop()
        if self._thread and self._thread.isRunning():
            self._thread.quit()
            if not self._thread.wait(2000):
                # Still running — worker.stop() only takes effect on the
                # *next* loop iteration, but a single capture_block() call
                # can block for several seconds waiting on a real trigger
                # edge (see OscilloscopeController.capture_block). Wait as
                # long as it actually takes rather than dropping the QThread
                # reference while its underlying OS thread is still alive —
                # that mismatch is what "QThread: Destroyed while thread is
                # still running" means, and it can crash the app.
                self._thread.wait()
        self._thread = None
        self._worker = None
        self._refresh_plot()

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    @pyqtSlot(object, object, float)
    def _on_data(self, time_us: np.ndarray, voltage_mv: np.ndarray, captured_at: float) -> None:
        self._last_time = time_us
        self._last_voltage = voltage_mv

        self._avg_append(time_us, voltage_mv, captured_at)

        # Capture time, not arrival time: frames from the acquisition
        # process can arrive in bursts, which would distort the rate.
        self._frame_times.append(captured_at)
        now = time.monotonic()
        if now - self._last_redraw < _REDRAW_INTERVAL_S:
            return
        self._last_redraw = now
        self._refresh_plot()
        self._btn_save.setEnabled(True)
        self._btn_save_average.setEnabled(True)
        self._btn_save_avg_singles.setEnabled(True)
        self._btn_set_bg.setEnabled(True)

        if len(self._frame_times) >= 2:
            elapsed = self._frame_times[-1] - self._frame_times[0]
            if elapsed > 0:
                rate_hz = (len(self._frame_times) - 1) / elapsed
                self._lbl_acq_rate.setText(f"{rate_hz:.1f} Hz")

    def _refresh_plot(self) -> None:
        if self._last_time is not None:
            self._curve.setData(self._last_time, self._display_voltage())
        self._update_bg_label()

    def _display_voltage(self) -> np.ndarray | None:
        """What the plot should show for the latest data: the running
        average of the buffered traces if Average is on, else the raw
        latest trace. Display-only — never affects _last_voltage/Save Trace.
        """
        if self._btn_average.isChecked() and self._avg_buffer:
            voltage = self._avg_mean()
        else:
            voltage = self._last_voltage
        bg = self._bg_for(self._last_time)
        if voltage is not None and bg is not None:
            voltage = voltage - bg
        return voltage

    def _on_average_toggled(self, _checked: bool) -> None:
        """Re-render immediately with whatever's already buffered, rather
        than waiting for the next capture to reflect the new toggle state."""
        self._refresh_plot()

    # --- background subtraction ---

    def _set_background(self) -> None:
        mean = self._avg_mean()
        if mean is None:
            return
        n = len(self._avg_buffer)
        self._bg_voltage = np.array(mean, copy=True)
        self._bg_time = self._avg_time
        self._bg_info = {
            "set_at": metadata.now_iso(),
            "averaged_captures": n,
            "acquisition_started_at": self._acq_started_at,
            "scope": self._acq_settings,
        }
        self._btn_subtract_bg.setEnabled(True)
        self._refresh_plot()
        self.log_message.emit(f"[Scope] Background set from the average of {n} captures")

    def _on_subtract_bg_toggled(self, _checked: bool) -> None:
        self._refresh_plot()

    def _bg_matches(self, time_us: np.ndarray | None) -> bool:
        """Whether the background was recorded on the same time axis —
        not the case after changing duration, sample rate or pre-trigger."""
        return (
            self._bg_voltage is not None and time_us is not None
            and len(time_us) == len(self._bg_time) and time_us[0] == self._bg_time[0]
        )

    def _bg_for(self, time_us: np.ndarray | None) -> np.ndarray | None:
        """The background to subtract from data on time_us, or None if
        subtraction is off or the background doesn't fit that time axis."""
        if self._btn_subtract_bg.isChecked() and self._bg_matches(time_us):
            return self._bg_voltage
        return None

    def _update_bg_label(self) -> None:
        if self._bg_voltage is None:
            text, style = "Background: none", "color: gray;"
        else:
            text = (f"Background: avg of {self._bg_info['averaged_captures']}, "
                    f"set {self._bg_info['set_at'][11:19]}")
            style = ""
            if self._last_time is not None and not self._bg_matches(self._last_time):
                text += " — recorded with other timing settings, NOT subtracted"
                style = "color: #E5A000; font-weight: bold;"
        if text != self._lbl_bg.text():
            self._lbl_bg.setText(text)
            self._lbl_bg.setStyleSheet(style)

    def _save_background_copy(self, csv_path: str) -> dict:
        """Write the background next to a saved trace (<name>_background.csv)
        and return its metadata block."""
        bg_path = Path(csv_path).with_name(Path(csv_path).stem + "_background.csv")
        self._write_csv(bg_path, self._bg_time, self._bg_voltage)
        return {
            "subtracted": True,
            "file": bg_path.name,
            "column": "voltage_minus_bg_mv = voltage_mv - background",
            **self._bg_info,
        }

    # --- rolling average buffer ---

    def _avg_clear(self) -> None:
        self._avg_buffer.clear()
        self._avg_sum = None
        self._avg_time = None

    def _avg_append(self, time_us: np.ndarray, voltage_mv: np.ndarray, captured_at: float) -> None:
        # A different time axis (duration / sample rate / pre-trigger
        # changed) makes the buffered traces incomparable — start over.
        if self._avg_time is not None and (
            len(time_us) != len(self._avg_time) or time_us[0] != self._avg_time[0]
        ):
            self._avg_clear()
        if self._avg_sum is None:
            self._avg_sum = np.array(voltage_mv, dtype=float)
            self._avg_time = time_us
        else:
            if len(self._avg_buffer) == self._avg_buffer.maxlen:
                self._avg_sum -= self._avg_buffer[0][1]   # about to be evicted
            self._avg_sum += voltage_mv
        self._avg_buffer.append((captured_at, voltage_mv))

    def _avg_mean(self) -> np.ndarray | None:
        if not self._avg_buffer:
            return None
        return self._avg_sum / len(self._avg_buffer)

    def _on_avg_n_changed(self, n: int) -> None:
        """Resize the buffer, keeping the n most recent traces."""
        kept = list(self._avg_buffer)[-n:]
        self._avg_buffer = deque(kept, maxlen=n)
        if kept:
            self._avg_sum = np.sum([v for _, v in kept], axis=0, dtype=float)
        else:
            self._avg_sum = None
            self._avg_time = None
        self._refresh_plot()

    @pyqtSlot(str)
    def _on_error(self, msg: str) -> None:
        self.log_message.emit(f"[Scope] Error: {msg}")
        self._reset_buttons()

    @pyqtSlot()
    def _on_worker_finished(self) -> None:
        self._reset_buttons()

    def _reset_buttons(self) -> None:
        # Frames skipped by the redraw throttle in _on_data: make sure the
        # plot ends on the last one received.
        self._refresh_plot()
        if self._last_time is not None:
            self._btn_save.setEnabled(True)
            self._btn_save_average.setEnabled(True)
            self._btn_save_avg_singles.setEnabled(True)
            self._btn_set_bg.setEnabled(True)
        self._btn_stop.setEnabled(False)
        self._btn_single.setEnabled(True)
        self._btn_continuous.blockSignals(True)
        self._btn_continuous.setChecked(False)
        self._btn_continuous.setStyleSheet("")
        self._btn_continuous.setText("Continuous")
        self._btn_continuous.blockSignals(False)
        self._lbl_acq_rate.setText("-- Hz")

    # ------------------------------------------------------------------
    # Save trace
    # ------------------------------------------------------------------

    _DEFAULT_SAVE_DIR = Path("/home/xray/Documents/setup/traces")

    def _save_trace(self) -> None:
        if self._last_time is None:
            return
        self._DEFAULT_SAVE_DIR.mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Trace", str(self._DEFAULT_SAVE_DIR), "CSV files (*.csv)"
        )
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        bg = self._bg_for(self._last_time)
        self._write_csv(path, self._last_time, self._last_voltage, bg)
        bg_meta = self._save_background_copy(path) if bg is not None else None
        meta_path = self._write_trace_metadata(path, background=bg_meta)
        extra = f", {bg_meta['file']}" if bg_meta else ""
        self.log_message.emit(f"Trace saved → {path} (+ {meta_path.name}{extra})")

    @staticmethod
    def _write_csv(path, time_us: np.ndarray, voltage_mv: np.ndarray,
                   background: np.ndarray | None = None) -> None:
        """time_us, voltage_mv (raw) — plus voltage_minus_bg_mv when a
        background is given."""
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            if background is None:
                writer.writerow(["time_us", "voltage_mv"])
                writer.writerows(zip(time_us, voltage_mv))
            else:
                writer.writerow(["time_us", "voltage_mv", "voltage_minus_bg_mv"])
                writer.writerows(zip(time_us, voltage_mv, voltage_mv - background))

    def _save_average_trace(self, with_singles: bool = False) -> None:
        """Save the average of the buffered captures; with_singles also
        saves each of those captures to <folder>/single_traces/<name>_NNN.csv."""
        if not self._avg_buffer:
            return
        self._DEFAULT_SAVE_DIR.mkdir(parents=True, exist_ok=True)
        title = "Save Average + Single Traces" if with_singles else "Save Average Trace"
        path, _ = QFileDialog.getSaveFileName(
            self, title, str(self._DEFAULT_SAVE_DIR), "CSV files (*.csv)"
        )
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        # Snapshot now: in Continuous mode new captures keep arriving, and
        # the average must be exactly the mean of the singles saved with it.
        frames = list(self._avg_buffer)
        time_us = self._avg_time
        n_averaged = len(frames)
        avg_voltage = np.mean([v for _, v in frames], axis=0)
        n_wanted = self._avg_buffer.maxlen
        bg = self._bg_for(time_us)

        singles_meta = None
        if with_singles:
            folder = Path(path).parent / _SINGLES_SUBFOLDER
            folder.mkdir(exist_ok=True)
            stem = Path(path).stem
            width = max(3, len(str(n_averaged - 1)))
            t0 = frames[0][0]
            files = []
            for i, (_, voltage) in enumerate(frames):
                name = f"{stem}_{i:0{width}d}.csv"
                self._write_csv(folder / name, time_us, voltage, bg)
                files.append(name)
            singles_meta = {
                "folder": _SINGLES_SUBFOLDER,
                "files": files,
                "order": "capture order, oldest first",
                # Seconds since the first single's capture; gaps larger than
                # one laser period mean shots were missed in between.
                "capture_time_s": [round(t - t0, 6) for t, _ in frames],
            }

        self._write_csv(path, time_us, avg_voltage, bg)
        bg_meta = self._save_background_copy(path) if bg is not None else None
        meta_path = self._write_trace_metadata(
            path, t=time_us, averaged=n_averaged, singles=singles_meta, background=bg_meta
        )
        note = "" if n_averaged == n_wanted else f" — only {n_averaged} of N = {n_wanted} collected"
        extra = f" + {n_averaged} singles in {_SINGLES_SUBFOLDER}/" if with_singles else ""
        if bg_meta:
            extra += f", {bg_meta['file']}"
        self.log_message.emit(
            f"Average trace ({n_averaged} captures{note}) saved → {path} "
            f"(+ {meta_path.name}{extra})"
        )
