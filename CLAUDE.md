# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RPiCpuFanControl is a Raspberry Pi CPU fan controller with a Tkinter GUI. It reads CPU temperature via `gpiozero`, runs a PID control loop to vary fan speed via PWM on GPIO 18, and counts tachometer pulses on GPIO 17 to display RPM. A live Matplotlib chart shows the last 60 seconds of temperature and duty cycle.

## Running the Application

```bash
# Run directly (requires Raspberry Pi hardware and GPIO access)
python3 fanController.py
```

There is no build step — this is a plain Python 3 application.

## Autostart

The app autostarts via `~/.config/autostart/fan.desktop` (desktop session autostart), which launches `fanController.py` directly when the Pi desktop loads. This is the correct approach for a GUI app — a systemd service won't work because system services start before a display is available (the old service/init scripts were removed for that reason).

## Installation

The production install path is `/usr/local/projects/RPiCpuFanControl/`. `CONFIGURATION_FILE` resolves to `config.ini` next to `fanController.py`, so the installed copy uses the installed config and a run from the git checkout uses the repo's `config.ini` (careful: running from the repo while the installed app is running means two controllers fighting over the same GPIO). See `scripts/readme.txt` for full installation steps.

## Architecture

The app runs two concurrent threads:

- **Main thread** — Tkinter GUI: displays temperature, duty cycle %, and RPM labels; up/down buttons to adjust setpoint; Matplotlib chart embedded via `FigureCanvasTkAgg` (built from `matplotlib.figure.Figure`, not pyplot — pyplot's hidden figure manager keeps `mainloop()` from returning on close).
- **Control loop thread** — 1-second loop: reads CPU temp, counts tach pulses, runs the PID controller (`simple_pid`), applies an asymmetric slew rate to the output, and writes the PWM duty cycle.

**Thread safety:** Tkinter is not thread-safe, so the control loop never touches widgets or matplotlib objects. It puts `("sample", temp, duty, rpm)` / `("error", msg)` tuples on `gui_queue`; `PollGuiQueue()` drains it on the main thread every `GUI_POLL_PERIOD_MS`. Shutdown is signalled with `stop_event` (a `threading.Event`), which `on_close` sets before destroying the window. Labels and chart both update every sample. The chart uses blitting (`BlittedChart`): the two lines are `animated`, so full draws render only the static parts (axes, grid, labels, legend), which are cached on `draw_event` (also fired on resize); each sample restores that background and redraws just the lines (~35 ms vs ~250 ms for a full redraw on a Pi 4; the app went from ~48% to ~6% of a core). The legend sits above the plot area (`bbox_to_anchor=(0.5, 1.0)`, hence `top=0.86`) so it's part of the static background — animating it would cost ~50 ms per update to re-render its text.

**Fail-safe:** if anything in the control loop raises (GPIO setup, sensor read, pigpiod disconnect), the fan is forced to `FAILSAFE_DUTY_CYCLE` (100%), a red error label appears in the GUI, and the output is held until the app is closed.

**Tach:** the pulse counter is only ever written by the GPIO callback; the loop computes RPM from the count delta over the measured elapsed time (`TACH_PULSES_PER_REVOLUTION = 2`).

GPIO pin assignments (defined as module-level constants in `fanController.py`):
- `FAN_PWM_PIN = 18` — PWM output to fan at `FAN_PWM_FREQUENCY = 25000` Hz. Uses the `HardwarePwmFan` wrapper (pigpio `hardware_PWM`), not gpiozero's `PWMOutputDevice`: gpiozero uses pigpio software PWM, which maxes out at 8 kHz and silently rounds other frequencies. GPIO 18 must stay a hardware-PWM pin (12, 13, 18, 19), and pigpiod must keep its default PCM clock (no `-t 0`).
- `TACH_PIN = 17` — Tachometer pulse input

## Configuration

`config.ini` (INI format, `[configuration]` section) stores:
- `set_point` — target CPU temperature in °C
- `kp`, `ki`, `kd` — PID gains
- `window_geometry` — last window position/size (e.g. `420x380+100+200`), written on close and restored on startup

The file is read once at startup (`LoadConfigFile`); every key has a fallback default (`*_DEFAULT` constants), so a missing file or key doesn't prevent startup.

The GUI writes updated setpoint values back to `config.ini` when the user presses the up/down buttons. Window geometry is saved via a `WM_DELETE_WINDOW` handler (`on_close`). All writes go through `WriteConfigFile()`, which writes a temp file and `os.replace`s it (falling back to an in-place write if the directory isn't writable), and failures are logged rather than raised so the window always closes.

**Important:** `config.ini` must be writable by the user running the app. After a `sudo cp` install, run `sudo chown -R pi:pi /usr/local/projects/RPiCpuFanControl` — otherwise config writes (setpoint, geometry) fail (a warning is printed to the console).

## PID Control Design

The PID is configured as a **reverse-acting controller** — gains are negated (`PID(-kp, -ki, -kd)`) so that temperature *above* setpoint increases fan duty cycle.

Key design decisions:
- **`differential_on_measurement=True`** — derivative is computed on the temperature reading rather than the error, preventing a sudden output spike ("derivative kick") when the setpoint is changed via the up/down buttons.
- **`sample_time=None`** — the loop paces itself; with `sample_time=1.0` simple_pid silently returns its previous output whenever loop jitter makes `dt` slightly under 1 s.
- **Asymmetric slew rate** — spin-down is capped at `SPIN_DOWN_SLEW_RATE = 5.0`% per second so the fan eases to lower speeds gradually. Spin-up is unrestricted for thermal safety.
- **Fan minimum duty** — `ApplyFanMinimum()` maps PID demand to the applied duty: the fan is either off (0%) or at least `FAN_MIN_DUTY_CYCLE = 20`% (Noctua NF-A4x10 5V PWM's rated minimum, 1200 rpm @ 20%), so it never runs in the stall-prone low range. Hysteresis: it switches on when demand reaches `FAN_START_DEMAND = 10`% and off only when demand falls to 0. The slew limiter acts on the PID demand (`previous_duty_cycle`), before the minimum is applied.
- **Setpoint update guard** — `pid.setpoint` is only written when `desired_temperature` actually changes, not on every loop iteration.
- **`output_limits = (0, 100)`** — clamps duty cycle and implicitly handles integral windup via `simple_pid`'s built-in clamping.

## Dependencies

```bash
pip3 install -r requirements.txt   # matplotlib, simple-pid, gpiozero, pigpio
sudo apt-get install -y pigpiod
sudo systemctl enable pigpiod && sudo systemctl start pigpiod
```
`tkinter` and `configparser` are standard library.

`pigpiod` is the GPIO backend used by `gpiozero` (via `PiGPIOFactory`). `RPi.GPIO` is not used — it breaks on kernel 6.x because `/proc/cpuinfo` no longer includes the `Hardware` field it requires for Pi detection.

## Key Files

- `fanController.py` — entire application (GUI + control loop)
- `config.ini` — runtime configuration (PID gains, setpoint, window geometry)
- `requirements.txt` — Python dependencies
- `scripts/fan.desktop` — desktop shortcut / autostart entry
- `scripts/readme.txt` — installation guide
