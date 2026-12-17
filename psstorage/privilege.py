"""Privilege boundary for the command-line entrypoint (not library calls)."""
import os
import shutil
import sys

PRIVILEGED = frozenset(('mount','open','unlock','close','lock','status',
                        'umount','unmount','list','backup','restore',
                        'bgft-cleanup','template','deploy-image'))
DRIVER_ENV = 'PSSTORAGE_FUSE_BIN'


def find_driver():
    """Use the caller's PATH, resolving an executable before sudo resets it."""
    found = shutil.which('fuse-ufs') or shutil.which('fuse-ufs-bin')
    return os.path.abspath(found) if found else None


def fallback_driver():
    path = os.environ.get(DRIVER_ENV)
    if path and os.path.isabs(path):
        found = shutil.which(path)
        if found:
            return found
    return find_driver()


def sudo_command(argv):
    """Prepare an exec without putting secrets on the command line."""
    args = list(argv)
    # Resolve explicitly named executables using the original user's PATH,
    # including --fuse-bin=foo and relative paths. Do not alter arguments
    # after the positional-only separator.
    for i, arg in enumerate(args):
        if arg == '--':
            break
        if arg == '--fuse-bin' and i+1 < len(args):
            found = shutil.which(args[i+1])
            if found:
                args[i+1] = os.path.abspath(found)
        elif arg.startswith('--fuse-bin='):
            found = shutil.which(arg.partition('=')[2])
            if found:
                args[i] = '--fuse-bin='+os.path.abspath(found)
    sudo = shutil.which('sudo')
    if not sudo:
        raise RuntimeError('this command needs root privileges; install sudo or run as root')
    env = os.environ.copy()
    preserve = []
    if env.get('PS_DRIVE_KEY'):
        preserve.append('PS_DRIVE_KEY')
    driver = find_driver()
    if driver:
        env[DRIVER_ENV] = driver
        preserve.append(DRIVER_ENV)
    else:
        env.pop(DRIVER_ENV, None)
    command = [os.path.abspath(sudo)]
    if preserve:
        command.append('--preserve-env='+','.join(preserve))
    # Do NOT resolve the interpreter symlink: a venv's bin/python must
    # stay in the venv for its installed psstorage package/dependencies.
    command.extend(['--',os.path.abspath(sys.executable),'-m','psstorage.cli',*args])
    return command,env


def elevate_if_needed(argv):
    if (not argv or argv[0] not in PRIVILEGED or os.geteuid()==0
            or any(a in ('-h','--help') for a in argv)):
        return
    command,env = sudo_command(argv)
    # Preserve the terminal and exit status. sudo handles authentication.
    # No -E, no key in argv, no wholesale PATH/PYTHONPATH preservation.
    os.execve(command[0],command,env)
