"""Windows handles for the private NAS spool. Never remove an unpinned pathname."""
import ctypes
import hashlib
import os
import stat
from ctypes import wintypes

if os.name == 'nt':
    import _winapi
    import msvcrt


class AttributeTag(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD), ('tag', wintypes.DWORD)]


class RenameInfo(ctypes.Structure):
    _fields_ = [('flags', wintypes.DWORD), ('root', wintypes.HANDLE),
                ('length', wintypes.DWORD), ('name', wintypes.WCHAR * 1)]


def api(name, args, result):
    fn = getattr(kernel, name)
    fn.argtypes, fn.restype = args, result
    return fn


if os.name == 'nt':
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = api('CreateFileW', [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE], wintypes.HANDLE)
    get_info = api('GetFileInformationByHandleEx', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL)
    set_info = api('SetFileInformationByHandle', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL)
    close_handle = api('CloseHandle', [wintypes.HANDLE], wintypes.BOOL)


def check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


def fingerprint(st):
    if not stat.S_ISREG(st.st_mode) or getattr(st, 'st_file_attributes', 0) & 0x400 or st.st_nlink != 1 or not st.st_ino:
        raise ValueError('本机成品不是独占的普通文件')
    return (str(st.st_dev), str(st.st_ino), st.st_size, st.st_mtime_ns)


class Pinned:
    def __init__(self, path, *, directory=False):
        if os.name != 'nt':
            raise OSError('本地成品清理需要 Windows 文件句柄')
        self.path = path
        self.handle = create(str(path), 0x80 if directory else 0x80010000, 3 if directory else 1, None, 3,
                             0x00200000 | (0x02000000 if directory else 0x08000000), None)
        if self.handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            tag = AttributeTag()
            check(get_info(self.handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)))
            if tag.attributes & 0x400 or bool(tag.attributes & 0x10) != directory:
                raise ValueError('本地成品路径包含重解析点或类型不符：' + path.name)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle is not None:
            check(close_handle(self.handle))
            self.handle = None

    def verify(self, expected, digest):
        process = _winapi.GetCurrentProcess()
        duplicate = _winapi.DuplicateHandle(process, self.handle, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
        with os.fdopen(msvcrt.open_osfhandle(duplicate, os.O_RDONLY | os.O_BINARY), 'rb') as stream:
            if fingerprint(os.fstat(stream.fileno())) != expected or hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError('本机成品被改动或替换：' + self.path.name)

    def rename(self, dest):
        # UTF-16 byte length excludes the terminator. Flags=0 refuses replacement.
        data = str(dest).encode('utf-16-le')
        offset = RenameInfo.name.offset
        buf = ctypes.create_string_buffer(max(ctypes.sizeof(RenameInfo), offset + len(data) + 2))
        header = RenameInfo.from_buffer(buf)
        header.length = len(data)
        ctypes.memmove(ctypes.addressof(buf) + offset, data, len(data))
        check(set_info(self.handle, 3, buf, len(buf)))
        self.path = dest

    def dispose(self):
        delete = ctypes.c_ubyte(1)
        check(set_info(self.handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)))
        self.close()

