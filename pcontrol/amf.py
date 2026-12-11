"""Codificador H.264 da placa de vídeo AMD (AMF), usado direto do amfrt64.dll com ctypes.

A entrada é a textura da captura (D3D11, BGRA) no mesmo dispositivo da placa de vídeo: a imagem
nem passa pela CPU. Com os ajustes de latência mínima o pacote de cada quadro sai em ~4 ms e antes
de o próximo quadro entrar (nenhum quadro fica preso dentro do codificador).

Todas as chamadas devem vir da mesma thread (a de captura, screen.executor). As chamadas do ctypes
soltam o GIL, então a espera pelo codificador não trava o resto do servidor.
"""

import ctypes
import logging
import os
import threading
import time
from ctypes import wintypes

log = logging.getLogger("pcontrol")

# AMF_RESULT (core/Result.h), na ordem do enum.
_RESULTS = (
    "OK", "FAIL", "UNEXPECTED", "ACCESS_DENIED", "INVALID_ARG", "OUT_OF_RANGE", "OUT_OF_MEMORY",
    "INVALID_POINTER", "NO_INTERFACE", "NOT_IMPLEMENTED", "NOT_SUPPORTED", "NOT_FOUND",
    "ALREADY_INITIALIZED", "NOT_INITIALIZED", "INVALID_FORMAT", "WRONG_STATE", "FILE_NOT_OPEN",
    "NO_DEVICE", "DIRECTX_FAILED", "OPENCL_FAILED", "GLX_FAILED", "XV_FAILED", "ALSA_FAILED", "EOF",
    "REPEAT", "INPUT_FULL", "RESOLUTION_CHANGED", "RESOLUTION_UPDATED", "INVALID_DATA_TYPE",
    "INVALID_RESOLUTION", "CODEC_NOT_SUPPORTED", "SURFACE_FORMAT_NOT_SUPPORTED",
    "SURFACE_MUST_BE_SHARED", "DECODER_NOT_PRESENT", "DECODER_SURFACE_ALLOCATION_FAILED",
    "DECODER_NO_FREE_SURFACES", "ENCODER_NOT_PRESENT",
)
AMF_OK = 0
AMF_EOF = 23
AMF_REPEAT = 24
AMF_INPUT_FULL = 25

AMF_DX11_0 = 110
AMF_SURFACE_BGRA = 3
AMF_SURFACE_NV12 = 1
AMF_MEMORY_DX11 = 3
ENCODER_AVC = "AMFVideoEncoderVCE_AVC"
CONVERTER = "AMFVideoConverter"
CONVERTER_BICUBIC = 1
CONVERTER_709 = 1  # AMF_VIDEO_CONVERTER_COLOR_PROFILE_709 (faixa limitada, como o codificador faz sozinho)
MIN_VERSION = (1 << 48) | (4 << 32)  # 1.4.0.0: o que este arquivo conhece da vtable

OUTPUT_TIMEOUT = 1.0  # segundos esperando o pacote de um quadro antes de desistir
QUERY_TIMEOUT_MS = 50  # QueryOutput bloqueia até o pacote sair (em vez de girar em falso)
MAX_QP = 51  # o maior QP do H.264 (sem teto)

# Índices na vtable (versão C dos cabeçalhos; Release = 1 em todas as interfaces).
_RELEASE = 1
_QUERY_INTERFACE = 2
_SET_PROPERTY = 3
_GET_PROPERTY = 4
_FACTORY_CREATE_CONTEXT = 0
_FACTORY_CREATE_COMPONENT = 1
_CONTEXT_TERMINATE = 13
_CONTEXT_INIT_DX11 = 18
_CONTEXT_SURFACE_FROM_DX11 = 49
_COMPONENT_INIT = 17
_COMPONENT_TERMINATE = 19
_COMPONENT_SUBMIT = 22
_COMPONENT_QUERY = 23
_BUFFER_GET_SIZE = 24
_BUFFER_GET_NATIVE = 25

# Tipos do AMFVariantStruct
_V_BOOL, _V_INT64, _V_SIZE, _V_RATE = 1, 2, 5, 7


class AmfError(OSError):
    pass


