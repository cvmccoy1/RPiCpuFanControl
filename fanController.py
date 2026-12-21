#!/usr/bin/python3
import configparser
import os
import queue
import signal
import tempfile
import threading
import tkinter as tk
import traceback
from collections import deque
from time import monotonic, sleep

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure  # not pyplot: its hidden figure manager can keep mainloop alive

import gpiod
from gpiod.line import Bias, Edge
from simple_pid import PID

GPIO_CHIP = "/dev/gpiochip0"
TACH_PIN = 17
FAN_PWM_PIN = 18
FAN_PWM_FREQUENCY = 25000  # Intel 4-wire fan spec / Noctua: 25 kHz (needs hardware PWM, see HardwarePwmFan)
TACH_PULSES_PER_REVOLUTION = 2
CPU_TEMPERATURE_FILE = "/sys/class/thermal/thermal_zone0/temp"  # millidegrees Celsius

DESIRED_TEMPERATURE_DEFAULT = 35  # In celsius
DESIRED_TEMPERATURE_MIN = 0
DESIRED_TEMPERATURE_MAX = 100

DUTY_CYCLE_MIN = 0
DUTY_CYCLE_MAX = 100
FAILSAFE_DUTY_CYCLE = DUTY_CYCLE_MAX  # Applied if the control loop hits an error
SPIN_DOWN_SLEW_RATE = 5.0  # max % duty cycle decrease per second

# Noctua NF-A4x10 5V PWM: rated minimum is 1200 rpm at 20% PWM, so never run it below that.
# The fan may still be fully off (0%). Hysteresis keeps it from toggling between 0 and 20%:
# it switches on once the PID demands FAN_START_DEMAND, and off only when demand reaches 0.
FAN_MIN_DUTY_CYCLE = 20.0
FAN_START_DEMAND = 10.0

CONTROL_LOOP_PERIOD = 1.0  # In seconds
GUI_POLL_PERIOD_MS = 100   # How often the GUI drains updates from the control loop
CHART_POINTS = 60          # Seconds of history shown on the chart

# Default PID arguments...actual values are retrieved from the ini file
KP_DEFAULT = 10.0
KI_DEFAULT = 1.0
KD_DEFAULT = 0.5

# config.ini lives next to this script (the install dir in production, the repo when developing)
CONFIGURATION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
CONFIG_SECTION = "configuration"
config_parser = configparser.ConfigParser()

degree_sign = "℃"
up_arrow = "▲"
down_arrow = "▼"

desired_temperature = DESIRED_TEMPERATURE_DEFAULT

# The control loop never touches Tkinter/matplotlib directly; it posts messages here
# and the GUI thread drains them (Tkinter is not thread-safe).
gui_queue = queue.Queue()
stop_event = threading.Event()


