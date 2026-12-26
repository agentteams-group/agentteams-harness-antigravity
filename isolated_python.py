"""Linux-only execution boundary. Do not import any staged module before lockdown."""
import ctypes as c
import errno
import os
from pathlib import Path
import resource
import runpy
import sys


def filesystem(output):
    # Linux Landlock ABI 3 adds mediation of truncate. Require all three ABIs.
    libc = c.CDLL(None, use_errno=True)
    create, add, restrict = 444, 445, 446  # Linux arm64 and amd64
    read, list_dir, write, truncate = 1 << 2, 1 << 3, 1 << 1, 1 << 14
    if libc.prctl(38, 1, 0, 0, 0) or libc.syscall(create, 0, 0, 1) < 3:
        raise RuntimeError("Landlock unavailable")
    handled = c.c_uint64((1 << 15) - 1)
    rules = libc.syscall(create, c.byref(handled), c.sizeof(handled), 0)
    if rules < 0:
        raise RuntimeError("ruleset unavailable")

    class PathRule(c.Structure):
        _pack_ = 1
        _fields_ = [("access", c.c_uint64), ("parent", c.c_int32)]

    def allow(path, rights):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            if libc.syscall(add, rules, 1, c.byref(PathRule(rights, fd)), 0):
                raise RuntimeError("path rule unavailable")
        finally:
            os.close(fd)

    try:
        for directory in (".", "/usr/local/lib", "/usr/lib", "/opt/venv/lib"):
            allow(directory, read | list_dir)
        if output:
            allow(output, write | truncate)
        if libc.syscall(restrict, rules, 0):
            raise RuntimeError("restriction unavailable")
    finally:
        os.close(rules)


def syscalls():
    # Default deny, including subprocesses, network, cross-process access,
    # new namespaces, syscalls with asynchronous side effects and exec.
    lib = c.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = c.c_void_p
    ctx = c.c_void_p(lib.seccomp_init(0x00050000 | errno.EPERM))
    if not ctx:
        raise RuntimeError("filter unavailable")
    allowed = """
        read write readv writev pread64 pwrite64 openat close lseek fstat
        newfstatat statx faccessat readlinkat getdents64 getcwd
        ftruncate fsync fdatasync fcntl dup dup3
        brk mmap mremap munmap mprotect madvise futex
        clock_gettime clock_nanosleep gettimeofday getrusage times
        getuid geteuid getgid getegid getpid gettid getrandom uname
        rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack sched_yield
        exit exit_group
    """.split()
    if os.uname().machine == "x86_64":
        allowed += "stat lstat access open readlink dup2 time".split()
    try:
        for name in allowed:
            nr = lib.seccomp_syscall_resolve_name(name.encode())
            if nr < 0 or lib.seccomp_rule_add(ctx, 0x7fff0000, nr, 0):
                raise RuntimeError("invalid syscall rule")
        if lib.seccomp_load(ctx):
            raise RuntimeError("filter unavailable")
    finally:
        lib.seccomp_release(ctx)


def main():
    script, output = sys.argv[1:]
    if os.getuid() != 10302 or os.uname().machine not in ("aarch64", "x86_64"):
        raise RuntimeError("unexpected platform")
    for key, limit in ((resource.RLIMIT_CPU, 10), (resource.RLIMIT_AS, 384 << 20),
                       (resource.RLIMIT_FSIZE, 16 << 20), (resource.RLIMIT_CORE, 0),
                       (resource.RLIMIT_NOFILE, 48)):
        resource.setrlimit(key, (limit, limit))
    filesystem(output)
    syscalls()
    sys.argv = [script]
    sys.path.insert(0, str(Path.cwd()))
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
