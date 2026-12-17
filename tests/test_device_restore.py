import unittest
from psstorage import device_restore
from psstorage.block import RawReader
from psstorage.device_restore import decide, compatible, check_bounds, confirm_replacement
from unittest.mock import patch
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import nullcontext
import argparse
import base64
import errno
import hashlib
import os
import struct

def volume(header='a',size=1000,ncg=1):
    return dict(header_sha256=header,fs_id=[1,1],geometry=dict(
        type='ufs2',byte_order='little',bsize=65536,fsize=8192,frag=8,
        ipg=26624,fpg=425984,iblkno=32,sblkno=16,cblkno=24,dblkno=864,
        ncg=ncg,size_bytes=size))

class DeviceRestoreTests(unittest.TestCase):
    def test_deploy_image_cli_requires_force_or_dry_run(self):
        from psstorage.cli import management
        argv=['deploy-image','--source','/image','--output','/dev/test']
        with patch('sys.stderr',StringIO()) as err:
            with self.assertRaises(SystemExit) as exc:
                management(argv)
            self.assertEqual(exc.exception.code,1)
            self.assertIn('--force is required',err.getvalue())

    def test_deploy_image_reuses_image_and_guarded_deployer(self):
        from psstorage.cli import management
        with TemporaryDirectory() as tmp:
            image=Path(tmp)/'restore.img'
            image.write_bytes(bytes(2048))
            target='/dev/disk/by-id/test'
            binding=('/dev/sdc',123,2048,'1','hash')
            argv=['deploy-image','--source',str(image),'--output',target]
            with patch.object(device_restore.manager,'check_state_dir'), \
                    patch.object(device_restore.vt,'offline') as offline, \
                    patch.object(device_restore,'target_snapshot',return_value=binding), \
                    patch.object(device_restore.manager,'file_lock',return_value=nullcontext()) as lock, \
                    patch.object(device_restore,'check_offline') as check, \
                    patch.object(device_restore,'deploy',return_value='verified') as deploy, \
                    patch('sys.stdout',StringIO()) as out:
                management(argv+['--dry-run'])
                self.assertIn('"status": "dry-run"',out.getvalue())
                deploy.assert_not_called()
                management(argv+['--force','--yes','--sparse-after-trim'])
                deploy.assert_called_once_with(image,target,binding,assume_yes=True,sparse_after_trim=True,
                                               verify_data_only=False)
                offline.assert_called_with(image)
                lock.assert_called_with(device_restore.manager.STATE/'.device-restore-123.lock')
                check.assert_called_with('/dev/sdc')
                self.assertIn('"image_sha256": "verified"',out.getvalue())
                management(argv+['--force','--sparse-after-trim','--verify-data-only'])
                self.assertTrue(deploy.call_args.kwargs['verify_data_only'])
                self.assertIn('"written_data_sha256": "verified"',out.getvalue())
                image.write_bytes(bytes(1024))
                with patch('sys.stderr',StringIO()) as err:
                    with self.assertRaises(SystemExit):
                        management(argv+['--force'])
                    self.assertIn('staged image capacity differs from target',err.getvalue())
                self.assertEqual(deploy.call_count,2)
            self.assertTrue(image.exists())

    def test_sparse_extent_walk_avoids_source_holes(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            chunk=1024**2
            size=8*chunk
            with src.open('wb') as f:
                f.truncate(size)
                f.seek(2*chunk)
                f.write(b'A'*4096)
                f.seek(6*chunk+4096)
                f.write(b'B'*4096)
            with dst.open('wb') as f:
                f.truncate(size)
            expected=src.read_bytes()
            with RawReader(src) as reader, dst.open('r+b') as target:
                # Some filesystems legally report the entire file as data.
                if list(device_restore.sparse_chunk_offsets(reader,chunk))!=[2*chunk,6*chunk]:
                    self.skipTest('host filesystem does not expose these sparse extents')
                with patch.object(reader,'read_at',wraps=reader.read_at) as reads, \
                        patch.object(device_restore,'read_device_exact',wraps=device_restore.read_device_exact) as verify, \
                        patch('sys.stderr',StringIO()):
                    digest=device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True)
                    self.assertEqual([c.args[0] for c in reads.call_args_list],[2*chunk,6*chunk])
                    self.assertEqual(digest,hashlib.sha256(expected).hexdigest())
                    reads.reset_mock()
                    verify.reset_mock()
                    os.pwrite(target.fileno(),b'STALE',0)
                    digest=device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True,
                                                          verify_data_only=True)
                    self.assertEqual([c.args[0] for c in reads.call_args_list],[2*chunk,6*chunk])
                    self.assertEqual([c.args[2] for c in verify.call_args_list],[2*chunk,6*chunk])
                    self.assertEqual(os.pread(target.fileno(),5,0),b'STALE')
                    self.assertNotEqual(digest,hashlib.sha256(expected).hexdigest())

    def test_sparse_extent_walk_falls_back_when_unsupported(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            src.write_bytes(bytes(2500))
            with RawReader(src) as reader, patch.object(os,'lseek',side_effect=OSError(errno.EINVAL,'unsupported')):
                self.assertEqual(list(device_restore.sparse_chunk_offsets(reader,1024)),[0,1024,2048])

    def test_data_only_rejects_corrupt_written_chunk(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            src.write_bytes(b'A'*1024+bytes(1024))
            dst.write_bytes(bytes(2048))
            with RawReader(src) as reader, dst.open('r+b') as target, \
                    patch.object(device_restore,'SPARSE_CHUNK',1024), \
                    patch.object(device_restore,'write_exact',side_effect=lambda fd,data,off: os.pwrite(fd,b'X'*len(data),off)), \
                    patch('sys.stderr',StringIO()):
                with self.assertRaisesRegex(ValueError,'written data digest mismatch at byte offset 0'):
                    device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True,verify_data_only=True)

    def test_short_verification_read_identifies_offset_and_lengths(self):
        with patch.object(device_restore,'CHUNK',1024), \
                patch.object(device_restore.os,'pread',side_effect=[bytes(1024),bytes(512)]), \
                patch('sys.stderr',StringIO()):
            with self.assertRaisesRegex(ValueError,
                    r'Verify device at byte offset 1,024 \(0x400\), requested 1,024 bytes, received 512 bytes'):
                device_restore.device_digest(123,2048)

    def test_short_sparse_fallback_read_identifies_phase(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            src.write_bytes(bytes(1024)+b'A'*1024)
            dst.write_bytes(b'X'*2048)
            real_pread=os.pread
            with RawReader(src) as reader, dst.open('r+b') as target:
                def short_read(fd,length,offset):
                    if fd==target.fileno() and length==1024 and offset==0:
                        return b''
                    return real_pread(fd,length,offset)
                with patch.object(device_restore,'SPARSE_CHUNK',1024), \
                        patch.object(device_restore,'CHUNK',2048), \
                        patch.object(device_restore.os,'pread',side_effect=short_read), \
                        patch('sys.stderr',StringIO()):
                    with self.assertRaisesRegex(ValueError,
                            r'Sparse fallback read at byte offset 0 \(0x0\), requested 1,024 bytes, received 0 bytes'):
                        device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True)

    def test_sparse_deployment_skips_zero_chunks_and_tail(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            # Real sparse holes and an explicitly written zero block.
            with src.open('wb') as f:
                f.truncate(4*1024+512)
                f.seek(1024)
                f.write(b'A'*1024)
                f.write(bytes(1024))
                f.write(b'B'*1024)
            with dst.open('wb') as f:
                f.truncate(src.stat().st_size)
            expected=src.read_bytes()
            with RawReader(src) as reader, dst.open('r+b') as target, \
                    patch.object(device_restore,'SPARSE_CHUNK',1024), \
                    patch.object(device_restore,'CHUNK',2048), \
                    patch.object(device_restore,'write_exact',wraps=device_restore.write_exact) as writes, \
                    patch.object(device_restore,'device_digest',wraps=device_restore.device_digest) as verify, \
                    patch('sys.stderr',StringIO()) as err:
                digest=device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True)
                self.assertEqual([c.args[2] for c in writes.call_args_list],[1024,3072])
                self.assertEqual(verify.call_count,1)
                self.assertIn('skipped 2,560 zero bytes',err.getvalue())
            self.assertEqual(dst.read_bytes(),expected)
            self.assertEqual(digest,hashlib.sha256(expected).hexdigest())

    def test_sparse_deployment_repairs_dirty_zero_regions(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            expected=bytes(1024)+b'A'*1024+bytes(1024)+bytes(512)
            src.write_bytes(expected)
            dst.write_bytes(b'X'*1024+bytes(2048)+b'Y'*512)
            with RawReader(src) as reader, dst.open('r+b') as target, \
                    patch.object(device_restore,'SPARSE_CHUNK',1024), \
                    patch.object(device_restore,'CHUNK',2048), \
                    patch.object(device_restore,'write_exact',wraps=device_restore.write_exact) as writes, \
                    patch.object(device_restore,'device_digest',wraps=device_restore.device_digest) as verify, \
                    patch('sys.stderr',StringIO()) as err:
                digest=device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True)
                self.assertEqual([c.args[2] for c in writes.call_args_list],[1024,0,3072])
                self.assertEqual(verify.call_count,2)
                self.assertIn('Sparse fallback: wrote 1,536',err.getvalue())
            self.assertEqual(dst.read_bytes(),expected)
            self.assertEqual(digest,hashlib.sha256(expected).hexdigest())

    def test_dense_deployment_still_writes_zeros(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            expected=bytes(1024)+b'A'*1024+bytes(512)
            src.write_bytes(expected)
            dst.write_bytes(b'X'*len(expected))
            with RawReader(src) as reader, dst.open('r+b') as target, \
                    patch.object(device_restore,'CHUNK',1024), \
                    patch.object(device_restore,'write_exact',wraps=device_restore.write_exact) as writes, \
                    patch('sys.stderr',StringIO()):
                digest=device_restore.deploy_contents(reader,target.fileno())
                self.assertEqual([c.args[2] for c in writes.call_args_list],[0,1024,2048])
            self.assertEqual(dst.read_bytes(),expected)
            self.assertEqual(digest,hashlib.sha256(expected).hexdigest())

    def test_sparse_deployment_does_not_accept_corrupt_nonzero_data(self):
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.img'
            dst=Path(tmp)/'target.img'
            src.write_bytes(bytes(1024)+b'A'*1024)
            dst.write_bytes(bytes(2048))
            def corrupt_write(fd,data,offset):
                os.pwrite(fd,b'X'*len(data),offset)
            with RawReader(src) as reader, dst.open('r+b') as target, \
                    patch.object(device_restore,'SPARSE_CHUNK',1024), \
                    patch.object(device_restore,'write_exact',side_effect=corrupt_write), \
                    patch('sys.stderr',StringIO()):
                with self.assertRaisesRegex(ValueError,'device readback digest mismatch'):
                    device_restore.deploy_contents(reader,target.fileno(),sparse_after_trim=True)

    def test_sparse_flag_requires_block_device_and_force(self):
        from psstorage.titles import command
        args=argparse.Namespace(command='restore',output='/nonexistent',source='/backup',
                                titles=['CUSA00473'],force=False,sparse_after_trim=True)
        with self.assertRaisesRegex(ValueError,'--sparse-after-trim requires a block-device output'):
            command(args)
        with patch('psstorage.titles.archives',return_value=[(Path('/backup/CUSA00473'),
                                                            {'title_id':'CUSA00473'})]):
            with self.assertRaisesRegex(ValueError,'--sparse-after-trim requires --force'):
                device_restore.restore_device(args)

    def test_sparse_flag_cli(self):
        from psstorage.cli import management
        with patch('psstorage.titles.command',return_value={}) as command, patch('sys.stdout',StringIO()):
            management(['restore','--source','/backup','--output','/dev/test',
                        '--force','--sparse-after-trim','CUSA00473'])
            self.assertTrue(command.call_args.args[0].sparse_after_trim)
            management(['restore','--source','/backup','--output','/dev/test',
                        '--force','CUSA00473'])
            self.assertFalse(command.call_args.args[0].sparse_after_trim)

    def test_replacement_confirmation(self):
        binding=('/dev/sdc',123,256641603584,'1','hash')
        for answer in ('yes\n','YES\n',' yes \n'):
            with patch('sys.stdin',StringIO(answer)) as stream, patch('sys.stderr',StringIO()) as err:
                with patch.object(stream,'isatty',return_value=True):
                    confirm_replacement('/dev/disk/by-id/test',binding)
                self.assertIn('/dev/sdc',err.getvalue())
                self.assertIn('256,641,603,584',err.getvalue())
                self.assertIn('/dev/disk/by-id/test',err.getvalue())
        for answer in ('','\n','no\n','y\n'):
            with patch('sys.stdin',StringIO(answer)) as stream, patch('sys.stderr',StringIO()):
                with patch.object(stream,'isatty',return_value=True):
                    with self.assertRaisesRegex(ValueError,'replacement cancelled'):
                        confirm_replacement('/dev/sdc',binding)

    def test_replacement_confirmation_noninteractive(self):
        binding=('/dev/sdc',123,256641603584,'1','hash')
        with patch('sys.stdin',StringIO('yes\n')) as stream, patch('sys.stderr',StringIO()):
            with self.assertRaisesRegex(ValueError,'interactive confirmation required'):
                confirm_replacement('/dev/sdc',binding)
            confirm_replacement('/dev/sdc',binding,assume_yes=True)
            self.assertEqual(stream.tell(),0)

    def test_same_lineage_in_place_even_with_force(self):
        self.assertEqual(decide(volume(),volume(),1000,False),'in-place')
        self.assertEqual(decide(volume(),volume(),1000,True),'in-place')
    def test_wrong_lineage_requires_force_and_rejects_growth(self):
        with self.assertRaisesRegex(ValueError,'use --force'):
            decide(volume('b'),volume(),1000,False)
        self.assertEqual(decide(volume('b'),volume(),1000,True),'replace')
        self.assertEqual(decide(None,volume(),1000,True),'replace')
        self.assertEqual(decide(None,volume(),500,True),'replace')
        with self.assertRaisesRegex(ValueError,'larger-capacity'):
            decide(None,volume(),1500,True)
    def test_ps5_portable(self):
        self.assertEqual(decide(volume('b'),None,1000,False),'in-place')
        with self.assertRaises(ValueError):
            decide(None,None,1000,True)
    def test_existing_resized_lineage(self):
        self.assertTrue(compatible(volume(size=500,ncg=2),volume()))
    def test_extent_and_inode_bounds(self):
        identity=base64.b64encode(struct.pack('<8I',1,1,26624,425984,8192,32,10,1)).decode()
        archive={'entries':[{'path':'pkg','native_identity':identity}]}
        plan={'packages':{'pkg':{'runs':[[80,2]],'tables':[[1,12,96]]}}}
        check_bounds(archive,plan,volume()['geometry'],104)
        with self.assertRaisesRegex(ValueError,'extent outside'):
            check_bounds(archive,plan,volume()['geometry'],103)
        with self.assertRaisesRegex(ValueError,'inode outside'):
            check_bounds(archive,plan,{**volume()['geometry'],'ncg':0},104)

if __name__=='__main__':
    unittest.main()
