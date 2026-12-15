#!/usr/bin/env python3
"""
Windows PC 微信 4.x（Weixin.exe / Weixin.dll）无常驻快捷方式启动器。

功能：
1. 默认模式：拉起 Weixin.exe -> 毫秒级等待 Weixin.dll 加载 -> 挂起进程 ->
   校验 .text 代码段完整指令上下文 -> 写入目标版本号并恢复页保护与刷新指令缓存 ->
   恢复进程后启动器立刻退出（0 后台常驻）。
2. --scan 模式：只读扫描磁盘 Weixin.dll 的 .text 节区与注册表版本号交叉校验，不修改任何内存。
3. --attach 模式：仅附加到已运行且加载了 Weixin.dll 的主进程执行修补（不新拉起进程）。
4. --create-shortcut 模式：在桌面创建带原生微信图标的无黑框（pythonw.exe）快捷方式。

注意：
- 必须使用 64 位 Python 运行。
- 仅用于个人技术研究与兼容启动；修改客户端内存存在不可量化的账号风控风险，请自行评估。
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from typing import Iterable, Optional
import winreg

# =========================
# 可按需修改的默认配置区
# =========================
# 默认伪装目标版本号：4.2.1.9 -> 0xF2542109（以后官方提高最低版本门槛时只改这一行）
DEFAULT_TARGET_VERSION_HEX = 0xF2542109

# 可选：手动指定 Weixin.exe 完整路径；留 None 则自动从注册表与默认目录查找
DEFAULT_WEIXIN_EXE: Optional[str] = None

# 可选：手动覆盖源版本号（uint32）；留 None 则自动从注册表读取并与 Weixin.dll 交叉核对
DEFAULT_SOURCE_VERSION_HEX: Optional[int] = None

# 可选：跳过某些扫描序号（从 0 开始，例如 {3, 7}），便于针对特定小版本微调
DEFAULT_EXCLUDE_INDICES: set[int] = set()

# 等待 Weixin.dll 载入的最长时间（秒）与轮询间隔（秒）
DEFAULT_WAIT_TIMEOUT_SEC = 15.0
POLL_INTERVAL_SEC = 0.02

# 命中条数安全上下限（超出则认为版本格式异常，拒绝盲写）
MIN_EXPECTED_HITS = 1
MAX_EXPECTED_HITS = 32

# 上下文校验窗口：立即数前 CONTEXT_BEFORE 字节 + 4 字节立即数 + 后 CONTEXT_AFTER 字节
CONTEXT_BEFORE = 4
CONTEXT_AFTER = 4

# 在真实 4.1.x Weixin.dll .text 段中已观测到的 x86-64 立即数加载/比较操作码前缀
KNOWN_OPCODE_PREFIXES_2B = (
    b"\x41\xb8",  # mov r8d, imm32
    b"\x41\xb9",  # mov r9d, imm32
    b"\x41\xba",  # mov r10d, imm32
    b"\x41\xbb",  # mov r11d, imm32
    b"\x48\xb8",  # mov rax, imm64 (低 32 位命中)
    b"\x81\xf8",  # cmp eax, imm32
    b"\x81\xf9",  # cmp ecx, imm32
    b"\x81\xfa",  # cmp edx, imm32
    b"\x81\xfb",  # cmp ebx, imm32
    b"\x81\xfe",  # cmp esi, imm32
    b"\x81\xff",  # cmp edi, imm32
)
KNOWN_OPCODE_PREFIXES_1B = (
    b"\xb8",  # mov eax, imm32
    b"\xb9",  # mov ecx, imm32
    b"\xba",  # mov edx, imm32
    b"\xbb",  # mov ebx, imm32
    b"\xbe",  # mov esi, imm32
    b"\xbf",  # mov edi, imm32
)

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
RUNTIME_DIR = REPO_ROOT / "runtime"
CACHE_FILE = RUNTIME_DIR / "rva_cache.json"
LOG_FILE = RUNTIME_DIR / "weixin_launcher.log"

# =========================
# Win32 API 常量与结构体
# =========================
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

ERROR_ACCESS_DENIED = 5
ERROR_BAD_LENGTH = 24
ERROR_PARTIAL_COPY = 299

PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_PATCH_ACCESS = (
    PROCESS_VM_OPERATION
    | PROCESS_VM_READ
    | PROCESS_VM_WRITE
    | PROCESS_QUERY_INFORMATION
    | PROCESS_SUSPEND_RESUME
)

PAGE_SIZE = 4096
PAGE_EXECUTE_READWRITE = 0x40
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONINFORMATION = 0x00000040

MAX_PATH = 260
MAX_MODULE_NAME32 = 255


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", wintypes.WCHAR * (MAX_MODULE_NAME32 + 1)),
        ("szExePath", wintypes.WCHAR * MAX_PATH),
    ]


class VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class PatchSite:
    index: int
    file_offset: int
    rva: int
    ctx_rva: int
    imm_rel_offset: int
    expected_ctx_hex: str
    opcode_hint: str


@dataclass(frozen=True)
class ModuleInfo:
    base_addr: int
    base_size: int
    exe_path: str


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
version_dll = ctypes.WinDLL("version", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL
kernel32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
kernel32.Module32FirstW.restype = wintypes.BOOL
kernel32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
kernel32.Module32NextW.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.ReadProcessMemory.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
kernel32.ReadProcessMemory.restype = wintypes.BOOL
kernel32.WriteProcessMemory.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
kernel32.WriteProcessMemory.restype = wintypes.BOOL
kernel32.VirtualProtectEx.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    ctypes.c_size_t,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.VirtualProtectEx.restype = wintypes.BOOL
kernel32.FlushInstructionCache.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    ctypes.c_size_t,
]
kernel32.FlushInstructionCache.restype = wintypes.BOOL

ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
ntdll.NtSuspendProcess.restype = wintypes.LONG
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.restype = wintypes.LONG

version_dll.GetFileVersionInfoSizeW.argtypes = [
    wintypes.LPCWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
version_dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
version_dll.GetFileVersionInfoW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
]
version_dll.GetFileVersionInfoW.restype = wintypes.BOOL
version_dll.VerQueryValueW.argtypes = [
    ctypes.c_void_p,
    wintypes.LPCWSTR,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(wintypes.UINT),
]
version_dll.VerQueryValueW.restype = wintypes.BOOL


def is_windowless() -> bool:
    exe_name = Path(sys.executable).name.lower()
    return exe_name == "pythonw.exe" or sys.stdout is None


def setup_logging(verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger("weixin_launcher")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    file_err: Optional[Exception] = None
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError as exc:
        file_err = exc

    if sys.stdout is not None and not is_windowless():
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)

    if not logger.handlers:
        logger.addHandler(logging.NullHandler())

    if file_err is not None:
        logger.warning("无法打开日志文件 %s（将仅继续运行不写文件日志）: %s", LOG_FILE, file_err)
    return logger


def notify_user(title: str, message: str, is_error: bool = False) -> None:
    if is_windowless():
        flags = MB_OK | (MB_ICONERROR if is_error else MB_ICONINFORMATION)
        user32.MessageBoxW(None, message, title, flags)


def ensure_64bit_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("本脚本仅支持 Windows 系统。")
    if sys.maxsize <= 2**32:
        raise RuntimeError(
            "检测到当前运行的是 32 位 Python，无法可靠操作 64 位 Weixin.exe。请改用 64 位 Python。"
        )


def parse_hex_or_int(raw: str) -> int:
    val = int(raw.strip(), 0)
    if not (0 <= val <= 0xFFFFFFFF):
        raise ValueError(f"版本号超出 32 位无符号整数范围: {raw}")
    return val


def normalize_win_path(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def read_weixin_registry() -> tuple[Optional[str], Optional[int]]:
    install_path: Optional[str] = None
    reg_version: Optional[int] = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Tencent\Weixin") as key:
            try:
                val, _ = winreg.QueryValueEx(key, "InstallPath")
                if isinstance(val, str) and val.strip():
                    install_path = val.strip()
            except FileNotFoundError:
                pass
            try:
                val, _ = winreg.QueryValueEx(key, "Version")
                if isinstance(val, int):
                    reg_version = val & 0xFFFFFFFF
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    return install_path, reg_version


def get_file_version_tuple(file_path: Path) -> Optional[tuple[int, int, int, int]]:
    dummy = wintypes.DWORD(0)
    size = version_dll.GetFileVersionInfoSizeW(str(file_path), ctypes.byref(dummy))
    if size == 0:
        return None
    buf = ctypes.create_string_buffer(size)
    if not version_dll.GetFileVersionInfoW(str(file_path), 0, size, buf):
        return None
    val_ptr = ctypes.c_void_p()
    val_len = wintypes.UINT(0)
    if not version_dll.VerQueryValueW(buf, "\\", ctypes.byref(val_ptr), ctypes.byref(val_len)):
        return None
    if val_len.value < ctypes.sizeof(VS_FIXEDFILEINFO):
        return None
    info = ctypes.cast(val_ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    if info.dwSignature != 0xFEEF04BD:
        return None
    return (
        (info.dwFileVersionMS >> 16) & 0xFFFF,
        info.dwFileVersionMS & 0xFFFF,
        (info.dwFileVersionLS >> 16) & 0xFFFF,
        info.dwFileVersionLS & 0xFFFF,
    )


def decode_weixin4_version_hex(ver_u32: int) -> Optional[tuple[int, int, int, int]]:
    """
    解码微信 4.x 注册表 Version（如 0xF2541F09 -> (4, 1, 15, 9)）。
    仅当高 12 位为已观测的 0xF25 平台前缀时返回解码结果；否则返回 None。
    """
    if ((ver_u32 >> 20) & 0xFFF) != 0xF25:
        return None
    major = (ver_u32 >> 16) & 0xF
    minor = (ver_u32 >> 12) & 0xF
    patch = (ver_u32 >> 8) & 0xF
    build = ver_u32 & 0xFF
    return (major, minor, patch, build)


def resolve_weixin_exe(exe_override: Optional[str] = None) -> Path:
    candidates: list[Path] = []
    if exe_override:
        candidates.append(Path(exe_override))
    if DEFAULT_WEIXIN_EXE:
        candidates.append(Path(DEFAULT_WEIXIN_EXE))
    reg_install, _ = read_weixin_registry()
    if reg_install:
        candidates.append(Path(reg_install) / "Weixin.exe")
    candidates.extend(
        [
            Path(r"C:\Program Files\Tencent\Weixin\Weixin.exe"),
            Path(r"D:\Program Files\Tencent\Weixin\Weixin.exe"),
        ]
    )
    for c in candidates:
        if c.is_file():
            return c.resolve()
    raise FileNotFoundError(
        "未找到 Weixin.exe，请通过 --exe 参数或修改脚本 DEFAULT_WEIXIN_EXE 指定路径。"
    )


def find_disk_weixin_dll(install_dir: Path, reg_ver: Optional[int]) -> Path:
    """在 --scan 模式下从安装目录定位当前生效的 Weixin.dll。"""
    dlls = sorted(
        install_dir.glob("4.*\\Weixin.dll"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not dlls:
        direct = install_dir / "Weixin.dll"
        if direct.is_file():
            return direct.resolve()
        raise FileNotFoundError(f"未在 {install_dir} 下找到 4.*\\Weixin.dll")

    if reg_ver is not None:
        decoded = decode_weixin4_version_hex(reg_ver)
        if decoded is not None:
            expected_dir = ".".join(str(x) for x in decoded)
            for d in dlls:
                if d.parent.name == expected_dir:
                    return d.resolve()
    return dlls[0].resolve()


def verify_version_consistency(
    dll_path: Path,
    source_ver: int,
    source_from_registry: bool,
    logger: logging.Logger,
) -> tuple[Optional[tuple[int, int, int, int]], str]:
    """
    交叉核对 Weixin.dll 文件版本、所在版本目录名与 source_ver。
    若来源是注册表且明确检测到版本不一致，直接抛出异常阻止盲写。
    """
    file_ver = get_file_version_tuple(dll_path)
    file_ver_str = ".".join(str(x) for x in file_ver) if file_ver else "未知"
    parent_name = dll_path.parent.name

    if file_ver and parent_name.startswith("4.") and parent_name != file_ver_str:
        raise RuntimeError(
            f"Weixin.dll 目录名 ({parent_name}) 与文件版本号 ({file_ver_str}) 不一致，拒绝继续。"
        )

    decoded = decode_weixin4_version_hex(source_ver)
    if file_ver and decoded is not None:
        if file_ver[2] < 16 and decoded != file_ver:
            msg = (
                f"注册表/指定源版本 0x{source_ver:08X} 解码为 {'.'.join(map(str, decoded))}，"
                f"但实际加载的 {dll_path} 文件版本为 {file_ver_str}。"
            )
            if source_from_registry:
                raise RuntimeError(
                    msg + " 可能存在注册表版本过期或目录残留，已拒绝写入（可用 --source 显式覆盖）。"
                )
            logger.warning(msg + "（因显式指定 --source，继续进行精确字节扫描）")
    return file_ver, file_ver_str


def parse_pe_text_section(data: bytes) -> tuple[int, int, int, int]:
    """
    解析 64 位 PE 文件的 .text 节区。
    返回: (virtual_address, virtual_size, raw_ptr, raw_size)
    """
    if len(data) < 0x100 or data[:2] != b"MZ":
        raise ValueError("无效的 PE 文件（缺少 MZ 头）")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew + 24 > len(data) or data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise ValueError("无效的 PE 文件（缺少 PE 签名）")

    machine, num_sections = struct.unpack_from("<HH", data, e_lfanew + 4)
    if machine != 0x8664:
        raise ValueError(f"目标 DLL 非 64 位 PE（Machine=0x{machine:04X}）")

    opt_header_size = struct.unpack_from("<H", data, e_lfanew + 20)[0]
    sec_table_off = e_lfanew + 24 + opt_header_size
    if sec_table_off + num_sections * 40 > len(data):
        raise ValueError("PE 节区表超出文件范围")

    for i in range(num_sections):
        o = sec_table_off + i * 40
        name = data[o : o + 8].rstrip(b"\x00").decode("ascii", errors="ignore")
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, o + 8)
        if name == ".text":
            if rsize == 0 or rptr + rsize > len(data):
                raise ValueError(".text 节区原始数据范围无效")
            return vaddr, vsize, rptr, rsize

    raise ValueError("未在 PE 中找到 .text 节区")


def classify_opcode_prefix(data: bytes, file_off: int) -> Optional[str]:
    if file_off >= 2:
        p2 = data[file_off - 2 : file_off]
        if p2 in KNOWN_OPCODE_PREFIXES_2B:
            return p2.hex()
    if file_off >= 1:
        p1 = data[file_off - 1 : file_off]
        if p1 in KNOWN_OPCODE_PREFIXES_1B:
            return p1.hex()
    return None


def validate_patch_site(
    site: PatchSite,
    text_rva_bounds: Optional[tuple[int, int]] = None,
) -> bytes:
    """
    严格校验 PatchSite 字段类型、窗口内偏移与 rva == ctx_rva + imm_rel_offset 关系。
    返回解码后的 expected_ctx bytes；任何不合法直接抛 ValueError。
    """
    for field_name in ("index", "file_offset", "rva", "ctx_rva", "imm_rel_offset"):
        val = getattr(site, field_name)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError(f"PatchSite.{field_name} 非法: {val!r}")
    if not isinstance(site.expected_ctx_hex, str) or not site.expected_ctx_hex:
        raise ValueError("PatchSite.expected_ctx_hex 非法")
    if not isinstance(site.opcode_hint, str) or not site.opcode_hint:
        raise ValueError("PatchSite.opcode_hint 非法")

    ctx_bytes = bytes.fromhex(site.expected_ctx_hex)
    if len(ctx_bytes) < 4:
        raise ValueError(f"PatchSite #{site.index} 上下文长度不足 4 字节")
    if site.imm_rel_offset + 4 > len(ctx_bytes):
        raise ValueError(f"PatchSite #{site.index} imm_rel_offset 越界")
    if site.rva != site.ctx_rva + site.imm_rel_offset:
        raise ValueError(
            f"PatchSite #{site.index} 地址关系异常: rva=0x{site.rva:X} != "
            f"ctx_rva(0x{site.ctx_rva:X}) + imm_rel_offset({site.imm_rel_offset})"
        )
    if text_rva_bounds is not None:
        t_start, t_end = text_rva_bounds
        if not (t_start <= site.ctx_rva and site.ctx_rva + len(ctx_bytes) <= t_end):
            raise ValueError(
                f"PatchSite #{site.index} 上下文窗口超出 .text 范围 [0x{t_start:X}, 0x{t_end:X})"
            )
        if not (t_start <= site.rva and site.rva + 4 <= t_end):
            raise ValueError(
                f"PatchSite #{site.index} 写入地址超出 .text 范围 [0x{t_start:X}, 0x{t_end:X})"
            )
    return ctx_bytes


def get_text_rva_bounds(dll_path: Path) -> tuple[int, int]:
    """仅读取 PE 头解析 .text 节区 RVA 范围 [start, end)，无需读入整个 200MB DLL。"""
    with dll_path.open("rb") as f:
        head = f.read(65536)
    if len(head) < 0x100 or head[:2] != b"MZ":
        raise ValueError("无效的 PE 文件（缺少 MZ 头）")
    e_lfanew = struct.unpack_from("<I", head, 0x3C)[0]
    if e_lfanew + 24 > len(head) or head[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise ValueError("无效的 PE 文件（缺少 PE 签名）")
    machine, num_sections = struct.unpack_from("<HH", head, e_lfanew + 4)
    if machine != 0x8664:
        raise ValueError(f"目标 DLL 非 64 位 PE（Machine=0x{machine:04X}）")
    opt_header_size = struct.unpack_from("<H", head, e_lfanew + 20)[0]
    sec_table_off = e_lfanew + 24 + opt_header_size
    if sec_table_off + num_sections * 40 > len(head):
        raise ValueError("PE 节区表超出预读范围")
    file_size = dll_path.stat().st_size
    for i in range(num_sections):
        o = sec_table_off + i * 40
        name = head[o : o + 8].rstrip(b"\x00").decode("ascii", errors="ignore")
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", head, o + 8)
        if name == ".text":
            if rsize == 0 or rptr + rsize > file_size:
                raise ValueError(".text 节区原始数据范围无效")
            return vaddr, vaddr + max(vsize, rsize)
    raise ValueError("未在 PE 中找到 .text 节区")


def scan_text_for_version(
    dll_path: Path,
    source_ver: int,
) -> tuple[list[PatchSite], list[int]]:
    """
    仅扫描 64 位 PE 的 .text 节区，精确计算 RVA 并提取指令上下文。
    返回: (已知指令模式命中列表, 其他未识别前缀的 .text 命中文件偏移列表)
    """
    data = dll_path.read_bytes()
    vaddr, vsize, raw_ptr, raw_size = parse_pe_text_section(data)
    sec_end = raw_ptr + raw_size
    text_bounds = (vaddr, vaddr + max(vsize, raw_size))

    pat = struct.pack("<I", source_ver)
    sites: list[PatchSite] = []
    unclassified_offsets: list[int] = []

    cursor = raw_ptr
    while cursor <= sec_end - 4:
        idx = data.find(pat, cursor, sec_end)
        if idx == -1:
            break
        cursor = idx + 1

        opcode_hint = classify_opcode_prefix(data, idx)
        if opcode_hint is None:
            unclassified_offsets.append(idx)
            continue

        rel_in_sec = idx - raw_ptr
        if rel_in_sec < 0 or rel_in_sec + 4 > raw_size:
            continue
        rva = vaddr + rel_in_sec

        ctx_start = max(raw_ptr, idx - CONTEXT_BEFORE)
        ctx_end = min(sec_end, idx + 4 + CONTEXT_AFTER)
        ctx_rva = vaddr + (ctx_start - raw_ptr)
        imm_rel = idx - ctx_start
        ctx_bytes = data[ctx_start:ctx_end]

        site = PatchSite(
            index=len(sites),
            file_offset=idx,
            rva=rva,
            ctx_rva=ctx_rva,
            imm_rel_offset=imm_rel,
            expected_ctx_hex=ctx_bytes.hex(),
            opcode_hint=opcode_hint,
        )
        validate_patch_site(site, text_rva_bounds=text_bounds)
        sites.append(site)

    return sites, unclassified_offsets


def load_or_scan_sites(
    dll_path: Path,
    source_ver: int,
    use_cache: bool,
    logger: logging.Logger,
) -> tuple[list[PatchSite], list[int], tuple[int, int]]:
    stat = dll_path.stat()
    text_bounds = get_text_rva_bounds(dll_path)
    cache_key = f"{normalize_win_path(dll_path)}|{stat.st_size}|{stat.st_mtime_ns}|0x{source_ver:08X}"

    if use_cache and CACHE_FILE.is_file():
        try:
            cache_data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            entry = cache_data.get(cache_key) if isinstance(cache_data, dict) else None
            if isinstance(entry, dict) and isinstance(entry.get("sites"), list):
                sites: list[PatchSite] = []
                for item in entry["sites"]:
                    if not isinstance(item, dict):
                        raise ValueError("缓存条目非字典")
                    site = PatchSite(**item)
                    validate_patch_site(site, text_rva_bounds=text_bounds)
                    sites.append(site)
                raw_unclassified = entry.get("unclassified_offsets", [])
                if not isinstance(raw_unclassified, list) or not all(
                    isinstance(x, int) and not isinstance(x, bool) for x in raw_unclassified
                ):
                    raise ValueError("缓存 unclassified_offsets 格式无效")
                logger.info("命中本地 RVA 缓存（%d 处，已通过完整性校验），跳过磁盘重扫。", len(sites))
                return sites, list(raw_unclassified), text_bounds
        except Exception as exc:
            logger.warning("本地 RVA 缓存无效或已损坏，将丢弃并重新扫描: %s", exc)

    t0 = time.perf_counter()
    sites, unclassified = scan_text_for_version(dll_path, source_ver)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    logger.info(
        "完成 .text 扫描（耗时 %.1f ms）：已知指令模式 %d 处，未归类命中 %d 处。",
        elapsed_ms,
        len(sites),
        len(unclassified),
    )

    if use_cache and sites:
        try:
            cache_data = {}
            if CACHE_FILE.is_file():
                try:
                    loaded = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        cache_data = loaded
                except Exception:
                    cache_data = {}
            cache_data[cache_key] = {
                "sites": [asdict(s) for s in sites],
                "unclassified_offsets": unclassified,
            }
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            CACHE_FILE.write_text(
                json.dumps(cache_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("写入 RVA 缓存失败（不影响本次运行）: %s", exc)

    return sites, unclassified, text_bounds


def get_process_image_path_from_handle(h_proc: int) -> Optional[str]:
    buf_len = wintypes.DWORD(32768)
    buf = ctypes.create_unicode_buffer(buf_len.value)
    if not kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(buf_len)):
        return None
    return buf.value


def get_process_image_path(pid: int) -> Optional[str]:
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return None
    try:
        return get_process_image_path_from_handle(h_proc)
    finally:
        kernel32.CloseHandle(h_proc)


def list_pids_by_name(exe_name: str, expected_exe_path: Optional[Path] = None) -> set[int]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        raise OSError(f"CreateToolhelp32Snapshot(PROCESS) 失败, err={ctypes.get_last_error()}")
    pids: set[int] = set()
    expected_norm = normalize_win_path(expected_exe_path) if expected_exe_path else None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        target = exe_name.lower()
        while ok:
            if entry.szExeFile.lower() == target:
                pid = int(entry.th32ProcessID)
                if expected_norm is not None:
                    img = get_process_image_path(pid)
                    if img is not None and normalize_win_path(img) != expected_norm:
                        ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
                        continue
                pids.add(pid)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def get_module_info(pid: int, module_name: str) -> tuple[Optional[ModuleInfo], int]:
    """
    枚举指定 PID 是否已加载 module_name。
    返回: (ModuleInfo 或 None, Win32 错误码 0 表示快照成功)
    """
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if snap == INVALID_HANDLE_VALUE:
        return None, ctypes.get_last_error()
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        ok = kernel32.Module32FirstW(snap, ctypes.byref(entry))
        target = module_name.lower()
        while ok:
            if entry.szModule.lower() == target:
                return (
                    ModuleInfo(
                        base_addr=int(entry.modBaseAddr),
                        base_size=int(entry.modBaseSize),
                        exe_path=str(entry.szExePath),
                    ),
                    0,
                )
            ok = kernel32.Module32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return None, 0


def read_process_bytes(h_proc: int, addr: int, size: int) -> bytes:
    buf = ctypes.create_string_buffer(size)
    read_count = ctypes.c_size_t(0)
    ok = kernel32.ReadProcessMemory(
        h_proc, ctypes.c_void_p(addr), buf, size, ctypes.byref(read_count)
    )
    if not ok or read_count.value != size:
        raise OSError(
            f"ReadProcessMemory 失败 addr=0x{addr:X} size={size} "
            f"read={read_count.value} err={ctypes.get_last_error()}"
        )
    return buf.raw


def _split_page_spans(addr: int, size: int) -> list[tuple[int, int]]:
    """把 [addr, addr+size) 按 4KB 页边界拆分，确保跨页修改时各自保存与恢复原页保护。"""
    spans: list[tuple[int, int]] = []
    cur = addr
    end = addr + size
    while cur < end:
        page_end = ((cur // PAGE_SIZE) + 1) * PAGE_SIZE
        chunk_end = min(end, page_end)
        spans.append((cur, chunk_end - cur))
        cur = chunk_end
    return spans


def write_protected_bytes(h_proc: int, addr: int, payload: bytes) -> None:
    """
    安全写入只读/可执行页：
    - 跨页时分页保存与恢复原保护属性；
    - 严格校验恢复 VirtualProtectEx 的返回值，不静默吞错。
    """
    size = len(payload)
    if size == 0:
        return
    spans = _split_page_spans(addr, size)
    saved_prots: list[tuple[int, int, int]] = []
    write_exc: Optional[Exception] = None
    restore_errors: list[str] = []

    try:
        for span_addr, span_len in spans:
            old_prot = wintypes.DWORD(0)
            if not kernel32.VirtualProtectEx(
                h_proc,
                ctypes.c_void_p(span_addr),
                span_len,
                PAGE_EXECUTE_READWRITE,
                ctypes.byref(old_prot),
            ):
                raise OSError(
                    f"VirtualProtectEx(RWX) 失败 addr=0x{span_addr:X} len={span_len} "
                    f"err={ctypes.get_last_error()}"
                )
            saved_prots.append((span_addr, span_len, int(old_prot.value)))

        written = ctypes.c_size_t(0)
        buf = ctypes.create_string_buffer(payload, size)
        ok = kernel32.WriteProcessMemory(
            h_proc, ctypes.c_void_p(addr), buf, size, ctypes.byref(written)
        )
        if not ok or written.value != size:
            raise OSError(
                f"WriteProcessMemory 失败 addr=0x{addr:X} written={written.value}/{size} "
                f"err={ctypes.get_last_error()}"
            )
    except Exception as exc:
        write_exc = exc
    finally:
        for span_addr, span_len, orig_prot in reversed(saved_prots):
            dummy = wintypes.DWORD(0)
            if not kernel32.VirtualProtectEx(
                h_proc,
                ctypes.c_void_p(span_addr),
                span_len,
                orig_prot,
                ctypes.byref(dummy),
            ):
                restore_errors.append(
                    f"addr=0x{span_addr:X} len={span_len} orig=0x{orig_prot:X} "
                    f"err={ctypes.get_last_error()}"
                )

    if write_exc is not None and restore_errors:
        raise OSError(
            f"{write_exc}；且恢复页保护失败: {'; '.join(restore_errors)}"
        ) from write_exc
    if write_exc is not None:
        raise write_exc
    if restore_errors:
        raise OSError(f"写入完成但恢复页保护失败: {'; '.join(restore_errors)}")


def patch_memory_targets(
    h_proc: int,
    base_addr: int,
    module_size: int,
    sites: Iterable[PatchSite],
    source_ver: int,
    target_ver: int,
    logger: logging.Logger,
    suspend_process: bool = True,
    text_rva_bounds: Optional[tuple[int, int]] = None,
) -> tuple[int, int]:
    """
    核心内存修补引擎（可独立单元测试）。
    1. 校验每个 PatchSite 的字段、rva == ctx_rva + imm_rel_offset、模块与 .text 边界；
    2. 可选挂起进程，确保修改 .text 时不会有线程读到半截指令；
    3. 阶段 A：先只读校验全部上下文，任一不符则 0 字节写入直接报错；
    4. 阶段 B：每次尝试写入前先登记回滚清单，逐处写入并回读核验；
       中途写入/回读失败时自动逆序回滚全部已尝试地址（含当前地址）并回读确认；
    5. 严格检查 FlushInstructionCache 与 NtResumeProcess 返回值，不吞错。

    返回: (新写入处数, 本就已是目标版本的处数)
    """
    site_list = list(sites)
    if not site_list:
        raise RuntimeError("没有待修补的目标偏移列表。")

    old_bytes = struct.pack("<I", source_ver)
    new_bytes = struct.pack("<I", target_ver)

    validated: list[tuple[PatchSite, bytes]] = []
    for s in site_list:
        expected_old_ctx = validate_patch_site(s, text_rva_bounds=text_rva_bounds)
        if s.ctx_rva + len(expected_old_ctx) > module_size:
            raise RuntimeError(
                f"偏移 #{s.index} 上下文窗口超出模块映射边界 "
                f"(ctx_rva=0x{s.ctx_rva:X}, len={len(expected_old_ctx)}, mod_size=0x{module_size:X})"
            )
        write_rva = s.ctx_rva + s.imm_rel_offset
        if write_rva + 4 > module_size:
            raise RuntimeError(
                f"偏移 #{s.index} 写入地址超出模块映射边界 (rva=0x{write_rva:X}, mod_size=0x{module_size:X})"
            )
        if expected_old_ctx[s.imm_rel_offset : s.imm_rel_offset + 4] != old_bytes:
            raise RuntimeError(f"缓存上下文与源版本号内部不一致（#{s.index}），拒绝写入。")
        validated.append((s, expected_old_ctx))

    suspended = False
    if suspend_process:
        status = ntdll.NtSuspendProcess(h_proc)
        if status != 0:
            raise OSError(f"NtSuspendProcess 失败 NTSTATUS=0x{status & 0xFFFFFFFF:08X}")
        suspended = True

    primary_exc: Optional[Exception] = None
    result: tuple[int, int] = (0, 0)
    try:
        # 阶段 A：全量只读上下文核验（一处不符，一字节不写）
        to_write: list[tuple[PatchSite, int, bytes]] = []
        already_patched = 0

        for s, expected_old_ctx in validated:
            expected_new_ctx = (
                expected_old_ctx[: s.imm_rel_offset]
                + new_bytes
                + expected_old_ctx[s.imm_rel_offset + 4 :]
            )
            actual_ctx = read_process_bytes(h_proc, base_addr + s.ctx_rva, len(expected_old_ctx))
            if actual_ctx == expected_old_ctx:
                # 严格从已校验窗口派生写入地址
                write_addr = base_addr + s.ctx_rva + s.imm_rel_offset
                orig_imm = actual_ctx[s.imm_rel_offset : s.imm_rel_offset + 4]
                to_write.append((s, write_addr, orig_imm))
            elif actual_ctx == expected_new_ctx:
                already_patched += 1
            else:
                raise RuntimeError(
                    f"内存上下文校验失败（#{s.index} RVA=0x{s.rva:X}）："
                    f"预期={expected_old_ctx.hex()} 实际={actual_ctx.hex()}，已中止写入。"
                )

        if not to_write:
            logger.info("全部 %d 处位置均已是目标版本，无需重复写入。", already_patched)
            result = (0, already_patched)
        else:
            # 阶段 B：写前登记回滚清单 -> 写入 -> 回读确认；失败时连同当前点一并逆序回滚并验证
            attempted: list[tuple[int, int, bytes]] = []
            try:
                for s, addr, orig_imm in to_write:
                    attempted.append((s.index, addr, orig_imm))
                    write_protected_bytes(h_proc, addr, new_bytes)
                    verify = read_process_bytes(h_proc, addr, 4)
                    if verify != new_bytes:
                        raise RuntimeError(
                            f"回读校验失败（#{s.index} addr=0x{addr:X}）：实际={verify.hex()}"
                        )
                if not kernel32.FlushInstructionCache(h_proc, None, 0):
                    raise OSError(f"FlushInstructionCache 失败 err={ctypes.get_last_error()}")
            except Exception as write_fail_exc:
                logger.error("写入、回读或刷新指令缓存失败，正在回滚 %d 处已尝试写入的内存...", len(attempted))
                rb_errors: list[str] = []
                for idx, rb_addr, orig_imm in reversed(attempted):
                    try:
                        write_protected_bytes(h_proc, rb_addr, orig_imm)
                        rb_verify = read_process_bytes(h_proc, rb_addr, 4)
                        if rb_verify != orig_imm:
                            rb_errors.append(
                                f"#{idx} 0x{rb_addr:X} 回读不符(actual={rb_verify.hex()})"
                            )
                    except Exception as rb_exc:
                        rb_errors.append(f"#{idx} 0x{rb_addr:X} 异常({rb_exc})")
                if not kernel32.FlushInstructionCache(h_proc, None, 0):
                    rb_errors.append(f"回滚后 FlushInstructionCache 失败(err={ctypes.get_last_error()})")
                if rb_errors:
                    raise RuntimeError(
                        f"{write_fail_exc}；且回滚存在异常: {'; '.join(rb_errors)}"
                    ) from write_fail_exc
                raise

            result = (len(attempted), already_patched)
    except Exception as exc:
        primary_exc = exc
    finally:
        resume_err: Optional[str] = None
        if suspended:
            r_status = ntdll.NtResumeProcess(h_proc)
            if r_status != 0:
                resume_err = f"NtResumeProcess 失败 NTSTATUS=0x{r_status & 0xFFFFFFFF:08X}"
                logger.error(resume_err)

        if primary_exc is not None and resume_err is not None:
            raise RuntimeError(f"{primary_exc}；且 {resume_err}") from primary_exc
        if primary_exc is not None:
            raise primary_exc
        if resume_err is not None:
            raise OSError(resume_err)

    return result


def patch_weixin_pid(
    pid: int,
    mod: ModuleInfo,
    expected_exe_path: Optional[Path],
    source_override: Optional[int],
    target_ver: int,
    exclude_indices: set[int],
    use_cache: bool,
    logger: logging.Logger,
) -> tuple[int, int]:
    dll_path = Path(mod.exe_path)
    _, reg_ver = read_weixin_registry()

    if source_override is not None:
        source_ver = source_override
        from_reg = False
    elif reg_ver is not None:
        source_ver = reg_ver
        from_reg = True
    else:
        raise RuntimeError(
            "无法从注册表读取源版本号，请通过 --source 0x... 显式指定当前微信版本十六进制值。"
        )

    _, file_ver_str = verify_version_consistency(dll_path, source_ver, from_reg, logger)

    if source_ver == target_ver:
        logger.info(
            "当前微信版本 %s (0x%08X) 与目标版本一致，无需修改内存。",
            file_ver_str,
            source_ver,
        )
        return 0, 0

    sites, unclassified, text_bounds = load_or_scan_sites(dll_path, source_ver, use_cache, logger)
    if unclassified:
        logger.warning(
            "检测到 %d 处未识别指令前缀的 .text 命中（已自动忽略，不修改）。",
            len(unclassified),
        )

    filtered_sites = [s for s in sites if s.index not in exclude_indices]
    if not (MIN_EXPECTED_HITS <= len(filtered_sites) <= MAX_EXPECTED_HITS):
        raise RuntimeError(
            f"有效命中数量异常（{len(filtered_sites)} 处，允许范围 {MIN_EXPECTED_HITS}~{MAX_EXPECTED_HITS}），"
            "为防止误改已拒绝写入。请先运行 --scan 检查。"
        )

    h_proc = kernel32.OpenProcess(PROCESS_PATCH_ACCESS, False, pid)
    if not h_proc:
        raise OSError(
            f"OpenProcess(PID={pid}) 失败, err={ctypes.get_last_error()}（请确认权限一致或未受保护）"
        )
    try:
        # 打开句柄后二次核对进程镜像路径与当前 Weixin.dll 映射，关闭 PID 复用窗口
        actual_img = get_process_image_path_from_handle(h_proc)
        if not actual_img:
            raise OSError(f"无法核对 PID={pid} 进程镜像路径, err={ctypes.get_last_error()}")
        if expected_exe_path is not None and normalize_win_path(actual_img) != normalize_win_path(
            expected_exe_path
        ):
            raise RuntimeError(
                f"PID={pid} 进程路径已变化（实际={actual_img}，预期={expected_exe_path}），拒绝写入。"
            )
        rechecked_mod, snap_err = get_module_info(pid, "Weixin.dll")
        if rechecked_mod is None or normalize_win_path(rechecked_mod.exe_path) != normalize_win_path(
            dll_path
        ):
            raise RuntimeError(
                f"打开句柄后二次核对 Weixin.dll 失败（PID={pid}, snap_err={snap_err}），拒绝写入。"
            )

        patched, already = patch_memory_targets(
            h_proc=h_proc,
            base_addr=rechecked_mod.base_addr,
            module_size=rechecked_mod.base_size,
            sites=filtered_sites,
            source_ver=source_ver,
            target_ver=target_ver,
            logger=logger,
            suspend_process=True,
            text_rva_bounds=text_bounds,
        )
        logger.info(
            "PID %d (%s, 0x%08X -> 0x%08X) 修补完成：新写入 %d 处，已存在 %d 处。",
            pid,
            file_ver_str,
            source_ver,
            target_ver,
            patched,
            already,
        )
        return patched, already
    finally:
        kernel32.CloseHandle(h_proc)


def find_loaded_main_processes(
    expected_exe_path: Optional[Path] = None,
) -> tuple[dict[int, ModuleInfo], int]:
    result: dict[int, ModuleInfo] = {}
    last_err = 0
    for pid in list_pids_by_name("Weixin.exe", expected_exe_path=expected_exe_path):
        mod, err = get_module_info(pid, "Weixin.dll")
        if mod is not None:
            result[pid] = mod
        elif err != 0:
            last_err = err
    return result, last_err


def cmd_scan(args: argparse.Namespace, logger: logging.Logger) -> int:
    exe_path = resolve_weixin_exe(args.exe)
    _, reg_ver = read_weixin_registry()

    if args.source is not None:
        source_ver = parse_hex_or_int(args.source)
        from_reg = False
    elif DEFAULT_SOURCE_VERSION_HEX is not None:
        source_ver = DEFAULT_SOURCE_VERSION_HEX
        from_reg = False
    elif reg_ver is not None:
        source_ver = reg_ver
        from_reg = True
    else:
        raise RuntimeError("注册表未找到 Version，请使用 --source 0x... 指定待扫描版本号。")

    dll_path = Path(args.dll).resolve() if args.dll else find_disk_weixin_dll(exe_path.parent, reg_ver)
    _, file_ver_str = verify_version_consistency(dll_path, source_ver, from_reg, logger)
    sites, unclassified, _ = load_or_scan_sites(dll_path, source_ver, use_cache=False, logger=logger)

    print(f"Weixin.exe     : {exe_path}")
    print(f"Weixin.dll     : {dll_path}")
    print(f"文件版本号     : {file_ver_str}")
    print(f"注册表 Version : {'0x%08X' % reg_ver if reg_ver is not None else '未找到'}")
    print(f"扫描目标值     : 0x{source_ver:08X}")
    print(f"已知指令命中   : {len(sites)} 处")
    for s in sites:
        print(
            f"  [#{s.index:02d}] file=0x{s.file_offset:08X}  rva=0x{s.rva:08X}  "
            f"op={s.opcode_hint:4s}  ctx={s.expected_ctx_hex}"
        )
    if unclassified:
        print(f"未归类 .text 命中: {len(unclassified)} 处 -> {[hex(x) for x in unclassified[:10]]}")
    return 0


def cmd_launch_or_attach(args: argparse.Namespace, logger: logging.Logger) -> int:
    target_ver = (
        parse_hex_or_int(args.target)
        if args.target is not None
        else DEFAULT_TARGET_VERSION_HEX
    )
    source_override = (
        parse_hex_or_int(args.source)
        if args.source is not None
        else DEFAULT_SOURCE_VERSION_HEX
    )
    exclude = set(DEFAULT_EXCLUDE_INDICES)
    if args.exclude:
        exclude.update(int(x.strip()) for x in args.exclude.split(",") if x.strip())

    exe_path = resolve_weixin_exe(args.exe)

    if args.attach:
        mains, last_err = find_loaded_main_processes(expected_exe_path=exe_path)
        if not mains:
            raise RuntimeError(
                f"未发现匹配 {exe_path} 且已加载 Weixin.dll 的主进程（last_win32_err={last_err}）。"
            )
        for pid, mod in mains.items():
            patch_weixin_pid(
                pid, mod, exe_path, source_override, target_ver, exclude, not args.no_cache, logger
            )
        return 0

    # 方案 1：快捷方式启动器（拉起 -> 等待 Weixin.dll -> 立即修补 -> 退出，0 后台常驻）
    existing_pids = list_pids_by_name("Weixin.exe", expected_exe_path=exe_path)

    logger.info("正在拉起微信: %s", exe_path)
    proc = subprocess.Popen([str(exe_path), "StartPort=30001", "RecvType=1", "CallBackURL=http://127.0.0.1:18998"],
        cwd=str(exe_path.parent),
        close_fds=True,
    )

    deadline = time.monotonic() + args.timeout
    target_pid: Optional[int] = None
    target_mod: Optional[ModuleInfo] = None
    last_snap_err = 0
    handed_off_logged = False

    while time.monotonic() < deadline:
        # 1. 优先检查自己直接拉起的 PID
        if proc.poll() is None:
            mod, err = get_module_info(proc.pid, "Weixin.dll")
            if mod is not None:
                target_pid = proc.pid
                target_mod = mod
                break
            if err == ERROR_ACCESS_DENIED:
                raise PermissionError(
                    f"枚举目标进程 PID={proc.pid} 模块被拒绝（ERROR_ACCESS_DENIED），请确认权限一致。"
                )
            if err != 0:
                last_snap_err = err

        # 2. 检查与目标 exe_path 匹配的新增 Weixin.exe 进程（兼容启动器转交子主进程）
        current_pids = list_pids_by_name("Weixin.exe", expected_exe_path=exe_path)
        new_pids = current_pids - existing_pids
        for pid in new_pids:
            mod, err = get_module_info(pid, "Weixin.dll")
            if mod is not None:
                target_pid = pid
                target_mod = mod
                break
            if err == ERROR_ACCESS_DENIED:
                raise PermissionError(
                    f"枚举新进程 PID={pid} 模块被拒绝（ERROR_ACCESS_DENIED），请确认权限一致。"
                )
            if err != 0:
                last_snap_err = err
        if target_pid is not None:
            break

        # 3. 若子进程已退出（单实例接管），持续在截止时间内轮询匹配同一 exe_path 的已有主进程
        if proc.poll() is not None and not new_pids:
            if not handed_off_logged:
                logger.info("检测到拉起进程已退出（可能触发单实例交接），继续在超时内检查同路径已有主进程...")
                handed_off_logged = True
            existing_mains, err = find_loaded_main_processes(expected_exe_path=exe_path)
            if err == ERROR_ACCESS_DENIED:
                raise PermissionError(
                    "枚举已有微信主进程模块被拒绝（ERROR_ACCESS_DENIED），请确认权限一致。"
                )
            if err != 0:
                last_snap_err = err
            if existing_mains:
                for pid, emod in existing_mains.items():
                    patch_weixin_pid(
                        pid,
                        emod,
                        exe_path,
                        source_override,
                        target_ver,
                        exclude,
                        not args.no_cache,
                        logger,
                    )
                return 0

        time.sleep(POLL_INTERVAL_SEC)

    if target_pid is None or target_mod is None:
        raise TimeoutError(
            f"在 {args.timeout:.1f} 秒内未检测到 {exe_path} 加载 Weixin.dll"
            f"（last_win32_err={last_snap_err}），修补超时。"
        )

    patch_weixin_pid(
        target_pid,
        target_mod,
        exe_path,
        source_override,
        target_ver,
        exclude,
        not args.no_cache,
        logger,
    )
    return 0


def cmd_create_shortcut(args: argparse.Namespace, logger: logging.Logger) -> int:
    exe_path = resolve_weixin_exe(args.exe)
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pythonw = Path(sys.executable)

    shortcut_name = args.shortcut_name or "微信 (兼容启动).lnk"
    if not shortcut_name.lower().endswith(".lnk"):
        shortcut_name += ".lnk"

    script_self = str(Path(__file__).resolve())
    argv_for_shortcut = [script_self, "--exe", str(exe_path)]
    if args.target is not None:
        argv_for_shortcut.extend(["--target", args.target])
    if args.source is not None:
        argv_for_shortcut.extend(["--source", args.source])
    if args.exclude:
        argv_for_shortcut.extend(["--exclude", args.exclude])
    shortcut_args = subprocess.list2cmdline(argv_for_shortcut)

    # 通过环境变量传参给固定 PowerShell 脚本，完全避免任何引号/特殊字符插值注入
    fixed_ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$desk = $ws.SpecialFolders('Desktop'); "
        "$lnkPath = Join-Path $desk $env:WL_SHORTCUT_NAME; "
        "$sc = $ws.CreateShortcut($lnkPath); "
        "$sc.TargetPath = $env:WL_TARGET_PATH; "
        "$sc.Arguments = $env:WL_ARGUMENTS; "
        "$sc.WorkingDirectory = $env:WL_WORKDIR; "
        "$sc.IconLocation = $env:WL_ICON_LOC; "
        "$sc.Description = '拉起微信并自动修补内存版本号（无后台常驻）'; "
        "$sc.Save(); "
        "Write-Output $lnkPath"
    )
    ps_env = os.environ.copy()
    ps_env["WL_SHORTCUT_NAME"] = shortcut_name
    ps_env["WL_TARGET_PATH"] = str(pythonw)
    ps_env["WL_ARGUMENTS"] = shortcut_args
    ps_env["WL_WORKDIR"] = str(SCRIPT_DIR)
    ps_env["WL_ICON_LOC"] = f"{exe_path},0"

    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", fixed_ps],
        capture_output=True,
        text=True,
        env=ps_env,
        check=True,
    )
    created_path = completed.stdout.strip() or str((Path.home() / "Desktop") / shortcut_name)
    logger.info("已创建桌面快捷方式: %s (Arguments=%s)", created_path, shortcut_args)
    print(f"已创建桌面快捷方式: {created_path}")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PC 微信 4.x 无常驻快捷方式启动器（精确 .text 上下文校验 + 失败回滚）"
    )
    p.add_argument("--scan", action="store_true", help="仅只读扫描磁盘 Weixin.dll，不修改任何内存")
    p.add_argument("--attach", action="store_true", help="附加到已运行的主进程修补（不启动新实例）")
    p.add_argument("--create-shortcut", action="store_true", help="在桌面创建无黑框微信图标快捷方式")
    p.add_argument("--shortcut-name", help="桌面快捷方式名称（默认: 微信 (兼容启动).lnk）")
    p.add_argument("--exe", help="手动指定 Weixin.exe 完整路径")
    p.add_argument("--dll", help="配合 --scan 使用：手动指定待扫描的 Weixin.dll 路径")
    p.add_argument("--source", help="手动覆盖源版本号（如 0xF254173B）")
    p.add_argument("--target", help=f"目标伪装版本号（默认 0x{DEFAULT_TARGET_VERSION_HEX:08X}）")
    p.add_argument("--exclude", help="排除某些扫描序号（逗号分隔，如 3,7）")
    p.add_argument("--timeout", type=float, default=DEFAULT_WAIT_TIMEOUT_SEC, help="等待 Weixin.dll 载入超时（秒）")
    p.add_argument("--no-cache", action="store_true", help="禁用本次 RVA 磁盘缓存")
    p.add_argument("--verbose", action="store_true", help="输出更详细的调试日志")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    logger: Optional[logging.Logger] = None
    try:
        parser = build_arg_parser()
        args = parser.parse_args(argv)
        logger = setup_logging(verbose=args.verbose)
        ensure_64bit_windows()
        if args.scan:
            return cmd_scan(args, logger)
        if args.create_shortcut:
            return cmd_create_shortcut(args, logger)
        return cmd_launch_or_attach(args, logger)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except Exception as exc:
        if logger is not None:
            logger.exception("执行失败: %s", exc)
        notify_user("微信兼容启动器失败", f"{exc}\n\n详细日志见：\n{LOG_FILE}", is_error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

