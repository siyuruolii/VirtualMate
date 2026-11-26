"""将 Windows 命令的进程树绑定到一个关闭即终止的 Job Object。"""

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        """映射 JOBOBJECT_BASIC_LIMIT_INFORMATION 的 Windows 布局。"""

        _fields_ = [
            ("process_time", ctypes.c_int64),
            ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        """映射扩展限制结构，包含六个 64 位 I/O 计数器。"""

        _fields_ = [
            ("basic", _BasicLimits),
            ("io", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    class WindowsJob:
        """持有独占的 Job 句柄，关闭时终止所有归属进程。"""

        def __init__(self) -> None:
            """建立空 Job 并设置关闭回收；配置失败时立即释放句柄。"""
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel.SetInformationJobObject.restype = wintypes.BOOL
            kernel.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE,
                wintypes.HANDLE,
            ]
            kernel.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL

            self._kernel = kernel
            self._handle = kernel.CreateJobObjectW(None, None)
            if not self._handle:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(
                self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                error = ctypes.WinError(ctypes.get_last_error())
                self.close()
                raise error

        def assign(self, pid: int) -> None:
            """在启动器获准开启 shell 前，将其加入当前 Job。"""
            # AssignProcessToJobObject requires PROCESS_SET_QUOTA | PROCESS_TERMINATE.
            process = self._kernel.OpenProcess(0x0101, False, pid)
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not self._kernel.AssignProcessToJobObject(self._handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self._kernel.CloseHandle(process)

        def close(self) -> None:
            """关闭 Job 句柄，要求系统回收其进程树。"""
            if self._handle:
                if not self._kernel.CloseHandle(self._handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._handle = None

else:

    class WindowsJob:
        """非 Windows 平台的占位类型，不提供 Job Object。"""

        def __init__(self) -> None:
            """阻止在非 Windows 平台创建 Job Object。"""
            raise RuntimeError("WindowsJob is only available on Windows.")

        def assign(self, pid: int) -> None:
            """占位方法，仅供非 Windows 平台保持类型接口一致。"""
            raise RuntimeError("WindowsJob is only available on Windows.")

        def close(self) -> None:
            """占位方法，仅供非 Windows 平台保持类型接口一致。"""
            return None
