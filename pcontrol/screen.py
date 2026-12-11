"""Captura da tela: na placa de vídeo para o vídeo H.264 e em JPEG para o modo de imagens.

Usa a placa de vídeo (DXGI Desktop Duplication) quando dá: é rápida e só entrega quadro quando a
tela muda. Se não der (área de trabalho remota, driver antigo, tela girada), o modo de imagens usa
o GDI pelo mss. Cada monitor tem UMA duplicação e UMA sequência de quadros, dividida entre todos
que assistem: o JPEG lê a imagem da placa só quando precisa, e o vídeo a codifica de lá mesmo.
Tudo aqui roda numa única thread (`executor`): nem o mss nem os objetos do DXGI são thread-safe.
"""

import ctypes
import io
import logging
import time
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor

import mss
from PIL import Image

from . import dxgi

log = logging.getLogger("pcontrol")


def _boost_thread():
    """Prioridade alta para a thread de captura: o Windows a trata como tarefa de multimídia
    "Capture" (MMCSS), como fazem os programas de transmissão. Nunca falha: sem isso ela só fica
    com a prioridade normal."""
    try:
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        avrt.AvSetMmThreadCharacteristicsW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        task = wintypes.DWORD(0)
        if avrt.AvSetMmThreadCharacteristicsW("Capture", ctypes.byref(task)):
            return
    except (OSError, AttributeError):
        pass
    try:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentThread.restype = wintypes.HANDLE
        kernel32.SetThreadPriority.argtypes = (wintypes.HANDLE, ctypes.c_int)
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST
    except (OSError, AttributeError):
        pass


executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="captura", initializer=_boost_thread)

DXGI_RETRY_SECONDS = 5
GDI_IDLE_SECONDS = 0.1


class _Monitor:
    def __init__(self, rect: dict):
        self.rect = rect
        self.seq = 0  # sobe a cada quadro diferente, venha de onde vier
        self.size: tuple | None = None  # (largura, altura) do quadro atual
        self.image: Image.Image | None = None  # quadro em PIL (do GDI, ou lido da placa para o JPEG)
        self.image_seq = 0  # quadro a que `image` corresponde
        self.raw: bytes | None = None  # último quadro do GDI, para saber se mudou
        self.dupl: dxgi.Duplication | None = None
        self.gpu_seq = 0  # quadro que está no gpu_frame da duplicação (0 = nenhum)
        self.present_qpc = 0  # quando esse quadro apareceu na tela (QPC; 0 = veio do GDI)
        self.dxgi_retry_at = 0.0
        self.dxgi_error: str | None = None
        self.jpeg: tuple | None = None  # (seq, escala, qualidade, bytes): reaproveitado entre celulares

    def close(self):
        if self.dupl:
            self.dupl.close()
            self.dupl = None
        self.gpu_seq = 0


_sct = None
_monitors: list[_Monitor] = []
monitors_gen = 0  # muda quando a lista de monitores muda (web.py avisa os celulares)


def _mss():
    global _sct
    if _sct is None:
        _sct = mss.MSS()
    return _sct


def _key(rect):
    return rect["left"], rect["top"], rect["width"], rect["height"]


def list_monitors():
    """Relê os monitores (chamar quando um celular conecta ou a resolução muda)."""
    global _sct, monitors_gen
    if _sct is not None:
        _sct.close()
        _sct = None
    rects = _mss().monitors[1:]
    old = {_key(m.rect): m for m in _monitors}
    before = list(old)
    fresh = []
    for rect in rects:
        mon = old.pop(_key(rect), None) or _Monitor(rect)
        mon.rect = rect
        fresh.append(mon)
    for mon in old.values():
        mon.close()
    if [_key(m.rect) for m in fresh] != before:
        monitors_gen += 1
    _monitors[:] = fresh
    return [
        {
            "left": m["left"],
            "top": m["top"],
            "width": m["width"],
            "height": m["height"],
            "primary": bool(m.get("is_primary")),
        }
        for m in rects
    ]


def _monitor(index: int) -> _Monitor:
    if not _monitors:
        list_monitors()
    return _monitors[index] if 0 <= index < len(_monitors) else _monitors[0]


_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN, _SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN, _SM_CMONITORS = 76, 77, 78, 79, 80


def monitor_count() -> int:
    """Quantos monitores a última list_monitors() achou (0 se ainda não leu). Qualquer thread."""
    return len(_monitors)


def display_signature() -> tuple:
    """Assinatura barata da área de trabalho (posição e tamanho da tela virtual e nº de monitores).
    Muda quando a resolução ou os monitores mudam. Pode ser chamada de qualquer thread."""
    metric = _user32.GetSystemMetrics
    return tuple(metric(i) for i in (_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN, _SM_CXVIRTUALSCREEN,
                                     _SM_CYVIRTUALSCREEN, _SM_CMONITORS))


