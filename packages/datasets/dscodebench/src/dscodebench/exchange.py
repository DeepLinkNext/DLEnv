"""Bounded data streams between the dataset's isolated grading stages.

Workspace still transfers ordinary files. Fixed names and validated manifests
keep each file below its limit; no archive paths or executable objects are read.
"""

import hashlib
import json
import zlib

CHUNK_BYTES = 8 * 1024 * 1024
MAX_CHUNKS = 1024
MAX_RECORD_BYTES = 64 * 1024 * 1024
MANIFEST_BYTES = 256 * 1024
# Official numpy100 returns three arrays totaling up to434,895,552 bytes.
# Bound the complete result, not each array; two comparison values fit task memory.
MAX_VALUE_BYTES = 512 * 1024 * 1024
MAX_BUFFERS = 1024
PREFIXES = {"inputs", "outputs", "reference", "candidate"}


def _name(prefix, index=None):
    if prefix not in PREFIXES:
        raise ValueError("Invalid grading stream name")
    return f"{prefix}.manifest.json" if index is None else f"{prefix}.{index:04d}.zlib"


def _manifest(content):
    if len(content) > MANIFEST_BYTES:
        raise ValueError("Grading manifest limit")
    value = json.loads(content)
    if not isinstance(value, dict) or set(value) != {"version", "chunks"} or value["version"] != 1:
        raise ValueError("Invalid grading manifest")
    chunks = value["chunks"]
    if not isinstance(chunks, list) or len(chunks) > MAX_CHUNKS:
        raise ValueError("Grading stream limit")
    for part in chunks:
        if not isinstance(part, dict) or set(part) != {"size", "raw_size", "sha256"}:
            raise ValueError("Invalid grading chunk")
        if type(part["size"]) is not int or not 0 < part["size"] <= CHUNK_BYTES + 65536:
            raise ValueError("Grading chunk size limit")
        if type(part["raw_size"]) is not int or not 0 < part["raw_size"] <= CHUNK_BYTES:
            raise ValueError("Grading decoded chunk limit")
        digest = part["sha256"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Invalid grading chunk digest")
    return chunks


def write_stream(chunks, write_file, prefix):
    parts, pending = [], bytearray()

    def flush():
        if len(parts) >= MAX_CHUNKS:
            raise ValueError("Grading stream limit")
        packed = zlib.compress(pending, level=1)
        write_file(_name(prefix, len(parts)), packed)
        parts.append({"size": len(packed), "raw_size": len(pending), "sha256": hashlib.sha256(packed).hexdigest()})
        pending.clear()

    for block in chunks:
        view = memoryview(block)
        while view:
            length = min(len(view), CHUNK_BYTES - len(pending))
            pending.extend(view[:length])
            view = view[length:]
            if len(pending) == CHUNK_BYTES:
                flush()
    if pending:
        flush()
    write_file(_name(prefix), json.dumps({"version": 1, "chunks": parts}).encode())


def _read_chunk(read_file, prefix, index, part):
    content = read_file(_name(prefix, index))
    if len(content) != part["size"] or hashlib.sha256(content).hexdigest() != part["sha256"]:
        raise ValueError("Grading chunk integrity mismatch")
    return content


def read_stream(read_file, prefix):
    for index, part in enumerate(_manifest(read_file(_name(prefix)))):
        content = _read_chunk(read_file, prefix, index, part)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(content, CHUNK_BYTES + 1)
        if len(raw) != part["raw_size"] or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("Invalid compressed grading chunk")
        yield raw


def collect_stream(read_file, prefix):
    """Copy opaque data through Scorer without decoding candidate objects."""
    manifest = read_file(_name(prefix))
    result = {_name(prefix): manifest}
    for index, part in enumerate(_manifest(manifest)):
        result[_name(prefix, index)] = _read_chunk(read_file, prefix, index, part)
    return result


def rename_stream(files, source, target):
    manifest = files[_name(source)]
    result = {_name(target): manifest}
    for index, part in enumerate(_manifest(manifest)):
        result[_name(target, index)] = _read_chunk(files.__getitem__, source, index, part)
    return result


def value_records(values):
    """Frame bounded JSON metadata separately from raw numeric buffers.

    The outer stream still hashes/compresses fixed-size files. Arrays never
    become a giant base64 string, and outputs are consumed one at a time.
    """
    for value in values:
        buffers = []
        total = 0

        def attach(item):
            nonlocal total
            if not isinstance(item, memoryview):
                raise TypeError("Invalid numeric buffer")
            total += len(item)
            if total > MAX_VALUE_BYTES or len(buffers) >= MAX_BUFFERS:
                raise ValueError("Grading value buffer limit")
            index = len(buffers)
            buffers.append(item)
            return {"buffer": index}

        encoded = json.dumps(value, default=attach, allow_nan=False, separators=(",", ":"))
        metadata = json.dumps({"value": json.loads(encoded), "buffers": [len(b) for b in buffers]},
                              allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(metadata) > MAX_RECORD_BYTES:
            raise ValueError("Grading record limit")
        yield len(metadata).to_bytes(8, "big")
        yield metadata
        yield from buffers


class _StreamReader:
    """Consume exact frame lengths without buffering the complete stream."""
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.pending = memoryview(b"")

    def read(self, size, *, allow_eof=False):
        result = bytearray(size)
        offset = 0
        while offset < size:
            if not self.pending:
                try:
                    self.pending = memoryview(next(self.chunks))
                except StopIteration:
                    if allow_eof and offset == 0:
                        return None
                    raise ValueError("Incomplete grading record") from None
            count = min(size - offset, len(self.pending))
            result[offset:offset + count] = self.pending[:count]
            self.pending = self.pending[count:]
            offset += count
        return result


def read_values(chunks):
    reader = _StreamReader(chunks)
    while (header := reader.read(8, allow_eof=True)) is not None:
        size = int.from_bytes(header, "big")
        if not 0 < size <= MAX_RECORD_BYTES:
            raise ValueError("Grading record limit")
        metadata = json.loads(reader.read(size))
        if not isinstance(metadata, dict) or set(metadata) != {"value", "buffers"}:
            raise ValueError("Invalid grading record")
        sizes = metadata["buffers"]
        if (not isinstance(sizes, list) or len(sizes) > MAX_BUFFERS
                or any(type(n) is not int or n < 0 for n in sizes)
                or sum(sizes) > MAX_VALUE_BYTES):
            raise ValueError("Grading value buffer limit")
        buffers = [reader.read(n) for n in sizes]
        index = 0

        def restore(value, depth=0):
            nonlocal index
            if depth > 100:
                raise ValueError("Test value nesting limit")
            if isinstance(value, list):
                return [restore(v, depth + 1) for v in value]
            if isinstance(value, dict):
                if set(value) == {"buffer"}:
                    if type(value["buffer"]) is not int or value["buffer"] != index or index >= len(buffers):
                        raise ValueError("Invalid grading buffer index")
                    result = buffers[index]
                    index += 1
                    return result
                return {k: restore(v, depth + 1) for k, v in value.items()}
            return value

        value = restore(metadata["value"])
        if index != len(buffers):
            raise ValueError("Unused grading buffers")
        yield value
