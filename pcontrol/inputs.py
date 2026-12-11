"""Mouse e teclado via SendInput (Win32)."""

import concurrent.futures
import ctypes
import functools
import logging
from ctypes import wintypes

log = logging.getLogger("pcontrol")

user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008
MAPVK_VK_TO_CHAR = 2
MAPVK_VK_TO_VSC_EX = 4

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.VkKeyScanW.argtypes = (wintypes.WCHAR,)
user32.VkKeyScanW.restype = ctypes.c_short
user32.VkKeyScanExW.argtypes = (wintypes.WCHAR, wintypes.HKL)
user32.VkKeyScanExW.restype = ctypes.c_short
user32.MapVirtualKeyExW.argtypes = (wintypes.UINT, wintypes.UINT, wintypes.HKL)
user32.MapVirtualKeyExW.restype = wintypes.UINT
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.c_void_p)
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
user32.GetKeyboardLayout.restype = wintypes.HKL
user32.ToUnicodeEx.argtypes = (wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte), wintypes.LPWSTR,
                               ctypes.c_int, wintypes.UINT, wintypes.HKL)
user32.ToUnicodeEx.restype = ctypes.c_int
user32.GetKeyState.argtypes = (ctypes.c_int,)
user32.GetKeyState.restype = ctypes.c_short

VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "shift": 0x10, "ctrl": 0x11, "alt": 0x12,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "space": 0x20, "pageup": 0x21, "pagedown": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E, "win": 0x5B, "menu": 0x5D,
    "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2, "mediaplay": 0xB3,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}

# Teclas que precisam da flag "extended" para não virarem as do teclado numérico.
EXTENDED = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5D,
    0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3,
}

# Teclas de mídia e volume vão só pelo VK (o Windows trata pelo VK; o scan code delas varia).
VK_ONLY = set(range(0xA6, 0xB8)) | {0x13}  # 0x13 = Pause (sequência E1 especial)

BUTTONS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def _send(inputs):
    if not inputs:
        return
    for start in range(0, len(inputs), 200):
        chunk = inputs[start:start + 200]
        arr = (INPUT * len(chunk))(*chunk)
        user32.SendInput(len(chunk), arr, ctypes.sizeof(INPUT))


def _mouse(flags, dx=0, dy=0, data=0):
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return inp


def virtual_screen():
    gm = user32.GetSystemMetrics
    return gm(SM_XVIRTUALSCREEN), gm(SM_YVIRTUALSCREEN), gm(SM_CXVIRTUALSCREEN), gm(SM_CYVIRTUALSCREEN)


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE),
                ("ptScreenPos", wintypes.POINT)]


user32.GetCursorInfo.argtypes = (ctypes.POINTER(CURSORINFO),)
user32.GetCursorInfo.restype = wintypes.BOOL
CURSOR_SHOWING = 0x1


def cursor_visible() -> bool:
    """O ponteiro está aparecendo? Jogos costumam escondê-lo; aí o celular também esconde."""
    info = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if not user32.GetCursorInfo(ctypes.byref(info)):
        return True  # na dúvida, mostra
    return bool(info.flags & CURSOR_SHOWING)


def cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def move_to(x, y) -> tuple[int, int]:
    """Move o cursor e devolve a posição de destino (já limitada à área de trabalho)."""
    left, top, width, height = virtual_screen()
    x = min(max(int(x), left), left + width - 1)
    y = min(max(int(y), top), top + height - 1)
    nx = round((x - left) * 65535 / max(width - 1, 1))
    ny = round((y - top) * 65535 / max(height - 1, 1))
    _send([_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)])
    return x, y


def move_by(dx, dy) -> tuple[int, int]:
    x, y = cursor_pos()
    return move_to(x + dx, y + dy)


def button(name, action):
    down, up = BUTTONS.get(name, BUTTONS["left"])
    if action == "down":
        _send([_mouse(down)])
    elif action == "up":
        _send([_mouse(up)])
    elif action == "double":
        _send([_mouse(down), _mouse(up), _mouse(down), _mouse(up)])
    else:
        _send([_mouse(down), _mouse(up)])


def scroll(dy=0, dx=0):
    inputs = []
    if dy:
        inputs.append(_mouse(MOUSEEVENTF_WHEEL, data=int(dy)))
    if dx:
        inputs.append(_mouse(MOUSEEVENTF_HWHEEL, data=int(dx)))
    _send(inputs)


# --- teclado ------------------------------------------------------------------------
# Jogos (raw input, DirectInput) leem o código de varredura da tecla física e ignoram o
# KEYEVENTF_UNICODE. Então tudo o que o layout do PC sabe digitar vai como tecla de verdade
# (scan code + VK, com Shift se precisar); só o resto (á pelo acento morto, emoji) vai como unicode.

