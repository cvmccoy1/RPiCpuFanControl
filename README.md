# RPiCpuFanControl

A Raspberry Pi CPU fan controller with a real-time GUI. It reads the CPU temperature, drives a PWM fan via GPIO, and displays live temperature, duty cycle, and RPM — along with a rolling 60-second chart.

![Fan Control GUI](images/screenshot.png)

## How it works

Two threads run concurrently:

- **Control loop** — runs every second, reads the CPU temperature, computes a new duty cycle using a PID controller, applies a slew rate limit, writes the PWM signal to GPIO 18, and counts tachometer pulses on GPIO 17 (via libgpiod) to calculate RPM. Results are passed to the GUI through a queue (Tkinter isn't thread-safe). If the loop hits an error, the fan is forced to 100% and the error is shown in the window.
- **GUI** — Tkinter window showing current temperature, duty cycle %, RPM, and a live Matplotlib chart that updates every second. The chart uses blitting (only the two lines are redrawn over a cached background), which keeps the whole app at under 2% of one core on a Pi 4, down from about 48% with a full redraw each second. Up/Down buttons let you adjust the target setpoint, which is saved to `config.ini` immediately. Window position is saved on close and restored on the next startup.

The PID is a reverse-acting controller — gains are negated so that temperature above the setpoint increases fan speed. Derivative is computed on the measurement rather than the error to avoid output spikes when the setpoint changes. Spin-down is rate-limited to 5%/sec for smooth fan transitions; spin-up is unrestricted for thermal safety. While running, the fan never drops below 20% duty (the Noctua NF-A4x10 5V PWM's rated minimum of 1200 rpm), so it can't stall; it switches fully off when the CPU is cool enough.

## Hardware

| Signal      | GPIO (BCM) |
|-------------|-----------|
| Fan PWM out | 18        |
| Tach input  | 17        |

PWM frequency: 25 kHz (kernel hardware PWM on GPIO 18, per the Intel 4-wire fan spec). Enable it by adding this line to `/boot/firmware/config.txt` and rebooting:

```
dtoverlay=pwm,pin=18,func=2
```

The user running the app must be in the `gpio` group (the default `pi` user is).

Fan: Noctua NF-A4x10 5V PWM (20% minimum duty while running = its rated 1200 rpm)

## Dependencies

Raspberry Pi OS Trixie (no `pigpiod` needed):

```bash
sudo apt-get install -y python3-matplotlib python3-libgpiod
pip3 install --user --break-system-packages simple-pid   # not packaged in apt
```

## Configuration

`config.ini` (read from the same directory as `fanController.py`; missing keys fall back to built-in defaults):

```ini
[configuration]
set_point = 48   # target CPU temperature in °C
kp = 5.0
ki = 0.5
kd = 0.5
window_geometry = 420x380+100+200   # saved automatically on close
```

The setpoint can also be adjusted live in the GUI. `window_geometry` is written automatically when the app closes and read back on the next startup — no manual editing needed.

## Installation

```bash
cd ~/git
gh repo clone cvmccoy1/RPiCpuFanControl
cd RPiCpuFanControl

# Copy application files
sudo mkdir -p /usr/local/projects/RPiCpuFanControl
sudo cp ./fanController.py ./config.ini /usr/local/projects/RPiCpuFanControl/
sudo chown -R pi:pi /usr/local/projects/RPiCpuFanControl

# Desktop icon
sudo cp ./images/fan*.png /usr/share/pixmaps/
sudo cp ./scripts/fan.desktop /home/pi/Desktop/
```

## Autostart

Because this is a GUI app, it autostarts via the desktop session rather than a systemd service (which runs before a display is available). Copy the desktop shortcut to the autostart folder:

```bash
mkdir -p ~/.config/autostart
cp /home/pi/Desktop/fan.desktop ~/.config/autostart/
```

The app will launch automatically each time the Pi desktop loads. When it exits (window closed, logout, or `kill`), it leaves the fan at 100% so the Pi stays cooled.

## Running manually

```bash
python3 /usr/local/projects/RPiCpuFanControl/fanController.py
```
