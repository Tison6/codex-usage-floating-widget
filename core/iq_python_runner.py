"""Render a drawing in a disposable Windows AppContainer with no capabilities."""

import ctypes as ct
from ctypes import wintypes as wt
import importlib.util
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
from uuid import uuid4


LOG = logging.getLogger("widget." + __name__)


class RenderError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class StartupInfo(ct.Structure):
    _fields_ = [("cb", wt.DWORD), *[(name, wt.LPWSTR) for name in ("reserved", "desktop", "title")],
                *[(name, wt.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")],
                ("show", wt.WORD), ("reserved_size", wt.WORD), ("reserved_data", ct.c_void_p),
                *[(name, wt.HANDLE) for name in ("stdin", "stdout", "stderr")]]


class StartupInfoEx(ct.Structure):
    _fields_ = [("info", StartupInfo), ("attributes", ct.c_void_p)]


class ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


class SecurityCapabilities(ct.Structure):
    _fields_ = [("sid", ct.c_void_p), ("capabilities", ct.c_void_p), ("count", wt.DWORD), ("reserved", wt.DWORD)]


class BasicJobLimits(ct.Structure):
    _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", wt.DWORD),
                ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t),
                ("active_processes", wt.DWORD), ("affinity", ct.c_size_t),
                ("priority", wt.DWORD), ("scheduling", wt.DWORD)]


class JobLimits(ct.Structure):
    _fields_ = [("basic", BasicJobLimits), ("io", ct.c_uint64 * 6),
                ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
                ("peak_process", ct.c_size_t), ("peak_job", ct.c_size_t)]


def _api(dll, name, result, *arguments):
    method = getattr(dll, name)
    method.restype = result
    method.argtypes = arguments
    return method


def _check(result):
    if not result:
        raise ct.WinError(ct.get_last_error())
    return result


def _prepare_python(folder):
    source = Path(sys.base_prefix)
    folder.mkdir()
    for pattern in ("pythonw.exe", "python*.dll", "vcruntime*.dll"):
        for file in source.glob(pattern):
            shutil.copyfile(file, folder / file.name)
    shutil.copytree(source / "DLLs", folder / "DLLs", ignore=shutil.ignore_patterns("__pycache__", "_test*"))
    shutil.copytree(source / "Lib", folder / "Lib", ignore=shutil.ignore_patterns(
        "__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter", "turtledemo"))
    spec = importlib.util.find_spec("PIL")
    if spec and spec.origin:
        shutil.copytree(Path(spec.origin).parent, folder / "Lib" / "site-packages" / "PIL",
                        ignore=shutil.ignore_patterns("__pycache__"))
    return folder / "pythonw.exe"


def _run_isolated(sid, executable, folder, cancelled, timeout):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    pointer, handle, dword = ct.c_void_p, wt.HANDLE, wt.DWORD
    close = _api(kernel, "CloseHandle", wt.BOOL, handle)
    initialize = _api(kernel, "InitializeProcThreadAttributeList", wt.BOOL, pointer, dword, dword,
                      ct.POINTER(ct.c_size_t))
    update = _api(kernel, "UpdateProcThreadAttribute", wt.BOOL, pointer, dword, ct.c_size_t,
                  pointer, ct.c_size_t, pointer, pointer)
    delete = _api(kernel, "DeleteProcThreadAttributeList", None, pointer)
    create = _api(kernel, "CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, pointer, pointer, wt.BOOL,
                  dword, pointer, wt.LPCWSTR, ct.POINTER(StartupInfoEx), ct.POINTER(ProcessInfo))
    job = _check(_api(kernel, "CreateJobObjectW", handle, pointer, wt.LPCWSTR)(None, None))
    process = ProcessInfo()
    try:
        limits = JobLimits()
        limits.basic.flags = 0x2000 | 0x100 | 0x8  # Kill on close, limit memory and active processes.
        limits.basic.active_processes = 1
        limits.process_memory = 384 * 1024 * 1024
        set_limits = _api(kernel, "SetInformationJobObject", wt.BOOL, handle, dword, pointer, dword)
        _check(set_limits(job, 9, ct.byref(limits), ct.sizeof(limits)))
        length = ct.c_size_t()
        initialize(None, 2, 0, ct.byref(length))
        attributes = ct.create_string_buffer(length.value)
        _check(initialize(attributes, 2, 0, ct.byref(length)))
        try:
            capabilities = SecurityCapabilities(sid, None, 0, 0)
            child_policy = dword(1)
            _check(update(attributes, 0, 0x20009, ct.byref(capabilities), ct.sizeof(capabilities), None, None))
            _check(update(attributes, 0, 0x2000E, ct.byref(child_policy), ct.sizeof(child_policy), None, None))
            startup = StartupInfoEx()
            startup.info.cb = ct.sizeof(startup)
            startup.attributes = ct.cast(attributes, pointer)
            command = ct.create_unicode_buffer(subprocess.list2cmdline(
                [str(executable), "-I", "-B", "-X", "utf8", "drawing.py"]))
            values = {key: os.environ[key] for key in ("SystemRoot", "SystemDrive", "USERPROFILE", "LOCALAPPDATA",
                                                        "APPDATA", "ProgramData") if key in os.environ}
            values.update(TEMP=str(folder), TMP=str(folder))
            environment = ct.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(values.items())) + "\0\0")
            _check(create(str(executable), command, None, None, False,
                          0x00080404, environment, str(folder), ct.byref(startup), ct.byref(process)))
        finally:
            delete(attributes)
        assign = _api(kernel, "AssignProcessToJobObject", wt.BOOL, handle, handle)
        try:
            _check(assign(job, process.process))
        except OSError:
            _api(kernel, "TerminateProcess", wt.BOOL, handle, dword)(process.process, 1)
            raise
        resume = _api(kernel, "ResumeThread", dword, handle)
        _check(resume(process.thread) != 0xFFFFFFFF)
        wait = _api(kernel, "WaitForSingleObject", dword, handle, dword)
        end = time.monotonic() + timeout
        while True:
            if cancelled():
                raise RenderError("cancelled", "本轮已取消，本机绘图已停止")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RenderError("render_timeout", "绘图代码在本机执行超时")
            state = wait(process.process, max(1, min(100, int(remaining * 1000))))
            if state == 0:
                code = dword()
                get_exit_code = _api(kernel, "GetExitCodeProcess", wt.BOOL, handle, ct.POINTER(dword))
                _check(get_exit_code(process.process, ct.byref(code)))
                if code.value:
                    raise RenderError("render_execution", "绘图代码在本机执行失败")
                return
            if state != 258:
                raise ct.WinError(ct.get_last_error())
    finally:
        close(job)
        if process.process:
            _api(kernel, "WaitForSingleObject", dword, handle, dword)(process.process, 1000)
            close(process.thread)
            close(process.process)


