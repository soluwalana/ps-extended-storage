"""Line-oriented transfer diagnostics. Never write to stdout."""
import sys
import time


def amount(n):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if n < 1024 or unit == 'TiB':
            return f'{n:.2f} {unit}'
        n /= 1024


def duration(seconds):
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}'


class Progress:
    def __init__(self, *, verbose=False, stream=None, interval=2.0):
        self.verbose = verbose
        self.stream = sys.stderr if stream is None else stream
        self.interval = interval
        self.started = time.monotonic()
        self.last = self.started
        self.phase_total = self.phase_done = 0
        self.file_total = self.file_done = 0
        self.file_started = self.started
        self.phase_name = ''
        self.file_name = ''
        self.action = ''

    def log(self, message):
        print(f'[{duration(time.monotonic()-self.started)}] {message}',
              file=self.stream, flush=True)

    def phase(self, name, total):
        self.phase_name = name
        self.phase_total = total
        self.phase_done = 0
        self.phase_started = self.last = time.monotonic()
        self.log(f'{name}: {amount(total)} of I/O work')

    def start_file(self, action, path, size):
        self.action = action
        self.file_name = str(path)
        self.file_total = size
        self.file_done = 0
        self.file_started = time.monotonic()
        if self.verbose or size >= 64 * 1024**2:
            self.log(f'{action} {self.file_name} ({amount(size)})')

    def advance(self, size):
        self.file_done += size
        self.phase_done += size
        now = time.monotonic()
        if now - self.last >= self.interval:
            self.report(now)

    def report(self, now):
        rate = self.file_done / max(now-self.file_started, 0.001)
        phase_rate = self.phase_done / max(now-self.phase_started, 0.001)
        file_pct = 100 * self.file_done / self.file_total if self.file_total else 100
        phase_pct = 100 * self.phase_done / self.phase_total if self.phase_total else 100
        eta = duration((self.phase_total-self.phase_done)/phase_rate) if phase_rate else '--:--:--'
        self.log(f'{self.action} {self.file_name}: '
                 f'{amount(self.file_done)}/{amount(self.file_total)} ({file_pct:.1f}%) '
                 f'{rate/1024**2:.1f} MiB/s | {self.phase_name}: '
                 f'{amount(self.phase_done)}/{amount(self.phase_total)} ({phase_pct:.1f}%) '
                 f'phase ETA {eta}')
        self.last = now

    def finish_file(self):
        if self.verbose or self.file_total >= 64 * 1024**2:
            self.report(time.monotonic())

    def finish_phase(self):
        self.log(f'{self.phase_name} complete: {amount(self.phase_done)} '
                 f'in {duration(time.monotonic()-self.phase_started)}')
