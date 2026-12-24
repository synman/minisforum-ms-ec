"""Config versions: the stored config kept each time it changes, the newest VERSIONS_MAX of them (config-ui spec §6).

Stdlib only, functions and no class. Every function takes the directory, so tests pass a temp dir.
"""
import json
import logging
import os
import re

log = logging.getLogger("boardctl.versions")

VERSIONS_MAX = 50  # the ring's size
DIR = "var/lib/boardctl/config-versions"  # under the core's root, beside LAST_GOOD
ID_RE = re.compile(r"\d{13}-[0-9a-f]{12}\Z")  # the only ids accepted; guards the path
FIELDS = {"id", "ts", "source", "outside", "sig", "doc"}  # the keys of a stored version


def _files(directory):
    """The version file names in the directory, oldest first; anything not named <id>.json is ignored."""
    try:
        names = os.listdir(directory)
    except OSError as err:
        log.debug("no config versions folder error=%s", type(err).__name__)
        return []
    return sorted(name for name in names if name.endswith(".json") and ID_RE.match(name[:-5]))


def newest_sig(directory):
    """The sig of the newest readable version; None when there is none."""
    for header in listing(directory):
        if "unreadable" not in header:
            return header["sig"]
    return None


def record(directory, doc, sig, source, outside, now):
    """Write doc as a new version unless sig is the newest one's sig. Returns the new id, or None when nothing was written.
    Raises OSError when the write fails."""
    if sig == newest_sig(directory):
        return None
    os.makedirs(directory, mode=0o700, exist_ok=True)
    version_id = f"{int(now * 1000):013d}-{sig[:12]}"
    text = json.dumps({"id": version_id, "ts": now, "source": source, "outside": outside, "sig": sig, "doc": doc},
                      sort_keys=True)
    final = os.path.join(directory, version_id + ".json")
    tmp = final + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, final)
    except OSError:
        try:  # a partial .tmp is never listed or pruned, so it would stay and eat the space the next write needs
            os.remove(tmp)
        except OSError as err:
            log.debug("no temp file to remove error=%s", type(err).__name__)
        raise
    for name in _files(directory)[:-VERSIONS_MAX]:
        os.remove(os.path.join(directory, name))
    return version_id


def listing(directory):
    """The version headers, newest first. A file that cannot be read or parsed is listed as unreadable; a missing
    directory gives an empty list."""
    headers = []
    for name in reversed(_files(directory)):
        version_id = name[:-5]
        path = os.path.join(directory, name)
        try:
            with open(path) as handle:
                obj = json.load(handle)
            headers.append({"id": version_id, "ts": obj["ts"], "source": obj["source"], "outside": obj["outside"],
                            "sig": obj["sig"], "bytes": os.path.getsize(path)})
        except (OSError, ValueError, KeyError, TypeError) as err:
            log.debug("config version not read id=%s error=%s", version_id, type(err).__name__)
            headers.append({"id": version_id, "unreadable": True})
    return headers


def read(directory, version_id):
    """The stored version object. KeyError when the id is malformed or the file is absent; ValueError when the file is
    unreadable or not the stored shape."""
    if not isinstance(version_id, str) or not ID_RE.match(version_id):
        raise KeyError(version_id)
    path = os.path.join(directory, version_id + ".json")
    try:
        with open(path) as handle:
            obj = json.load(handle)
    except FileNotFoundError as exc:
        raise KeyError(version_id) from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"config version {version_id} is unreadable") from exc
    if not isinstance(obj, dict) or set(obj) != FIELDS:
        raise ValueError(f"config version {version_id} is not the stored shape")
    return obj
