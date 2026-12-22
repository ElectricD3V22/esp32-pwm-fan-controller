# ESP32 PWM Fan Controller

A small, fail-safe **4-pin PWM fan controller** built on a cheap ESP32 dev board.
A host computer reads an NVIDIA GPU temperature with `nvidia-smi` and sends it to
the ESP32 over USB serial once every 1–2 seconds. The ESP32 turns that
temperature into a fan speed using a fan curve, drives the fan's PWM wire, and
reports the fan's RPM back.

- **MicroPython firmware** for the ESP32, with a fan curve that can be changed
  from the host and saved on the board.
- **Host scripts** for Linux (Python) and Windows (PowerShell, no Python needed).
- **Fan curve GUI** (Tkinter) to drag curve points on a graph or edit them in a table.
- **Fail-safe by design:** if the host stops sending temperatures (crash, unplug,
  `nvidia-smi` failure), the fan goes to **100%**.

Created by **ElectricD3V**.

> **3D-printed case:** a free snap-fit case for the 30-pin USB-C ESP32 board used
> here is available on **Cults3D** from **ElectricD3V**
> (*ESP32 Fan Controller Case — 30-Pin USB-C DevKit, Snap-Clip Lid*).

---

## Contents

| Path | What it is |
|---|---|
| `firmware/linux/main.py` | ESP32 firmware used with the Linux host and the GUI. Curve set with `C`, read with `Q`. 5 s fail-safe, 15% minimum duty. |
| `firmware/windows/main.py` | ESP32 firmware used with the Windows host. Same pins and protocol, plus manual override (`M`/`A`), 15 s fail-safe, 20% minimum duty, answers `S` with `id=ESP32_FAN`. |
| `host/linux/v100_fan_host.py` | Linux host: reads the GPU temp, sends `T <n>`, pushes `curve.json` to the board when it changes, logs to `host.log`. |
| `host/linux/fan_curve_gui.py` | Tkinter fan-curve editor. "Apply to fan" writes `curve.json`. |
| `host/linux/curve.json` | Default Linux curve: 15% at ≤40 °C, linear to 100% at 85 °C. |
| `host/linux/presets/` | Example curve presets (default, cooler, quiet). |
| `host/linux/v100-fan.service` | systemd **user** service for the Linux host. |
| `host/windows/gpu_fan_host.ps1` | Windows host (PowerShell 5.1). Finds the ESP32 by probing COM ports, smooths the temperature, pushes `curve.json`. |
| `host/windows/start_fan_host.vbs` | Starts the Windows host hidden (no console window). |
| `host/windows/curve.json` | Default Windows curve for case fans: 25% at ≤40 °C … 100% at ≥75 °C. |
| `requirements.txt` | Python packages for the host tools (`pyserial`, plus `esptool` and `mpremote` for flashing). |

Use the firmware and host from the **same folder pair**: `firmware/linux` with
`host/linux`, or `firmware/windows` with `host/windows`.

---

## How it works

1. The host reads the GPU temperature with `nvidia-smi`.
2. The host sends `T <temp>\n` over USB serial (115200 baud).
3. The ESP32 looks up the fan duty from its curve and sets the 25 kHz PWM signal
   on **GPIO 25**.
4. The ESP32 counts pulses on the fan's tach wire (**GPIO 26**) and replies with a
   status line: temperature, duty, RPM, and fail-safe state.
5. Curves are edited in `curve.json` (by hand or with the GUI). The host notices
   the file change and sends the new curve to the board, which saves it.

---

## Hardware (bill of materials)

| Item | Notes |
|---|---|
| **ESP32 DevKit, 30-pin, USB-C, CH340** USB chip | Any ESP32-WROOM DevKit with a CH340 (or CP2102) works. The case is designed for the 30-pin USB-C board, about 51.8 × 28.7 mm. |
| **USB data cable** (USB-C) | Must carry data, not charge-only. Powers the ESP32 from the PC. |
| **4-pin PWM fan** (4-wire) | Server/blower fans and desktop PWM fans both work. A 3-pin fan has no PWM input and cannot be speed-controlled this way. |
| **12 V power source for the fan** | For example a SATA power connector from the PC power supply, a 4-pin fan hub, or a 12 V adapter. The ESP32 **cannot** power the fan. |
| Jumper wires / Dupont leads | To connect the fan wires to the ESP32. |
| Optional: 3D-printed case | Free snap-fit case by ElectricD3V on Cults3D. |

---

## Wiring / pinout

These pins match the firmware: `PWM_PIN = 25` and `TACH_PIN = 26`.

