"""The mics and playback device, picked in the toolbar's Audio menu.

- input_index: the primary mic, drives the live recording UI
- extra_input_indices: mics recorded alongside it, each to its own file
- output_index: the playback device
- mics_locked: set while a recording is open, so every segment of it uses the
  same mics and nothing rescans under an open stream

Playback is the system default until a pick, which lasts until close. PortAudio
reads the default at init, so an OS change shows after a Rescan. Not saved:
indices shift with hardware. Mic picks are saved.
"""
import sounddevice as sd
from config.config import INPUT_DEVICE_INDEX
from gui.services import playback, user_config


def _is_output(device):
    return device.get("max_output_channels", 0) > 0


def _is_input(device):
    return device.get("max_input_channels", 0) > 0


def _device(index, in_direction):
    """The device at `index`, or None if there isn't one in that direction."""
    if index is None:
        return None
    try:
        device = sd.query_devices(index)
        return device if in_direction(device) else None
    except Exception:
        return None


def _system_default_index(direction):
    """The OS default, whatever is pinned. None if there's none."""
    try:
        index = sd.query_hostapis(sd.default.hostapi)[f"default_{direction}_device"]
    except Exception:
        return None
    return index if index >= 0 else None


# ---- playback --------------------------------------------------------------

output_index = None
# None while following the system default. Not an index: those shift on a
# rescan.
_picked_name_and_api = None


def _pin_output(index):
    """Playback opens on ``sd.default``. None unpins, back to the OS default."""
    sd.default.device[1] = index


def system_default_index():
    """The OS default output, whatever is pinned. None if there's none."""
    return _system_default_index("output")


def follow_system_default():
    global output_index, _picked_name_and_api
    _pin_output(None)
    _picked_name_and_api = None
    output_index = system_default_index()


def set_output(index):
    global output_index, _picked_name_and_api
    device = _device(index, _is_output)
    if not device:
        return
    _pin_output(index)
    output_index = index
    _picked_name_and_api = (device["name"], device.get("hostapi"))


def following_system_default():
    return _picked_name_and_api is None


follow_system_default()


# ---- mics ------------------------------------------------------------------

def _pin_input(index):
    sd.default.device[0] = index


input_index = INPUT_DEVICE_INDEX
if not _device(input_index, _is_input):
    input_index = _system_default_index("input")
_pin_input(input_index)

extra_input_indices = [
    i for i in user_config.read_user_config().get("EXTRA_INPUT_DEVICE_INDICES", [])
    if i != input_index and _device(i, _is_input)
]


def _persist(updates):
    try:
        user_config.write_user_config(updates)
    except Exception:
        pass


def set_input(index):
    global input_index, extra_input_indices
    input_index = index
    _pin_input(index)
    updates = {"INPUT_DEVICE_INDEX": index}
    if index in extra_input_indices:
        extra_input_indices = [i for i in extra_input_indices if i != index]
        updates["EXTRA_INPUT_DEVICE_INDICES"] = extra_input_indices
    _persist(updates)


def set_extras(indices):
    global extra_input_indices
    extra_input_indices = [i for i in indices if i != input_index]
    _persist({"EXTRA_INPUT_DEVICE_INDICES": extra_input_indices})


def recording_mics():
    """(primary, extras) - what a recording session should capture."""
    return input_index, list(extra_input_indices)


mics_locked = False


def lock_mics(on):
    global mics_locked
    mics_locked = on


# ---- names -----------------------------------------------------------------

# MME cuts every name to 31 characters ("Voicemeeter Out B3 (VB-Audio Vo").
# The other Windows host APIs list the same device whole.
_MME_NAME_LIMIT = 31


def _full_name(name, all_devices, in_direction=_is_output):
    """Display only. Shortest wins (WDM-KS adds " Wave")."""
    if len(name) != _MME_NAME_LIMIT:
        return name
    longer = [d["name"] for d in all_devices
              if in_direction(d) and len(d["name"]) > len(name)
              and d["name"].startswith(name)]
    return min(longer, key=len) if longer else name


def _devices(in_direction):
    """[(index, full name)] on the default host API (the others are
    duplicates)."""
    try:
        api = sd.default.hostapi
        all_devices = list(sd.query_devices())
    except Exception:
        return []
    return [(i, _full_name(d["name"], all_devices, in_direction))
            for i, d in enumerate(all_devices)
            if d.get("hostapi") == api and in_direction(d)]


def output_devices():
    return _devices(_is_output)


def input_devices():
    return _devices(_is_input)


def _name(index, in_direction):
    device = _device(index, in_direction)
    if not device:
        return None
    try:
        return _full_name(device["name"], list(sd.query_devices()), in_direction)
    except Exception:
        return device["name"]


def device_name(index):
    """Full name of the output at `index`, None if there's no such device."""
    return _name(index, _is_output)


def output_name():
    return device_name(output_index)


def input_name(index):
    return _name(index, _is_input) or f"device {index}"


# ---- rescan ----------------------------------------------------------------

def _find(name, api, all_devices, in_direction):
    for i, d in enumerate(all_devices):
        if d["name"] == name and d.get("hostapi") == api and in_direction(d):
            return i
    return None


def _find_output(name, api, all_devices):
    return _find(name, api, all_devices, _is_output)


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


def _name_and_api(index):
    device = _device(index, _is_input)
    return (device["name"], device.get("hostapi")) if device else None


def _output_find_again():
    global output_index
    picked_index = None
    if _picked_name_and_api:
        try:
            picked_index = _find_output(*_picked_name_and_api, list(sd.query_devices()))
        except Exception:
            pass
    if picked_index is None:
        follow_system_default()
    else:
        _pin_output(picked_index)
        output_index = picked_index


def _mics_find_again(mic, extras):
    """Each (name, api) at its new index. Saved only when a mic that is still
    there moved: one unplugged for now keeps its saved pick."""
    global input_index, extra_input_indices
    try:
        all_devices = list(sd.query_devices())
    except Exception:
        return
    before = recording_mics()
    found = _find(*mic, all_devices, _is_input) if mic else None
    input_index = found if found is not None else _system_default_index("input")
    _pin_input(input_index)
    found_extras = [_find(*extra, all_devices, _is_input) for extra in extras if extra]
    extra_input_indices = [i for i in found_extras if i is not None and i != input_index]
    if found is not None and None not in found_extras and recording_mics() != before:
        _persist({"INPUT_DEVICE_INDEX": input_index,
                  "EXTRA_INPUT_DEVICE_INDICES": extra_input_indices})


def rescan():
    """Relist hardware. PortAudio lists devices once, at init, so only a
    terminate/initialize cycle sees one plugged in since: ~340 ms on Windows,
    hence a button. Undefined with a stream open, so playback stops first and
    callers don't offer it while recording.
    """
    playback.shutdown()
    mic = _name_and_api(input_index)
    extras = [_name_and_api(i) for i in extra_input_indices]
    if not _portaudio_reinitialize():
        return
    _output_find_again()
    _mics_find_again(mic, extras)