def _layout():
    """Layout de teclado da janela em primeiro plano (é ela que recebe as teclas)."""
    hwnd = user32.GetForegroundWindow()
    thread = user32.GetWindowThreadProcessId(hwnd, None) if hwnd else 0
    return user32.GetKeyboardLayout(thread)


def _scan(vk: int, hkl=None) -> int:
    """Scan code com o prefixo E0 das teclas estendidas (0 = a tecla não tem)."""
    return _scan_in(vk, _layout() if hkl is None else hkl)


@functools.lru_cache(maxsize=1024)
def _scan_in(vk: int, hkl) -> int:
    return user32.MapVirtualKeyExW(vk, MAPVK_VK_TO_VSC_EX, hkl) & 0xFFFF


def _key(vk=0, up=False, scan=0, flags=0, hkl=None):
    if flags & KEYEVENTF_UNICODE:
        if up:
            flags |= KEYEVENTF_KEYUP
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.ki = KEYBDINPUT(0, scan, flags, 0, 0)
        return inp
    if vk and not scan and vk not in VK_ONLY:
        scan = _scan(vk, hkl)
    if scan:
        flags |= KEYEVENTF_SCANCODE
        if scan & 0xFF00 in (0xE000, 0xE100) or vk in EXTENDED:
            flags |= KEYEVENTF_EXTENDEDKEY
        scan &= 0xFF
    elif vk in EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    if up:
        flags |= KEYEVENTF_KEYUP
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return inp


@functools.lru_cache(maxsize=4096)
def _char_key_raw(ch: str, hkl) -> tuple[int, bool] | None:
    """(vk, precisa de Shift) no layout, sem contar o Caps Lock; None = vai como unicode."""
    res = user32.VkKeyScanExW(ch, hkl)
    if res == -1:
        return None
    vk, state = res & 0xFF, (res >> 8) & 0xFF
    if state & ~1:  # Ctrl/Alt (AltGr) ou estados especiais: unicode é mais seguro (não vira atalho)
        return None
    shift = bool(state & 1)
    if _dead(vk, shift, hkl):
        return None  # acento morto (~ ^ ´ ` ¨ no ABNT2): sozinho não sai o caractere
    return vk, shift


def _char_key(ch: str, hkl, caps: bool | None = None) -> tuple[int, bool] | None:
    """(vk, precisa de Shift) para digitar ch como tecla de verdade no layout; None = não dá (sem
    tecla, acento morto, AltGr): vai como unicode."""
    mapped = _char_key_raw(ch, hkl)
    if mapped is None:
        return None
    vk, shift = mapped
    if caps is None:
        caps = bool(user32.GetKeyState(VK["capslock"]) & 1)
    if caps and ch.isalpha():
        shift = not shift  # Caps Lock ligado inverte as letras
    return vk, shift


def _dead(vk: int, shift: bool, hkl) -> bool:
    """A tecla (com ou sem Shift) é um acento morto nesse layout?"""
    state = (ctypes.c_ubyte * 256)()
    if shift:
        state[VK["shift"]] = 0x80
    buf = ctypes.create_unicode_buffer(8)
    # flag 4: não mexe no estado de acento morto do teclado (Windows 10 1607+)
    return user32.ToUnicodeEx(vk, user32.MapVirtualKeyExW(vk, 0, hkl), state, buf, 8, 4, hkl) < 0


def _vk_for(name: str, hkl=None) -> tuple[int, list[int]]:
    """Converte o nome de uma tecla em (vk, modificadores extras necessários)."""
    name = name.lower()
    if name in VK:
        return VK[name], []
    if len(name) == 1 and len(name.encode("utf-16-le")) == 2:
        res = user32.VkKeyScanExW(name, hkl if hkl is not None else _layout())
        if res == -1:
            return 0, []
        vk, shift_state = res & 0xFF, (res >> 8) & 0xFF
        extra = []
        if shift_state & 1:
            extra.append(VK["shift"])
        return vk, extra
    return 0, []


def key_vk(name: str) -> int:
    """VK de uma tecla segurável ("w", "space", "shift"...); 0 = desconhecida. Sem Shift extra:
    segurar "w" num jogo é a tecla W, não "W maiúsculo". Caractere que só sai com AltGr: 0."""
    name = name.lower()
    if name in VK:
        return VK[name]
    if len(name) != 1 or len(name.encode("utf-16-le")) != 2:
        return 0
    res = user32.VkKeyScanExW(name, _layout())
    if res == -1 or (res >> 8) & 0xFE:
        return 0
    return res & 0xFF