| Fan wire | Typical desktop fan color | Typical server / blower fan color | Connect to |
|---|---|---|---|
| Ground | Black | Black | 12 V supply ground **and** an ESP32 **GND** pin (shared ground is required) |
| +12 V | Yellow | Red | 12 V supply +12 V |
| PWM (speed control) | Blue | Blue | ESP32 **GPIO 25** |
| Tach (RPM sense) | Green | Yellow | ESP32 **GPIO 26** (internal pull-up enabled in firmware) |

- **Fan wire colors vary by maker.** Check your fan's pinout or datasheet. The
  pin order of a 4-pin fan connector is standard: 1 = GND, 2 = +12 V, 3 = Tach,
  4 = PWM.
- If you power the fan from **SATA**, use the SATA **yellow (+12 V)** and
  **black (ground)** wires. Leave the SATA **red (+5 V)** wire unused and
  insulate it.
- **+12 V must never touch any ESP32 pin.** Double-check before powering up.
- The ESP32 is powered only by USB from the PC. The fan is powered only by the
  12 V supply.
- The tach wire is optional. Without it the fan still follows the curve; RPM
  just reads 0.

### Electrical notes

- A 4-wire fan's PWM input is designed to be driven open-collector/open-drain,
  and most fans pull it up internally to about 5 V (sometimes 3.3 V). This build
  drives it directly from a 3.3 V push-pull GPIO. That works with nearly all
  4-wire fans, but it is outside the strict Intel 4-wire fan spec. If a fan
  ignores the PWM signal, drive the PWM wire through an NPN transistor or
  N-MOSFET (open collector) from GPIO 25. That **inverts** the signal, so the
  duty in `set_duty()` would need to become `100 - pct`.
- The tach output is open-collector too. The ESP32's internal pull-up (to 3.3 V)
  is used, so the tach never sees more than 3.3 V. If RPM readings are noisy
  with long wires, add an external 10 kΩ pull-up from GPIO 26 to **3.3 V**
  (never 5 V or 12 V).

---

## Serial protocol (115200 baud, newline-terminated)

**Host → ESP32**

| Command | Meaning |
|---|---|
| `T 54` | Temperature in °C (accepted range −20 … 130). The Windows firmware also accepts a bare number. |
| `C 40:15,85:100` | Set the fan curve as `temp:duty` points (up to 10), saved on the board as `curve.txt`. |
| `C` or `Q` | Print the current curve. |
| `S` or `?` | Print status. |
| `M 60` / `A` | Windows firmware only: manual duty override / back to automatic. |

**ESP32 → host**

```
S temp=54 duty=63 rpm=8400 failsafe=0
```

The Windows firmware adds `id=ESP32_FAN` and `manual=<0|1>`. One status line is
sent per `T` line, plus a heartbeat while in fail-safe (`temp=NA` until the
first reading).

---

## Fan curve and fail-safe

**Linux firmware**

- Default curve: 15% at ≤40 °C, rising linearly to 100% at 85 °C.
- At or above **85 °C** the fan is always 100%.
- Minimum duty 15%.
- No valid temperature for **5 s** (including right after boot) → 100%, `failsafe=1`.

**Windows firmware**

- Default curve: 25% at ≤40 °C, 50% at 55 °C, 75% at 65 °C, 100% at ≥75 °C.
- At or above **80 °C** the fan is always 100%.
- Minimum duty 20%, so case fans don't stall.
- No valid temperature for **15 s** → 100%, `failsafe=1`.

**Both**

- The fan runs at 100% from the moment the board powers up, until the first
  temperature arrives.
- If `nvidia-smi` fails, the host sends nothing, so the board goes to 100%.
- If `main.py` exits for any reason, it sets the fan to 100% first.
- PWM is 25 kHz. Tach pulses are counted with the ESP32 hardware pulse counter
  and a 10 µs glitch filter, which rejects noise coupled from the PWM signal.
  `rpm=-1` means the reading was above 30,000 RPM and is treated as invalid.

---

## Flashing the ESP32

Install the tools (a virtual environment is recommended):

