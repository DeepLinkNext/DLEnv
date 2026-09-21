"""Worker image entrypoint; optional engine is private to this Worker container."""
import yaml
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def engine_command(config, cgroup):
    docker = config['runtime'].get('docker')
    if not docker:
        return None
    if docker['socket'] != '/run/uenv/docker.sock':
        raise ValueError('Worker image requires its private /run/uenv/docker.sock')
    return ['dockerd', '--host=unix:///run/uenv/docker.sock', '--data-root=/var/lib/uenv/docker',
            '--exec-root=/run/uenv/docker', '--pidfile=/run/uenv/docker.pid',
            '--exec-opt=native.cgroupdriver=cgroupfs', '--cgroup-parent='+str(cgroup/'tasks')]


def main():
    args = sys.argv[1:]
    if len(args) != 4 or args[0] != '--config' or args[2] != '--delegate-cgroup':
        raise ValueError('Expected managed Worker --config PATH --delegate-cgroup RESOURCES')
    config = yaml.safe_load(Path(args[1]).read_text())
    relative = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))
    if '..' in Path(relative).parts:
        raise ValueError('Invalid delegated cgroup')
    cgroup = Path('/sys/fs/cgroup') / relative.lstrip('/')
    command = engine_command(config, cgroup)
    worker_command = ['/opt/uenv/platform/bin/uenv-worker', *args]
    if command is None:
        os.execv(worker_command[0], worker_command)
    Path('/run/uenv').mkdir(exist_ok=True)
    engine = subprocess.Popen(command)
    worker = None
    def stop(*_):
        if worker is not None and worker.poll() is None:
            worker.send_signal(signal.SIGTERM)
        else:
            raise InterruptedError('Worker startup interrupted')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        deadline = time.monotonic()+60
        while True:
            if engine.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('Private Docker engine did not become ready')
            check = subprocess.run(['docker', '--host=unix:///run/uenv/docker.sock', 'info'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if check.returncode == 0:
                break
            time.sleep(.2)
        worker = subprocess.Popen(worker_command)
        while worker.poll() is None:
            if engine.poll() is not None:
                worker.terminate()
                raise RuntimeError('Private Docker engine exited')
            time.sleep(.2)
        return worker.returncode
    finally:
        # Keep the engine alive until Worker drain and result delivery finish.
        if worker is not None and worker.poll() is None:
            worker.terminate()
            worker.wait()
        if engine.poll() is None:
            engine.terminate()
            try:
                engine.wait(timeout=30)
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait()


if __name__ == '__main__':
    sys.exit(main())
