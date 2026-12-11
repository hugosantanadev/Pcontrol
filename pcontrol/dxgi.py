"""Captura da tela pela placa de vídeo (DXGI Desktop Duplication), só com ctypes.

Bem mais rápida que a captura por GDI e só entrega quadro quando a tela muda de verdade.
A imagem fica na placa de vídeo (`gpu_frame`): o vídeo H.264 (amf.py) a codifica dali mesmo, e o
modo de imagens (JPEG) só a copia para a memória quando precisa.
Todos os objetos daqui devem ser usados sempre pela mesma thread (a de captura).
"""

import ctypes
import itertools
import uuid
from ctypes import wintypes

from PIL import Image

HRESULT = ctypes.c_long
S_OK = 0
DXGI_ERROR_NOT_FOUND = ctypes.c_long(0x887A0002).value
DXGI_ERROR_WAIT_TIMEOUT = ctypes.c_long(0x887A0027).value
DXGI_ERROR_ACCESS_LOST = ctypes.c_long(0x887A0026).value

D3D_DRIVER_TYPE_UNKNOWN = 0
D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_SDK_VERSION = 7
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_USAGE_DEFAULT = 0
D3D11_USAGE_STAGING = 3
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_BIND_RENDER_TARGET = 0x20
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_FORMAT_B8G8R8A8_UNORM_SRGB = 91
BGRA_FORMATS = (DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_B8G8R8A8_UNORM_SRGB)
DXGI_MODE_ROTATION_UNSPECIFIED, DXGI_MODE_ROTATION_IDENTITY = 0, 1
DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020 = 12  # HDR10 na área de trabalho

# Índices na vtable
_DEVICE_CREATE_TEXTURE2D = 5
_CONTEXT_MAP, _CONTEXT_UNMAP = 14, 15
_CONTEXT_COPY_RESOURCE = 47
_CONTEXT_UPDATE_SUBRESOURCE = 48
_TEXTURE_GET_DESC = 10
_DUPL_GET_DESC, _DUPL_ACQUIRE, _DUPL_RELEASE_FRAME = 7, 8, 14
_OUTPUT1_DUPLICATE = 22
_OUTPUT6_GET_DESC1 = 27
_MULTITHREAD_SET_PROTECTED = 5


class DxgiError(OSError):
    pass


class UnsupportedError(DxgiError):
    """A tela não serve para o vídeo (girada, HDR, formato que não é BGRA): tentar de novo não resolve."""


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text):
        u = uuid.UUID(text)
        super().__init__(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))


IID_IDXGIFactory1 = GUID("770aae78-f26f-4dba-a829-253c83d1b387")
IID_IDXGIOutput1 = GUID("00cddea8-939b-4b83-a340-a685226666cc")
IID_IDXGIOutput6 = GUID("068346e8-aaec-4b84-add7-137f513f77a1")
IID_ID3D11Texture2D = GUID("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
IID_ID3D10Multithread = GUID("9b7e4e00-342c-4106-a19f-4f2704f689f0")


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", wintypes.WCHAR * 32),
        ("DesktopCoordinates", wintypes.RECT),
        ("AttachedToDesktop", wintypes.BOOL),
        ("Rotation", ctypes.c_uint),
        ("Monitor", wintypes.HMONITOR),
    ]


class DXGI_OUTPUT_DESC1(ctypes.Structure):
    _fields_ = [
        ("DeviceName", wintypes.WCHAR * 32),
        ("DesktopCoordinates", wintypes.RECT),
        ("AttachedToDesktop", wintypes.BOOL),
        ("Rotation", ctypes.c_uint),
        ("Monitor", wintypes.HMONITOR),
        ("BitsPerColor", ctypes.c_uint),
        ("ColorSpace", ctypes.c_uint),
        ("RedPrimary", ctypes.c_float * 2),
        ("GreenPrimary", ctypes.c_float * 2),
        ("BluePrimary", ctypes.c_float * 2),
        ("WhitePoint", ctypes.c_float * 2),
        ("MinLuminance", ctypes.c_float),
        ("MaxLuminance", ctypes.c_float),
        ("MaxFullFrameLuminance", ctypes.c_float),
    ]


class DXGI_RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", ctypes.c_uint), ("Denominator", ctypes.c_uint)]


