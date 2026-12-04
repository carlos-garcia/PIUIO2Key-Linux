"""
Background worker thread that runs the bridge loop for the Qt tray mode.

The loop itself lives in bridge.run_session (shared with terminal mode); it
picks the LXIO or PIUIO backend on its own and reconnects after unplugs and
Pico mode switches.
"""

from PyQt6.QtCore import QThread, pyqtSignal

from ..bridge import run_session


class BridgeWorker(QThread):
    """Runs the bridge poll loop in a background thread.

    Signals:
      status_changed(str)  - human-readable status update (tooltip/menu)
      error_occurred(str)  - fatal or recoverable error message
      state_updated(int)   - new bitmask of pressed buttons (for diagnostics)
      mode_changed(str)    - short mode name ("LXIO v2", ...), "" if none
    """

    status_changed = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    state_updated = pyqtSignal(int)
    mode_changed = pyqtSignal(str)

    def __init__(self, keymap, poll_hz, reactive_lights=False):
        super().__init__()
        self.keymap = keymap
        self.poll_hz = poll_hz
        self.reactive_lights = reactive_lights
        self._running = True

    def stop(self):
        self._running = False

    def run(self):
        try:
            run_session(
                self.keymap, self.poll_hz, self.reactive_lights,
                is_running=lambda: self._running,
                on_status=self.status_changed.emit,
                on_error=self.error_occurred.emit,
                on_state=self.state_updated.emit,
                on_mode=lambda label: self.mode_changed.emit(label or ""),
            )
        except Exception as err:
            self.error_occurred.emit(str(err))
        if self._running:
            self.status_changed.emit("Stopped")
