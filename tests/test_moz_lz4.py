import struct
import unittest

from firefox_extension_backup import moz_lz4


class MozLZ4Tests(unittest.TestCase):
    def test_round_trip_literal_lengths(self):
        for length in (0, 1, 14, 15, 270, 6000):
            value = {'value': 'x' * length}
            self.assertEqual(moz_lz4.decode_json(moz_lz4.encode_json(value)), value)

    def test_compressed_overlap_match(self):
        compressed = moz_lz4.MAGIC + struct.pack('<I', 12) + b'\x35abc\x03\x00'
        self.assertEqual(moz_lz4.decompress(compressed), b'abcabcabcabc')

    def test_rejects_corrupt_or_truncated_data(self):
        for encoded in (b'', b'invalid!', moz_lz4.MAGIC + struct.pack('<I', 5) + b'\x10a\x00\x00',
                        moz_lz4.MAGIC + struct.pack('<I', 2) + b'\x30a'):
            with self.assertRaises(ValueError):
                moz_lz4.decompress(encoded)


if __name__ == '__main__':
    unittest.main()
