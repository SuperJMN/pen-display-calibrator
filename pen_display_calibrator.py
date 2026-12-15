#!/usr/bin/env python3
"""
Pen Display Calibrator for Linux (Wayland & X11)

Calibrates pen displays (Huion, XP-Pen, Wacom, Gaomon, etc.) using the Linux
kernel's evdev axis limits via systemd-hwdb (EVDEV_ABS_00 / EVDEV_ABS_01).

Why evdev/hwdb instead of LIBINPUT_CALIBRATION_MATRIX?
libinput's tablet tool backend (evdev-tablet) does not support calibration
matrices on graphics tablets (returning LIBINPUT_CONFIG_STATUS_UNSUPPORTED).
Adjusting the evdev ABS_X / ABS_Y min:max range works universally across
Wayland compositors (COSMIC, GNOME, KDE, Sway, Hyprland, Niri) and X11,
without proprietary drivers or background daemons.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import html
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

HWDB_PATH = Path("/etc/udev/hwdb.d/99-pen-display-calibration.hwdb")

# ioctl EVIOCGABS(axis): _IOR('E', 0x40 + axis, struct input_absinfo[24 bytes])
EVIOCGABS_X = 0x80184540
EVIOCGABS_Y = 0x80184541

# 5 calibration targets in normalized [0, 1] screen coordinates (10% margin + center)
TARGETS = [
    (0.10, 0.10, "Top-Left"),
    (0.90, 0.10, "Top-Right"),
    (0.90, 0.90, "Bottom-Right"),
    (0.10, 0.90, "Bottom-Left"),
    (0.50, 0.50, "Center"),
]


@dataclass
class TabletDevice:
    event_path: str
    name: str
    modalias: str
    hid_driver_dir: Optional[str]
    hid_device_id: Optional[str]


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _find_hid_binding(sys_input_device: Path) -> tuple[Optional[str], Optional[str]]:
    """Walk up sysfs from an input device to locate its HID driver binding."""
    cur = sys_input_device.resolve()
    for _ in range(6):
        driver_link = cur / "driver"
        if driver_link.is_symlink():
            driver_path = driver_link.resolve()
            if "/bus/hid/drivers/" in str(driver_path):
                return str(driver_path), cur.name
        if cur.parent == cur:
            break
        cur = cur.parent
    return None, None


def _has_pen_capabilities(sys_dev: Path) -> bool:
    """Return True if the input device looks like a drawing tablet stylus."""
    # Check ABS_X (bit 0) and ABS_Y (bit 1) in capabilities/abs
    abs_hex = _read_text(sys_dev / "capabilities" / "abs")
    if not abs_hex:
        return False
    try:
        last_word = int(abs_hex.split()[-1], 16)
    except ValueError:
        return False
    if (last_word & 0x3) != 0x3:
        return False

    # Require BTN_TOOL_PEN (0x140) so Touch Strip / Dial / Pad nodes are excluded
    modalias = _read_text(sys_dev / "modalias")
    has_btn_tool_pen = bool(re.search(r"(?:k|,)140(?:,|$)", modalias))
    if not has_btn_tool_pen:
        return False

    # Check udev properties for ID_INPUT_TABLET=1 and exclude pads
    event_node = f"/dev/input/{sys_dev.parent.name}"
    try:
        out = subprocess.check_output(
            ["udevadm", "info", "-q", "property", "-n", event_node],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        out = ""

    props = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k] = v

    if props.get("ID_INPUT_TABLET_PAD") == "1":
        return False
    return props.get("ID_INPUT_TABLET") == "1" or has_btn_tool_pen


def discover_tablets() -> list[TabletDevice]:
    tablets: list[TabletDevice] = []
    for event_dir in sorted(glob.glob("/sys/class/input/event*")):
        event_name = os.path.basename(event_dir)
        sys_dev = Path(event_dir) / "device"
        if not sys_dev.exists():
            continue
        if not _has_pen_capabilities(sys_dev):
            continue
        name = _read_text(sys_dev / "name")
        modalias = _read_text(sys_dev / "modalias")
        if not name or not modalias:
            continue
        hid_driver_dir, hid_device_id = _find_hid_binding(sys_dev)
        tablets.append(
            TabletDevice(
                event_path=f"/dev/input/{event_name}",
                name=name,
                modalias=modalias,
                hid_driver_dir=hid_driver_dir,
                hid_device_id=hid_device_id,
            )
        )
    return tablets


def find_tablet_by_modalias(modalias: str) -> Optional[TabletDevice]:
    for t in discover_tablets():
        if t.modalias == modalias:
            return t
    return None


def read_abs_limits(event_path: str) -> dict[str, int]:
    """Read current ABS_X and ABS_Y input_absinfo via ioctl(EVIOCGABS)."""
    with open(event_path, "rb") as f:
        buf_x = bytearray(24)
        buf_y = bytearray(24)
        fcntl.ioctl(f, EVIOCGABS_X, buf_x)
        fcntl.ioctl(f, EVIOCGABS_Y, buf_y)
    _, min_x, max_x, _, _, res_x = struct.unpack("6i", buf_x)
    _, min_y, max_y, _, _, res_y = struct.unpack("6i", buf_y)
    return {
        "min_x": min_x,
        "max_x": max_x,
        "res_x": res_x,
        "min_y": min_y,
        "max_y": max_y,
        "res_y": res_y,
    }


def fit_axis(
    targets: list[float], measured: list[float], old_min: int, old_max: int
) -> tuple[int, int, float]:
    """
    Fit new evdev [min, max] via least squares so that normalized coordinates
    (raw - new_min) / (new_max - new_min) match target positions.

    Returns (new_min, new_max, rms_norm_error).
    """
    span = old_max - old_min
    if span <= 0:
        raise ValueError(f"Invalid current axis range: {old_min}..{old_max}")

    raws = [old_min + m * span for m in measured]
    n = len(targets)
    mean_t = sum(targets) / n
    mean_r = sum(raws) / n

    denom = sum((t - mean_t) ** 2 for t in targets)
    if denom < 1e-9:
        raise ValueError("Calibration target points are degenerate.")

    slope = sum((t - mean_t) * (r - mean_r) for t, r in zip(targets, raws)) / denom
    intercept = mean_r - slope * mean_t

    new_min = round(intercept)
    new_max = round(intercept + slope)
    new_span = new_max - new_min

    if new_span <= 0 or new_span < span * 0.4 or new_span > span * 2.5:
        raise ValueError(
            f"Computed range ({new_min}..{new_max}) looks invalid compared to "
            f"current range ({old_min}..{old_max}). Please retry clicking directly "
            f"on each target with the pen."
        )

    sq_err = sum(((r - new_min) / new_span - t) ** 2 for t, r in zip(targets, raws))
    rms_err = math.sqrt(sq_err / n)
    return new_min, new_max, rms_err


def rebind_hid_device(driver_dir: Optional[str], device_id: Optional[str]) -> bool:
    """Rebind the HID device so udev applies hwdb and compositors reload absinfo."""
    if not driver_dir or not device_id:
        return False
    unbind = Path(driver_dir) / "unbind"
    bind = Path(driver_dir) / "bind"
    if not (unbind.exists() and bind.exists()):
        return False
    try:
        unbind.write_text(device_id, encoding="utf-8")
        time.sleep(0.35)
        bind.write_text(device_id, encoding="utf-8")
        subprocess.run(["udevadm", "settle", "--timeout=5"], check=False)
        time.sleep(0.25)
        return True
    except OSError:
        return False


def build_hwdb_content(
    tablet: TabletDevice,
    new_min_x: int,
    new_max_x: int,
    new_min_y: int,
    new_max_y: int,
    old_abs: dict[str, int],
) -> str:
    return (
        "# Generated by pen-display-calibrator\n"
        f"# Device: {tablet.name}\n"
        f"# Previous axis ranges: X={old_abs['min_x']}:{old_abs['max_x']}, "
        f"Y={old_abs['min_y']}:{old_abs['max_y']}\n"
        f"evdev:{tablet.modalias}\n"
        f" EVDEV_ABS_00={new_min_x}:{new_max_x}\n"
        f" EVDEV_ABS_01={new_min_y}:{new_max_y}\n"
    )


def apply_calibration_privileged(payload: dict) -> dict:
    """Privileged helper: read EVIOCGABS, fit limits, write hwdb, update, rebind."""
    modalias = payload["modalias"]
    tablet = find_tablet_by_modalias(modalias)
    if tablet is None:
        raise RuntimeError(f"Could not find tablet with modalias: {modalias}")

    old_abs = read_abs_limits(tablet.event_path)
    targets_x = [p[0] for p in payload["targets"]]
    targets_y = [p[1] for p in payload["targets"]]
    meas_x = [p[0] for p in payload["measured"]]
    meas_y = [p[1] for p in payload["measured"]]

    new_min_x, new_max_x, rms_x = fit_axis(
        targets_x, meas_x, old_abs["min_x"], old_abs["max_x"]
    )
    new_min_y, new_max_y, rms_y = fit_axis(
        targets_y, meas_y, old_abs["min_y"], old_abs["max_y"]
    )

    hwdb_text = build_hwdb_content(
        tablet, new_min_x, new_max_x, new_min_y, new_max_y, old_abs
    )

    if not payload.get("dry_run"):
        HWDB_PATH.parent.mkdir(parents=True, exist_ok=True)
        HWDB_PATH.write_text(hwdb_text, encoding="utf-8")
        subprocess.run(["systemd-hwdb", "update"], check=True)
        rebound = rebind_hid_device(tablet.hid_driver_dir, tablet.hid_device_id)
        if not rebound:
            subprocess.run(
                ["udevadm", "trigger", tablet.event_path],
                check=False,
            )
    else:
        rebound = False

    return {
        "old_abs": old_abs,
        "new_min_x": new_min_x,
        "new_max_x": new_max_x,
        "new_min_y": new_min_y,
        "new_max_y": new_max_y,
        "rms_x": rms_x,
        "rms_y": rms_y,
        "hwdb_path": str(HWDB_PATH),
        "hwdb_text": hwdb_text,
        "rebound": rebound,
    }


def reset_calibration_privileged(modalias: Optional[str]) -> dict:
    """Privileged helper: remove hwdb file, update hwdb, and rebind tablet."""
    removed = False
    if HWDB_PATH.exists():
        HWDB_PATH.unlink()
        removed = True
    subprocess.run(["systemd-hwdb", "update"], check=True)

    rebound = False
    if modalias:
        tablet = find_tablet_by_modalias(modalias)
        if tablet:
            rebound = rebind_hid_device(tablet.hid_driver_dir, tablet.hid_device_id)
    else:
        for tablet in discover_tablets():
            if rebind_hid_device(tablet.hid_driver_dir, tablet.hid_device_id):
                rebound = True

    return {"removed": removed, "rebound": rebound}


def run_privileged_action(action: str, data: dict, use_sudo: bool = False) -> dict:
    """Invoke this script with pkexec (or sudo) for a single privileged operation."""
    if os.geteuid() == 0:
        if action == "apply":
            return apply_calibration_privileged(data)
        if action == "reset":
            return reset_calibration_privileged(data.get("modalias"))
        raise ValueError(f"Unknown action: {action}")

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    ) as tf:
        json.dump(data, tf)
        temp_path = tf.name

    try:
        script_path = str(Path(__file__).resolve())
        if use_sudo or not shutil.which("pkexec"):
            cmd = ["sudo", sys.executable, script_path, f"--internal-{action}", temp_path]
        else:
            cmd = ["pkexec", sys.executable, script_path, f"--internal-{action}", temp_path]

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(err or f"Privileged command failed (exit {proc.returncode})")
        return json.loads(proc.stdout.strip())
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def _extract_ron_block(text: str, key: str) -> Optional[str]:
    """Extract the parenthesized value for a quoted key in a RON map."""
    m = re.search(re.escape(f'"{key}"') + r"\s*:\s*\(", text)
    if not m:
        return None
    depth = 1
    i = m.end()
    while i < len(text) and depth > 0:
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
        i += 1
    return text[m.end() : i - 1] if depth == 0 else None


def detect_cosmic_mapped_model(device_name: str) -> Optional[str]:
    """If running on COSMIC, look up the monitor model mapped to device_name."""
    cfg = Path.home() / ".config/cosmic/com.system76.CosmicComp/v1/input_devices"
    if not cfg.exists():
        return None
    text = _read_text(cfg)
    block = _extract_ron_block(text, device_name)
    if not block:
        return None
    out_m = re.search(r'map_to_output\s*:\s*Some\("([^"]+)"\)', block)
    if not out_m:
        return None
    output_name = out_m.group(1)

    if not shutil.which("cosmic-randr"):
        return None
    try:
        randr = subprocess.check_output(["cosmic-randr", "list"], text=True)
    except Exception:
        return None
    randr = re.sub(r"\x1b\[[0-9;]*m", "", randr)

    in_block = False
    for line in randr.splitlines():
        if not line.startswith(" "):
            in_block = line.startswith(output_name + " ")
        elif in_block and "Model:" in line:
            return line.split("Model:", 1)[1].strip()
    return None


def launch_gui(args: argparse.Namespace) -> int:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    tablets = discover_tablets()
    if not tablets:
        print("Error: No drawing tablet stylus devices detected.", file=sys.stderr)
        return 1

    display = Gdk.Display.get_default()
    if display is None:
        print("Error: Could not connect to graphical display.", file=sys.stderr)
        return 1

    monitors = []
    for i in range(display.get_n_monitors()):
        mon = display.get_monitor(i)
        geom = mon.get_geometry()
        monitors.append(
            {
                "index": i,
                "model": mon.get_model() or f"Monitor {i}",
                "manufacturer": mon.get_manufacturer() or "",
                "width": geom.width,
                "height": geom.height,
            }
        )

    # Pick tablet
    selected_tablet = tablets[0]
    if args.device:
        matches = [
            t
            for t in tablets
            if args.device.lower() in t.name.lower() or args.device == t.event_path
        ]
        if not matches:
            print(f"Error: Tablet matching '{args.device}' not found.", file=sys.stderr)
            return 1
        selected_tablet = matches[0]

    # Guess target monitor (COSMIC config -> model keyword -> fallback)
    guessed_mon_idx = 0
    cosmic_model = detect_cosmic_mapped_model(selected_tablet.name)
    if args.monitor is not None:
        if args.monitor.isdigit():
            guessed_mon_idx = int(args.monitor)
        else:
            for m in monitors:
                if args.monitor.lower() in m["model"].lower():
                    guessed_mon_idx = m["index"]
                    break
    elif cosmic_model:
        for m in monitors:
            if cosmic_model.lower() in m["model"].lower():
                guessed_mon_idx = m["index"]
                break
    else:
        for m in monitors:
            if any(
                k in m["model"].lower()
                for k in ("kamvas", "cintiq", "artist", "huion", "wacom", "xp-pen", "gaomon")
            ):
                guessed_mon_idx = m["index"]
                break

    # Show setup dialog unless explicitly skipped
    if not args.no_dialog and (len(tablets) > 1 or len(monitors) > 1):
        dialog = Gtk.Dialog(title="Pen Display Calibrator", flags=0)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        if HWDB_PATH.exists():
            dialog.add_button("Reset to Factory", 100)
        start_btn = dialog.add_button("Start Calibration", Gtk.ResponseType.OK)
        start_btn.get_style_context().add_class("suggested-action")
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.set_border_width(16)

        box = dialog.get_content_area()
        box.set_spacing(10)

        intro = Gtk.Label()
        intro.set_markup(
            "<b>Pen Display Calibrator</b>\n"
            "Select your tablet stylus and the display it is mapped to.\n"
            "A fullscreen target window will open on that display."
        )
        intro.set_xalign(0)
        box.add(intro)

        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        box.add(grid)

        grid.attach(Gtk.Label(label="Tablet stylus:", xalign=0), 0, 0, 1, 1)
        tablet_combo = Gtk.ComboBoxText()
        for idx, t in enumerate(tablets):
            tablet_combo.append_text(f"{t.name} ({t.event_path})")
            if t.event_path == selected_tablet.event_path:
                tablet_combo.set_active(idx)
        grid.attach(tablet_combo, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Target display:", xalign=0), 0, 1, 1, 1)
        mon_combo = Gtk.ComboBoxText()
        for m in monitors:
            mon_combo.append_text(f"{m['model']} ({m['width']}x{m['height']})")
        mon_combo.set_active(guessed_mon_idx)
        grid.attach(mon_combo, 1, 1, 1, 1)

        dialog.show_all()
        resp = dialog.run()
        chosen_t_idx = tablet_combo.get_active()
        chosen_m_idx = mon_combo.get_active()
        dialog.destroy()

        if resp == 100:
            try:
                res = run_privileged_action(
                    "reset",
                    {"modalias": tablets[chosen_t_idx].modalias},
                    use_sudo=args.sudo,
                )
                msg = (
                    "Calibration removed and device reloaded."
                    if res.get("rebound")
                    else "Calibration removed. Unplug and replug your tablet USB."
                )
                print(msg)
            except Exception as exc:
                print(f"Reset failed: {exc}", file=sys.stderr)
                return 1
            return 0
        if resp != Gtk.ResponseType.OK:
            return 0

        selected_tablet = tablets[chosen_t_idx]
        guessed_mon_idx = chosen_m_idx

    class CalibratorWindow(Gtk.Window):
        def __init__(self, tablet: TabletDevice, monitor_index: int) -> None:
            super().__init__(title="Pen Display Calibrator")
            self.tablet = tablet
            self.monitor_index = monitor_index
            self.mode = "calibrate"  # "calibrate" | "verify" | "applying"
            self.measured: list[tuple[float, float]] = []
            self.last_click_time = 0.0
            self.status_message = ""
            self.error_message = ""
            self.verify_strokes: list[list[tuple[float, float]]] = []
            self.hover_pos: Optional[tuple[float, float]] = None
            self.drawing_stroke = False
            self.last_result: Optional[dict] = None
            self.canvas_w = 0
            self.canvas_h = 0
            self._render_scheduled = False

            self.set_decorated(False)

            self.image = Gtk.Image()
            self.event_box = Gtk.EventBox()
            self.event_box.add(self.image)
            self.event_box.add_events(
                Gdk.EventMask.BUTTON_PRESS_MASK
                | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.POINTER_MOTION_MASK
            )
            self.event_box.connect("size-allocate", self.on_size_allocate)
            self.event_box.connect("button-press-event", self.on_button_press)
            self.event_box.connect("button-release-event", self.on_button_release)
            self.event_box.connect("motion-notify-event", self.on_motion)

            # Floating action bar shown only in verify mode
            self.overlay = Gtk.Overlay()
            self.overlay.add(self.event_box)

            self.verify_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            self.verify_bar.set_halign(Gtk.Align.CENTER)
            self.verify_bar.set_valign(Gtk.Align.END)
            self.verify_bar.set_margin_bottom(36)

            btn_recal = Gtk.Button(label="Recalibrate (R)")
            btn_recal.connect("clicked", lambda *_: self.restart_calibration())
            btn_reset = Gtk.Button(label="Reset to Factory")
            btn_reset.connect("clicked", lambda *_: self.reset_factory())
            btn_done = Gtk.Button(label="Done (Esc / Enter)")
            btn_done.get_style_context().add_class("suggested-action")
            btn_done.connect("clicked", lambda *_: Gtk.main_quit())

            self.verify_bar.pack_start(btn_recal, False, False, 0)
            self.verify_bar.pack_start(btn_reset, False, False, 0)
            self.verify_bar.pack_start(btn_done, False, False, 0)

            self.overlay.add_overlay(self.verify_bar)
            self.add(self.overlay)

            self.connect("key-press-event", self.on_key_press)
            self.connect("destroy", Gtk.main_quit)

            self.show_all()
            self.verify_bar.hide()

            screen = self.get_screen()
            self.fullscreen_on_monitor(screen, self.monitor_index)

        def on_size_allocate(self, _widget, alloc) -> None:
            if alloc.width > 1 and alloc.height > 1 and (
                alloc.width != self.canvas_w or alloc.height != self.canvas_h
            ):
                self.canvas_w = alloc.width
                self.canvas_h = alloc.height
                self.schedule_render()

        def schedule_render(self) -> None:
            if not self._render_scheduled:
                self._render_scheduled = True
                GLib.idle_add(self._render_now)

        def _render_now(self) -> bool:
            self._render_scheduled = False
            if self.canvas_w <= 1 or self.canvas_h <= 1:
                return False
            svg_bytes = self._build_svg(self.canvas_w, self.canvas_h).encode("utf-8")
            loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
            loader.write(svg_bytes)
            loader.close()
            self.image.set_from_pixbuf(loader.get_pixbuf())
            return False

        def restart_calibration(self) -> None:
            self.mode = "calibrate"
            self.measured.clear()
            self.verify_strokes.clear()
            self.error_message = ""
            self.status_message = ""
            self.verify_bar.hide()
            self.schedule_render()

        def reset_factory(self) -> None:
            self.status_message = "Restoring factory defaults..."
            self.schedule_render()

            def worker() -> None:
                try:
                    res = run_privileged_action(
                        "reset",
                        {"modalias": self.tablet.modalias},
                        use_sudo=args.sudo,
                    )
                    GLib.idle_add(self._on_reset_done, res, None)
                except Exception as exc:
                    GLib.idle_add(self._on_reset_done, None, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        def _on_reset_done(self, res: Optional[dict], err: Optional[str]) -> bool:
            if err:
                self.error_message = f"Reset failed: {err}"
            elif res and res.get("rebound"):
                self.status_message = "Factory defaults restored (live)."
                self.error_message = ""
            else:
                self.status_message = (
                    "Factory defaults restored. Unplug & replug tablet USB."
                )
                self.error_message = ""
            self.verify_strokes.clear()
            self.schedule_render()
            return False

        def on_key_press(self, _widget, event) -> bool:
            keyval = event.keyval
            if keyval == Gdk.KEY_Escape:
                Gtk.main_quit()
                return True
            if self.mode == "calibrate" and keyval == Gdk.KEY_BackSpace:
                if self.measured:
                    self.measured.pop()
                    self.error_message = ""
                    self.schedule_render()
                return True
            if self.mode == "verify":
                if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                    Gtk.main_quit()
                    return True
                if keyval in (Gdk.KEY_r, Gdk.KEY_R):
                    self.restart_calibration()
                    return True
                if keyval in (Gdk.KEY_c, Gdk.KEY_C):
                    self.verify_strokes.clear()
                    self.schedule_render()
                    return True
            return False

        def on_button_press(self, widget, event) -> bool:
            if event.button != 1:
                return False
            w = self.canvas_w or widget.get_allocated_width()
            h = self.canvas_h or widget.get_allocated_height()
            if w <= 0 or h <= 0:
                return False

            if self.mode == "verify":
                self.drawing_stroke = True
                self.verify_strokes.append([(event.x, event.y)])
                self.hover_pos = (event.x, event.y)
                self.schedule_render()
                return True

            if self.mode != "calibrate":
                return False

            now = time.monotonic()
            if now - self.last_click_time < 0.30:
                return True
            self.last_click_time = now

            nx = event.x / float(w)
            ny = event.y / float(h)
            self.measured.append((nx, ny))
            self.error_message = ""

            if len(self.measured) >= len(TARGETS):
                self.mode = "applying"
                self.status_message = "Applying calibration (authentication may be requested)..."
                self.schedule_render()
                self._start_apply_calibration(w, h)
            else:
                self.schedule_render()
            return True

        def on_button_release(self, _widget, _event) -> bool:
            self.drawing_stroke = False
            return False

        def on_motion(self, _widget, event) -> bool:
            if self.mode == "verify":
                self.hover_pos = (event.x, event.y)
                if self.drawing_stroke and self.verify_strokes:
                    last_x, last_y = self.verify_strokes[-1][-1]
                    if (event.x - last_x) ** 2 + (event.y - last_y) ** 2 >= 9.0:
                        self.verify_strokes[-1].append((event.x, event.y))
                self.schedule_render()
            return False

        def _start_apply_calibration(self, width: int, height: int) -> None:
            payload = {
                "modalias": self.tablet.modalias,
                "targets": [(t[0], t[1]) for t in TARGETS],
                "measured": list(self.measured),
                "dry_run": args.dry_run,
            }

            def worker() -> None:
                try:
                    res = run_privileged_action("apply", payload, use_sudo=args.sudo)
                    GLib.idle_add(self._on_apply_done, width, height, res, None)
                except Exception as exc:
                    GLib.idle_add(self._on_apply_done, width, height, None, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        def _on_apply_done(
            self, width: int, height: int, res: Optional[dict], err: Optional[str]
        ) -> bool:
            if err or res is None:
                self.error_message = err or "Unknown error"
                self.measured.clear()
                self.mode = "calibrate"
                self.status_message = ""
                self.schedule_render()
                return False

            self.last_result = res
            rms_px_x = res["rms_x"] * width
            rms_px_y = res["rms_y"] * height
            if args.dry_run:
                self.status_message = (
                    f"Dry run complete (fit RMS: {rms_px_x:.1f}px X, {rms_px_y:.1f}px Y). "
                    f"No files written."
                )
            elif res.get("rebound"):
                self.status_message = (
                    f"Calibration applied live! Fit accuracy: "
                    f"±{rms_px_x:.1f} px (X), ±{rms_px_y:.1f} px (Y). "
                    f"Test the pen anywhere on screen."
                )
            else:
                self.status_message = (
                    f"Calibration saved to {res['hwdb_path']}. "
                    f"Unplug & replug tablet USB to activate."
                )
            print(res["hwdb_text"])
            self.mode = "verify"
            self.verify_strokes.clear()
            self.verify_bar.show_all()
            self.schedule_render()
            return False

        def _svg_crosshair(self, x: float, y: float, active: bool) -> str:
            r = 26 if active else 16
            arm = r + 12
            parts = []
            if active:
                parts.append(
                    f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r + 10}" '
                    f'fill="#33c7ff" fill-opacity="0.20"/>'
                )
                stroke = "#40d9ff"
                sw = "2.5"
                dot_fill = "#ff5959"
            else:
                stroke = "#59d973"
                sw = "1.8"
                dot_fill = "#59d973"

            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" '
                f'fill="none" stroke="{stroke}" stroke-width="{sw}"/>'
            )
            parts.append(
                f'<line x1="{x - arm:.1f}" y1="{y:.1f}" x2="{x + arm:.1f}" y2="{y:.1f}" '
                f'stroke="{stroke}" stroke-width="{sw}"/>'
            )
            parts.append(
                f'<line x1="{x:.1f}" y1="{y - arm:.1f}" x2="{x:.1f}" y2="{y + arm:.1f}" '
                f'stroke="{stroke}" stroke-width="{sw}"/>'
            )
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="{dot_fill}"/>'
            )
            return "\n".join(parts)

        def _svg_text(
            self, cx: float, cy: float, text: str, size: int, fill: str, bold: bool = False
        ) -> str:
            weight = "bold" if bold else "normal"
            esc = html.escape(text)
            return (
                f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" '
                f'dominant-baseline="middle" font-family="Sans" '
                f'font-size="{size}" font-weight="{weight}" fill="{fill}">{esc}</text>'
            )

        def _build_svg(self, w: int, h: int) -> str:
            elems = [
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}">',
                f'<rect width="{w}" height="{h}" fill="#171a1f"/>',
            ]

            # Subtle reference grid
            for frac in (0.1, 0.25, 0.5, 0.75, 0.9):
                elems.append(
                    f'<line x1="{w * frac:.1f}" y1="0" x2="{w * frac:.1f}" y2="{h}" '
                    f'stroke="#ffffff" stroke-opacity="0.06" stroke-width="1"/>'
                )
                elems.append(
                    f'<line x1="0" y1="{h * frac:.1f}" x2="{w}" y2="{h * frac:.1f}" '
                    f'stroke="#ffffff" stroke-opacity="0.06" stroke-width="1"/>'
                )

            if self.mode in ("calibrate", "applying"):
                idx = len(self.measured)
                for i, (tx, ty, _label) in enumerate(TARGETS):
                    if i < idx:
                        elems.append(self._svg_crosshair(tx * w, ty * h, active=False))
                        mx, my = self.measured[i]
                        elems.append(
                            f'<circle cx="{mx * w:.1f}" cy="{my * h:.1f}" r="4.5" '
                            f'fill="#ffbf40" fill-opacity="0.9"/>'
                        )
                    elif i == idx and self.mode == "calibrate":
                        elems.append(self._svg_crosshair(tx * w, ty * h, active=True))

                elems.append(
                    self._svg_text(
                        w / 2,
                        h * 0.24,
                        f"Pen Display Calibrator — {self.tablet.name}",
                        size=22,
                        fill="#f2f5fa",
                        bold=True,
                    )
                )
                if self.mode == "calibrate":
                    label = TARGETS[idx][2]
                    elems.append(
                        self._svg_text(
                            w / 2,
                            h * 0.29,
                            f"Point {idx + 1} of {len(TARGETS)} ({label}): tap the center of the blue crosshair with your pen",
                            size=16,
                            fill="#bfd9f2",
                        )
                    )
                    elems.append(
                        self._svg_text(
                            w / 2,
                            h * 0.33,
                            "Hold the pen in your normal drawing posture  •  Backspace: undo  •  Esc: cancel",
                            size=13,
                            fill="#99a3b3",
                        )
                    )
                else:
                    elems.append(
                        self._svg_text(
                            w / 2,
                            h * 0.30,
                            self.status_message,
                            size=16,
                            fill="#f2d973",
                        )
                    )

                if self.error_message:
                    elems.append(
                        self._svg_text(
                            w / 2,
                            h * 0.65,
                            f"Error: {self.error_message}",
                            size=14,
                            fill="#ff7373",
                        )
                    )

            elif self.mode == "verify":
                for tx, ty, _label in TARGETS:
                    elems.append(self._svg_crosshair(tx * w, ty * h, active=False))

                for stroke in self.verify_strokes:
                    if len(stroke) == 1:
                        px, py = stroke[0]
                        elems.append(
                            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="#40d9ff"/>'
                        )
                    elif len(stroke) > 1:
                        pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in stroke)
                        elems.append(
                            f'<polyline points="{pts}" fill="none" stroke="#40d9ff" '
                            f'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>'
                        )

                if self.hover_pos:
                    hx, hy = self.hover_pos
                    elems.append(
                        f'<line x1="{hx - 14:.1f}" y1="{hy:.1f}" x2="{hx + 14:.1f}" y2="{hy:.1f}" '
                        f'stroke="#ff6666" stroke-width="1.5"/>'
                    )
                    elems.append(
                        f'<line x1="{hx:.1f}" y1="{hy - 14:.1f}" x2="{hx:.1f}" y2="{hy + 14:.1f}" '
                        f'stroke="#ff6666" stroke-width="1.5"/>'
                    )

                elems.append(
                    self._svg_text(
                        w / 2,
                        h * 0.24,
                        "Verify Alignment",
                        size=24,
                        fill="#66eb94",
                        bold=True,
                    )
                )
                elems.append(
                    self._svg_text(
                        w / 2,
                        h * 0.29,
                        self.status_message,
                        size=15,
                        fill="#e6edf7",
                    )
                )
                elems.append(
                    self._svg_text(
                        w / 2,
                        h * 0.33,
                        "Tap the green crosshairs or draw anywhere to check the nib alignment  •  C: clear",
                        size=13,
                        fill="#9ea8b8",
                    )
                )
                if self.error_message:
                    elems.append(
                        self._svg_text(
                            w / 2,
                            h * 0.65,
                            f"Error: {self.error_message}",
                            size=14,
                            fill="#ff7373",
                        )
                    )

            elems.append("</svg>")
            return "\n".join(elems)

    CalibratorWindow(selected_tablet, guessed_mon_idx)
    Gtk.main()
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Universal Linux pen display calibrator (Wayland & X11 via evdev/hwdb)."
    )
    parser.add_argument("--device", help="Tablet name substring or /dev/input/eventX path.")
    parser.add_argument("--monitor", help="Target monitor index or model substring.")
    parser.add_argument(
        "--no-dialog",
        action="store_true",
        help="Skip the device/monitor chooser and open fullscreen directly.",
    )
    parser.add_argument(
        "--sudo",
        action="store_true",
        help="Use sudo instead of pkexec when applying hwdb changes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Calculate and print the hwdb calibration without modifying the system.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List detected drawing tablet devices and exit.",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Remove saved calibration and reload the tablet device.",
    )
    # Internal privileged entrypoints
    parser.add_argument("--internal-apply", help=argparse.SUPPRESS)
    parser.add_argument("--internal-reset", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    if args.internal_apply:
        payload = json.loads(Path(args.internal_apply).read_text(encoding="utf-8"))
        res = apply_calibration_privileged(payload)
        print(json.dumps(res))
        return 0

    if args.internal_reset:
        payload = json.loads(Path(args.internal_reset).read_text(encoding="utf-8"))
        res = reset_calibration_privileged(payload.get("modalias"))
        print(json.dumps(res))
        return 0

    if args.list:
        tablets = discover_tablets()
        if not tablets:
            print("No drawing tablet stylus devices found.")
            return 1
        for t in tablets:
            print(f"{t.event_path}  name={t.name!r}")
            print(f"  modalias: {t.modalias}")
            if t.hid_driver_dir and t.hid_device_id:
                print(f"  hid:      {t.hid_driver_dir} ({t.hid_device_id})")
        return 0

    if args.reset:
        res = run_privileged_action("reset", {"modalias": None}, use_sudo=args.sudo)
        if res.get("removed"):
            print(f"Removed {HWDB_PATH}.")
        else:
            print(f"No calibration file found at {HWDB_PATH}.")
        if res.get("rebound"):
            print("Tablet reloaded with factory axis limits.")
        else:
            print("Unplug and replug your tablet USB to apply factory limits.")
        return 0

    return launch_gui(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
