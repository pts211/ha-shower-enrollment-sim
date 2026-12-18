"""Apply one of this project's firmware patches to the stock image it was made from.

A patch holds what our build inserts into Moen's image and what it replaces, and none of
Moen's image itself. It names the SHA-256 of the one stock image it fits and of the result.
This is the `apply` half of tools/cfw-patch.py in the project's own repository.
"""
import hashlib
import json
import struct

MAGIC = b"ULPATCH1"


class PatchError(Exception):
    """A refusal with a message that is safe to show."""


def parse(patch):
    try:
        if patch[:8] != MAGIC:
            raise ValueError
        size, = struct.unpack_from("<I", patch, 8)
        header = json.loads(patch[12:12+size])
        body = patch[12+size:]
        runs, last = header["runs"], 0
        if not (0 <= header["insert_at"] <= header["base_size"]
                and header["insert_size"] == header["result_size"]-header["base_size"] >= 0):
            raise ValueError
        for offset, length in runs:
            if length < 1 or offset < last or offset+length > header["result_size"]:
                raise ValueError
            last = offset+length
        if len(body) != header["insert_size"] + sum(length for _, length in runs):
            raise ValueError
    except (ValueError, KeyError, TypeError, struct.error):
        raise PatchError("The firmware patch in this app is damaged.") from None
    return header, body


def apply(stock, patch):
    """The patched image. Raises PatchError unless the stock image and the result both match."""
    header, body = parse(patch)
    if len(stock) != header["base_size"] or hashlib.sha256(stock).hexdigest() != header["base_sha256"]:
        raise PatchError("The stock image file is not the one this firmware is made from.")
    at, added = header["insert_at"], header["insert_size"]
    out = bytearray(stock[:at] + body[:added] + stock[at:])
    used = added
    for offset, length in header["runs"]:
        out[offset:offset+length] = body[used:used+length]
        used += length
    if len(out) != header["result_size"] or hashlib.sha256(out).hexdigest() != header["result_sha256"]:
        raise PatchError("The patched firmware does not match its checksum. Nothing was sent.")
    return bytes(out)
