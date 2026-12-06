import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from psstorage.block import RawReader
from psstorage import volume_template as vt


class SparseTemplateTests(unittest.TestCase):
    def test_sparse_dense_equivalence_and_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            sparse = Path(tmp) / 'sparse'
            dense = Path(tmp) / 'dense'
            clone = Path(tmp) / 'clone'
            size = 3 * vt.CHUNK + 37
            with sparse.open('wb') as f:
                f.seek(vt.CHUNK + 7)
                f.write(b'abc')
                f.seek(size - 1)
                f.write(b'Z')
            dense.write_bytes(sparse.read_bytes())
            with RawReader(sparse) as r:
                sparse_hash = vt.sparse_content(r)
                self.assertEqual(vt.copy_checked(r, clone, sparse_hash), sparse_hash)
                with patch('psstorage.volume_template.os.lseek',
                           side_effect=OSError(errno.EINVAL, 'unsupported')):
                    self.assertEqual(vt.sparse_content(r), sparse_hash)
            with RawReader(dense) as r:
                self.assertEqual(vt.sparse_content(r), sparse_hash)
            self.assertEqual(clone.read_bytes(), dense.read_bytes())
            self.assertEqual(sparse_hash['nonzero_chunks'], 2)

    def test_existing_destination_and_digest_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = (Path(tmp) / name for name in ('src', 'dst'))
            src.write_bytes(b'hello')
            dst.write_bytes(b'keep')
            with RawReader(src) as r:
                with self.assertRaises(FileExistsError):
                    vt.copy_checked(r, dst)
                self.assertEqual(dst.read_bytes(), b'keep')
                dst.unlink()
                with self.assertRaisesRegex(ValueError, 'content mismatch'):
                    vt.copy_checked(r, dst, {'sha256': 'wrong'})
                self.assertFalse(dst.exists())

    def test_capture_verify_instantiate_and_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'native.img'
            src.write_bytes(b'opaque native bytes')
            template = root / 'template'
            clone = root / 'clone.img'
            desc = {'geometry': {}, 'fs_id': [1, 1], 'header_sha256': 'test'}
            with patch.object(vt, 'offline'), patch.object(vt, 'describe', return_value=desc):
                self.assertEqual(vt.capture(src, template, b'key')['status'], 'captured')
                self.assertEqual(vt.verify(template, b'key')['status'], 'verified')
                self.assertEqual(vt.instantiate(template, clone, b'key')['status'], 'instantiated')
                self.assertEqual(clone.read_bytes(), src.read_bytes())
                image = template / 'volume.img'
                image.chmod(0o600)
                image.write_bytes(b'altered native bytes')
                with self.assertRaisesRegex(ValueError, 'content mismatch'):
                    vt.verify(template, b'key')
                with self.assertRaisesRegex(ValueError, 'content mismatch'):
                    vt.instantiate(template, root / 'bad.img', b'key')
                self.assertFalse((root / 'bad.img').exists())

    def test_fails_empty_gate_before_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'native.img'
            src.write_bytes(b'data')
            with patch.object(vt, 'offline'), patch.object(
                    vt, 'describe', side_effect=ValueError('not empty')):
                with self.assertRaisesRegex(ValueError, 'not empty'):
                    vt.capture(src, root / 'template', b'key')
            self.assertFalse((root / 'template').exists())

    def test_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            src.write_bytes(b'bytes')
            alias = Path(tmp) / 'alias'
            alias.symlink_to(src)
            with self.assertRaises(ValueError):
                vt.regular_image(alias)


if __name__ == '__main__':
    unittest.main()
