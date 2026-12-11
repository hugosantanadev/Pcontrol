"""Som do PC para o celular: captura em loopback do WASAPI (o que está tocando na saída padrão),
Opus de 10 ms e pacotes tipo 2 no mesmo /ws/video do vídeo.

Uma thread só ("áudio", prioridade MMCSS "Pro Audio") captura e codifica para todas as conexões que
querem som; ela roda só enquanto houver alguma. Cada pacote vai para o asyncio com o instante (QPC)
da primeira amostra. Sem nada tocando, o Windows não entrega dados e nada é mandado; silêncio de
verdade por mais de 200 ms também para o envio até o som voltar.

Opus pelo PyAV (FFmpeg com libopus): RESTRICTED_LOWDELAY, CBR, complexidade 5, 128 ou 64 kbps.
"""

import array
import collections
import ctypes
import logging
import math
import os
import struct
import threading
import time
import uuid
from ctypes import wintypes
from fractions import Fraction

log = logging.getLogger("pcontrol")

RATE = 48000
CHANNELS = 2
FRAME = 480  # 10 ms
FRAME_US = FRAME / RATE * 1e6
SILENCE_FRAMES = 20  # 200 ms de silêncio verdadeiro: para de mandar
SILENCE_LEVEL = 1e-4  # -80 dBFS
POLL = 0.005  # o WASAPI entrega um pacote a cada 10 ms; olhar a cada 5 ms
DEVICE_CHECK = 0.5  # troca da saída padrão (fone plugado): reabre em até ~0,5 s
RETRY_FIRST = 0.3  # o dispositivo sumiu (fone tirado): tenta logo
RETRY = 2.0
GAP_US = 20_000  # dados que não emendam com os anteriores (mais de 20 ms): começa de novo
BITRATE_GOOD, BITRATE_BAD = 128_000, 64_000

# --- WASAPI por ctypes -------------------------------------------------------------

_ole32 = ctypes.OleDLL("ole32")
_ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
_ole32.CoTaskMemFree.restype = None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateEventW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

CLSCTX_ALL = 0x17
COINIT_MULTITHREADED = 0
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
WAIT_TIMEOUT_MS = 20  # sem som o evento não vem: confere inscritos e dispositivo assim mesmo
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_E_DEVICE_INVALIDATED = ctypes.c_long(0x88890004).value
WAVE_FORMAT_PCM, WAVE_FORMAT_IEEE_FLOAT, WAVE_FORMAT_EXTENSIBLE = 1, 3, 0xFFFE
E_NOTFOUND = ctypes.c_long(0x80070490).value