class DXGI_MODE_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("RefreshRate", DXGI_RATIONAL),
        ("Format", ctypes.c_uint),
        ("ScanlineOrdering", ctypes.c_uint),
        ("Scaling", ctypes.c_uint),
    ]


class DXGI_OUTDUPL_DESC(ctypes.Structure):
    _fields_ = [("ModeDesc", DXGI_MODE_DESC), ("Rotation", ctypes.c_uint), ("DesktopImageInSystemMemory", wintypes.BOOL)]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_longlong),
        ("LastMouseUpdateTime", ctypes.c_longlong),
        ("AccumulatedFrames", ctypes.c_uint),
        ("RectsCoalesced", wintypes.BOOL),
        ("ProtectedContentMaskedOut", wintypes.BOOL),
        ("PointerPosition", wintypes.POINT),
        ("PointerVisible", wintypes.BOOL),
        ("TotalMetadataBufferSize", ctypes.c_uint),
        ("PointerShapeBufferSize", ctypes.c_uint),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint),
        ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint),
        ("SampleCount", ctypes.c_uint),
        ("SampleQuality", ctypes.c_uint),
        ("Usage", ctypes.c_uint),
        ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint),
        ("MiscFlags", ctypes.c_uint),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", ctypes.c_uint), ("DepthPitch", ctypes.c_uint)]


_dxgi = ctypes.WinDLL("dxgi")
_d3d11 = ctypes.WinDLL("d3d11")
_dxgi.CreateDXGIFactory1.argtypes = (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
_dxgi.CreateDXGIFactory1.restype = HRESULT
_d3d11.D3D11CreateDevice.argtypes = (
    ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
    ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
)
_d3d11.D3D11CreateDevice.restype = HRESULT

_protos: dict = {}


def _call(obj, index, *args, argtypes=(), restype=HRESULT):
    """Chama o método `index` da vtable de um objeto COM."""
    key = (index, restype, argtypes)
    proto = _protos.get(key)
    if proto is None:
        proto = _protos[key] = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return proto(vtable[index])(obj, *args)


def _check(hr, what):
    if hr != S_OK:
        raise DxgiError(f"{what} falhou (0x{hr & 0xFFFFFFFF:08X})")


def _release(obj):
    if obj:
        _call(obj, 2, restype=ctypes.c_ulong)


def _query(obj, iid) -> ctypes.c_void_p:
    out = ctypes.c_void_p()
    _check(_call(obj, 0, ctypes.byref(iid), ctypes.byref(out),
                 argtypes=(ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))), "QueryInterface")
    return out


def outputs():
    """[(adaptador, saída, (left, top, right, bottom), rotação)] das telas ligadas à área de trabalho.
    Quem chama precisa liberar adaptador e saída com close_outputs()."""
    factory = ctypes.c_void_p()
    _check(_dxgi.CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory)), "CreateDXGIFactory1")
    found = []
    try:
        i = 0
        while True:
            adapter = ctypes.c_void_p()
            hr = _call(factory, 12, i, ctypes.byref(adapter), argtypes=(ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)))
            if hr == DXGI_ERROR_NOT_FOUND:
                break
            _check(hr, "EnumAdapters1")
            i += 1
            j = 0
            while True:
                output = ctypes.c_void_p()
                hr = _call(adapter, 7, j, ctypes.byref(output), argtypes=(ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)))
                if hr == DXGI_ERROR_NOT_FOUND:
                    break
                j += 1
                if hr != S_OK:
                    continue
                desc = DXGI_OUTPUT_DESC()
                if _call(output, 7, ctypes.byref(desc), argtypes=(ctypes.POINTER(DXGI_OUTPUT_DESC),)) != S_OK or not desc.AttachedToDesktop:
                    _release(output)
                    continue
                r = desc.DesktopCoordinates
                _call(adapter, 1, restype=ctypes.c_ulong)  # AddRef: cada saída guarda o seu
                found.append((adapter, output, (r.left, r.top, r.right, r.bottom), desc.Rotation))
            _release(adapter)
    finally:
        _release(factory)
    return found


def close_outputs(items):
    for adapter, output, _rect, _rot in items:
        _release(output)
        _release(adapter)


