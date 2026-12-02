"""Replace pillow-heif's x265 encoder (libx265-*.dll, ~22 MB) with a tiny stub DLL.

libheif links libx265 so that it can *save* HEIC files. This program only reads them, and reading
goes through libde265. libheif imports just two functions from libx265:

    x265_api_get_NNN   - asked for only when an encoder is created (saving, libheif_info())
    x265_cleanup       - called once when libheif shuts down

The stub exports the same names; each returns 0 (no encoder available, nothing to clean up).
It is a minimal 64-bit PE DLL written byte by byte, so no C compiler is needed for the build.

Safety: the stub is used only if libheif imports nothing but those two functions. Any other import
(a newer pillow-heif) keeps the real library. On Windows the stub is also loaded and called once
before it is used. The built exe then opens a real HEIC file in its self-test.
"""
import os
import re
import shutil
import struct
import sys
import tempfile

SAFE_SYMBOLS = re.compile(r'^(x265_api_get_\d+|x265_cleanup)$')

_IMAGE_BASE = 0x180000000
_FILE_ALIGN = 0x200
_SECT_ALIGN = 0x1000
_TEXT_RVA = 0x1000
# xor eax, eax ; ret  - returns 0 / NULL, harmless for a void function too
_RETURN_ZERO = b'\x31\xC0\xC3'


def _align(n, a):
    return (n + a - 1) // a * a


# --- reading ----------------------------------------------------------------------------------

def pe_imports(data):
    """{dll name: [imported symbol names]} of a 64-bit PE file."""
    pe = struct.unpack_from('<I', data, 0x3C)[0]
    if data[pe:pe + 4] != b'PE\0\0':
        raise ValueError('not a PE file')
    nsec, = struct.unpack_from('<H', data, pe + 6)
    optsize, = struct.unpack_from('<H', data, pe + 20)
    opt = pe + 24
    if struct.unpack_from('<H', data, opt)[0] != 0x20B:
        raise ValueError('not a 64-bit PE file')
    imp_rva, = struct.unpack_from('<I', data, opt + 112 + 8)
    sections = []
    for i in range(nsec):
        o = opt + optsize + 40 * i
        vsize, va, rsize, raw = struct.unpack_from('<IIII', data, o + 8)
        sections.append((va, max(vsize, rsize), raw))

    def off(rva):
        for va, size, raw in sections:
            if va <= rva < va + size:
                return rva - va + raw
        raise ValueError(f'RVA {rva:#x} outside sections')

    def cstr(rva):
        o = off(rva)
        return data[o:data.index(b'\0', o)].decode('ascii')

    result = {}
    p = off(imp_rva) if imp_rva else None
    while p is not None:
        lookup, _, _, name_rva, thunks = struct.unpack_from('<IIIII', data, p)
        if not name_rva:
            break
        names, q = [], off(lookup or thunks)
        while True:
            entry, = struct.unpack_from('<Q', data, q)
            if not entry:
                break
            names.append(f'#{entry & 0xFFFF}' if entry >> 63 else cstr((entry & 0x7FFFFFFF) + 2))
            q += 8
        result[cstr(name_rva)] = names
        p += 20
    return result


def pe_exports(data):
    """Exported symbol names of a 64-bit PE file (used by the tests)."""
    pe = struct.unpack_from('<I', data, 0x3C)[0]
    nsec, = struct.unpack_from('<H', data, pe + 6)
    optsize, = struct.unpack_from('<H', data, pe + 20)
    opt = pe + 24
    exp_rva, = struct.unpack_from('<I', data, opt + 112)
    sections = []
    for i in range(nsec):
        o = opt + optsize + 40 * i
        vsize, va, rsize, raw = struct.unpack_from('<IIII', data, o + 8)
        sections.append((va, max(vsize, rsize), raw))

    def off(rva):
        for va, size, raw in sections:
            if va <= rva < va + size:
                return rva - va + raw
        raise ValueError(rva)
    d = off(exp_rva)
    count, names_rva = struct.unpack_from('<I', data, d + 24)[0], struct.unpack_from('<I', data, d + 32)[0]
    out = []
    for i in range(count):
        n = off(struct.unpack_from('<I', data, off(names_rva) + 4 * i)[0])
        out.append(data[n:data.index(b'\0', n)].decode('ascii'))
    return out


# --- writing ----------------------------------------------------------------------------------

