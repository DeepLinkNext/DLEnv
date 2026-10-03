"""Bounded data streams between the dataset's isolated grading stages.

Workspace still transfers ordinary files. Fixed names and validated manifests
keep each file below its limit; no archive paths or executable objects are read.
"""

import hashlib
import bisect
import io
import json
import zlib
from collections.abc import Mapping
from pathlib import Path

CHUNK_BYTES = 8 * 1024 * 1024
# Full official 200-case tensor results can exceed 8 GiB before compression.
# This finite wire bound does not exempt any workspace from its resource quota.
MAX_CHUNKS = 2048
MAX_RECORD_BYTES = 64 * 1024 * 1024
MANIFEST_BYTES = 256 * 1024
# Official numpy100 returns three arrays totaling up to434,895,552 bytes.
# Bound the complete result, not each array; two comparison values fit task memory.
MAX_VALUE_BYTES = 512 * 1024 * 1024
MAX_BUFFERS = 1024
# 200 official LightGBM41 references reach depth 134. Keep a finite bound
# above that shape while rejecting excessively nested stream metadata.
MAX_NESTING = 256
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


class ChunkWriter:
    """File-like writer over the same bounded, authenticated chunk format."""
    def __init__(self, write_file, prefix):
        _name(prefix)
        self.write_file, self.prefix = write_file, prefix
        self.parts, self.pending = [], bytearray()
        self.position, self.finished = 0, False

    def _flush_chunk(self):
        if len(self.parts) >= MAX_CHUNKS:
            raise ValueError("Grading stream limit")
        packed = zlib.compress(self.pending, level=1)
        self.write_file(_name(self.prefix, len(self.parts)), packed)
        self.parts.append({"size": len(packed), "raw_size": len(self.pending), "sha256": hashlib.sha256(packed).hexdigest()})
        self.pending.clear()

    def write(self, block):
        if self.finished:
            raise ValueError("Grading stream already finished")
        view = memoryview(block).cast("B")
        count = len(view)
        if self.position + count > MAX_CHUNKS * CHUNK_BYTES:
            raise ValueError("Grading stream limit")
        while view:
            length = min(len(view), CHUNK_BYTES - len(self.pending))
            self.pending.extend(view[:length])
            view = view[length:]
            if len(self.pending) == CHUNK_BYTES:
                self._flush_chunk()
        self.position += count
        return count

    def tell(self):
        return self.position

    def flush(self):
        # Serializers may flush; finish alone commits the final manifest.
        pass

    def finish(self):
        if self.finished:
            raise ValueError("Grading stream already finished")
        if self.pending:
            self._flush_chunk()
        self.write_file(_name(self.prefix), json.dumps({"version": 1, "chunks": self.parts}).encode())
        self.finished = True


def write_stream(chunks, write_file, prefix):
    writer = ChunkWriter(write_file, prefix)
    for block in chunks:
        writer.write(block)
    writer.finish()


def _read_chunk(read_file, prefix, index, part):
    content = read_file(_name(prefix, index))
    if len(content) != part["size"] or hashlib.sha256(content).hexdigest() != part["sha256"]:
        raise ValueError("Grading chunk integrity mismatch")
    return content


def _decode_chunk(read_file, prefix, index, part):
    content = _read_chunk(read_file, prefix, index, part)
    decoder = zlib.decompressobj()
    raw = decoder.decompress(content, CHUNK_BYTES + 1)
    if len(raw) != part["raw_size"] or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("Invalid compressed grading chunk")
    return raw


def read_stream(read_file, prefix):
    for index, part in enumerate(_manifest(read_file(_name(prefix)))):
        yield _decode_chunk(read_file, prefix, index, part)


class ChunkReader(io.RawIOBase):
    """Seek within validated chunks, retaining only the currently read chunk.

    Trusted input serializers need seek/readinto; candidate output comparison
    continues to use the data-only sequential read_stream/read_values path.
    """
    def __init__(self, read_file, prefix, *, start=0):
        self.read_file, self.prefix = read_file, prefix
        self.parts = _manifest(read_file(_name(prefix)))
        self.offsets = [0]
        for part in self.parts:
            self.offsets.append(self.offsets[-1] + part["raw_size"])
        if type(start) is not int or not 0 <= start <= self.offsets[-1]:
            raise ValueError("Invalid grading stream start")
        self.start, self.position = start, 0
        self.size = self.offsets[-1] - start
        self.cached_index, self.cached = None, b""

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        self._checkClosed()
        if type(offset) is not int:
            raise TypeError("Grading stream seek requires an integer")
        if whence not in (io.SEEK_SET, io.SEEK_CUR, io.SEEK_END):
            raise ValueError("Invalid seek mode")
        position = offset + (0 if whence == io.SEEK_SET else self.position if whence == io.SEEK_CUR else self.size)
        if not 0 <= position <= self.size:
            raise ValueError("Grading stream seek out of bounds")
        self.position = position
        return position

    def read(self, size=-1):
        self._checkClosed()
        size = self.size - self.position if size < 0 else min(size, self.size - self.position)
        if size > MAX_VALUE_BYTES:
            raise ValueError("Grading stream read limit")
        result = bytearray(size)
        self.readinto(result)
        return bytes(result)

    def readinto(self, buffer):
        self._checkClosed()
        view = memoryview(buffer).cast("B")
        if len(view) > MAX_VALUE_BYTES:
            raise ValueError("Grading stream read limit")
        count = min(len(view), self.size - self.position)
        copied = 0
        while copied < count:
            absolute = self.start + self.position
            index = bisect.bisect_right(self.offsets, absolute) - 1
            if index != self.cached_index:
                self.cached = _decode_chunk(self.read_file, self.prefix, index, self.parts[index])
                self.cached_index = index
            begin = absolute - self.offsets[index]
            length = min(count - copied, len(self.cached) - begin)
            view[copied:copied + length] = self.cached[begin:begin + length]
            copied += length
            self.position += length
        return count


class StreamFiles(Mapping):
    """Validated file names with lazy chunk reads, never a complete bytes dict."""
    def __init__(self, read_file, prefix):
        self.read_file, self.prefix = read_file, prefix
        self.manifest = read_file(_name(prefix))
        self.parts = _manifest(self.manifest)
        self.indices = {_name(prefix, i): i for i in range(len(self.parts))}

    def __iter__(self):
        yield _name(self.prefix)
        yield from self.indices

    def __len__(self):
        return 1 + len(self.parts)

    def __getitem__(self, name):
        if name == _name(self.prefix):
            return self.manifest
        index = self.indices[name]
        return _read_chunk(self.read_file, self.prefix, index, self.parts[index])


def spool_stream(read_file, directory, prefix):
    """Copy validated chunks to the protected Scorer's scoped temporary files.

    No second backend workspace or persistent artifact is opened. The caller's
    TemporaryDirectory owns cleanup; on Worker this remains private tmpfs under
    the attempt's aggregate memory quota, not an exemption from that quota.
    """
    directory = Path(directory)
    files = StreamFiles(read_file, prefix)
    for name, content in files.items():
        (directory / name).write_bytes(content)
    return StreamFiles(lambda name: (directory / name).read_bytes(), prefix)


def rename_stream(files, source, target):
    _name(source)
    return StreamFiles(lambda name: files[source + name[len(target):]], target)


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
            if depth > MAX_NESTING:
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