class HardwarePwmFan:
    """Fan PWM output on GPIO 18 via the kernel's hardware PWM driver (sysfs).

    Needs `dtoverlay=pwm,pin=18,func=2` in /boot/firmware/config.txt, which routes PWM0
    channel 0 to GPIO 18; on a Pi 4 it appears as /sys/class/pwm/pwmchip0/pwm0.
    Software PWM can't reach the 25 kHz that 4-wire fans expect; the hardware PWM peripheral can.
    (pigpio's hardware_PWM did this before, but Raspberry Pi OS Trixie has no pigpio daemon.)
    Same interface as PWMOutputDevice for our purposes: .value (0.0-1.0) and .close().

    close() leaves the fan running at FAILSAFE_DUTY_CYCLE, so the Pi keeps cooling after this
    program exits. (Before the program first starts after a boot, the PWM output is off.)"""

    UDEV_WAIT_SECONDS = 2.0  # udev grants the gpio group write access shortly after export

    def __init__(self, frequency: int, chip: int = 0, channel: int = 0):
        self._chip_dir = f"/sys/class/pwm/pwmchip{chip}"
        self._dir = f"{self._chip_dir}/pwm{channel}"
        self._value = 0.0
        if not os.path.isdir(self._chip_dir):
            raise RuntimeError(f"{self._chip_dir} not found: is 'dtoverlay=pwm,pin=18,func=2' "
                               "in /boot/firmware/config.txt (and has the Pi been rebooted)?")
        if not os.path.isdir(self._dir):
            self._write(f"{self._chip_dir}/export", channel)
        deadline = monotonic() + self.UDEV_WAIT_SECONDS
        while not os.access(f"{self._dir}/period", os.W_OK):
            if monotonic() > deadline:
                raise PermissionError(f"cannot write {self._dir}/period: is this user in the gpio group?")
            sleep(0.05)
        self._period_ns = int(round(1_000_000_000 / frequency))
        self._write(f"{self._dir}/duty_cycle", 0)  # the duty cycle may never exceed the period
        self._write(f"{self._dir}/period", self._period_ns)
        self.value = 0.0
        self._write(f"{self._dir}/enable", 1)

    @staticmethod
    def _write(path: str, value):
        with open(path, "w") as f:
            f.write(str(value))

    @property
    def value(self) -> float:
        return self._value

    @value.setter
    def value(self, value: float):
        value = min(1.0, max(0.0, value))
        self._write(f"{self._dir}/duty_cycle", int(round(value * self._period_ns)))
        self._value = value

    def close(self):
        # Fail safe: leave the fan running at full speed rather than off
        self.value = FAILSAFE_DUTY_CYCLE / 100


class TachCounter:
    """Counts fan tachometer pulses on TACH_PIN with libgpiod.

    The kernel timestamps and queues each rising edge, so no callback thread is needed (lgpio's
    alert thread, used by gpiozero on Trixie, polls and costs ~2.6% of a core even with no edges).
    The control loop calls read() once per period to drain the queue. 1024 events is the kernel's
    maximum buffer: enough for over 30000 rpm at 2 pulses/rev and a 1 s read interval."""

    EVENT_BUFFER_SIZE = 1024

    def __init__(self, pin: int):
        self._request = gpiod.request_lines(
            GPIO_CHIP, consumer="fanController",
            config={pin: gpiod.LineSettings(edge_detection=Edge.RISING, bias=Bias.PULL_UP)},
            event_buffer_size=self.EVENT_BUFFER_SIZE)

    def read(self) -> int:
        """Returns the number of pulses since the previous call."""
        pulses = 0
        while self._request.wait_edge_events(0):
            pulses += len(self._request.read_edge_events())
        return pulses

    def close(self):
        self._request.release()


def ReadCpuTemperature() -> float:
    with open(CPU_TEMPERATURE_FILE) as f:
        return int(f.read()) / 1000


class BlittedChart:
    """Redraws only the changing artists of a matplotlib chart, over a cached background.

    A full redraw of this chart costs ~250 ms of CPU on a Pi 4; blitting the lines costs ~30 ms.
    The artists are marked animated so full draws leave them out; every full draw (first show,
    resize) fires draw_event, where the static background (axes, grid, labels) is re-captured."""

    def __init__(self, canvas, ax, artists):
        self._canvas = canvas
        self._ax = ax
        self._artists = artists
        self._background = None
        for artist in artists:
            artist.set_animated(True)
        canvas.mpl_connect('draw_event', self._on_draw)

    def _on_draw(self, event):
        self._background = self._canvas.copy_from_bbox(self._ax.bbox)
        self._draw_artists()

    def _draw_artists(self):
        for artist in self._artists:
            self._ax.draw_artist(artist)
        self._canvas.blit(self._ax.bbox)

    def update(self):
        if self._background is None:
            self._canvas.draw()  # fires draw_event, which captures the background and draws the artists
        else:
            self._canvas.restore_region(self._background)
            self._draw_artists()


