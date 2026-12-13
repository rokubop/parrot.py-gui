"""Words lib's refusals and file errors for the GUI, and opens folders. Also
a take's metadata, mic summaries, and model edits."""
import contextlib
import json
import os
import sys
import shutil
import subprocess

from config.config import RECORDINGS_FOLDER
from lib import models, recordings
from lib.recordings import InvalidName, get_label_dir


class LibraryOpError(Exception):
    """A user-facing problem performing a library operation. refused: lib said
    no before touching any file."""

    def __init__(self, message, refused=False):
        super().__init__(message)
        self.refused = refused


_INVALID_NAME_TEXT = {
    InvalidName.EMPTY: "Please enter a {kind} name.",
    InvalidName.ILLEGAL_CHARACTER: "A {kind} name can't contain any of: < > : \" / \\ | ? * =",
    InvalidName.STARTS_WITH_DOT: "A {kind} name can't start with a dot.",
    InvalidName.ENDS_WITH_DOT: "A {kind} name can't end with a dot.",
    InvalidName.ONLY_DIGITS: "A {kind} name can't be only digits.",
    InvalidName.RESERVED: "'{name}' is reserved for the gaps between sounds.",
    InvalidName.UNWRITABLE: "'{name}' has characters this computer can't write into srt files.",
    InvalidName.CONTAINS: "A {kind} name can't contain “{name}”.",
    InvalidName.PREFIX: "That sound has a recording named '{name}', too close for training to tell their detection files apart.",
    InvalidName.EXISTS: "A {kind} called '{name}' already exists.",
    InvalidName.MISSING: "{Kind} '{name}' no longer exists.",
}


@contextlib.contextmanager
def user_facing_errors():
    """Raises lib's refusals and OSError as LibraryOpError, e.g. a file Windows
    has locked. Callers catch only LibraryOpError, and an exception escaping a
    Qt slot kills the app."""
    try:
        yield
    except InvalidName as exc:
        raise LibraryOpError(_INVALID_NAME_TEXT[exc.reason].format(
            kind=exc.kind, Kind=exc.kind.capitalize(), name=exc.name),
            # Gone from disk: the list is what's out of date
            refused=exc.reason != InvalidName.MISSING) from None
    except OSError as exc:
        raise LibraryOpError(f"{exc.strerror or exc}: {exc.filename or ''}".rstrip(": ")) from exc
    except UnicodeError as exc:   # a name the platform's encoding can't write
        raise LibraryOpError(f"Couldn't write that name: {exc.reason}") from exc


# What makes a model's name a bad file name. clean_name's other rules are about
# srts, which a model doesn't have
_FILE_NAME_RULES = (InvalidName.EMPTY, InvalidName.ILLEGAL_CHARACTER,
                    InvalidName.STARTS_WITH_DOT)


def sanitize_name(name, *, kind):
    """``name`` trimmed, or LibraryOpError. kind: "sound" or "model"."""
    try:
        return recordings.clean_name(name)
    except InvalidName as exc:
        if kind != recordings.SOUND and exc.reason not in _FILE_NAME_RULES:
            return (name or "").strip()
        raise LibraryOpError(_INVALID_NAME_TEXT[exc.reason].format(
            kind=kind, Kind=kind.capitalize(), name=exc.name), refused=True) from None


def source_dir(label):
    return os.path.join(RECORDINGS_FOLDER, label, "source")


def segments_dir(label):
    return os.path.join(RECORDINGS_FOLDER, label, "segments")


def sound_exists(label):
    return os.path.isdir(get_label_dir(label))


def recording_base(wav_path):
    """The shared filename stem for a recording (no .wav)."""
    return os.path.splitext(os.path.basename(wav_path))[0]


def recording_label(wav_path):
    """The sound label a recording belongs to, from its path
    (.../<label>/source/<base>.wav)."""
    return os.path.basename(os.path.dirname(os.path.dirname(wav_path)))


METADATA_VERSION = 1

# What a take re-detects with, by the process_wav_file argument each one feeds.
DETECTION_SETTINGS = ("strategy", "two_pass", "threshold_detection")


def metadata_path(wav_path):
    return os.path.join(segments_dir(recording_label(wav_path)),
                        recording_base(wav_path) + "_metadata.json")


