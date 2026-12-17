import os
import unittest
from unittest.mock import patch
from psstorage import privilege


class PrivilegeTests(unittest.TestCase):
    def test_key_and_driver_forwarding_without_key_in_argv(self):
        bins={'sudo':'/usr/bin/sudo','fuse-ufs-bin':'/home/me/bin/fuse-ufs-bin'}
        with patch.dict(os.environ,{'PS_DRIVE_KEY':'test-secret','PATH':'/home/me/bin'},clear=True), \
                patch.object(privilege.shutil,'which',side_effect=bins.get), \
                patch.object(privilege.sys,'executable','/home/me/venv/bin/python'):
            cmd,env=privilege.sudo_command(['backup','--source','/mnt/ps5','--all'])
            self.assertEqual(cmd[:5],['/usr/bin/sudo',
                '--preserve-env=PS_DRIVE_KEY,PSSTORAGE_FUSE_BIN','--',
                '/home/me/venv/bin/python','-m'])
            self.assertEqual(cmd[5:],['psstorage.cli','backup','--source','/mnt/ps5','--all'])
            self.assertEqual(env['PS_DRIVE_KEY'],'test-secret')
            self.assertEqual(env['PSSTORAGE_FUSE_BIN'],'/home/me/bin/fuse-ufs-bin')
            self.assertNotIn('test-secret',' '.join(cmd))
            self.assertNotIn('PATH',cmd[1])

    def test_explicit_driver_resolution(self):
        bins={'sudo':'/usr/bin/sudo','my-driver':'/opt/my-driver'}
        with patch.dict(os.environ,{},clear=True), \
                patch.object(privilege.shutil,'which',side_effect=bins.get):
            for opt in (['--fuse-bin','my-driver'],['--fuse-bin=my-driver']):
                cmd,_=privilege.sudo_command(['mount','/image','/mnt/ps5',*opt])
                self.assertTrue(cmd[-1].endswith('/opt/my-driver'))
                self.assertNotIn('--preserve-env=', ' '.join(cmd))

    def test_root_help_and_nonprivileged_commands_do_not_escalate(self):
        with patch.object(privilege.os,'execve') as execute:
            with patch.object(privilege.os,'geteuid',return_value=0):
                privilege.elevate_if_needed(['backup'])
            with patch.object(privilege.os,'geteuid',return_value=1000):
                for args in (['backup','--help'],['verify'],['info'],['disk.img','probe']):
                    privilege.elevate_if_needed(args)
            execute.assert_not_called()

    def test_internal_exec(self):
        with patch.object(privilege.os,'geteuid',return_value=1000), \
                patch.object(privilege,'sudo_command',return_value=(['/usr/bin/sudo','--','python'],{})), \
                patch.object(privilege.os,'execve') as execute:
            privilege.elevate_if_needed(['backup'])
            execute.assert_called_once_with('/usr/bin/sudo',['/usr/bin/sudo','--','python'],{})

    def test_deploy_image_elevation(self):
        argv=['deploy-image','--source','/image','--output','/dev/test','--force']
        with patch.object(privilege.os,'geteuid',return_value=1000), \
                patch.object(privilege,'sudo_command',return_value=(['/usr/bin/sudo','--','python'],{})) as prepare, \
                patch.object(privilege.os,'execve') as execute:
            privilege.elevate_if_needed(argv)
            prepare.assert_called_once_with(argv)
            execute.assert_called_once()

if __name__=='__main__':
    unittest.main()