class _Guid(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


_IID_AMFBuffer = _Guid(0xB04B7248, 0xB6F0, 0x4321, (ctypes.c_ubyte * 8)(0xB6, 0x91, 0xBA, 0xA4, 0x74, 0x0F, 0x9F, 0xCB))


class _Rate(ctypes.Structure):
    _fields_ = [("num", ctypes.c_uint32), ("den", ctypes.c_uint32)]


class _Size(ctypes.Structure):
    _fields_ = [("width", ctypes.c_int32), ("height", ctypes.c_int32)]


class _Value(ctypes.Union):
    _fields_ = [("boolValue", ctypes.c_bool), ("int64Value", ctypes.c_int64), ("doubleValue", ctypes.c_double),
                ("ptr", ctypes.c_void_p), ("rateValue", _Rate), ("sizeValue", _Size), ("raw", ctypes.c_ubyte * 16)]


class _Variant(ctypes.Structure):
    """AMFVariantStruct: {int tipo; 4 bytes de alinhamento; união de 16 bytes} = 24 bytes."""
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_int), ("u", _Value)]


assert ctypes.sizeof(_Variant) == 24


def _int(value) -> _Variant:
    v = _Variant()
    v.type = _V_INT64
    v.int64Value = int(value)
    return v


def _bool(value) -> _Variant:
    v = _Variant()
    v.type = _V_BOOL
    v.boolValue = bool(value)
    return v


def _size(width, height) -> _Variant:
    v = _Variant()
    v.type = _V_SIZE
    v.sizeValue = _Size(int(width), int(height))
    return v


def _rate(num, den=1) -> _Variant:
    v = _Variant()
    v.type = _V_RATE
    v.rateValue = _Rate(int(num), int(den))
    return v


_protos: dict = {}


def _vcall(obj, index, *args, argtypes=(), restype=ctypes.c_int):
    """Chama o método `index` da vtable de um objeto do AMF (AMF_STD_CALL; no x64 é a convenção única)."""
    key = (index, restype, argtypes)
    proto = _protos.get(key)
    if proto is None:
        proto = _protos[key] = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return proto(vtable[index])(obj, *args)


def _release(obj):
    if obj:
        try:
            _vcall(obj, _RELEASE, restype=ctypes.c_long)
        except OSError:
            log.exception("AMF: falha ao liberar um objeto")


def result_name(code: int) -> str:
    return _RESULTS[code] if 0 <= code < len(_RESULTS) else str(code)


def _ok(code, what):
    if code != AMF_OK:
        raise AmfError(f"{what} falhou ({result_name(code)})")


def _version_text(v: int) -> str:
    return f"{v >> 48}.{(v >> 32) & 0xFFFF}.{(v >> 16) & 0xFFFF}"


# --- carga do runtime --------------------------------------------------------

_lock = threading.Lock()
_factory = ctypes.c_void_p()  # AMFFactory não tem contagem de referência: vale até o fim do processo
_lib = None
_status: bool | None = None
_reason = ""


def _load():
    global _lib
    path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "amfrt64.dll")
    try:
        # Caminho completo: nunca carregar uma DLL com esse nome de outra pasta.
        lib = ctypes.WinDLL(path)
        query, init = lib.AMFQueryVersion, lib.AMFInit
    except (OSError, AttributeError):
        raise AmfError("o driver da AMD com o codificador de vídeo (AMF) não está instalado") from None
    query.argtypes = (ctypes.POINTER(ctypes.c_uint64),)
    query.restype = ctypes.c_int
    init.argtypes = (ctypes.c_uint64, ctypes.POINTER(ctypes.c_void_p))
    init.restype = ctypes.c_int
    version = ctypes.c_uint64()
    _ok(query(ctypes.byref(version)), "AMFQueryVersion")
    if version.value < MIN_VERSION:
        raise AmfError(f"driver da AMD antigo demais (AMF {_version_text(version.value)})")
    _ok(init(version.value, ctypes.byref(_factory)), "AMFInit")
    if not _factory:
        raise AmfError("AMFInit não devolveu a fábrica")
    _lib = lib
    return _version_text(version.value)


def available() -> bool:
    """O AMF funciona neste PC? A primeira chamada carrega o runtime; depois fica guardado."""
    global _status, _reason
    with _lock:
        if _status is None:
            try:
                version = _load()
            except OSError as exc:
                _status, _reason = False, str(exc) or exc.__class__.__name__
                log.info("vídeo rápido indisponível: %s", _reason)
            else:
                _status = True
                log.info("codificador de vídeo da placa (AMF %s) disponível", version)
        return _status


def known() -> bool | None:
    """Resultado de available() se já foi testado (None se não). Não espera a thread de captura."""
    return _status


