"""
Core bridge loop (shared by terminal and tray mode) and raw dump debug modes.

Supports two backends:
  - LXIO: pyusb interrupt transfers (16-byte packets)
  - PIUIO: pyusb vendor control transfers (8-byte, 4 mux reads)

The bridge loop survives the board going away: an unplug, or a true-lxio-pico
switching modes (P1 UL + P2 UL + TEST), which re-enumerates it with another
VID:PID about half a second later. It re-detects the board, picks the matching
backend and carries on with the same virtual keyboard.
"""

import time

import usb.core
from evdev import UInput, ecodes as e

from .config import (INPUT_ORDER, KNOWN_DEVICES, MODE_LABELS, NATIVE_DEVICES,
                     UINPUT_NAME, UINPUT_PRODUCT, UINPUT_VENDOR)
from .device import detect_device
from .keymap import build_input_table, build_piuio_input_table, extract_piuio_state, extract_state

# How often to look for the board while it is missing. The Pico re-attaches
# about 0.5 s after a mode switch.
RECONNECT_INTERVAL = 0.5  # s

# PIUIO is polled, so a board that stopped answering shows up as timeouts
# rather than an error. After this many in a row (~1 s at 10 ms each) treat it
# as gone. LXIO timeouts are normal (change-only reports) and are not counted.
PIUIO_MAX_TIMEOUTS = 100


def _create_uinput(all_keys):
    """Create the virtual keyboard device (shared by all backends)."""
    cap = {
        e.EV_KEY: list(all_keys),
        e.EV_MSC: [e.MSC_SCAN],
        # EV_REP is auto-enabled by the kernel for keyboard devices
    }
    return UInput(cap, name=UINPUT_NAME, vendor=UINPUT_VENDOR, product=UINPUT_PRODUCT)


_INPUT_INDEX = {name: i for i, name in enumerate(INPUT_ORDER)}
_LABEL_BY_DESC = {desc: MODE_LABELS.get(ids, desc)
                  for ids, desc in {**KNOWN_DEVICES, **NATIVE_DEVICES}.items()}


def mode_label(desc):
    """Short mode name for a detect_device() description ("LXIO v2", ...)."""
    return _LABEL_BY_DESC.get(desc, desc)


def _canonical_state(table, state):
    """Re-index a table-ordered bitmask into INPUT_ORDER.

    Table bit i follows the backend's table, which skips unmapped inputs, so
    its positions shift with the keymap. The diagnostics window needs fixed
    positions: bit INPUT_ORDER.index(name) for each pressed input.
    """
    out = 0
    for i, entry in enumerate(table):
        if state & (1 << i):
            out |= 1 << _INPUT_INDEX[entry[-1]]
    return out


def _emit_changes(ui, table, changed, state, key_index):
    """Emit MSC_SCAN + EV_KEY events for changed buttons, then SYN."""
    for i, entry in enumerate(table):
        bit = 1 << i
        if changed & bit:
            keycode = entry[key_index]
            pressed = 1 if (state & bit) else 0
            ui.write(e.EV_MSC, e.MSC_SCAN, keycode)
            ui.write(e.EV_KEY, keycode, pressed)
    ui.syn()


# ---------------------------------------------------------------------------
#  Backend links: one open board, read as a pressed-button bitmask
# ---------------------------------------------------------------------------

class DeviceGone(Exception):
    """The board stopped answering (unplugged, or re-enumerating in another mode)."""


class _LxioLink:
    key_index = 2  # table entries: (byte_idx, bit_idx, keycode, name)

    def __init__(self, keymap, reactive_lights):
        from .lxio import LxioDevice
        self.table, _ = build_input_table(keymap)
        self.dev = LxioDevice()
        self.dev.reactive_lights = reactive_lights

    def open(self):
        return self.dev.open()

    def close(self):
        self.dev.close()

    def description(self):
        return self.dev.description()

    def read_state(self):
        """Pressed-button bitmask, or None if no report arrived in time.

        With reactive lights, each poll writes the lamp report first and then
        reads the one IN report the board answers with (the order the game and
        the Windows build use). A missed reply costs one short timeout, after
        which the next write polls again. Without lights the bridge never
        writes, and change-only boards (true-lxio-pico) report on each change.
        """
        from .lxio import LXIO_POLL_TIMEOUT, LXIO_TIMEOUT
        try:
            if self.dev.reactive_lights:
                self.dev.write_lights()
                data = self.dev.read(LXIO_POLL_TIMEOUT)
            else:
                data = self.dev.read(LXIO_TIMEOUT)
        except usb.core.USBError as err:
            raise DeviceGone(str(err)) from err
        if data is None:
            return None
        self.dev.set_lights_from_input(data)
        return extract_state(data, self.table)