def _read_png(folder, size):
    candidates = [folder / "result.png", *sorted(folder.glob("*.png"))]
    for candidate in dict.fromkeys(candidates):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not 33 <= metadata.st_size <= 1_499_000):
            continue
        with candidate.open("rb") as stream:
            header = stream.read(24)
            if (header[:16] == bytes.fromhex("89504e470d0a1a0a0000000d49484452")
                    and int.from_bytes(header[16:20], "big") == size[0]
                    and int.from_bytes(header[20:24], "big") == size[1]):
                return header + stream.read(1_499_000)
    raise RenderError("render_output", "绘图代码没有生成指定尺寸的 PNG")


def render_python(code, size, cancelled=lambda: False, timeout=25):
    if sys.platform != "win32":
        raise RenderError("renderer_unavailable", "当前平台没有本机隔离绘图环境")
    if cancelled():
        raise RenderError("cancelled", "本轮已取消，本机绘图尚未开始")
    userenv = ct.WinDLL("userenv", use_last_error=True)
    advapi = ct.WinDLL("advapi32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    ole = ct.WinDLL("ole32", use_last_error=True)
    pointer, string = ct.c_void_p, wt.LPCWSTR
    name = "AIHub.IQ.Drawing." + uuid4().hex
    sid = pointer()
    create_profile = _api(userenv, "CreateAppContainerProfile", ct.c_long, string, string, string,
                          pointer, wt.DWORD, ct.POINTER(pointer))
    if create_profile(name, "AIHub IQ 绘图", "仅用于单题离线绘图", None, 0, ct.byref(sid)) < 0:
        raise RenderError("renderer_unavailable", "无法启动本机隔离绘图环境")
    try:
        sid_string, location = wt.LPWSTR(), wt.LPWSTR()
        try:
            convert = _api(advapi, "ConvertSidToStringSidW", wt.BOOL, pointer, ct.POINTER(wt.LPWSTR))
            _check(convert(sid, ct.byref(sid_string)))
            locate = _api(userenv, "GetAppContainerFolderPath", ct.c_long, string, ct.POINTER(wt.LPWSTR))
            if locate(sid_string, ct.byref(location)) < 0:
                raise OSError("AppContainer folder unavailable")
            folder = Path(location.value) / "Temp" / "drawing"
            folder.mkdir(parents=True, exist_ok=False)
        finally:
            _api(kernel, "LocalFree", pointer, pointer)(ct.cast(sid_string, pointer))
            _api(ole, "CoTaskMemFree", None, pointer)(ct.cast(location, pointer))
        executable = _prepare_python(folder / "python")
        (folder / "drawing.py").write_text(code, encoding="utf-8")
        parents = (folder, folder.parent, folder.parent.parent)
        identities = [path.lstat() for path in parents]
        if any(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for info in identities):
            raise OSError("Unexpected reparse point in drawing directory")
        if cancelled():
            raise RenderError("cancelled", "本轮已取消，本机绘图尚未开始")
        _run_isolated(sid, executable, folder, cancelled, timeout)
        for path, before in zip(parents, identities):
            after = path.lstat()
            if not os.path.samestat(before, after) or after.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise RenderError("render_output", "本机绘图目录已变化，无法读取结果")
        return _read_png(folder, size)
    except OSError as error:
        LOG.warning("IQ drawing environment error (Win32 %s)", getattr(error, "winerror", None))
        raise RenderError("renderer_unavailable", "本机隔离绘图环境无法访问或启动") from None
    finally:
        _api(advapi, "FreeSid", pointer, pointer)(sid)
        delete_profile = _api(userenv, "DeleteAppContainerProfile", ct.c_long, string)
        if delete_profile(name) < 0:
            LOG.warning("IQ temporary drawing profile could not be deleted")
