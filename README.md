# Pen Display Calibrator

A lightweight, compositor-agnostic 5-point calibration tool for Linux pen displays (**Huion Kamvas**, **XP-Pen Artist**, **Wacom Cintiq**, **Gaomon**, and other kernel-supported drawing displays) on **Wayland** and **X11**.

Fixes pen-to-cursor **parallax** and edge alignment offsets using only the Linux kernel and `systemd-hwdb` — **no proprietary drivers, no background daemons, no pip dependencies**.

## Why does this exist?

Most pen displays work out of the box on modern Linux via in-kernel drivers (`hid_uclogic`, `wacom`, `digimend`). However, vendor Linux drivers often break multi-monitor mapping on Wayland, while desktop environments usually map the tablet to the display without offering a parallax calibration tool.

Traditional calibration tools (`xinput_calibrator`, `LIBINPUT_CALIBRATION_MATRIX`) do not work on Wayland drawing tablets because `libinput`'s `evdev-tablet` backend does not support calibration matrices (`LIBINPUT_CONFIG_STATUS_UNSUPPORTED`).

**Pen Display Calibrator** solves this at the `evdev` / `udev` layer by writing calibrated `EVDEV_ABS_00` (`ABS_X`) and `EVDEV_ABS_01` (`ABS_Y`) axis bounds to `/etc/udev/hwdb.d/99-pen-display-calibration.hwdb`:

- **Universal:** works on COSMIC, GNOME, KDE Plasma, Sway, Hyprland, Niri, and X11.
- **Persistent & zero-overhead:** once calibrated, calibration is applied automatically by `udev` on every boot or USB reconnect — nothing stays running in the background.
- **Live reload:** performs a software HID rebind so you can verify alignment immediately without unplugging any cables.
- **Single-file Python + GTK 3:** no external Python packages required (not even `python3-gi-cairo`).

## Requirements

- Linux with `systemd-hwdb` / `udev`
- Python 3 + PyGObject GTK 3 (`python3-gi`, `gir1.2-gtk-3.0`) — preinstalled on Pop!_OS, Ubuntu, Fedora, and most desktop distributions
- `pkexec` or `sudo` (requested once to read `EVIOCGABS` and save the `hwdb` rule)

## Quick Start

1. Map your tablet stylus to its display in your desktop settings first (e.g., COSMIC Settings → *Input Devices* → *Drawing tablet* → *Map to display*, or equivalent in GNOME / KDE / Sway / Hyprland).
2. Download and run:

```bash
git clone https://github.com/SuperJMN/pen-display-calibrator.git
cd pen-display-calibrator
./pen_display_calibrator.py
```

3. Select your tablet stylus and target monitor (auto-detected on COSMIC and single-tablet setups).
4. Tap the 5 blue crosshairs with your pen in your **normal drawing posture** (`Backspace` undoes the previous point, `Esc` cancels).
5. Authenticate once to save `/etc/udev/hwdb.d/99-pen-display-calibration.hwdb` and hot-reload the tablet.
6. Check the alignment immediately on the built-in verification canvas. You can **Recalibrate** iteratively to fine-tune further, or click **Reset to Factory** at any time.

## CLI Options

```bash
# List detected drawing tablet stylus devices
./pen_display_calibrator.py --list

# Skip the chooser dialog and open fullscreen directly on a matching monitor
./pen_display_calibrator.py --monitor "Kamvas" --no-dialog

# Preview the computed hwdb entry without modifying the system
./pen_display_calibrator.py --dry-run

# Use sudo instead of pkexec
./pen_display_calibrator.py --sudo

# Remove saved calibration and restore factory axis limits
./pen_display_calibrator.py --reset
```

## How It Works

1. Opens a fullscreen GTK 3 Wayland/X11 window on the pen display and records 5 stylus taps at `(10%, 10%)`, `(90%, 10%)`, `(90%, 90%)`, `(10%, 90%)`, and `(50%, 50%)`.
2. Reads the current `ABS_X` and `ABS_Y` ranges via `ioctl(EVIOCGABS)` so calibration is accurate whether starting from factory defaults or refining a previous calibration.
3. Fits new `[min, max]` ranges per axis via least squares and writes them to `/etc/udev/hwdb.d/99-pen-display-calibration.hwdb`, matched strictly to the stylus `modalias` (leaving pads, touch strips, and dials untouched).
4. Runs `systemd-hwdb update` and rebinds the HID device in `/sys/bus/hid/drivers/<driver>/` so `udev` and your compositor pick up the new ranges immediately.

## Troubleshooting

- **Calibration didn't change after saving:** if software HID rebind is unavailable for your device, unplug and replug the tablet's USB cable once so the compositor reloads `absinfo`.
- **Want to revert completely:** run `./pen_display_calibrator.py --reset` (or delete `/etc/udev/hwdb.d/99-pen-display-calibration.hwdb`, run `sudo systemd-hwdb update`, and reconnect the tablet).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