def build_stub(dll_name, symbols):
    """Bytes of a 64-bit DLL named dll_name exporting `symbols`, each a function returning 0."""
    symbols = sorted(set(symbols))          # the export name table must be sorted
    body = bytearray()
    func_rva = {}
    for name in symbols:
        func_rva[name] = _TEXT_RVA + len(body)
        body += _RETURN_ZERO.ljust(16, b'\xCC')

    export_rva = _TEXT_RVA + len(body)
    n = len(symbols)
    eat_rva = export_rva + 40
    names_rva = eat_rva + 4 * n
    ords_rva = names_rva + 4 * n
    strings_rva = _align(ords_rva + 2 * n, 4)
    strings = bytearray()
    dll_name_rva = strings_rva + len(strings)
    strings += dll_name.encode('ascii') + b'\0'
    name_rvas = []
    for name in symbols:
        name_rvas.append(strings_rva + len(strings))
        strings += name.encode('ascii') + b'\0'
    export = struct.pack('<IIHHIIIIIII', 0, 0, 0, 0, dll_name_rva, 1, n, n, eat_rva, names_rva, ords_rva)
    export += b''.join(struct.pack('<I', func_rva[s]) for s in symbols)
    export += b''.join(struct.pack('<I', r) for r in name_rvas)
    export += b''.join(struct.pack('<H', i) for i in range(n))
    export = export.ljust(strings_rva - export_rva, b'\0') + strings
    body += export
    export_size = len(export)

    # One base-relocation block holding only padding entries: nothing needs fixing, and the
    # loader may place the DLL at any address (the code has no absolute addresses).
    body += b'\0' * (_align(len(body), 4) - len(body))
    reloc_rva = _TEXT_RVA + len(body)
    body += struct.pack('<IIHH', _TEXT_RVA, 12, 0, 0)
    reloc_size = 12

    raw_size = _align(len(body), _FILE_ALIGN)
    image_size = _TEXT_RVA + _align(len(body), _SECT_ALIGN)

    dos = bytearray(64)
    dos[0:2] = b'MZ'
    struct.pack_into('<I', dos, 0x3C, 64)
    coff = struct.pack('<HHIIIHH', 0x8664, 1, 0, 0, 0, 240,
                       0x0002 | 0x0020 | 0x2000)          # executable image, large address aware, DLL
    dirs = [(0, 0)] * 16
    dirs[0] = (export_rva, export_size)
    dirs[5] = (reloc_rva, reloc_size)
    opt = struct.pack('<HBBIIIII', 0x20B, 14, 0, raw_size, 0, 0, 0, _TEXT_RVA)
    opt += struct.pack('<QIIHHHHHHIIIIHH', _IMAGE_BASE, _SECT_ALIGN, _FILE_ALIGN, 6, 0, 0, 0, 6, 0, 0,
                       image_size, _FILE_ALIGN, 0, 2,
                       0x0020 | 0x0040 | 0x0100)          # high-entropy VA, dynamic base, NX
    opt += struct.pack('<QQQQII', 0x100000, 0x1000, 0x100000, 0x1000, 0, 16)
    opt += b''.join(struct.pack('<II', *d) for d in dirs)
    assert len(opt) == 240
    section = struct.pack('<8sIIIIIIHHI', b'.text', len(body), _TEXT_RVA, raw_size, _FILE_ALIGN, 0, 0, 0, 0,
                          0x60000020)                     # code, execute, read
    headers = (bytes(dos) + b'PE\0\0' + coff + opt + section).ljust(_FILE_ALIGN, b'\0')
    return headers + bytes(body).ljust(raw_size, b'\0')


# --- use in the PyInstaller spec ---------------------------------------------------------------

def _check_on_windows(path, symbols):
    """Load the stub under a temporary name and call every function once."""
    import ctypes
    folder = tempfile.mkdtemp()
    probe = os.path.join(folder, 'x265_stub_probe.dll')
    shutil.copyfile(path, probe)
    lib = ctypes.WinDLL(probe)
    try:
        for name in symbols:
            fn = getattr(lib, name)
            fn.restype = ctypes.c_void_p
            if fn(0):
                raise OSError(f'{name} returned non-zero')
    finally:
        ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(lib._handle))
        shutil.rmtree(folder, ignore_errors=True)


def stub_x265(toc, workdir, log=print):
    """Return the PyInstaller TOC with libx265-*.dll replaced by a stub when that is safe."""
    base = lambda entry: entry[0].replace('\\', '/').rsplit('/', 1)[-1].lower()
    x265 = [e for e in toc if base(e).startswith('libx265') and base(e).endswith('.dll')]
    heif = [e for e in toc if base(e).startswith('libheif') and base(e).endswith('.dll')]
    if len(x265) != 1 or len(heif) != 1:
        log(f'x265 stub: skipped (found {len(x265)} libx265 and {len(heif)} libheif)')
        return toc
    dll_name = x265[0][0].replace('\\', '/').rsplit('/', 1)[-1]
    with open(heif[0][1], 'rb') as f:
        imports = pe_imports(f.read())
    symbols = next((v for k, v in imports.items() if k.lower() == dll_name.lower()), None)
    if not symbols or not all(SAFE_SYMBOLS.match(s) for s in symbols):
        log(f'x265 stub: skipped, libheif imports {symbols!r} from {dll_name}; keeping the real library')
        return toc
    os.makedirs(workdir, exist_ok=True)
    path = os.path.join(workdir, dll_name)
    with open(path, 'wb') as f:
        f.write(build_stub(dll_name, symbols))
    if sys.platform == 'win32':
        try:
            _check_on_windows(path, symbols)
        except Exception as e:
            log(f'x265 stub: skipped, the stub did not load ({e}); keeping the real library')
            return toc
    log(f'x265 stub: {dll_name} replaced ({os.path.getsize(x265[0][1]) // 1024} KB -> '
        f'{os.path.getsize(path) // 1024 or 1} KB), exports {symbols}')
    return [(e[0], path, e[2]) if e is x265[0] else e for e in toc]
