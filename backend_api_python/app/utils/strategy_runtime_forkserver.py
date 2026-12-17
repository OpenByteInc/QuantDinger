"""Private Linux launcher for disposable, credential-free strategy processes.

Only file descriptors and a spawn acknowledgement cross the control socket.
The owner exchanges JSON directly with each sandbox over fresh pipes.
"""

from __future__ import annotations

import atexit
from contextlib import ExitStack
import gc
import os
import select
import signal
import socket
import subprocess
import sys
import threading


def _run_child(channel, descriptors, run_session):
    status = 1
    try:
        # Open our own handle so a fast exit and PID reuse cannot target another process.
        pid = os.getpid()
        pidfd = os.pidfd_open(pid)
        try:
            socket.send_fds(channel, [str(pid).encode("ascii")], [pidfd])
        finally:
            os.close(pidfd)
        channel.close()
        os.setsid()
        os.fchdir(descriptors[3])
        for target, source in enumerate(descriptors[:3]):
            os.dup2(source, target)
        os.closerange(3, os.sysconf("SC_OPEN_MAX"))
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        gc.enable()
        status = run_session()
    finally:
        # Never unwind into the launcher or run its shutdown hooks.
        os._exit(status)


def serve(control_fd, run_session):
    """Run only in a clean python -I process, never in an application worker."""
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    gc.collect()
    gc.freeze()
    gc.disable()
    with socket.socket(fileno=control_fd) as channel:
        while True:
            message, fds, flags, _ = socket.recv_fds(channel, 1, 4)
            if not message:
                return 0
            try:
                if message != b"S" or len(fds) != 4 or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                    return 1
                # Native libraries can start threads even when threading.active_count() == 1.
                if len(os.listdir("/proc/self/task")) != 1:
                    return 1
                pid = os.fork()
                if pid == 0:
                    _run_child(channel, fds, run_session)
            finally:
                for fd in fds:
                    os.close(fd)


class ForkedProcess:
    """Subset of Popen used by the JSON transport for a non-child process."""

    def __init__(self, pid, pidfd, streams):
        self.pid = pid
        self._pidfd = pidfd
        self.stdin, self.stdout, self.stderr = streams

    def poll(self):
        if self._pidfd is not None:
            events = select.poll()
            events.register(self._pidfd, select.POLLIN)
            if not events.poll(0):
                return None
            os.close(self._pidfd)
            self._pidfd = None
        # The fork server, not this process, is the child's parent.
        return "exited"

    def wait(self, timeout):
        if self._pidfd is not None:
            events = select.poll()
            events.register(self._pidfd, select.POLLIN)
            if not events.poll(int(timeout * 1000)):
                raise subprocess.TimeoutExpired("strategy sandbox", timeout)
        return self.poll()

    def kill(self):
        if self._pidfd is not None:
            try:
                signal.pidfd_send_signal(self._pidfd, signal.SIGKILL)
            except ProcessLookupError:
                pass


class _Launcher:
    def __init__(self):
        self.lock = threading.Lock()
        self.channel = None
        self.process = None

    def _start(self, worker, env):
        if not sys.platform.startswith("linux") or not hasattr(signal, "pidfd_send_signal") or not hasattr(os, "pidfd_open"):
            raise OSError("live strategy sandboxes require Linux with pidfd support")
        # A container policy can disable these syscalls even on newer kernels.
        probe = os.pidfd_open(os.getpid())
        try:
            signal.pidfd_send_signal(probe, 0)
        finally:
            os.close(probe)
        self.channel, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with peer:
            self.channel.settimeout(10)
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-B", str(worker), "--forkserver", str(peer.fileno())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, cwd="/", close_fds=True, pass_fds=(peer.fileno(),), start_new_session=True,
            )

    def _spawn(self, directory):
        with ExitStack() as pipes, ExitStack() as owner:
            streams = []
            fds = []
            for mode in ("wb", "rb", "rb"):
                read, write = os.pipe()
                local, remote = (write, read) if mode == "wb" else (read, write)
                pipes.callback(os.close, remote)
                streams.append(owner.enter_context(os.fdopen(local, mode)))
                fds.append(remote)
            cwd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            pipes.callback(os.close, cwd)
            socket.send_fds(self.channel, [b"S"], [*fds, cwd])
            response, handles, flags, _ = socket.recv_fds(self.channel, 32, 1)
            for handle in handles:
                owner.callback(os.close, handle)
            if len(handles) != 1 or not response.isdigit() or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                raise OSError("strategy launcher unavailable")
            os.set_inheritable(handles[0], False)
            child = ForkedProcess(int(response), handles[0], streams)
            owner.pop_all()
            return child

    def spawn(self, worker, directory, env):
        with self.lock:
            try:
                if self.process is None or self.process.poll() is not None:
                    self.close()
                    self._start(worker, env)
                return self._spawn(directory)
            except OSError:
                self.close()
                raise

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.process is not None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None

    def detach(self):
        # A prefork application worker must not share its owner's control socket.
        if self.channel is not None:
            self.channel.close()
        self.__init__()


launcher = _Launcher()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=launcher.detach)
atexit.register(launcher.close)
