"""Lossless Planet Crafter JSON object scanning, shared by the server and client."""
import json

FILENAME_PATTERN = r"[a-zA-Z0-9_-]{1,80}\.json"


def _json_objects(blob: bytes):
    """Yield (start, end, dict) for top-level JSON objects in game save bytes.

    Planet Crafter separates sections with @ and records with |, but some
    records/sections are separated by bare CR or LF with no pipe. Scan balanced
    JSON objects instead of assuming a particular separator or newline style.
    String literals and escaped quotes are respected; all bytes are retained.
    """
    depth = 0
    start = None
    in_string = False
    escaped = False
    for pos, char in enumerate(blob):
        if depth == 0:
            if char == 123:  # {
                start = pos
                depth = 1
                in_string = False
                escaped = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == 92:  # backslash
                escaped = True
            elif char == 34:  # double quote
                in_string = False
        elif char == 34:
            in_string = True
        elif char == 123:
            depth += 1
        elif char == 125:
            depth -= 1
            if depth == 0:
                end = pos + 1
                try:
                    obj = json.loads(blob[start:end])
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict):
                    yield start, end, obj


def player_records(blob: bytes):
    """Return player record byte spans and objects without rewriting the save."""
    return [((start, end), obj) for start, end, obj in _json_objects(blob)
            if type(obj.get("host")) is bool]


def is_complete(blob: bytes):
    """Whether the file ends the way the game ends every save; false if the write was cut off."""
    return blob.rstrip().endswith(b"@")


def _world_settings(blob: bytes):
    for _, _, obj in _json_objects(blob):
        if isinstance(obj.get("saveDisplayName"), str):
            return obj
    return {}


def display_name(blob: bytes):
    """Return the world name shown in the game's menu, or None."""
    return _world_settings(blob).get("saveDisplayName")


def world_seed(blob: bytes):
    """Return the random seed that stays with a world for life, or None."""
    return _world_settings(blob).get("worldSeed") or None