class _Guid(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text):
        u = uuid.UUID(text)
        super().__init__(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

    def __eq__(self, other):
        return bytes(self) == bytes(other)


CLSID_MMDeviceEnumerator = _Guid("bcde0395-e52f-467c-8e3d-c4579291692e")
IID_IMMDeviceEnumerator = _Guid("a95664d2-9614-4f35-a746-de8db63617e6")
IID_IAudioClient = _Guid("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
IID_IAudioCaptureClient = _Guid("c8adbd64-e71e-48a0-a4de-185c395cd317")
SUBTYPE_PCM = _Guid("00000001-0000-0010-8000-00aa00389b71")
SUBTYPE_FLOAT = _Guid("00000003-0000-0010-8000-00aa00389b71")


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1  # mmreg.h: 18 bytes, sem preenchimento
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("Format", WAVEFORMATEX), ("wValidBitsPerSample", wintypes.WORD),
                ("dwChannelMask", wintypes.DWORD), ("SubFormat", _Guid)]


_protos: dict = {}


def _call(obj, index, *args, argtypes=(), restype=ctypes.c_long):
    key = (index, restype, argtypes)
    proto = _protos.get(key)
    if proto is None:
        proto = _protos[key] = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return proto(vtable[index])(obj, *args)


def _release(obj):
    if obj:
        _call(obj, 2, restype=ctypes.c_ulong)


class AudioError(OSError):
    pass


def _check(hr, what):
    if hr < 0:
        raise AudioError(hr, f"{what} falhou (0x{hr & 0xFFFFFFFF:08X})")


_PP = ctypes.POINTER(ctypes.c_void_p)


class _Loopback:
    """Captura em loopback da saída padrão. Só na thread de áudio (COM inicializado nela)."""

    def __init__(self):
        self.enum = ctypes.c_void_p()
        self.device = ctypes.c_void_p()
        self.client = ctypes.c_void_p()
        self.capture = ctypes.c_void_p()
        self.device_id = None
        self.event = None  # avisado pelo Windows a cada período (10 ms) com dados novos
        try:
            _check(_ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None, CLSCTX_ALL,
                                           ctypes.byref(IID_IMMDeviceEnumerator), ctypes.byref(self.enum)),
                   "CoCreateInstance(MMDeviceEnumerator)")
            self.device_id = self.default_id()
            _check(_call(self.enum, 4, 0, 0, ctypes.byref(self.device),
                         argtypes=(ctypes.c_int, ctypes.c_int, _PP)), "GetDefaultAudioEndpoint")
            _check(_call(self.device, 3, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(self.client),
                         argtypes=(ctypes.POINTER(_Guid), wintypes.DWORD, ctypes.c_void_p, _PP)), "Activate")
            fmt_ptr = ctypes.c_void_p()
            _check(_call(self.client, 8, ctypes.byref(fmt_ptr), argtypes=(_PP,)), "GetMixFormat")
            try:
                self._read_format(fmt_ptr)
                self._initialize(fmt_ptr)
            finally:
                _ole32.CoTaskMemFree(fmt_ptr)
            _check(_call(self.client, 14, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(self.capture),
                         argtypes=(ctypes.POINTER(_Guid), _PP)), "GetService(IAudioCaptureClient)")
            _check(_call(self.client, 10), "Start")
        except BaseException:
            self.close()
            raise

    def _initialize(self, fmt_ptr):
        args = (ctypes.c_int, wintypes.DWORD, ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p)
        flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        hr = _call(self.client, 3, AUDCLNT_SHAREMODE_SHARED, flags, 500_000, 0, fmt_ptr, None, argtypes=args)
        if hr >= 0:
            self.event = _kernel32.CreateEventW(None, False, False, None)
            if self.event and _call(self.client, 13, self.event, argtypes=(wintypes.HANDLE,)) >= 0:
                return
            # Sem evento (Windows antigo): este cliente já foi inicializado; recomeça sem a flag.
            _release(self.client)
            self.client = ctypes.c_void_p()
            _check(_call(self.device, 3, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(self.client),
                         argtypes=(ctypes.POINTER(_Guid), wintypes.DWORD, ctypes.c_void_p, _PP)), "Activate")
        if self.event:
            _kernel32.CloseHandle(self.event)
            self.event = None
        _check(_call(self.client, 3, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK, 500_000, 0, fmt_ptr, None,
                     argtypes=args), "Initialize")

    def wait(self):
        """Espera dados novos (o evento do Windows ou, sem ele, 5 ms)."""
        if self.event:
            _kernel32.WaitForSingleObject(self.event, WAIT_TIMEOUT_MS)
        else:
            time.sleep(POLL)

    def _read_format(self, ptr):
        fmt = WAVEFORMATEX.from_address(ptr.value)
        tag, bits = fmt.wFormatTag, fmt.wBitsPerSample
        if tag == WAVE_FORMAT_EXTENSIBLE:
            ext = WAVEFORMATEXTENSIBLE.from_address(ptr.value)
            tag = WAVE_FORMAT_IEEE_FLOAT if ext.SubFormat == SUBTYPE_FLOAT else (
                WAVE_FORMAT_PCM if ext.SubFormat == SUBTYPE_PCM else 0)
        if tag == WAVE_FORMAT_IEEE_FLOAT and bits == 32:
            self.sample_fmt = "flt"
        elif tag == WAVE_FORMAT_PCM and bits in (16, 32):
            self.sample_fmt = "s16" if bits == 16 else "s32"
        else:
            raise AudioError(0, f"formato de áudio do Windows não suportado (tag {tag}, {bits} bits)")
        self.channels = fmt.nChannels
        self.rate = fmt.nSamplesPerSec
        self.block = fmt.nBlockAlign

    def default_id(self) -> str | None:
        dev = ctypes.c_void_p()
        hr = _call(self.enum, 4, 0, 0, ctypes.byref(dev), argtypes=(ctypes.c_int, ctypes.c_int, _PP))
        if hr < 0:
            return None
        try:
            text = ctypes.c_wchar_p()
            if _call(dev, 5, ctypes.byref(text), argtypes=(ctypes.POINTER(ctypes.c_wchar_p),)) < 0:
                return None
            try:
                return text.value
            finally:
                _ole32.CoTaskMemFree(ctypes.cast(text, ctypes.c_void_p))
        finally:
            _release(dev)

    def read(self):
        """Pacotes prontos: [(bytes, quadros, silencioso, qpc em µs)]."""
        out = []
        size = wintypes.UINT()
        while True:
            hr = _call(self.capture, 5, ctypes.byref(size), argtypes=(ctypes.POINTER(wintypes.UINT),))
            _check(hr, "GetNextPacketSize")
            if not size.value:
                return out
            data = ctypes.c_void_p()
            frames = wintypes.UINT()
            flags = wintypes.DWORD()
            qpc = ctypes.c_uint64()
            _check(_call(self.capture, 3, ctypes.byref(data), ctypes.byref(frames), ctypes.byref(flags), None,
                         ctypes.byref(qpc), argtypes=(_PP, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.DWORD),
                                                      ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64))), "GetBuffer")
            try:
                n = frames.value
                silent = bool(flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data.value
                raw = bytes(n * self.block) if silent else ctypes.string_at(data.value, n * self.block)
                out.append((raw, n, silent, qpc.value // 10))  # QPC em unidades de 100 ns
            finally:
                _call(self.capture, 4, frames.value, argtypes=(wintypes.UINT,))

    def close(self):
        if self.client:
            try:
                _call(self.client, 11)  # Stop
            except OSError:
                pass
        for name in ("capture", "client", "device", "enum"):
            obj = getattr(self, name)
            setattr(self, name, ctypes.c_void_p())
            _release(obj)
        if self.event:
            _kernel32.CloseHandle(self.event)
            self.event = None


class SineSource:
    """Fonte sintética (testes; PCONTROL_TEST_AUDIO=1): seno estéreo em tempo real, no formato da
    mixagem de sempre. Nada toca nos alto-falantes."""

    sample_fmt, channels, rate, block = "flt", 2, RATE, 8
    device_id = "teste"
    label = "a fonte de teste (seno)"

    def __init__(self, freq: float = 440.0, amp: float = 0.25, period: int = 480):
        self.freq, self.amp, self.period = freq, amp, period
        self.start = time.perf_counter()
        self.done = 0  # amostras já entregues
        # 1 s pronto (frequência inteira: emenda sem salto); ler custa só uma fatia, como o WASAPI
        k = 2 * math.pi * freq / self.rate
        values = [amp * math.sin(k * i) for i in range(self.rate)]
        self.table = struct.pack(f"<{2 * self.rate}f", *(v for v in values for _ in (0, 1)))

    def default_id(self):
        return self.device_id

    def wait(self):
        due = self.start + (self.done + self.period) / self.rate
        time.sleep(max(0.0, min(0.02, due - time.perf_counter())))

    def read(self):
        due = int((time.perf_counter() - self.start) * self.rate)
        out = []
        while due - self.done >= self.period:
            n = self.period
            at = self.start + self.done / self.rate
            pos = self.done % self.rate * 8
            raw = (self.table[pos:] + self.table)[:n * 8]
            out.append((raw, n, False, int(at * 1e6)))
            self.done += n
        return out

    def close(self):
        pass


# --- Opus ---------------------------------------------------------------------------

_av = None


def _load_av():
    global _av
    if _av is None:
        import av  # noqa: PLC0415  (pesado: só quando o som é usado)
        _av = av
    return _av


def warm():
    """Na subida do servidor, numa thread: importa o PyAV e cria um codificador uma vez. Sem isso a
    primeira conexão com som pagava ~120 ms de import segurando o GIL (o asyncio travava junto)."""
    try:
        enc = OpusEncoder(BITRATE_BAD)
        enc.encode(bytes(FRAME * 8))
        _Converter("s16", 2, 44100)  # carrega também o reamostrador
    except Exception as exc:  # sem PyAV: o som só não funciona, o resto segue
        log.info("áudio: Opus indisponível (%s)", exc)


class OpusEncoder:
    """Opus de 10 ms, 48 kHz estéreo, entrada float intercalada (o formato da mixagem do Windows)."""

    def __init__(self, bitrate: int):
        av = _load_av()
        self.bitrate = bitrate
        ctx = av.CodecContext.create("libopus", "w")
        ctx.sample_rate = RATE
        ctx.layout = "stereo"
        ctx.format = "flt"
        ctx.bit_rate = bitrate
        ctx.time_base = Fraction(1, RATE)
        # lowdelay = OPUS_APPLICATION_RESTRICTED_LOWDELAY (2,5 ms de atraso do codificador)
        ctx.options = {"application": "lowdelay", "frame_duration": "10", "vbr": "off", "compression_level": "5"}
        ctx.open()
        self.ctx = ctx
        head = bytes(ctx.extradata or b"")
        self.preskip = int.from_bytes(head[10:12], "little") if head[:8] == b"OpusHead" else 120
        self.pts = 0

    def encode(self, pcm: bytes) -> bytes | None:
        """480 amostras estéreo float32 intercaladas -> um pacote Opus."""
        frame = _av.AudioFrame(format="flt", layout="stereo", samples=FRAME)
        frame.sample_rate = RATE
        frame.time_base = Fraction(1, RATE)
        frame.pts = self.pts
        self.pts += FRAME
        frame.planes[0].update(pcm)
        packets = self.ctx.encode(frame)
        return bytes(packets[0]) if packets else None


class _Converter:
    """Qualquer formato da mixagem -> float32 estéreo 48 kHz em blocos de 10 ms, cada um com o QPC (µs)
    da sua primeira amostra. Um buraco nos dados (nada tocando por um tempo) recomeça a contagem."""

    def __init__(self, sample_fmt: str, channels: int, rate: int):
        av = _load_av()
        self.sample_fmt, self.channels, self.rate = sample_fmt, channels, rate
        self.direct = sample_fmt == "flt" and channels == 2 and rate == RATE
        self.layout = "stereo" if channels == 2 else av.AudioLayout(channels).name
        self.resampler = None if self.direct else av.AudioResampler(format="flt", layout="stereo", rate=RATE)
        self.buf = bytearray()
        self.head_us = 0.0  # instante da primeira amostra em buf
        self.end_us: float | None = None  # instante logo depois da última amostra recebida

    def push(self, raw: bytes, frames: int, qpc_us: int) -> int:
        """Devolve quantos blocos de 10 ms ficaram sem dados antes deste (buraco: nada tocando), para a
        contagem de blocos seguir o tempo de verdade."""
        if not frames:
            return 0
        if self.direct:
            data = raw
        else:
            frame = _av.AudioFrame(format=self.sample_fmt, layout=self.layout, samples=frames)
            frame.sample_rate = self.rate
            frame.planes[0].update(raw)
            data = b"".join(bytes(f.planes[0])[:f.samples * 8] for f in self.resampler.resample(frame))
        skipped = 0
        if self.end_us is None:
            self.head_us = float(qpc_us)  # começo
        else:
            gap = qpc_us - self.end_us
            if abs(gap) > GAP_US:
                # Voltou depois de um buraco: o resto do bloco anterior sai e a contagem pula o tempo parado.
                skipped = max(0, round(gap / FRAME_US))
                self.buf.clear()
                self.head_us = float(qpc_us)
            else:
                # Emenda: segue o relógio do PC (o da placa de som anda um pouco diferente).
                self.head_us += gap
        self.buf += data
        self.end_us = qpc_us + frames / self.rate * 1e6
        return skipped

    def chunks(self):
        size = FRAME * 8  # float32 x 2 canais
        while len(self.buf) >= size:
            chunk = bytes(self.buf[:size])
            del self.buf[:size]
            at = self.head_us
            self.head_us += FRAME_US
            yield chunk, int(at)


# --- a thread de áudio e quem ouve ------------------------------------------------------

class Packet:
    __slots__ = ("bitrate", "epoch", "index", "qpc_us", "data", "ready_us")

    def __init__(self, bitrate, epoch, index, qpc_us, data, ready_us):
        self.bitrate, self.epoch, self.index, self.qpc_us, self.data = bitrate, epoch, index, qpc_us, data
        self.ready_us = ready_us  # QPC (µs) em que o pacote ficou pronto


class Hub:
    """A captura compartilhada. subscribe(dono, taxa, entrega, loop): entrega(Packet) roda no asyncio.
    A thread existe só enquanto houver alguém inscrito."""

    def __init__(self, source_factory=None):
        self._source_factory = source_factory or _Loopback
        self._lock = threading.Lock()
        self._subs: dict = {}  # dono -> (taxa, entrega, loop)
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self.preskip = 120
        self.epochs: dict = {}  # taxa -> número da (re)criação do codificador
        self.index = 0  # blocos de 10 ms capturados desde que a thread começou
        self.stats = {"pacotes": 0, "cap_ms": collections.deque(maxlen=2000), "cpu": 0.0}
        self.error: str | None = None

    def subscribe(self, owner, bitrate: int, deliver, loop):
        with self._lock:
            self._subs[owner] = (bitrate, deliver, loop)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="áudio", daemon=True)
                self._thread.start()

    def unsubscribe(self, owner):
        with self._lock:
            self._subs.pop(owner, None)
        self._wake.set()

    def active(self) -> bool:
        with self._lock:
            return self._thread is not None

    def close(self, wait: float = 0.0):
        with self._lock:
            self._subs.clear()
            thread = self._thread
        self._wake.set()
        if wait and thread is not None:
            thread.join(wait)

    def _wanted(self):
        with self._lock:
            return list(self._subs.values())

    # --- thread ---

    def _run(self):
        mmcss = _mmcss_on()
        _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        failures = 0
        try:
            while True:
                with self._lock:
                    if not self._subs:
                        self._thread = None  # quem se inscrever depois disso cria outra thread
                        return
                self._wake.clear()
                try:
                    self._capture()
                    failures = 0
                except Exception as exc:  # dispositivo sumiu, driver... tenta de novo
                    failures += 1
                    if self.error != str(exc):
                        self.error = str(exc)
                        log.info("áudio: captura parou (%s); tentando de novo", exc)
                    self._wake.wait(RETRY_FIRST if failures == 1 else RETRY)
        finally:
            _ole32.CoUninitialize()
            _mmcss_off(mmcss)

    def _capture(self):
        source = self._source_factory()
        try:
            conv = _Converter(source.sample_fmt, source.channels, source.rate)
            encoders: dict = {}
            silent_run = 0
            next_check = time.monotonic() + DEVICE_CHECK
            cpu_from, wall_from = time.thread_time(), time.monotonic()
            log.info("áudio: capturando %s (%d Hz, %d canais, %s)", getattr(source, "label", "a saída padrão"),
                     source.rate, source.channels,
                     source.sample_fmt)
            self.error = None
            while True:
                subs = self._wanted()
                if not subs:
                    return
                wanted = {rate for rate, _, _ in subs}
                for rate in list(encoders):
                    if rate not in wanted:
                        del encoders[rate]  # ninguém mais nessa taxa; se voltar, é outro começo
                for raw, frames, _flag, qpc_us in source.read():
                    self.index += conv.push(raw, frames, qpc_us)
                for chunk, qpc_us in conv.chunks():
                    self.index += 1
                    silent_run = silent_run + 1 if _silent(chunk) else 0
                    if silent_run > SILENCE_FRAMES:
                        continue  # silêncio de verdade há mais de 200 ms: não manda nada
                    for rate in wanted:
                        enc = encoders.get(rate)
                        if enc is None:
                            enc = encoders[rate] = OpusEncoder(rate)
                            self.preskip = enc.preskip
                            self.epochs[rate] = self.epochs.get(rate, 0) + 1
                        data = enc.encode(chunk)
                        if not data:
                            continue
                        ready = time.perf_counter() * 1e6
                        packet = Packet(rate, self.epochs[rate], self.index, qpc_us, data, ready)
                        self.stats["pacotes"] += 1
                        self.stats["cap_ms"].append((ready - qpc_us) / 1000)
                        for r, deliver, loop in subs:
                            if r == rate:
                                _post(loop, deliver, packet)
                now = time.monotonic()
                if now >= next_check:
                    next_check = now + DEVICE_CHECK
                    if now - wall_from >= 5:
                        self.stats["cpu"] = (time.thread_time() - cpu_from) / (now - wall_from) * 100
                        cpu_from, wall_from = time.thread_time(), now
                    if source.default_id() != source.device_id:
                        log.info("áudio: a saída padrão mudou; reabrindo")
                        return
                source.wait()
        finally:
            source.close()


def _silent(chunk: bytes) -> bool:
    """Silêncio de verdade: nenhuma amostra acima de -80 dBFS (zeros, -0.0, ruído de arredondamento)."""
    values = array.array("f", chunk)
    return max(values) < SILENCE_LEVEL and min(values) > -SILENCE_LEVEL


def _post(loop, deliver, packet):
    try:
        loop.call_soon_threadsafe(deliver, packet)
    except RuntimeError:
        pass  # asyncio fechando


def _mmcss_on():
    try:
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        index = wintypes.DWORD(0)
        handle = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(index))
        return (avrt, handle) if handle else None
    except OSError:
        return None


def _mmcss_off(state):
    if state:
        avrt, handle = state
        avrt.AvRevertMmThreadCharacteristics.argtypes = (wintypes.HANDLE,)
        avrt.AvRevertMmThreadCharacteristics(handle)


hub = Hub(SineSource if os.environ.get("PCONTROL_TEST_AUDIO") == "1" else None)