def ControlLoop(kp: float, ki: float, kd: float):
    print("Starting the Control Loop")
    tach = None
    fan_pwm = None
    try:
        fan_pwm = HardwarePwmFan(FAN_PWM_FREQUENCY)  # GPIO 18 (FAN_PWM_PIN), set by the dtoverlay
        tach = TachCounter(TACH_PIN)

        # Reverse-acting PID (negative gains) since more fan means lower temperature.
        # sample_time=None: the loop below does the pacing; simple_pid would otherwise skip
        # updates whenever loop jitter makes dt a hair under the sample time.
        last_setpoint = desired_temperature
        pid = PID(-kp, -ki, -kd, setpoint=last_setpoint, sample_time=None,
                  output_limits=(DUTY_CYCLE_MIN, DUTY_CYCLE_MAX),
                  differential_on_measurement=True)
        previous_duty_cycle = DUTY_CYCLE_MIN  # PID demand after slew limiting (before the fan minimum)
        fan_running = False
        tach.read()  # discard anything counted before the loop starts
        last_tach_time = monotonic()

        while not stop_event.is_set():
            begin_time = monotonic()

            setpoint = desired_temperature
            if setpoint != last_setpoint:
                pid.setpoint = setpoint
                last_setpoint = setpoint

            current_temperature = ReadCpuTemperature()
            fan_duty_cycle = pid(current_temperature)
            if fan_duty_cycle < previous_duty_cycle:
                fan_duty_cycle = max(fan_duty_cycle,
                                     previous_duty_cycle - SPIN_DOWN_SLEW_RATE * CONTROL_LOOP_PERIOD)
            previous_duty_cycle = fan_duty_cycle
            fan_duty_cycle, fan_running = ApplyFanMinimum(fan_duty_cycle, fan_running)
            fan_pwm.value = fan_duty_cycle / 100

            now = monotonic()
            pulses = tach.read()
            elapsed = now - last_tach_time
            rpm = pulses / elapsed * 60 / TACH_PULSES_PER_REVOLUTION if elapsed > 0 else 0
            last_tach_time = now

            gui_queue.put(("sample", current_temperature, fan_duty_cycle, rpm))

            stop_event.wait(max(0.0, CONTROL_LOOP_PERIOD - (monotonic() - begin_time)))
    except Exception as e:
        traceback.print_exc()
        print(f"ERROR: control loop failed ({e!r}); fan set to {FAILSAFE_DUTY_CYCLE}%")
        try:
            if fan_pwm is not None:
                fan_pwm.value = FAILSAFE_DUTY_CYCLE / 100
        except Exception:
            traceback.print_exc()
        gui_queue.put(("error", f"Control error: {e} - fan forced to {FAILSAFE_DUTY_CYCLE}%"))
        # Hold the fail-safe output until the app is closed
        stop_event.wait()
    finally:
        for device in (tach, fan_pwm):
            if device is not None:
                try:
                    device.close()
                except Exception:
                    traceback.print_exc()
        print("Exiting the Control Loop")


def ApplyFanMinimum(demand: float, running: bool) -> tuple:
    """Map the PID's duty-cycle demand to what the fan actually gets so it never runs below
    FAN_MIN_DUTY_CYCLE (where it could stall). Returns (duty_cycle, running)."""
    if running:
        running = demand > DUTY_CYCLE_MIN
    else:
        running = demand >= FAN_START_DEMAND
    return (max(demand, FAN_MIN_DUTY_CYCLE) if running else DUTY_CYCLE_MIN), running


def PollGuiQueue():
    """Runs on the GUI thread: apply all pending updates from the control loop.
    Labels and chart both update every sample; the chart is blitted (see BlittedChart)."""
    redraw = False
    try:
        while True:
            message = gui_queue.get_nowait()
            if message[0] == "sample":
                _, temperature, duty_cycle, rpm = message
                DisplayTemperature(temperature)
                DisplayFanDutyCycle(duty_cycle)
                DisplayFanSpeed(rpm)
                temps.append(temperature)
                duties.append(duty_cycle)
                redraw = True
            elif message[0] == "error":
                lbl_status["text"] = message[1]
                lbl_status.grid()
    except queue.Empty:
        pass

    if redraw:
        x_vals = range(-len(temps) + 1, 1)  # "seconds ago"
        line_temp.set_data(x_vals, temps)
        line_duty.set_data(x_vals, duties)
        chart.update()

    root.after(GUI_POLL_PERIOD_MS, PollGuiQueue)