def reason() -> str:
    """Por que o AMF não funciona (vazio se funciona ou ainda não foi testado)."""
    return _reason


# --- codificador -------------------------------------------------------------

class H264Encoder:
    """Codificador H.264 de latência mínima sobre o dispositivo D3D11 da captura.

    Perfil High, sem quadros B, 1 quadro de referência, POC tipo 2 e taxa constante (CBR) com
    buffer de 2 quadros: o celular pode mostrar cada quadro assim que ele chega.
    """

    def __init__(self, device, width: int, height: int, fps: int, bitrate: int, source: tuple | None = None):
        """source = tamanho da textura da tela quando ele é diferente de width x height: aí a placa
        de vídeo reduz a imagem (AMFVideoConverter, BGRA -> NV12) antes de codificar."""
        if not available():
            raise AmfError(_reason)
        self.width, self.height = int(width), int(height)
        self.source = tuple(source) if source and tuple(source) != (self.width, self.height) else None
        self._conv = ctypes.c_void_p()
        self.fps, self.bitrate = int(fps), int(bitrate)
        self._init_fps = self.fps  # FrameRate gravado no codificador (ver set_rate)
        self._ctx = ctypes.c_void_p()
        self._enc = ctypes.c_void_p()
        self._blocking_query = False
        self._max_qp = MAX_QP  # MaxQP atual (as repetições de refino baixam; o resto usa o normal)
        self._qp_ok = True  # o driver aceita mudar o MaxQP com o codificador rodando
        device = device if isinstance(device, ctypes.c_void_p) else ctypes.c_void_p(device)
        try:
            _ok(_vcall(_factory, _FACTORY_CREATE_CONTEXT, ctypes.byref(self._ctx),
                       argtypes=(ctypes.POINTER(ctypes.c_void_p),)), "CreateContext")
            _ok(_vcall(self._ctx, _CONTEXT_INIT_DX11, device, AMF_DX11_0,
                       argtypes=(ctypes.c_void_p, ctypes.c_int)), "InitDX11")
            _ok(_vcall(_factory, _FACTORY_CREATE_COMPONENT, self._ctx, ENCODER_AVC, ctypes.byref(self._enc),
                       argtypes=(ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p))),
                "CreateComponent")
            if self.source:
                self._make_converter()
            self._configure()
            _ok(_vcall(self._enc, _COMPONENT_INIT, AMF_SURFACE_NV12 if self.source else AMF_SURFACE_BGRA,
                       self.width, self.height, argtypes=(ctypes.c_int, ctypes.c_int32, ctypes.c_int32)), "Init")
        except BaseException:
            self.close()
            raise

    @property
    def size(self):
        return self.width, self.height

    def _set(self, obj, name, value) -> bool:
        code = _vcall(obj, _SET_PROPERTY, name, value, argtypes=(ctypes.c_wchar_p, _Variant))
        if code != AMF_OK:
            # Cada driver aceita um conjunto um pouco diferente: segue sem essa propriedade.
            log.info("AMF: propriedade %s recusada (%s)", name, result_name(code))
        return code == AMF_OK

    def _configure(self):
        fps, bitrate = self.fps, self.bitrate
        mbs = ((self.width + 15) // 16) * ((self.height + 15) // 16)
        # 5.1 vai até 1080p a 120 fps; acima disso (fps ou resolução), 5.2.
        level = 52 if fps > 120 or mbs * fps > 983_040 else 51
        enc = self._enc
        self._set(enc, "Usage", _int(1))  # ULTRA_LOW_LATENCY. Primeiro: ele redefine todos os padrões.
        self._set(enc, "Profile", _int(100))  # High
        self._set(enc, "ProfileLevel", _int(level))
        self._set(enc, "QualityPreset", _int(1))  # SPEED
        self._set(enc, "LowLatencyInternal", _bool(True))  # POC tipo 2: o celular mostra na hora
        self._set(enc, "BPicturesPattern", _int(0))
        self._set(enc, "MaxNumRefFrames", _int(1))
        self._set(enc, "RateControlMethod", _int(1))  # CBR
        self._set(enc, "TargetBitrate", _int(bitrate))
        self._set(enc, "PeakBitrate", _int(bitrate))
        self._set(enc, "VBVBufferSize", _int(bitrate * 2 // fps))
        self._set(enc, "FillerDataEnable", _bool(False))
        self._set(enc, "RateControlSkipFrameEnable", _bool(False))
        self._set(enc, "EnforceHRD", _bool(True))
        self._set(enc, "EnablePreAnalysis", _bool(False))
        self._set(enc, "EnableVBAQ", _bool(False))
        self._set(enc, "IDRPeriod", _int(0))  # quadro-chave só quando pedido
        self._set(enc, "HeaderInsertionSpacing", _int(0))
        self._set(enc, "FrameRate", _rate(fps))
        self._blocking_query = self._set(enc, "QueryTimeout", _int(QUERY_TIMEOUT_MS))
        self._qp_ok = self._set(enc, "MaxQP", _int(MAX_QP))

    def set_rate(self, fps: int | None = None, bitrate: int | None = None):
        """Muda o FPS e/ou a taxa de bits na hora, sem reiniciar o codificador e sem quadro-chave."""
        if not self._enc:
            return
        fps = self.fps if fps is None else int(fps)
        bitrate = self.bitrate if bitrate is None else int(bitrate)
        if (fps, bitrate) == (self.fps, self.bitrate):
            return
        # Trocar o FrameRate faz o AMF soltar um IDR (medido no driver 1.4.37). O orçamento de cada
        # quadro é TargetBitrate / FrameRate: então o FrameRate fica o do início e a taxa vai na
        # mesma proporção. O buffer continua sendo de 2 quadros no FPS de verdade.
        scaled = max(1, bitrate * self._init_fps // fps)
        enc = self._enc
        self._set(enc, "TargetBitrate", _int(scaled))
        self._set(enc, "PeakBitrate", _int(scaled))
        self._set(enc, "VBVBufferSize", _int(bitrate * 2 // fps))
        self.fps, self.bitrate = fps, bitrate

    def _limit_qp(self, qp: int):
        qp = max(0, min(MAX_QP, int(qp)))
        if qp != self._max_qp and self._qp_ok:
            if self._set(self._enc, "MaxQP", _int(qp)):
                self._max_qp = qp
            else:
                self._qp_ok = False  # driver não deixa: as repetições ficam só com o CBR

    def _make_converter(self):
        _ok(_vcall(_factory, _FACTORY_CREATE_COMPONENT, self._ctx, CONVERTER, ctypes.byref(self._conv),
                   argtypes=(ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p))),
            "CreateComponent(conversor)")
        conv = self._conv
        for name, value in (("OutputFormat", _int(AMF_SURFACE_NV12)), ("MemoryType", _int(AMF_MEMORY_DX11)),
                            ("OutputSize", _size(self.width, self.height)), ("ScaleType", _int(CONVERTER_BICUBIC)),
                            ("ColorProfile", _int(CONVERTER_709))):
            if not self._set(conv, name, value) and name in ("OutputFormat", "OutputSize"):
                raise AmfError(f"o conversor recusou {name}")
        sw, sh = self.source
        _ok(_vcall(conv, _COMPONENT_INIT, AMF_SURFACE_BGRA, sw, sh,
                   argtypes=(ctypes.c_int, ctypes.c_int32, ctypes.c_int32)), "Init(conversor)")

    def _scale(self, surface, deadline: float) -> ctypes.c_void_p:
        """Reduz a imagem na placa de vídeo: devolve a superfície NV12 no tamanho do vídeo."""
        _ok(_vcall(self._conv, _COMPONENT_SUBMIT, surface, argtypes=(ctypes.c_void_p,)), "SubmitInput(conversor)")
        out = ctypes.c_void_p()
        while True:
            code = _vcall(self._conv, _COMPONENT_QUERY, ctypes.byref(out), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
            if out:
                return out
            if code not in (AMF_OK, AMF_REPEAT):
                _ok(code, "QueryOutput(conversor)")
            if time.perf_counter() > deadline:
                raise AmfError("o conversor não devolveu a imagem")
            time.sleep(0.0002)

    def _mark_idr(self, surface):
        self._set(surface, "ForcePictureType", _int(2))  # IDR
        self._set(surface, "InsertSPS", _bool(True))
        self._set(surface, "InsertPPS", _bool(True))

    def _query(self, deadline: float) -> ctypes.c_void_p:
        """Espera o pacote do quadro enviado. REPEAT = ainda não saiu."""
        data = ctypes.c_void_p()
        while True:
            started = time.perf_counter()
            code = _vcall(self._enc, _COMPONENT_QUERY, ctypes.byref(data), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
            if data:
                return data
            if code not in (AMF_OK, AMF_REPEAT):
                raise AmfError(f"QueryOutput falhou ({result_name(code)})")
            now = time.perf_counter()
            if now >= deadline:
                raise AmfError("o codificador não devolveu o quadro")
            if not self._blocking_query and now - started < 0.0005:
                time.sleep(0.0005)  # driver sem QueryTimeout: não girar em falso

    def encode(self, texture, idr: bool = False, max_qp: int = 0) -> tuple[bytes, bool]:
        """Codifica a textura (ID3D11Texture2D BGRA do mesmo dispositivo). Devolve (unidade de acesso
        H.264 em Annex B, é_IDR). Com idr=True o quadro sai como IDR com SPS e PPS.

        max_qp limita a quantização só deste quadro (as repetições de tela parada: com o buffer de
        2 quadros o CBR deixa texto borrado, e um teto de QP força o quadro a ficar nítido). 0 = o
        normal (51, só o CBR decide). Muda só um parâmetro dinâmico: o SPS e o PPS não mudam."""
        if not self._enc:
            raise AmfError("codificador fechado")
        self._limit_qp(max_qp or MAX_QP)
        texture = texture if isinstance(texture, ctypes.c_void_p) else ctypes.c_void_p(texture)
        surface, data, buffer = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        stale = ctypes.c_void_p()
        try:
            _ok(_vcall(self._ctx, _CONTEXT_SURFACE_FROM_DX11, texture, ctypes.byref(surface), None,
                       argtypes=(ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)),
                "CreateSurfaceFromDX11Native")
            if self._conv:
                scaled = self._scale(surface, time.perf_counter() + OUTPUT_TIMEOUT)
                _release(surface)
                surface = scaled
            if idr:
                self._mark_idr(surface)
            code = _vcall(self._enc, _COMPONENT_SUBMIT, surface, argtypes=(ctypes.c_void_p,))
            if code == AMF_INPUT_FULL:
                # Não devia acontecer (cada quadro sai antes do próximo entrar). Esvazia uma vez;
                # se saiu um pacote velho ele é descartado, então este quadro vira IDR para o
                # celular não depender do quadro perdido.
                _vcall(self._enc, _COMPONENT_QUERY, ctypes.byref(stale), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
                if stale and not idr:
                    self._mark_idr(surface)
                    idr = True
                code = _vcall(self._enc, _COMPONENT_SUBMIT, surface, argtypes=(ctypes.c_void_p,))
            _ok(code, "SubmitInput")
            data = self._query(time.perf_counter() + OUTPUT_TIMEOUT)
            _ok(_vcall(data, _QUERY_INTERFACE, ctypes.byref(_IID_AMFBuffer), ctypes.byref(buffer),
                       argtypes=(ctypes.POINTER(_Guid), ctypes.POINTER(ctypes.c_void_p))), "QueryInterface(AMFBuffer)")
            size = _vcall(buffer, _BUFFER_GET_SIZE, restype=ctypes.c_size_t)
            native = _vcall(buffer, _BUFFER_GET_NATIVE, restype=ctypes.c_void_p)
            if not native or not size:
                raise AmfError("o codificador devolveu um quadro vazio")
            payload = ctypes.string_at(native, size)
            kind = _Variant()
            code = _vcall(buffer, _GET_PROPERTY, "OutputDataType", ctypes.byref(kind),
                          argtypes=(ctypes.c_wchar_p, ctypes.POINTER(_Variant)))
            is_idr = code == AMF_OK and kind.type == _V_INT64 and kind.int64Value == 0
            return payload, is_idr
        finally:
            for obj in (buffer, data, stale, surface):
                _release(obj)

    def close(self):
        """Encerra e libera o codificador, o conversor e o contexto. Pode ser chamado mais de uma vez."""
        enc, self._enc = self._enc, ctypes.c_void_p()
        conv, self._conv = getattr(self, "_conv", None) or ctypes.c_void_p(), ctypes.c_void_p()
        ctx, self._ctx = self._ctx, ctypes.c_void_p()
        for obj, terminate in ((enc, _COMPONENT_TERMINATE), (conv, _COMPONENT_TERMINATE), (ctx, _CONTEXT_TERMINATE)):
            if not obj:
                continue
            try:
                _vcall(obj, terminate)
            except OSError:
                log.exception("AMF: falha ao encerrar")
            _release(obj)

    @property
    def closed(self) -> bool:
        return not self._enc
