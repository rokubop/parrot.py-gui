"""The mic recordings use and the device playback goes to, picked in the
toolbar's Audio menu.

Each is the system default until a pick, which lasts until close. PortAudio
reads the default at init, so an OS change shows after a Rescan. Not saved:
indices shift with hardware.
"""
import sounddevice as sd
from config.config import INPUT_DEVICE_INDEX
from gui.services import playback


class DevicePick:
    """The system default, or a device picked by name and host API.
    direction: "input" or "output"."""

    def __init__(self, direction):
        self.direction = direction
        self.index = None
        # None while following the system default. Not an index: those shift
        # on a rescan.
        self._picked_name_and_api = None

    def _has_channels(self, device):
        return device.get(f"max_{self.direction}_channels", 0) > 0

    def _device(self, index):
        """The device at `index`, or None if there isn't one in this direction."""
        if index is None:
            return None
        try:
            device = sd.query_devices(index)
            return device if self._has_channels(device) else None
        except Exception:
            return None

    def _pin(self, index):
        """Streams opened without a device use ``sd.default``. None unpins,
        back to the OS default."""
        sd.default.device[0 if self.direction == "input" else 1] = index

    def system_default_index(self):
        """The OS default, whatever is pinned. None if there's none."""
        try:
            index = sd.query_hostapis(sd.default.hostapi)[f"default_{self.direction}_device"]
        except Exception:
            return None
        return index if index >= 0 else None

    def follow_system_default(self):
        self._pin(None)
        self._picked_name_and_api = None
        self.index = self.system_default_index()

    def pick(self, index):
        device = self._device(index)
        if not device:
            return
        self._pin(index)
        self.index = index
        self._picked_name_and_api = (device["name"], device.get("hostapi"))

    def following_system_default(self):
        return self._picked_name_and_api is None

    def devices(self):
        """[(index, full name)] on the default host API (the others are
        duplicates)."""
        try:
            api = sd.default.hostapi
            all_devices = list(sd.query_devices())
        except Exception:
            return []
        this_direction = [d for d in all_devices if self._has_channels(d)]
        return [(i, _full_name(d["name"], this_direction))
                for i, d in enumerate(all_devices)
                if d.get("hostapi") == api and self._has_channels(d)]

    def name(self):
        return self.device_name(self.index)

    def device_name(self, index):
        """Full name of the device at `index`, None if there's no such device."""
        device = self._device(index)
        if not device:
            return None
        try:
            return _full_name(device["name"], [d for d in sd.query_devices() if self._has_channels(d)])
        except Exception:
            return device["name"]

    def _find(self, name, api, all_devices):
        for i, d in enumerate(all_devices):
            if d["name"] == name and d.get("hostapi") == api and self._has_channels(d):
                return i
        return None

    def _find_again(self):
        """After a rescan: the pick at its new index, or the system default if
        it's gone or there was none."""
        picked_index = None
        if self._picked_name_and_api:
            try:
                picked_index = self._find(*self._picked_name_and_api, list(sd.query_devices()))
            except Exception:
                pass
        if picked_index is None:
            self.follow_system_default()
        else:
            self._pin(picked_index)
            self.index = picked_index


mic = DevicePick("input")
output = DevicePick("output")
output.follow_system_default()
mic.follow_system_default()
# The CLI's mic, when its config names one other than the system default
if INPUT_DEVICE_INDEX != mic.index:
    mic.pick(INPUT_DEVICE_INDEX)

# Set while a recording is open, so every stretch of it uses one mic and
# nothing rescans under an open stream
mic_locked = False


def lock_mic(locked):
    global mic_locked
    mic_locked = locked


# MME cuts every name to 31 characters ("Voicemeeter Out B3 (VB-Audio Vo").
# The other Windows host APIs list the same device whole.
_MME_NAME_LIMIT = 31


def _full_name(name, devices):
    """Display only. `devices`: those of the same direction. Shortest wins
    (WDM-KS adds " Wave")."""
    if len(name) != _MME_NAME_LIMIT:
        return name
    longer = [d["name"] for d in devices
              if len(d["name"]) > len(name) and d["name"].startswith(name)]
    return min(longer, key=len) if longer else name


def _portaudio_reinitialize():
    """False if it stayed down."""
    try:
        sd._terminate()
    except Exception:
        pass              # already down, from a failed rescan: just bring it up
    try:
        sd._initialize()
    except Exception:
        return False
    return True


def rescan():
    """Relist hardware. PortAudio lists devices once, at init, so only a
    terminate/initialize cycle sees one plugged in since: ~340 ms on Windows,
    hence a button. Undefined with a stream open, so playback stops first and
    callers don't offer it while recording.
    """
    playback.shutdown()
    if not _portaudio_reinitialize():
        return
    mic._find_again()
    output._find_again()