def DisplayTemperature(temperature: float):
    lbl_temperature["text"] = f'Temperature = {temperature:.0f}' + degree_sign

def DisplayFanDutyCycle(duty_cycle: float):
    lbl_duty_cycle["text"] = f'Duty Cycle = {duty_cycle:.0f}%'

def DisplayFanSpeed(rpm: float):
    lbl_rpm["text"] = f'Fan Speed = {rpm:.0f} rpm'

def DisplaySetPoint(setpoint: int):
    lbl_setpoint["text"] = f'Set Point = {setpoint:.0f}' + degree_sign

def ChangeSetPoint(delta: int):
    global desired_temperature
    new_setpoint = min(DESIRED_TEMPERATURE_MAX, max(DESIRED_TEMPERATURE_MIN, desired_temperature + delta))
    if new_setpoint != desired_temperature:
        desired_temperature = new_setpoint
        config_parser.set(CONFIG_SECTION, 'set_point', str(new_setpoint))
        try:
            WriteConfigFile()
        except Exception as e:
            print(f'Warning: could not save set point: {e}')
    DisplaySetPoint(desired_temperature)

def UpArrowClickedEvent():
    ChangeSetPoint(+1)

def DownArrowClickedEvent():
    ChangeSetPoint(-1)


def LoadConfigFile():
    """Read config.ini once; a missing file or section falls back to the defaults."""
    config_parser.read(CONFIGURATION_FILE)
    if not config_parser.has_section(CONFIG_SECTION):
        config_parser.add_section(CONFIG_SECTION)

def WriteConfigFile():
    """Write config.ini atomically (temp file + rename) so a crash can't leave it truncated.
    Falls back to an in-place write if the directory isn't writable (only the file is)."""
    directory = os.path.dirname(CONFIGURATION_FILE)
    try:
        fd, temp_path = tempfile.mkstemp(dir=directory, prefix='.config.', suffix='.tmp')
    except PermissionError:
        with open(CONFIGURATION_FILE, "w") as config_file:
            config_parser.write(config_file)
        return
    try:
        with os.fdopen(fd, "w") as config_file:
            config_parser.write(config_file)
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, CONFIGURATION_FILE)
    except BaseException:
        os.unlink(temp_path)
        raise