def _protect(device, context) -> bool:
    """Liga a proteção do D3D11 para várias threads: o AMF usa o mesmo dispositivo nas threads dele."""
    for obj in (device, context):
        mt = ctypes.c_void_p()
        hr = _call(obj, 0, ctypes.byref(IID_ID3D10Multithread), ctypes.byref(mt),
                   argtypes=(ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)))
        if hr == S_OK and mt:
            try:
                _call(mt, _MULTITHREAD_SET_PROTECTED, True, argtypes=(wintypes.BOOL,), restype=wintypes.BOOL)
            finally:
                _release(mt)
            return True
    return False


def create_device(adapter=None) -> tuple[ctypes.c_void_p, ctypes.c_void_p]:
    """(dispositivo, contexto imediato) D3D11 na placa `adapter` (None = a padrão), com suporte a BGRA
    e protegido para várias threads. Quem chama libera os dois."""
    device, context = ctypes.c_void_p(), ctypes.c_void_p()
    driver = D3D_DRIVER_TYPE_UNKNOWN if adapter else D3D_DRIVER_TYPE_HARDWARE
    hr = S_OK
    for flags in (D3D11_CREATE_DEVICE_BGRA_SUPPORT, 0):
        hr = _d3d11.D3D11CreateDevice(adapter, driver, None, flags, None, 0, D3D11_SDK_VERSION,
                                      ctypes.byref(device), None, ctypes.byref(context))
        if hr == S_OK:
            break
    _check(hr, "D3D11CreateDevice")
    try:
        _protect(device, context)
    except BaseException:
        _release(context)
        _release(device)
        raise
    return device, context


def create_texture(device, width: int, height: int, staging: bool = False) -> ctypes.c_void_p:
    """Textura BGRA. Normal: fica na placa (o AMF lê dela). staging=True: para ler pela CPU."""
    if staging:
        desc = D3D11_TEXTURE2D_DESC(width, height, 1, 1, DXGI_FORMAT_B8G8R8A8_UNORM, 1, 0,
                                    D3D11_USAGE_STAGING, 0, D3D11_CPU_ACCESS_READ, 0)
    else:
        desc = D3D11_TEXTURE2D_DESC(width, height, 1, 1, DXGI_FORMAT_B8G8R8A8_UNORM, 1, 0, D3D11_USAGE_DEFAULT,
                                    D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET, 0, 0)
    texture = ctypes.c_void_p()
    _check(_call(device, _DEVICE_CREATE_TEXTURE2D, ctypes.byref(desc), None, ctypes.byref(texture),
                 argtypes=(ctypes.POINTER(D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))),
           "CreateTexture2D")
    return texture


def update_texture(context, texture, data, row_pitch: int):
    """Copia pixels BGRA da memória para a textura (UpdateSubresource)."""
    if isinstance(data, bytearray):
        data = (ctypes.c_char * len(data)).from_buffer(data)
    _call(context, _CONTEXT_UPDATE_SUBRESOURCE, texture, 0, None, data, row_pitch, 0,
          argtypes=(ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint),
          restype=None)


def _is_hdr(output) -> bool:
    """A área de trabalho dessa saída está em HDR (Windows 10 1803+)? Na dúvida, não."""
    out6 = ctypes.c_void_p()
    hr = _call(output, 0, ctypes.byref(IID_IDXGIOutput6), ctypes.byref(out6),
               argtypes=(ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)))
    if hr != S_OK or not out6:
        return False
    try:
        desc = DXGI_OUTPUT_DESC1()
        if _call(out6, _OUTPUT6_GET_DESC1, ctypes.byref(desc), argtypes=(ctypes.POINTER(DXGI_OUTPUT_DESC1),)) != S_OK:
            return False
        return desc.ColorSpace == DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020
    finally:
        _release(out6)


