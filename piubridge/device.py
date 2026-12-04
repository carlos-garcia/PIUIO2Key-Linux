"""
USB device detection for PIUIO and LXIO boards (via pyusb).
"""

from .config import KNOWN_DEVICES, NATIVE_DEVICES


def detect_device():
    """Auto-detect which PIU IO board is connected.

    Returns one of:
      ("piuio", description)  - PIUIO board, bridged via control transfers
      ("lxio", description)   - LXIO board, bridged via interrupt transfers
      ("native", description) - Pico in keyboard/joystick mode, no bridge needed
      (None, None)            - nothing found
    """
    try:
        from .piuio import find_piuio, PIUIO_VID, PIUIO_PID
        if find_piuio():
            desc = KNOWN_DEVICES.get((PIUIO_VID, PIUIO_PID), "PIUIO")
            return "piuio", desc
    except ImportError:
        pass

    try:
        from .lxio import find_lxio, LXIO_VID
        dev, pid = find_lxio()
        if dev is not None:
            desc = KNOWN_DEVICES.get((LXIO_VID, pid), "LXIO")
            return "lxio", desc
    except ImportError:
        pass

    try:
        import usb.core
        for (vid, pid), desc in NATIVE_DEVICES.items():
            if usb.core.find(idVendor=vid, idProduct=pid) is not None:
                return "native", desc
    except Exception:
        pass

    return None, None
