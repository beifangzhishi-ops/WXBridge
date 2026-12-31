"""Windows subprocess defaults for the headless read-only Reader chain."""

import subprocess


# Python API/Reader processes have no console. A console-subsystem child (for
# example git.exe) would otherwise create a transient visible CMD window.
NO_CONSOLE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def normal_reader_io():
    """Reset only this worker's inherited low I/O priority on Windows."""
    import sys
    if sys.platform != "win32":
        return
    import ctypes
    # NORMAL_PRIORITY_CLASS controls CPU scheduling. The task's I/O hint
    # is inherited separately. No other process or task settings are changed.
    process_io_priority = 33
    io_priority_normal = ctypes.c_ulong(2)
    current_process = ctypes.c_void_p(-1)
    ctypes.WinDLL("ntdll").NtSetInformationProcess(
        current_process, process_io_priority,
        ctypes.byref(io_priority_normal), ctypes.sizeof(io_priority_normal),
    )
