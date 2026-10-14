"""Closed-data checkpoint bytes; old JSON documents retain their logical schema."""

from __future__ import annotations

import hashlib
import shutil
import struct
import tempfile
import threading
from typing import Any

import msgpack

_MAGIC = b"OHLRYNCP\x01"
_BIG_INTEGER = 1
_FILE_MAGIC = b"OHLRYNCP\x02"
_CHUNK_SIZE = 1024 * 1024


def _extra(value):
    if type(value) is int:
        return msgpack.ExtType(_BIG_INTEGER, str(value).encode("ascii"))
    raise TypeError(f"unsupported checkpoint value: {type(value).__name__}")


def _restore_extra(code, value):
    if code != _BIG_INTEGER:
        raise ValueError("checkpoint_extension")
    return int(value.decode("ascii"))


def pack_document(document) -> memoryview:
    # The exported view owns the packer. Returning bytes would copy its entire
    # buffer while the original is still alive. No caller can mutate the view.
    packer = msgpack.Packer(
        autoreset=False, use_bin_type=True, default=_extra, unicode_errors="surrogatepass"
    )
    packer.pack(document)
    return packer.getbuffer().toreadonly()


def unpack_document(payload) -> dict[str, Any]:
    value = msgpack.unpackb(
        payload, raw=False, ext_hook=_restore_extra, unicode_errors="surrogatepass"
    )
    if not isinstance(value, dict):
        raise ValueError("checkpoint_not_object")
    return value


def write_document(stream, payload: memoryview, generation: str) -> None:
    metadata = msgpack.packb({"generation_id": generation}, use_bin_type=True)
    prefix = _MAGIC + struct.pack(">I", len(metadata)) + metadata
    digest = hashlib.sha256(prefix)
    digest.update(payload)
    stream.write(prefix)
    stream.write(digest.digest())
    stream.write(payload)


def read_document(contents: bytes) -> tuple[memoryview, str]:
    if not contents.startswith(_MAGIC) or len(contents) < len(_MAGIC) + 4:
        raise ValueError("checkpoint_binary_header")
    size = struct.unpack_from(">I", contents, len(_MAGIC))[0]
    boundary = len(_MAGIC) + 4 + size
    if boundary + 32 >= len(contents):
        raise ValueError("checkpoint_binary_truncated")
    metadata = msgpack.unpackb(contents[len(_MAGIC) + 4 : boundary], raw=False)
    if not isinstance(metadata, dict) or type(metadata.get("generation_id")) is not str:
        raise ValueError("checkpoint_binary_metadata")
    payload = memoryview(contents)[boundary + 32 :]
    digest = hashlib.sha256(memoryview(contents)[:boundary])
    digest.update(payload)
    if digest.digest() != contents[boundary : boundary + 32]:
        raise ValueError("checkpoint_binary_corrupt")
    return payload, metadata["generation_id"]


class SnapshotWriter:
    """Buffer small MessagePack pieces while hashing the bytes written to disk."""

    def __init__(self, stream, digest):
        self.stream = stream
        self.digest = digest
        self.packer = msgpack.Packer(
            autoreset=False, use_bin_type=True, default=_extra, unicode_errors="surrogatepass"
        )

    def flush(self):
        with self.packer.getbuffer() as chunk:
            self.digest.update(chunk)
            self.stream.write(chunk)
        self.packer.reset()

    def _flush_if_full(self):
        if len(self.packer.getbuffer()) >= _CHUNK_SIZE:
            self.flush()

    def pack(self, value):
        self.packer.pack(value)
        self._flush_if_full()

    def map_header(self, size):
        self.packer.pack_map_header(size)
        self._flush_if_full()

    def array_header(self, size):
        self.packer.pack_array_header(size)
        self._flush_if_full()


class FileSnapshot:
    """Immutable, privately owned temporary file; copies share its lifetime."""

    def __init__(self, stream, offset, generation):
        self._stream = stream
        self._offset = offset
        self.generation = generation
        self._lock = threading.Lock()

    @classmethod
    def capture(cls, generation, write_payload):
        metadata = msgpack.packb({"generation_id": generation}, use_bin_type=True)
        prefix = _FILE_MAGIC + struct.pack(">I", len(metadata)) + metadata
        stream = tempfile.TemporaryFile(mode="w+b")
        try:
            stream.write(prefix)
            stream.write(bytes(32))
            writer = SnapshotWriter(stream, hashlib.sha256(prefix))
            write_payload(writer)
            writer.flush()
            stream.seek(len(prefix))
            stream.write(writer.digest.digest())
            stream.flush()
            return cls(stream, len(prefix) + 32, generation)
        except BaseException:
            stream.close()
            raise

    @classmethod
    def read(cls, source):
        # Copy into a private file while validating, so later replacement or
        # mutation of the published path cannot alter an accepted snapshot.
        prefix = source.read(len(_FILE_MAGIC) + 4)
        if len(prefix) != len(_FILE_MAGIC) + 4 or not prefix.startswith(_FILE_MAGIC):
            raise ValueError("checkpoint_binary_header")
        size = struct.unpack_from(">I", prefix, len(_FILE_MAGIC))[0]
        if size > 65536:
            raise ValueError("checkpoint_binary_metadata")
        metadata = source.read(size)
        if len(metadata) != size:
            raise ValueError("checkpoint_binary_truncated")
        document = msgpack.unpackb(metadata, raw=False)
        if not isinstance(document, dict) or type(document.get("generation_id")) is not str:
            raise ValueError("checkpoint_binary_metadata")
        prefix += metadata
        expected = source.read(32)
        digest = hashlib.sha256(prefix)
        stream = tempfile.TemporaryFile(mode="w+b")
        try:
            stream.write(prefix)
            stream.write(expected)
            size = 0
            while chunk := source.read(_CHUNK_SIZE):
                digest.update(chunk)
                stream.write(chunk)
                size += len(chunk)
            if len(expected) != 32 or not size or digest.digest() != expected:
                raise ValueError("checkpoint_binary_corrupt")
            stream.flush()
            return cls(stream, len(prefix) + 32, document["generation_id"])
        except BaseException:
            stream.close()
            raise

    def document(self):
        with self._lock:
            self._stream.seek(0, 2)
            size = self._stream.tell() - self._offset
            self._stream.seek(self._offset)
            unpacker = msgpack.Unpacker(
                self._stream,
                raw=False,
                ext_hook=_restore_extra,
                unicode_errors="surrogatepass",
                read_size=65536,
                max_buffer_size=0,
            )
            value = unpacker.unpack()
            if unpacker.tell() != size:
                raise ValueError("checkpoint_binary_extra_data")
        if not isinstance(value, dict) or value.get("generation_id") != self.generation:
            raise ValueError("checkpoint_binary_generation")
        return value

    def write(self, destination):
        with self._lock:
            self._stream.seek(0)
            shutil.copyfileobj(self._stream, destination, length=_CHUNK_SIZE)