def read_metadata(wav_path):
    """A take's ``<base>_metadata.json``, or None. Takes the GUI didn't record
    have none, and nothing is guessed for them: the mic index in the filename
    cannot be resolved after the fact, device indices shift."""
    path = metadata_path(wav_path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_metadata(wav_path, **values):
    """Merge ``values`` into a take's metadata, creating it if needed."""
    data = read_metadata(wav_path) or {}
    data.update(values)
    data["version"] = METADATA_VERSION
    path = metadata_path(wav_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def detection_settings(wav_path):
    """process_wav_file kwargs for the settings this take was recorded with.
    Missing ones are left out, so the config default applies, as it always did."""
    data = read_metadata(wav_path) or {}
    return {key: data[key] for key in DETECTION_SETTINGS if data.get(key) is not None}


def take_strategy(wav_path):
    return detection_settings(wav_path).get("strategy")


def set_take_strategy(wav_path, strategy):
    if take_strategy(wav_path) != strategy:
        write_metadata(wav_path, strategy=strategy)


def mics_for_labels(labels):
    """What these sounds were recorded with, as
    {"names": [...], "indices": [...], "named": n, "takes": n}.

    Names come only from sidecars. Indices come from every filename but are
    never turned into names - device indices shift when hardware changes, so a
    late lookup would name the wrong microphone; they only count how many mics
    were involved. Callers should show names and fall back to a count.
    """
    names, indices, named, takes = [], [], 0, 0
    for label in labels:
        source = os.path.join(RECORDINGS_FOLDER, label, "source")
        if not os.path.isdir(source):
            continue
        for f in sorted(os.listdir(source)):
            if not f.endswith(".wav"):
                continue
            takes += 1
            base = f[:-4]
            if base.startswith("mici_"):
                index = base.split("__")[0]
                if index not in indices:
                    indices.append(index)
            info = read_metadata(os.path.join(source, f)) or {}
            name = (info.get("mic_name") or "").strip()
            if name:
                named += 1
                if name not in names:
                    names.append(name)
    return {"names": names, "indices": indices, "named": named, "takes": takes}


def describe_mics(summary):
    """One line for a mic summary, or "" when there is nothing to say.

    Never prints mici_<n>: an index looks like an identity and is not one.
    """
    if not summary:
        return ""
    names, count = summary.get("names") or [], len(summary.get("indices") or [])
    if not names:
        if count > 1:
            return f"{count} microphones, none named"
        return "Not recorded" if count else ""
    shown = ", ".join(names[:2]) + ("…" if len(names) > 2 else "")
    extra = count - len(names)
    if extra > 0:
        noun = "other" if extra == 1 else "others"
        return f"{shown}  (+{extra} unnamed {noun})"
    return shown


def delete_wav(wav_path):
    """One mic's wav and its segment files: the record screen's own files
    mid-take. A whole recording goes through AppState.delete_recording."""
    with user_facing_errors():
        if not recordings.delete_wav(wav_path):
            raise LibraryOpError("This recording no longer exists.")


def recordings_since(label, when):
    """(takes recorded after `when`, when the newest take was). A newest of None
    means the sound has no recordings at all.

    Counted rather than only compared, so a model can say how far behind it is
    instead of only that it is behind.

    Source wavs only. Re-segmenting a take rewrites segments/ and leaves its wav
    alone, so it does not show up here even though it changes what training
    reads - load_data pairs each wav with its highest-versioned .srt.
    """
    source_dir = os.path.join(RECORDINGS_FOLDER, label, "source")
    newest, count = None, 0
    if os.path.isdir(source_dir):
        for f in os.listdir(source_dir):
            if f.endswith(".wav"):
                try:
                    mtime = os.path.getmtime(os.path.join(source_dir, f))
                except OSError:
                    continue
                if newest is None or mtime > newest:
                    newest = mtime
                if mtime > when:
                    count += 1
    return count, newest


def delete_model(name):
    """Delete a model's pkl and all weight files. Destructive."""
    if not models.delete_model(name):
        raise LibraryOpError(f"Model '{name}' no longer exists.")


def rename_model(old, new):
    """Rename a model (pkl + all weight files). Returns the new name."""
    new_name = sanitize_name(new, kind="model")
    if not models.model_exists(old):
        raise LibraryOpError(f"Model '{old}' no longer exists.")
    if new_name == old:
        return old
    if models.model_exists(new_name):
        raise LibraryOpError(f"A model called '{new_name}' already exists.")
    models.rename_model(old, new_name)
    return new_name


def clone_model(old, new):
    """Copy a model (pkl + all weight files) to a new name. Returns it."""
    new_name = sanitize_name(new, kind="model")
    if not models.model_exists(old):
        raise LibraryOpError(f"Model '{old}' no longer exists.")
    if models.model_exists(new_name):
        raise LibraryOpError(f"A model called '{new_name}' already exists.")
    models.clone_model(old, new_name)
    return new_name


def open_in_file_manager(path):
    """Open ``path`` (a directory, or the folder containing a file) in the
    platform's file manager. Best-effort; raises on a hard failure."""
    if not os.path.exists(path):
        raise LibraryOpError("That location no longer exists.")
    target = path if os.path.isdir(path) else os.path.dirname(path)
    abs_target = os.path.abspath(target)
    try:
        if sys.platform == "win32":
            os.startfile(abs_target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", abs_target])
        else:
            # Linux/WSL: try wslview (opens Windows Explorer from WSL) first,
            # then fall back to xdg-open.
            for opener in ("wslview", "xdg-open"):
                if shutil.which(opener):
                    subprocess.Popen([opener, abs_target])
                    break
            else:
                raise LibraryOpError("No file manager found to open the folder.")
    except LibraryOpError:
        raise
    except Exception as exc:
        raise LibraryOpError(f"Couldn't open the folder: {exc}")
