import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from psstorage.export import export_image


class ExportTests(unittest.TestCase):
    def test_export_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'encrypted'
            output = Path(tmp) / 'decrypted'
            source.write_bytes(b'x' * 1024)
            with patch('psstorage.export.derive', return_value=b'key'), \
                 patch('psstorage.export.inspect', return_value={'size_bytes': 1024}), \
                 patch('psstorage.export.read_aligned', return_value=b'y' * 1024):
                self.assertEqual(export_image(source, output, master=b'key')['size_bytes'], 1024)
                self.assertEqual(output.read_bytes(), b'y' * 1024)
                self.assertEqual(source.read_bytes(), b'x' * 1024)
                with self.assertRaises(FileExistsError):
                    export_image(source, output, master=b'key')

    def test_validation_before_output_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'encrypted'
            output = Path(tmp) / 'decrypted'
            source.write_bytes(b'x' * 512)
            with patch('psstorage.export.derive', side_effect=ValueError('wrong key')):
                with self.assertRaises(ValueError):
                    export_image(source, output, master=b'key')
            self.assertFalse(output.exists())