class _PiuioLink:
    key_index = 1  # table entries: (bit_pos, keycode, name)

    def __init__(self, keymap, reactive_lights):
        from .piuio import PiuioDevice
        self.table, _ = build_piuio_input_table(keymap)
        self.dev = PiuioDevice()
        self.dev.reactive_lights = reactive_lights
        self._timeouts = 0

    def open(self):
        return self.dev.open()

    def close(self):
        self.dev.close()

    def description(self):
        from .config import KNOWN_DEVICES
        from .piuio import PIUIO_VID, PIUIO_PID
        return KNOWN_DEVICES.get((PIUIO_VID, PIUIO_PID), "PIUIO")

    def read_state(self):
        """Pressed-button bitmask, or None if this poll timed out."""
        try:
            combined = self.dev.poll()
        except usb.core.USBTimeoutError as err:
            self._timeouts += 1
            if self._timeouts >= PIUIO_MAX_TIMEOUTS:
                raise DeviceGone(f"no answer after {self._timeouts} polls") from err
            return None
        except usb.core.USBError as err:
            raise DeviceGone(str(err)) from err
        self._timeouts = 0
        self.dev.set_lights_from_input(combined)
        return extract_piuio_state(combined, self.table)


_LINKS = {"lxio": _LxioLink, "piuio": _PiuioLink}


def _sleep_while(is_running, seconds):
    """Sleep in short steps so a stop request is noticed quickly."""
    end = time.monotonic() + seconds
    while is_running() and time.monotonic() < end:
        time.sleep(0.05)


def run_session(keymap, poll_hz, reactive_lights=False, *,
                is_running=lambda: True, on_status=print, on_error=None,
                on_state=None, on_mode=None):
    """Bridge loop that keeps running across unplugs and Pico mode switches.

    Args:
        keymap: Key mapping dictionary
        poll_hz: Poll rate in Hz (0 for max speed)
        reactive_lights: If True, pad lights illuminate when pressed
        is_running: Callable; the loop stops once it returns False
        on_status: Called with a human-readable status line on every change
        on_error: Called with a message on fatal setup errors
        on_state: Called with the pressed-button bitmask (bit i = INPUT_ORDER[i])
            whenever it changes
        on_mode: Called with the short mode name ("LXIO v2", "Keyboard", ...)
            or None when no board is connected, whenever it changes

    Returns 0 on clean shutdown, 1 on setup error.
    """
    if on_error is None:
        on_error = lambda msg: print(f"ERROR: {msg}")  # noqa: E731

    # Both tables list the same keys; the union covers either backend so the
    # virtual keyboard never has to be recreated when the backend changes.
    _, lxio_keys = build_input_table(keymap)
    _, piuio_keys = build_piuio_input_table(keymap)
    all_keys = lxio_keys | piuio_keys
    if not all_keys:
        on_error("No valid key mappings!")
        return 1

    try:
        ui = _create_uinput(all_keys)
    except Exception as err:
        on_error(f"Failed to create uinput device: {err}")
        return 1

    poll_interval = 1.0 / poll_hz if poll_hz > 0 else 0
    lights_str = " + lights" if reactive_lights else ""
    last_msg = None
    last_mode = object()  # sentinel: report the first mode, even None

    def status(msg):
        nonlocal last_msg
        if msg != last_msg:
            on_status(msg)
            last_msg = msg

    def mode(desc):
        nonlocal last_mode
        label = mode_label(desc) if desc else None
        if on_mode and label != last_mode:
            on_mode(label)
        last_mode = label

    try:
        while is_running():
            backend, desc = detect_device()
            mode(desc)

            if backend not in _LINKS:
                if backend == "native":
                    status(f"{desc}: it sends keys itself, bridge idle")
                else:
                    status("Waiting for a PIUIO/LXIO device...")
                _sleep_while(is_running, RECONNECT_INTERVAL)
                continue

            link = _LINKS[backend](keymap, reactive_lights)
            try:
                opened = link.open()
                reason = "it disappeared"
            except usb.core.USBError as err:
                opened = False
                reason = str(err)
            if not opened:
                link.close()
                status(f"Found {desc} but could not open it ({reason}). "
                       "Check permissions (install-udev.sh).")
                _sleep_while(is_running, RECONNECT_INTERVAL)
                continue

            status(f"Running - {link.description()} "
                   f"({len(link.table)} inputs){lights_str}")
            prev_state = 0
            try:
                while is_running():
                    state = link.read_state()
                    if state is None:
                        continue

                    changed = state ^ prev_state
                    if changed:
                        _emit_changes(ui, link.table, changed, state, link.key_index)
                        if on_state:
                            on_state(_canonical_state(link.table, state))
                    prev_state = state

                    if poll_interval > 0:
                        time.sleep(poll_interval)
            except DeviceGone as err:
                status(f"{desc} disconnected ({err}), waiting for it to come back...")
            finally:
                # Never leave keys stuck down when the board goes away
                if prev_state:
                    _emit_changes(ui, link.table, prev_state, 0, link.key_index)
                    if on_state:
                        on_state(0)
                link.close()
    finally:
        ui.close()

    return 0