class Duplication:
    """Uma tela sendo duplicada.

    acquire() traz o quadro novo para `gpu_frame` (na placa de vídeo, sem passar pela CPU);
    read_image() o copia para um PIL.Image RGB; grab() faz os dois.
    """

    _ids = itertools.count(1)

    def __init__(self, adapter, output, rotation):
        if rotation not in (DXGI_MODE_ROTATION_UNSPECIFIED, DXGI_MODE_ROTATION_IDENTITY):
            raise UnsupportedError("tela girada")
        # Identifica este dispositivo: se a duplicação for recriada, o vídeo recria o codificador.
        self.uid = next(Duplication._ids)
        self.device = ctypes.c_void_p()
        self.context = ctypes.c_void_p()
        self.dupl = ctypes.c_void_p()
        self.gpu_frame = ctypes.c_void_p()  # cópia do último quadro, na placa de vídeo
        self.staging = ctypes.c_void_p()  # só para o modo de imagens (leitura pela CPU)
        self.size = (0, 0)
        self.format = DXGI_FORMAT_B8G8R8A8_UNORM  # formato do gpu_frame
        self.last_present_qpc = 0  # LastPresentTime (QPC) do quadro no gpu_frame
        self.hdr = False
        try:
            self.device, self.context = create_device(adapter)
            self.hdr = _is_hdr(output)
            output1 = _query(output, IID_IDXGIOutput1)
            try:
                _check(_call(output1, _OUTPUT1_DUPLICATE, self.device, ctypes.byref(self.dupl),
                             argtypes=(ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))), "DuplicateOutput")
            finally:
                _release(output1)
            desc = DXGI_OUTDUPL_DESC()
            _call(self.dupl, _DUPL_GET_DESC, ctypes.byref(desc), argtypes=(ctypes.POINTER(DXGI_OUTDUPL_DESC),),
                  restype=None)
            if desc.ModeDesc.Width and desc.ModeDesc.Height:
                self._ensure_frame(desc.ModeDesc.Width, desc.ModeDesc.Height)
        except BaseException:
            self.close()
            raise

    def close(self):
        for name in ("staging", "gpu_frame", "dupl", "context", "device"):
            obj = getattr(self, name)
            if obj:
                _release(obj)
                setattr(self, name, ctypes.c_void_p())

    def _ensure_frame(self, width, height):
        if self.gpu_frame and self.size == (width, height):
            return
        for name in ("staging", "gpu_frame"):
            _release(getattr(self, name))
            setattr(self, name, ctypes.c_void_p())
        self.size = (0, 0)
        self.gpu_frame = create_texture(self.device, width, height)
        self.size = (width, height)

    def acquire(self, timeout_ms) -> bool:
        """Espera até `timeout_ms` por um quadro novo e o copia para gpu_frame. True se veio quadro.
        Levanta DxgiError se a duplicação se perdeu (troca de resolução, tela de bloqueio, jogo em
        tela cheia): aí é preciso recriar."""
        info = DXGI_OUTDUPL_FRAME_INFO()
        resource = ctypes.c_void_p()
        hr = _call(self.dupl, _DUPL_ACQUIRE, max(0, int(timeout_ms)), ctypes.byref(info), ctypes.byref(resource),
                   argtypes=(ctypes.c_uint, ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(ctypes.c_void_p)))
        if hr == DXGI_ERROR_WAIT_TIMEOUT:
            return False
        _check(hr, "AcquireNextFrame")
        try:
            if info.LastPresentTime == 0:
                # Só o ponteiro do mouse mexeu (o cursor é desenhado no celular). O primeiro quadro
                # depois de criar a duplicação também vem assim, sem imagem.
                return False
            texture = _query(resource, IID_ID3D11Texture2D)
            try:
                desc = D3D11_TEXTURE2D_DESC()
                _call(texture, _TEXTURE_GET_DESC, ctypes.byref(desc), argtypes=(ctypes.POINTER(D3D11_TEXTURE2D_DESC),),
                      restype=None)
                if desc.Format not in BGRA_FORMATS:
                    raise UnsupportedError(f"formato de tela não suportado ({desc.Format})")
                self._ensure_frame(desc.Width, desc.Height)
                # Cópia dentro da placa de vídeo (UNORM e UNORM_SRGB são do mesmo grupo: pode).
                _call(self.context, _CONTEXT_COPY_RESOURCE, self.gpu_frame, texture,
                      argtypes=(ctypes.c_void_p, ctypes.c_void_p), restype=None)
            finally:
                _release(texture)
            self.last_present_qpc = info.LastPresentTime
            return True
        finally:
            _release(resource)
            _call(self.dupl, _DUPL_RELEASE_FRAME)

    def upload(self, data, width: int, height: int):
        """Põe uma imagem BGRA (da memória, ex.: captura pelo GDI) no gpu_frame."""
        if len(data) < width * height * 4:
            raise DxgiError("imagem menor que a tela")
        self._ensure_frame(width, height)
        update_texture(self.context, self.gpu_frame, data, width * 4)
        self.last_present_qpc = 0

    def read_image(self) -> Image.Image:
        """Cópia do gpu_frame num PIL.Image RGB novo."""
        if not self.gpu_frame:
            raise DxgiError("ainda não há imagem da tela")
        w, h = self.size
        if not self.staging:
            self.staging = create_texture(self.device, w, h, staging=True)
        _call(self.context, _CONTEXT_COPY_RESOURCE, self.staging, self.gpu_frame,
              argtypes=(ctypes.c_void_p, ctypes.c_void_p), restype=None)
        mapped = D3D11_MAPPED_SUBRESOURCE()
        _check(_call(self.context, _CONTEXT_MAP, self.staging, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped),
                     argtypes=(ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                               ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE))), "Map")
        try:
            buf = (ctypes.c_char * (mapped.RowPitch * h)).from_address(mapped.pData)
            # Com modo diferente do "raw" o Pillow copia os dados: seguro dar Unmap depois.
            img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", mapped.RowPitch, 1)
        finally:
            _call(self.context, _CONTEXT_UNMAP, self.staging, 0, argtypes=(ctypes.c_void_p, ctypes.c_uint), restype=None)
        return img

    def grab(self, timeout_ms: int) -> Image.Image | None:
        """Espera até `timeout_ms` por um quadro novo e o devolve como PIL.Image RGB, ou None se nada
        mudou. Levanta DxgiError se a duplicação se perdeu."""
        return self.read_image() if self.acquire(timeout_ms) else None