if __name__ == "__main__":
    controlLoopThread = None
    try:
        LoadConfigFile()
        desired_temperature = config_parser.getint(CONFIG_SECTION, 'set_point', fallback=DESIRED_TEMPERATURE_DEFAULT)
        kp = config_parser.getfloat(CONFIG_SECTION, 'kp', fallback=KP_DEFAULT)
        ki = config_parser.getfloat(CONFIG_SECTION, 'ki', fallback=KI_DEFAULT)
        kd = config_parser.getfloat(CONFIG_SECTION, 'kd', fallback=KD_DEFAULT)

        # Create and Populate the Main Window
        root = tk.Tk()
        root.title('Fan Control')
        root.geometry(config_parser.get(CONFIG_SECTION, 'window_geometry', fallback=None) or '420x380')

        def on_close():
            if stop_event.is_set():
                return  # already closing (e.g. a signal arrived during the window close)
            stop_event.set()
            config_parser.set(CONFIG_SECTION, 'window_geometry', root.geometry())
            try:
                WriteConfigFile()
            except Exception as e:
                print(f'Warning: could not save window geometry: {e}')
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", on_close)
        # Logout/kill send SIGTERM/SIGHUP, which would otherwise end the process without cleanup,
        # leaving the hardware PWM at its last value (possibly 0%). Close normally instead so the
        # fan is left at FAILSAFE_DUTY_CYCLE. Python runs the handler on the main thread the next
        # time it executes bytecode, which PollGuiQueue guarantees every GUI_POLL_PERIOD_MS.
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda signum, frame: on_close())
        frame = tk.Frame(root)
        frame.grid(padx=7, pady=7)

        # Chart setup
        chart_fig = Figure(figsize=(4, 2.5))
        chart_ax = chart_fig.add_subplot()
        chart_fig.subplots_adjust(left=0.15, right=0.95, top=0.86, bottom=0.2)
        canvas = FigureCanvasTkAgg(chart_fig, master=frame)
        canvas.get_tk_widget().grid(row=5, column=0, columnspan=3)

        # Rolling data window
        temps = deque(maxlen=CHART_POINTS)
        duties = deque(maxlen=CHART_POINTS)

        line_temp, = chart_ax.plot([], [], label='CPU Temp (°C)', color='red')
        line_duty, = chart_ax.plot([], [], label='Fan Duty (%)', color='blue')
        chart_ax.set_ylim(0, 110)
        chart_ax.set_xlim(-(CHART_POINTS - 1), 0)
        chart_ax.set_xlabel('Seconds Ago')
        chart_ax.set_ylabel('Value')
        # Legend sits in one row above the plot area so the lines never cover it; that keeps it
        # static (part of the cached background), since re-rendering its text costs ~50 ms per update
        chart_ax.legend(loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=2, frameon=False)
        chart_ax.grid(True)
        chart = BlittedChart(canvas, chart_ax, [line_temp, line_duty])

        # Create the Setpoint label and Up/Down buttons
        setpoint_frame = tk.Frame(master=frame)
        setpoint_frame.grid(row=0, column=0, columnspan=3, sticky="w")

        lbl_setpoint = tk.Label(master=setpoint_frame, font=("Arial 14 bold"))
        lbl_setpoint.pack(side="left")
        DisplaySetPoint(desired_temperature)

        btn_increase = tk.Button(master=setpoint_frame, text=up_arrow, font=("Arial", 10), width=2, command=UpArrowClickedEvent)
        btn_increase.pack(side="left", padx=(10, 5))

        btn_decrease = tk.Button(master=setpoint_frame, text=down_arrow, font=("Arial", 10), width=2, command=DownArrowClickedEvent)
        btn_decrease.pack(side="left")

        # Error/status label (hidden unless the control loop reports a problem)
        lbl_status = tk.Label(master=frame, font=("Arial 10 bold"), fg="red", wraplength=400, justify="left")
        lbl_status.grid(row=1, column=0, columnspan=3, sticky="w")
        lbl_status.grid_remove()

        # Create the Current Temperature label
        lbl_temperature = tk.Label(master=frame, font=("Arial 14 bold"))
        lbl_temperature.grid(row=2, column=0, columnspan=3, sticky="w", pady=(5,0))

        # Create the Fan Duty Cycle label
        lbl_duty_cycle = tk.Label(master=frame, font=("Arial 14 bold"))
        lbl_duty_cycle.grid(row=3, column=0, columnspan=3, sticky="w")

        # Create the Fan Speed (RPM) label
        lbl_rpm = tk.Label(master=frame, font=("Arial 14 bold"))
        lbl_rpm.grid(row=4, column=0, columnspan=3, sticky="w")

        # Start up the fan controller thread and the GUI update poller
        controlLoopThread = threading.Thread(target=ControlLoop, args=(kp, ki, kd))
        controlLoopThread.start()
        root.after(GUI_POLL_PERIOD_MS, PollGuiQueue)

        # Start up the window's event loop...will not return until the window is closed
        root.mainloop()
        print('Exiting Mainloop')
    except KeyboardInterrupt:
        print('Interrupted')
    finally:
        # Stop the fan controller thread and wait for it to exit
        stop_event.set()
        if controlLoopThread is not None:
            print('Waiting for Control Loop to Exit')
            controlLoopThread.join(2.0)

    print('Exiting Program')