# --- fila do teclado ----------------------------------------------------------------
# Tudo o que mexe no teclado roda numa thread só, na ordem em que chegou: digitar 5000 letras não
# trava o asyncio, e "segura Shift", "digita", "solta Shift" continuam nessa ordem.

_queue = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="teclado")
_taps: dict = {}  # dono -> (ficha, o que solta) da última letra digitada, ainda apertada


def run(fn, *args):
    """Põe fn(*args) na fila do teclado. Erros vão para o log (a fila continua)."""
    def safe():
        try:
            fn(*args)
        except Exception:
            log.exception("teclado: falha")
    try:
        return _queue.submit(safe)
    except RuntimeError:
        return None  # servidor fechando


def _release_tap(owner, token=None):
    tap = _taps.get(owner)
    if tap is not None and (token is None or tap[0] == token):
        del _taps[owner]
        _send(tap[1])


def release_tap(owner, token=None):
    """(Na fila) solta a letra que ficou apertada; com ficha, só se ainda for aquela."""
    _release_tap(owner, token)


def tap(owner, ch: str, token, skip: frozenset = frozenset()):
    """(Na fila) digita um caractere deixando a tecla apertada até release_tap: jogos que olham o
    teclado a cada quadro perdem um aperta-e-solta instantâneo. Sem tecla no layout: unicode."""
    _release_tap(owner)
    hkl = _layout()
    mapped = _char_key(ch, hkl) if len(ch.encode("utf-16-le")) == 2 and ch not in "\r\n\t\b" else None
    if mapped is None:
        _type(ch, hkl, skip)
        return
    vk, shift = mapped
    if vk in skip:
        return  # a tecla já está segurada (tecla de jogo): apertar e soltar a soltaria
    shift = shift and VK["shift"] not in skip
    down = ([_key(VK["shift"], hkl=hkl)] if shift else []) + [_key(vk, hkl=hkl)]
    up = [_key(vk, up=True, hkl=hkl)] + ([_key(VK["shift"], up=True, hkl=hkl)] if shift else [])
    _send(down)
    _taps[owner] = (token, up)


def key_state(name: str, down: bool) -> bool:
    vk = key_vk(name)
    if vk:
        send_vk(vk, down)
    return bool(vk)


def send_vk(vk: int, down: bool, owner=None):
    """(Na fila, ou direto) tecla de jogo descendo ou subindo."""
    if owner is not None:
        _release_tap(owner)
    _send([_key(vk, up=not down)])


def press(keys: list[str], repeat: int = 1, owner=None):
    """Pressiona uma combinação, ex.: ["ctrl", "shift", "esc"]."""
    if owner is not None:
        _release_tap(owner)
    hkl = _layout()
    vks = []
    for name in keys:
        vk, extra = _vk_for(name, hkl)
        for e in extra:
            if e not in vks:
                vks.append(e)
        if vk and vk not in vks:
            vks.append(vk)
    if not vks:
        return
    seq = []
    for _ in range(max(1, min(int(repeat), 500))):
        seq += [_key(vk, hkl=hkl) for vk in vks]
        seq += [_key(vk, up=True, hkl=hkl) for vk in reversed(vks)]
    _send(seq)


_NAMED = {"\n": "enter", "\t": "tab", "\b": "backspace"}


def type_text(text: str, owner=None, skip: frozenset = frozenset()):
    """Digita um texto. skip: VKs seguradas agora (teclas de jogo) — não são apertadas nem soltas."""
    if owner is not None:
        _release_tap(owner)
    _type(text, _layout(), skip)


def _type(text: str, hkl, skip: frozenset):
    caps = bool(user32.GetKeyState(VK["capslock"]) & 1)
    shift_vk = VK["shift"]
    shift_held = shift_vk in skip
    seq = []
    for ch in text:
        if ch == "\r":
            continue
        named = _NAMED.get(ch)
        if named:
            vk = VK[named]
            seq += [_key(vk, hkl=hkl), _key(vk, up=True, hkl=hkl)]
            continue
        mapped = _char_key(ch, hkl, caps) if len(ch.encode("utf-16-le")) == 2 else None
        if mapped:
            vk, shift = mapped
            if vk in skip:
                continue
            shift = shift and not shift_held
            if shift:
                seq.append(_key(shift_vk, hkl=hkl))
            seq += [_key(vk, hkl=hkl), _key(vk, up=True, hkl=hkl)]
            if shift:
                seq.append(_key(shift_vk, up=True, hkl=hkl))
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = int.from_bytes(units[i:i + 2], "little")
            seq.append(_key(scan=code, flags=KEYEVENTF_UNICODE))
            seq.append(_key(scan=code, flags=KEYEVENTF_UNICODE, up=True))
    _send(seq)