```bash
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

1. **Download MicroPython** for the ESP32 (generic ESP32 build, `.bin`) from
   <https://micropython.org/download/ESP32_GENERIC/>. The firmware here was
   developed with MicroPython v1.29.0.
2. **Find the serial port:** `/dev/ttyUSB0` on Linux (or
   `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0` for a CH340 board), or
   `COM5` etc. on Windows. On Linux your user needs serial-port access:
   `sudo usermod -aG dialout $USER`, then log out and back in.
3. **Flash MicroPython** (only needed once per board):

   ```bash
   esptool --port /dev/ttyUSB0 erase-flash
   esptool --port /dev/ttyUSB0 --baud 460800 write-flash 0x1000 ESP32_GENERIC-<version>.bin
   ```

4. **Copy the firmware** as `main.py`:

   ```bash
   mpremote connect /dev/ttyUSB0 fs cp firmware/linux/main.py :main.py + reset
   ```

   For the Windows host, use `firmware/windows/main.py` instead.

Stop the host script before flashing or copying files; only one program can use
the serial port at a time.

---

## Linux host setup

Copy `host/linux/` to a folder such as `~/esp32-fan`:

```bash
mkdir -p ~/esp32-fan
cp host/linux/* ~/esp32-fan/ -r
cd ~/esp32-fan
```

Run it in the foreground to test:

```bash
FAN_ECHO=1 python3 v100_fan_host.py
```

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `FAN_PORT` | `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0` | Serial port of the ESP32 |
| `FAN_GPU_NAME` | `V100` | Part of the GPU name to follow. If no name matches and there is exactly one GPU, that GPU is used. |
| `FAN_CURVE_JSON` | `curve.json` next to the script | Curve file to watch |
| `FAN_ECHO` | unset | Also print the log to the terminal |

**Run at boot (systemd user service):**

```bash
mkdir -p ~/.config/systemd/user
cp ~/esp32-fan/v100-fan.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now v100-fan.service
sudo loginctl enable-linger $USER    # start at boot without logging in
```

The service file expects the files in `~/esp32-fan` and a virtual environment
at `~/esp32-fan/venv` with `pyserial` installed. Edit the paths if yours differ.
Check it with `systemctl --user status v100-fan` and `tail -f ~/esp32-fan/host.log`.

### Fan curve GUI

The GUI needs Tkinter (`sudo apt install python3-tk` on Debian/Ubuntu; included
with the python.org Windows installer).

```bash
cd ~/esp32-fan
python3 fan_curve_gui.py
```

- Drag points on the graph, double-click empty space to add a point, or
  right-click a point to remove it. You can also edit the table.
- **Smooth** draws straight lines between points. **Step** is a drawing and
  editing aid in the GUI; the ESP32 itself always interpolates linearly between
  the points it is given.
- **Apply to fan** saves `curve.json`. The host pushes the new curve to the
  ESP32 within about a second.
- **Save preset… / Load preset…** store curves in `presets/`.
- The live readout (temperature, duty, RPM, fail-safe) comes from `host.log`.

The GUI enforces a 15% minimum duty and 100% at or above 85 °C, matching the
Linux firmware.

---

## Windows host setup

1. Flash the board with `firmware/windows/main.py` (see above).
2. Install the NVIDIA driver (it includes `nvidia-smi`). No Python is needed.
3. Copy `host/windows/` to a folder, for example `C:\fan-controller`.
4. Test it in a PowerShell window:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File C:\fan-controller\gpu_fan_host.ps1
   ```

   Status goes to `fan_host.log` in the same folder.
5. **Start hidden at logon:** put a shortcut to `start_fan_host.vbs` in your
   Startup folder (`Win+R`, then `shell:startup`), or create a Task Scheduler
   task that runs `wscript.exe` with the full path to `start_fan_host.vbs` at logon.

The host probes COM ports (USB serial adapters first) with `S` and uses the one
that answers with `id=ESP32_FAN`. It reads the temperature every 2 s (by default the only GPU, or the hottest one if there are several), smooths it
with a 15 s moving average, and ramps the fan gently (up 3%/s, down 1.5%/s),
except at 75 °C and above, where it reacts immediately. Set `FAN_GPU_NAME` to
part of a GPU name (for example `3060`) to follow a specific GPU; otherwise it
follows the only GPU, or the hottest GPU if there are several.

Edit `curve.json` in the same folder to change the curve; the host pushes it to
the board when the file changes.

---

## Known behavior

- Opening the serial port resets the ESP32, because the board's auto-reset
  circuit pulses EN. This is harmless: the board reboots with the fan at 100%
  and follows the temperature again within a couple of seconds. The host keeps
  the port open, so this only happens at start or reconnect.
- With no fan connected, RPM reads 0.

---

## License

MIT License. See [LICENSE](LICENSE). Copyright (c) 2026 ElectricD3V.

The 3D-printed case files on Cults3D have their own license (personal use only),
as stated on that listing.