# --- prioridade na placa de vídeo ------------------------------------------------

IID_IDXGIDevice = GUID("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
VENDOR_NVIDIA = 0x10DE
_PRIORITY_CLASS = {"normal": 2, "alta": 4, "tempo real": 5}  # D3DKMT_SCHEDULINGPRIORITYCLASS
_gpu_priority = "normal"


class DXGI_ADAPTER_DESC(ctypes.Structure):
    _fields_ = [("Description", wintypes.WCHAR * 128), ("VendorId", wintypes.UINT), ("DeviceId", wintypes.UINT),
                ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", ctypes.c_int64)]


def gpu_vendor(device) -> int | None:
    """Fabricante (PCI vendor id) da placa do dispositivo D3D11."""
    dxgi_device = adapter = None
    try:
        dxgi_device = _query(device, IID_IDXGIDevice)
        adapter = ctypes.c_void_p()
        _check(_call(dxgi_device, 7, ctypes.byref(adapter), argtypes=(ctypes.POINTER(ctypes.c_void_p),)), "GetAdapter")
        desc = DXGI_ADAPTER_DESC()
        _check(_call(adapter, 8, ctypes.byref(desc), argtypes=(ctypes.POINTER(DXGI_ADAPTER_DESC),)), "GetDesc")
        return desc.VendorId
    except OSError:
        return None
    finally:
        _release(adapter)
        _release(dxgi_device)


def hags_enabled() -> bool:
    """Agendamento de GPU acelerado por hardware (HAGS) ligado no Windows."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers") as key:
            return winreg.QueryValueEx(key, "HwSchMode")[0] == 2
    except OSError:
        return False


def set_gpu_priority(level: str) -> str:
    """Classe de prioridade do agendador da GPU para este processo ("normal", "alta", "tempo real";
    pedir "tempo real" cai para "alta" se o Windows recusar). Devolve a classe que ficou.

    Captura, conversão de cor e codificação são poucos ms por quadro: com tempo real, um jogo
    deixando a GPU 97% ocupada atrasa bem menos o vídeo (a pior latência cai à metade; o quadro
    ainda espera o desenho do jogo em andamento) e o jogo não perdeu desempenho no teste."""
    global _gpu_priority
    if level == _gpu_priority:
        return level
    try:
        fn = ctypes.WinDLL("gdi32").D3DKMTSetProcessSchedulingPriorityClass
        fn.argtypes = (wintypes.HANDLE, ctypes.c_int)
        fn.restype = ctypes.c_long
        process = ctypes.windll.kernel32.GetCurrentProcess()
        for name in ((level, "alta") if level == "tempo real" else (level,)):
            if fn(process, _PRIORITY_CLASS[name]) == 0:
                _gpu_priority = name
                break
    except (OSError, AttributeError):
        pass
    return _gpu_priority


def gpu_priority() -> str:
    return _gpu_priority