class _NotFound(dxgi.DxgiError):
    pass


def _open_dxgi(mon: _Monitor) -> dxgi.Duplication:
    r = mon.rect
    want = (r["left"], r["top"], r["left"] + r["width"], r["top"] + r["height"])
    items = dxgi.outputs()
    try:
        for adapter, output, rect, rotation in items:
            if rect == want:
                return dxgi.Duplication(adapter, output, rotation)
    finally:
        dxgi.close_outputs(items)
    raise _NotFound("monitor não encontrado no DXGI")


class SecureDesktopError(OSError):
    pass


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.OpenInputDesktop.restype = wintypes.HANDLE
_user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_user32.GetUserObjectInformationW.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
]
_user32.CloseDesktop.argtypes = [wintypes.HANDLE]
UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001


def secure_desktop() -> bool:
    """True quando a área de trabalho que recebe teclado e mouse não é a do usuário: aviso do UAC
    ou tela de bloqueio (desktop "Winlogon"). Um processo comum nem consegue abri-la.
    O Parsec contorna isso com um serviço que roda como SYSTEM; aqui só detectamos."""
    desk = _user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not desk:
        return True
    try:
        name = ctypes.create_unicode_buffer(64)
        needed = wintypes.DWORD()
        if not _user32.GetUserObjectInformationW(desk, UOI_NAME, name, ctypes.sizeof(name), ctypes.byref(needed)):
            return False
        return name.value.lower() != "default"
    finally:
        _user32.CloseDesktop(desk)


# --- sequência de quadros (compartilhada) ------------------------------------

def _gpu_frame_arrived(mon: _Monitor):
    mon.seq += 1
    mon.gpu_seq = mon.seq
    mon.present_qpc = mon.dupl.last_present_qpc
    mon.size = mon.dupl.size
    mon.image = None  # a imagem em PIL ficou velha; o JPEG lê de novo da placa se precisar


def _new_image(mon: _Monitor, img: Image.Image):
    mon.seq += 1
    mon.image = img
    mon.image_seq = mon.seq
    mon.size = img.size


def _has_image(mon: _Monitor) -> bool:
    """Dá para obter a imagem do quadro atual (`seq`)?"""
    if mon.image is not None and mon.image_seq == mon.seq:
        return True
    return mon.dupl is not None and mon.seq > 0 and mon.gpu_seq == mon.seq


def _lost(mon: _Monitor, exc):
    # Troca de resolução, tela de bloqueio, jogo em tela cheia... recria na próxima.
    log.info("captura pela placa de vídeo perdida: %s", exc)
    mon.close()
    mon.dxgi_retry_at = 0.0


def _open(mon: _Monitor):
    """Abre a duplicação do monitor (levanta OSError se não der)."""
    try:
        mon.dupl = _open_dxgi(mon)
    except OSError as exc:
        mon.dxgi_retry_at = time.monotonic() + DXGI_RETRY_SECONDS
        raise
    mon.gpu_seq = 0
    if mon.dxgi_error:
        log.info("captura pela placa de vídeo voltou")
    mon.dxgi_error = None


# --- modo de imagens (JPEG) --------------------------------------------------

def _gdi(mon: _Monitor, wait: float, force: bool = False) -> bool:
    shot = _mss().grab(mon.rect)
    raw = shot.bgra
    if raw == mon.raw and not force:
        time.sleep(min(wait, GDI_IDLE_SECONDS))
        return False
    mon.raw = raw
    _new_image(mon, Image.frombytes("RGB", shot.size, raw, "raw", "BGRX"))
    return True


def _capture(mon: _Monitor, wait: float) -> bool:
    """Traz um quadro novo do monitor. False se nada mudou em até `wait` segundos."""
    if mon.dupl is None and time.monotonic() >= mon.dxgi_retry_at:
        try:
            _open(mon)
        except OSError as exc:
            if str(exc) != mon.dxgi_error:
                log.info("captura pela placa de vídeo indisponível, usando GDI: %s", exc)
                mon.dxgi_error = str(exc)
    if mon.dupl is not None:
        try:
            got = mon.dupl.acquire(wait * 1000)
        except OSError as exc:
            _lost(mon, exc)
        else:
            if got:
                _gpu_frame_arrived(mon)
                return True
            if _has_image(mon):
                return False
            # Tela parada desde que a duplicação começou: o DXGI ainda não tem imagem; o GDI tem.
    if secure_desktop():
        # UAC ou tela de bloqueio: o GDI devolveria preto ou o último quadro, como se o PC
        # tivesse travado. Melhor avisar o celular (web.py mostra a mensagem).
        raise SecureDesktopError("o Windows está numa tela protegida (UAC ou bloqueio)")
    return _gdi(mon, wait, force=not _has_image(mon))


