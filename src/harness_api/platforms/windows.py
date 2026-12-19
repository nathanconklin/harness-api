"""Native Windows cleanup and at-rest protection, imported only on Windows.

The launcher is responsible for enforcing an isolated identity, DACLs, network
policy and application container BEFORE starting any provider child.
"""

import win32crypt
import win32job


def protect(raw):
    return win32crypt.CryptProtectData(raw, "Harness verifier", None, None, None, 1)


def unprotect(raw):
    return win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]


class Job:
    """An additional outer kill-on-close job for a trusted Windows launcher."""

    def __init__(self, memory_mib, processes):
        self.handle = win32job.CreateJobObject(None, None)
        info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] = (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info["BasicLimitInformation"]["ActiveProcessLimit"] = processes
        info["JobMemoryLimit"] = memory_mib * 1024**2
        win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)

    def attach(self, pid):
        import win32api
        import win32con

        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(self.handle, handle)
        finally:
            handle.Close()

    def close(self):
        self.handle.Close()
