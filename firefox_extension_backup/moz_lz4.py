"""Read and write Firefox's mozLz40 JSON format without dependencies."""

import json
import struct

MAGIC = b'mozLz40\0'
MAX_SIZE = 256 * 1024 * 1024


def decompress(data):
    if len(data) < 12 or data[:8] != MAGIC:
        raise ValueError('invalid mozLz40 header')
    expected = struct.unpack_from('<I', data, 8)[0]
    if expected > MAX_SIZE:
        raise ValueError('mozLz40 data is too large')
    pos = 12
    output = bytearray()

    def extended_length(initial):
        nonlocal pos
        length = initial
        if initial == 15:
            while True:
                if pos >= len(data):
                    raise ValueError('truncated LZ4 length')
                byte = data[pos]
                pos += 1
                length += byte
                if length > expected:
                    raise ValueError('LZ4 length exceeds declared size')
                if byte != 255:
                    break
        return length

    while pos < len(data):
        token = data[pos]
        pos += 1
        literal_length = extended_length(token >> 4)
        end = pos + literal_length
        if end > len(data) or len(output) + literal_length > expected:
            raise ValueError('invalid LZ4 literal length')
        output.extend(data[pos:end])
        pos = end
        if pos == len(data):
            break
        if pos + 2 > len(data):
            raise ValueError('truncated LZ4 offset')
        offset = data[pos] | (data[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(output):
            raise ValueError('invalid LZ4 offset')
        length = extended_length(token & 15) + 4
        if len(output) + length > expected:
            raise ValueError('LZ4 match exceeds declared size')
        while length:
            part = output[-offset:][:length]
            output.extend(part)
            length -= len(part)
    if len(output) != expected:
        raise ValueError('mozLz40 uncompressed length does not match')
    return bytes(output)


def encode_json(value):
    raw = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_SIZE:
        raise ValueError('mozLz40 data is too large')
    # A single literal-only LZ4 sequence is valid and avoids dependencies.
    length = len(raw)
    block = bytearray([min(length, 15) << 4])
    if length >= 15:
        extra = length - 15
        while extra >= 255:
            block.append(255)
            extra -= 255
        block.append(extra)
    block.extend(raw)
    return MAGIC + struct.pack('<I', length) + block


def decode_json(data):
    return json.loads(decompress(data))