def _image(mon: _Monitor) -> Image.Image | None:
    """O quadro atual em PIL (lê da placa de vídeo só na primeira vez que alguém pede)."""
    if mon.image is not None and mon.image_seq == mon.seq:
        return mon.image
    if mon.dupl is not None and mon.seq > 0 and mon.gpu_seq == mon.seq:
        try:
            img = mon.dupl.read_image()
        except OSError as exc:
            _lost(mon, exc)
            return None
        mon.image, mon.image_seq = img, mon.seq
        return img
    return None


def _encode(img: Image.Image, scale: float, quality: int) -> bytes:
    if scale < 0.99:
        w, h = img.size
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        factor = int(1 / scale)
        if factor >= 2:
            img = img.reduce(factor)  # média de blocos inteiros: bem mais barato que só o resize
        img = img.resize(size, Image.Resampling.BOX)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def grab(index: int, scale: float, quality: int, last_seq: int, wait: float = 0.05):
    """Retorna (jpeg, seq, (largura, altura) do monitor).

    jpeg é None quando a tela não mudou desde `last_seq` (espera até `wait` segundos por mudança).
    last_seq=0 pede o quadro atual mesmo que a tela esteja parada.
    """
    mon = _monitor(index)
    have = _has_image(mon)
    if last_seq == 0 or mon.seq == last_seq or not have:
        _capture(mon, 0 if (last_seq == 0 and have) else wait)
    if mon.seq == last_seq or not _has_image(mon):
        return None, mon.seq, mon.size
    cached = mon.jpeg
    if cached and cached[:3] == (mon.seq, scale, quality):
        return cached[3], mon.seq, mon.size
    img = _image(mon)
    if img is None:
        return None, mon.seq, mon.size
    jpeg = _encode(img, scale, quality)
    mon.jpeg = (mon.seq, scale, quality, jpeg)
    return jpeg, mon.seq, img.size


# --- vídeo (a imagem fica na placa de vídeo) ---------------------------------

def gpu_monitor(index: int) -> tuple[int, _Monitor]:
    """(índice usado, monitor) com a duplicação aberta, para o vídeo.

    Levanta SecureDesktopError (UAC ou bloqueio), dxgi.UnsupportedError (tela girada, formato
    estranho) ou outro OSError (vale tentar de novo daqui a pouco).
    """
    if not _monitors:
        list_monitors()
    for attempt in range(2):
        if not _monitors:
            raise dxgi.DxgiError("nenhum monitor encontrado")
        # Índice que não existe mais (a página lembrou um monitor antigo): o mais próximo, como no /ws.
        index = max(0, min(index, len(_monitors) - 1))
        mon = _monitors[index]
        if mon.dupl is not None:
            return index, mon
        try:
            _open(mon)
        except dxgi.UnsupportedError:
            raise
        except _NotFound:
            if secure_desktop():
                raise SecureDesktopError("o Windows está numa tela protegida (UAC ou bloqueio)") from None
            if attempt:
                raise
            # A resolução ou os monitores mudaram: relê a lista e tenta de novo.
            list_monitors()
        except OSError:
            if secure_desktop():
                raise SecureDesktopError("o Windows está numa tela protegida (UAC ou bloqueio)") from None
            raise
        else:
            return index, mon
    raise _NotFound("monitor não encontrado no DXGI")


def gpu_acquire(mon: _Monitor, timeout_ms: float) -> bool:
    """Espera até `timeout_ms` por um quadro novo e o deixa no gpu_frame. True se veio quadro.
    Se a duplicação se perdeu, fecha-a e levanta o erro."""
    try:
        got = mon.dupl.acquire(timeout_ms)
    except OSError as exc:
        _lost(mon, exc)
        raise
    if got:
        _gpu_frame_arrived(mon)
    return got


def gpu_seed(mon: _Monitor) -> bool:
    """Duplicação recém-aberta com a tela parada ainda não tem imagem. Copia a tela pelo GDI para o
    gpu_frame, para o primeiro quadro do vídeo já mostrar a tela de verdade."""
    shot = _mss().grab(mon.rect)
    size = (shot.width, shot.height)
    if size != mon.dupl.size:
        return False
    mon.dupl.upload(shot.raw, *size)
    mon.seq += 1
    mon.gpu_seq = mon.seq
    mon.present_qpc = 0
    mon.size = size
    mon.image = None
    return True
