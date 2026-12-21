cd ~/git
gh repo clone cvmccoy1/RPiCpuFanControl
cd RPiCpuFanControl

1) Install Python dependencies (Raspberry Pi OS Trixie)
    sudo apt-get install -y python3-matplotlib python3-libgpiod
    pip3 install --user --break-system-packages simple-pid

2) Enable hardware PWM on GPIO 18 (25 kHz fan PWM)
    Add this line to /boot/firmware/config.txt, then reboot:
        dtoverlay=pwm,pin=18,func=2
    The user running the app must be in the gpio group (pi is by default):
        groups | grep gpio || sudo usermod -aG gpio $USER   (then log out and back in)

3) Copy application files to install location
    sudo mkdir -p /usr/local/projects/RPiCpuFanControl
    sudo cp ./fanController.py ./config.ini /usr/local/projects/RPiCpuFanControl/.
    sudo chown -R pi:pi /usr/local/projects/RPiCpuFanControl

   (The app saves the setpoint and window position to config.ini, so the
    install directory must be owned by the user running it.)

4) Install desktop shortcut and icon
    sudo cp ./images/fan*.png /usr/share/pixmaps/.
    sudo cp ./scripts/fan.desktop /home/pi/Desktop/.
    Set the option in File manager-->Edit-->Preferences-->General-->Do not ask option on executable launch

5) Enable autostart via the desktop session
   (A systemd service will not work: it starts before a display is available.)
    mkdir -p ~/.config/autostart
    cp ~/Desktop/fan.desktop ~/.config/autostart/.