def run_bridge(keymap, poll_hz, reactive_lights=False):
    """Terminal-mode bridge. Returns 0 on clean shutdown, 1 on error."""
    print(f"Poll rate: {'max (tight loop)' if poll_hz == 0 else f'{poll_hz} Hz'}")
    if reactive_lights:
        print("Reactive lights: ENABLED (pads light up when pressed)")
    print("--- Bridge Running (Ctrl+C to stop) ---\n")
    try:
        return run_session(keymap, poll_hz, reactive_lights)
    except KeyboardInterrupt:
        print("\nStopped by user.")
        return 0
    except Exception as err:
        print(f"\nError: {err}")
        return 1


# ---------------------------------------------------------------------------
#  Raw dump debug modes
# ---------------------------------------------------------------------------

def run_dump_lxio():
    """Raw hex dump for LXIO — shows 16-byte packets, highlights changes."""
    from .lxio import LxioDevice

    dev = LxioDevice()
    if not dev.open():
        print("ERROR: Could not open LXIO USB device.")
        return

    print(f"--- LXIO Raw Dump Mode: {dev.description()} ---")
    print("Press buttons on the pad and watch for changes.")
    print("Format: byte0 byte1 ... byte15 (changed bytes in red)")
    print("Press Ctrl+C to stop.\n")

    prev = None
    try:
        while True:
            data = dev.read()
            if data is None:
                continue
            if data != prev:
                parts = []
                for i, b in enumerate(data):
                    if prev and b != prev[i]:
                        parts.append(f"\033[1;31m{b:02x}\033[0m")
                    else:
                        parts.append(f"{b:02x}")
                print(f"  [{' '.join(parts)}]")
                if prev:
                    for i, b in enumerate(data):
                        if b != prev[i]:
                            print(f"    ^ byte {i}: {prev[i]:08b} -> {b:08b}")
                prev = data
    except KeyboardInterrupt:
        print("\nDump stopped.")
    except usb.core.USBError as err:
        print(f"\nDevice disconnected: {err}")
    finally:
        dev.close()


def run_dump_piuio():
    """Raw dump for PIUIO — shows the 32-bit combined field each poll cycle."""
    from .piuio import PiuioDevice

    dev = PiuioDevice()
    if not dev.open():
        print("ERROR: Could not open PIUIO USB device.")
        return

    print("--- PIUIO Raw Dump Mode ---")
    print("Press buttons on the pad and watch for changes.")
    print("Format: hex(combined) [binary of bytes 3,2,1,0]")
    print("Press Ctrl+C to stop.\n")

    prev = None
    try:
        while True:
            combined = dev.poll()
            if combined != prev:
                b = combined.to_bytes(4, "big")
                bits = " ".join(f"{x:08b}" for x in b)
                marker = " <-- CHANGED" if prev is not None else ""
                print(f"  0x{combined:08x}  [{bits}]{marker}")
                prev = combined
            time.sleep(0.001)
    except KeyboardInterrupt:
        print("\nDump stopped.")
    except usb.core.USBError as err:
        print(f"\nDevice disconnected: {err}")
    finally:
        dev.close()
