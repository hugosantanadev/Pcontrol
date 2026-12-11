"""Tela ao vivo em vídeo H.264 pelo WebSocket /ws/video (app Android): bem menos atraso que o modo
de imagens.

Cada quadro é UMA tarefa na thread de captura (screen.executor): pega a tela nova (DXGI), que já
está na placa de vídeo, e a codifica com o AMF (~4 ms). O asyncio só decide quando capturar e manda
os bytes. O celular confirma cada quadro que sai do decodificador ("ack"); com isso o servidor
limita quantos quadros ficam a caminho (fila = atraso) e baixa a taxa de bits se a rede congestiona.

Protocolo, versão 1 (o contrato com o app Android):
- celular → PC, texto JSON: info, start, cfg, ack, idr, stop; pad (lote do controle físico), pad-off.
- PC → celular, texto JSON: hello, started, status, error, stats; pad (driver faltando), rumble.
- PC → celular, binário: cabeçalho de 16 bytes + UM quadro H.264 completo (Annex B, como o AMF o
  gerou). Byte 0 = 1; byte 1 = bit0 IDR (com SPS e PPS), bit1 repetição (mesma imagem codificada de
  novo); bytes 2-3 = 0; 4-7 = seq (big-endian, recomeça em 1 a cada "started"); 8-15 = quando a
  imagem apareceu na tela, em µs no relógio do time.perf_counter() (o celular ignora).
"""

import asyncio
import collections
import ctypes
import json
import logging
import math
import os
import struct
import sys
import threading
import time
import traceback
from dataclasses import dataclass

from aiohttp import WSMsgType

from . import amf, audio, dxgi, gamepad, screen

log = logging.getLogger("pcontrol")

PROTOCOL = 1
MAX_SESSIONS = 2
MAX_MESSAGE = 64 * 1024  # limite do WebSocket: o celular só manda mensagens pequenas
MAX_JSON = 4096
FPS_MIN, FPS_MAX = 10, 240
BITRATE_MIN, BITRATE_MAX = 1_000_000, 80_000_000
DEFAULT_FPS = 60
DEFAULT_BITRATE = 20_000_000

SLOW_STEP = 1.0  # passo de captura mais demorado que isso vai para o log
CAPTURE_WAIT = 0.030  # espera máxima por uma tela nova: pedidos do celular são atendidos logo
IDR_GAP = 0.2  # no máximo um quadro-chave a cada 200 ms (pedidos no meio são juntados)
REFINES = 6  # no máximo 6 repetições de uma tela parada (deixam nítido o que o CBR deixou borrado)
REFINE_IDLE = 0.120  # só refina tela parada há esse tempo (animação pequena não gera repetições)
# Teto de QP de cada repetição. O tamanho de cada uma é limitado pelo enlace: no máximo ~25 ms de
# envio. O driver aceita o MaxAUSize mas o ignora, então o teto de QP é escolhido pelo orçamento:
# o servidor aprende quanto cada repetição custa (bytes x QP) e escolhe o QP que cabe.
REFINE_BUDGET_TIME = 0.025
REFINE_BUDGET_MIN = 8_000
REFINE_SKIP_BELOW = 6_000  # enlace que não manda 6 KB em 25 ms (< 2 Mbps): não refina
REFINE_FIRST_QP = 44  # primeira repetição sem histórico e orçamento < 12 KB: conservadora
REFINE_QP_MIN, REFINE_QP_MAX = 24, 48
STALL_LOG = 2.0  # passo da captura travado há esse tempo: o log mostra onde (pilha da thread)
STUCK_AFTER = 0.2  # sem confirmação por 200 ms: manda uma repetição (desentope decodificadores)
STUCK_MAX = 5
NO_ACK_CLOSE = 5.0  # sem confirmação por 5 s: a conexão morreu; o celular reconecta
RETRY_EVERY = 1.0  # captura indisponível (UAC, bloqueio): tenta de novo a cada 1 s
DXGI_GIVE_UP = 10.0  # placa de vídeo sem capturar por 10 s (fora da tela protegida): modo de imagens
AMF_FAILS = 3  # 3 falhas do codificador em 10 s (ou seja, 2 recriações não resolveram): desiste
AMF_FAIL_WINDOW = 10.0
AMF_RETRY_DELAY = 0.25
HISTORY = 10.0  # janela dos mínimos de atraso
FIRST_WINDOW = 4
MIN_WINDOW, MAX_WINDOW = 2, 6  # limite duro em quadros (o limite de verdade é em bytes)
# Controle de taxa: fila quase vazia. A fila é medida pelo atraso de ida do PRIMEIRO byte de cada
# quadro (o tamanho do próprio quadro não conta) ou, sem isso, pelo rtt menos o tempo de envio dele.
START_TARGET = 8_000_000  # taxa inicial (o "Automática" pede até 50 Mbps: começa daqui e sobe)
MIN_TARGET = 1_000_000
QUEUE_CUT = 0.025  # fila acima de max(25 ms, 1,5 intervalo)...
CUT_HOLD = 0.080  # ...por 80 ms: corta
CUT_COOLDOWN = 0.300
CUT_FACTOR = 0.85
QUEUE_GROW = 0.010  # fila abaixo de 10 ms: sobe
GROW_EVERY = 0.250
GROW_FACTOR = 1.08
GROW_FAST = 1.25  # rede limpa há 1 s: sobe mais rápido (de 2 a 15 Mbps em ~3 s)
GROW_FAST_AFTER = 0.75
LIMITED_HOLD = 6.0  # por quanto tempo vale esse limite; depois sobe de novo para sondar a rede
PROBE_SLOW = 2.0  # sondando acima do limite: só passos pequenos nesse tempo
PROBE_MEMORY = 60.0  # até 60 s depois de a rede limitar, sondar só até 1,1x a banda medida agora
PROBE_GAIN = 1.10
PROBE_TIME = 2.0  # cada sondagem dura 2 s; se a banda não cresceu, volta a 80% dela por 6 s
ABOVE_BAND = 1.1  # na espera depois de a rede limitar, taxa acima de 1,1 x o cruzeiro: volta a ele
CRUISE = 0.70  # rede que já limitou: a taxa fica em 70% da banda medida (Wi-Fi oscila; folga para a fila)
CUT_TO_DELIVERY = 0.80  # corte com a rede piorando de repente: 80% do que ela entrega agora
MAX_STEP_DOWN = 0.5  # "acima da banda"/"fila parada" nunca cortam mais que à metade de uma vez
SAMPLE_MIN_CAP = 0.25  # quadro "app-limited" só diz algo da capacidade se tinha >= 25% do limite de bytes
QUEUE_PERSIST = 0.060  # fila >= 10 ms seguida por 60 ms: a rede limitou (um ack atrasado sozinho não)
DELIVERY_CONFIRM = (0.25, 1.0)  # 2a janela baixa entre 0,25 e 1 s depois da 1a: aí vale abaixo da metade
PROBE_CLEAN = 10.0  # rede que já limitou: sonda acima do cruzeiro só depois de 10 s de fila limpa
STANDING_AFTER = 0.5  # fila entre 10 e 25 ms por esse tempo: a taxa está no limite da rede
PAD_SILENCE = 1.5  # sem mensagem nenhuma do celular segurando o controle: solta
PAD_CHECK = 0.25
STALL_HIGH, STALL_LOW = 0.150, 0.040  # fila de verdade: para de capturar até ela esvaziar
BW_WINDOW = 2.0  # filtro de máximo da banda entregue
RECENT_WINDOW = 0.25  # janela da taxa entregue agora (usada no corte)
OWD_WINDOW = 10.0  # janela do atraso mínimo (a base da fila)
CAP_GAIN = 1.25
LOG_EVERY = 10.0  # linha de diagnóstico no log enquanto transmite
# Resoluções (altura; 0 = a da tela). Desce depois de 2 s abaixo do limite; sobe depois de 4 s
# acima de 1,3x o limite. Quadros menores com a mesma taxa ficam bem mais nítidos.
TIERS = (0, 720, 540)
TIER_LIMITS = (7_000_000, 3_000_000)  # abaixo disso desce para o próximo nível
TIER_DOWN_AFTER, TIER_UP_AFTER, TIER_UP_MARGIN = 2.0, 4.0, 1.3
TIER_SMOOTH = 2.0  # constante de tempo (s) da taxa suavizada que decide a resolução
# "Internet ruim" (cfg net:"bad"): teto 6 Mbps, começa em 2,5, no máximo 720p e 60 fps, som a 64 kbps
# e sonda a rede com cuidado (só depois de 10 s de fila limpa, passos de no máximo 10%).
NETS = ("good", "bad")
BAD_MAX_BITRATE = 6_000_000
BAD_START_TARGET = 2_500_000
BAD_FPS = 60
BAD_MIN_TIER = 1  # TIERS[1] = 720p
BAD_PROBE_AFTER = 10.0
# Som (tipo 2 no mesmo socket): sem confirmação; mais de 200 ms esperando para sair, os mais velhos caem.
AUDIO_QUEUE_MAX = 8  # 80 ms (o máximo do buffer do celular)
AUDIO_MAX_AGE = 0.060  # pacote parado mais que isso desde que ficou pronto: já chegaria tarde, sai
# "Internet boa": teto de 30 Mbps (config "video_max_mbps" muda). Em 1080p60 são ~62 KB por quadro,
# ~8 ms para sair num Wi-Fi de 60 Mbps; acima disso o H.264 quase não melhora e cada quadro demora
# mais para chegar (o Wi-Fi 2,4 GHz do usuário mede 45-63 Mbps: 50 Mbps não deixava folga nenhuma).
GOOD_MAX_BITRATE = 30_000_000

CLOSE_REPLACED = 4000
CLOSE_NO_ACK = 4001
CLOSE_ERROR = 1011

HEADER = struct.Struct(">BBHIQ")
TYPE_VIDEO, TYPE_AUDIO = 1, 2
FLAG_IDR = 0x01
FLAG_REPEAT = 0x02


def _qpc_frequency() -> int:
    freq = ctypes.c_int64()
    ctypes.WinDLL("kernel32").QueryPerformanceFrequency(ctypes.byref(freq))
    return freq.value or 10_000_000


_QPF = _qpc_frequency()


# --- mensagens do celular ------------------------------------------------------

def _number(value, low, high):
    """Número do JSON (não booleano, finito) preso entre low e high."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("número inválido")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("número inválido")
    return min(high, max(low, value))


def _monitor_index(value) -> int:
    """Índice do monitor. Fora da faixa não é erro: a página pode lembrar um monitor que já não
    existe; a captura usa o mais próximo que existe (screen.gpu_monitor)."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("monitor inválido")
    return max(0, min(63, value))


def _clean(text: str, limit: int = 80) -> str:
    """Texto do celular pronto para o log: curto e sem quebras de linha ou caracteres de controle."""
    return "".join(c if c.isprintable() else "?" for c in text[:limit])


def _wifi(value) -> dict | None:
    """Objeto "wifi" do info: só mhz, mbps e rssi, números plausíveis."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key, low, high in (("mhz", 1, 100_000), ("mbps", 0, 100_000), ("rssi", -200, 0)):
        v = value.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and low <= v <= high:
            out[key] = v
    return out or None


def _net_fields(data: dict, msg: dict):
    """"audio" (true/false) e "net" ("good"/"bad"), opcionais em start e cfg."""
    if "audio" in data:
        if not isinstance(data["audio"], bool):
            raise ValueError("audio inválido")
        msg["audio"] = data["audio"]
    if "net" in data:
        if data["net"] not in NETS:
            raise ValueError("net inválido")
        msg["net"] = data["net"]


def parse(text: str) -> dict | None:
    """Confere uma mensagem do celular. Devolve um dict só com campos conferidos, None para tipo
    desconhecido (ignorado) ou levanta ValueError se a mensagem for inválida."""
    if not isinstance(text, str) or len(text) > MAX_JSON:
        raise ValueError("mensagem grande demais")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("JSON inválido") from None
    if not isinstance(data, dict) or not isinstance(data.get("t"), str):
        raise ValueError("mensagem sem tipo")
    kind = data["t"]
    if kind == "ack":
        seq = data.get("s")
        if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq <= 0xFFFFFFFF:
            raise ValueError("ack sem seq válido")
        msg = {"t": "ack", "s": seq, "p": float(_number(data.get("p", 0), 0, 10_000))}
        # "a": instante (µs, relógio monotônico do celular) em que chegou o 1º byte do quadro;
        # "r": ms do 1º ao último byte. Opcionais; valor estranho invalida só o campo.
        a = data.get("a")
        if isinstance(a, (int, float)) and not isinstance(a, bool) and math.isfinite(a) and 0 <= a < 2 ** 62:
            msg["a"] = float(a)
            r = data.get("r")
            if isinstance(r, (int, float)) and not isinstance(r, bool) and math.isfinite(r) and abs(r) <= 600_000:
                msg["r"] = float(r)
        return msg
    if kind == "start":
        msg = {
            "t": "start",
            "monitor": _monitor_index(data.get("monitor", 0)),
            "fps": round(_number(data.get("fps", DEFAULT_FPS), FPS_MIN, FPS_MAX)),
            "bitrate": int(_number(data.get("bitrate", DEFAULT_BITRATE), BITRATE_MIN, BITRATE_MAX)),
        }
        _net_fields(data, msg)
        return msg
    if kind == "cfg":
        msg = {"t": "cfg"}
        if "fps" in data:
            msg["fps"] = round(_number(data["fps"], FPS_MIN, FPS_MAX))
        if "bitrate" in data:
            msg["bitrate"] = int(_number(data["bitrate"], BITRATE_MIN, BITRATE_MAX))
        _net_fields(data, msg)
        return msg
    if kind in ("idr", "stop", "pad-off", "pad-ka"):
        return {"t": kind}
    if kind == "pad":
        entries = gamepad.parse_message(data)
        if entries is None:
            raise ValueError("lote do controle inválido")
        return {"t": "pad", "m": entries}
    if kind == "info":
        msg = {"t": "info"}
        for key, value in list(data.items())[:20]:
            if key == "t":
                continue
            if key == "wifi":
                wifi = _wifi(value)
                if wifi:
                    msg["wifi"] = wifi
            elif key == "hz" and value is None:
                msg["hz"] = None  # o celular não sabe: desconhecida
            elif isinstance(value, str):
                msg[_clean(key, 32)] = _clean(value)
            elif isinstance(value, bool) or isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
                msg[_clean(key, 32)] = value
        return msg
    return None


# --- parte que roda na thread de captura --------------------------------------

class _Watchdog:
    """Uma thread só, parada até um passo da captura começar. Se o passo passa de STALL_LOG
    segundos, põe no log a pilha da thread de captura (mostra qual chamada do driver travou)."""

    def __init__(self):
        self._cond = threading.Condition()
        self._started = None  # (instante, ação, id da thread, nº do passo)
        self._count = 0
        self._thread = None

    def begin(self, action: str):
        with self._cond:
            self._count += 1
            self._started = (time.monotonic(), action, threading.get_ident(), self._count)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="video-watchdog", daemon=True)
                self._thread.start()
            self._cond.notify()

    def end(self):
        with self._cond:
            self._started = None
            self._cond.notify()

    def _run(self):
        while True:
            with self._cond:
                while self._started is None:
                    self._cond.wait()
                began, action, ident, count = self._started
                left = began + STALL_LOG - time.monotonic()
                if left > 0:
                    self._cond.wait(left)
                    continue
            frame = sys._current_frames().get(ident)
            stack = "".join(traceback.format_stack(frame)) if frame is not None else "(sem pilha)"
            log.warning("vídeo: a captura (%s) está travada há %.1f s; onde está:\n%s", action,
                        time.monotonic() - began, stack)
            with self._cond:
                while self._started is not None and self._started[3] == count:
                    self._cond.wait()  # um aviso por passo travado


_watchdog = _Watchdog()


@dataclass(slots=True)
class _Request:
    action: str  # start | idr | real | refine | stuck
    monitor: int
    fps: int
    bitrate: int
    wait: float = 0.0  # segundos esperando tela nova ("real")
    allow_new: bool = False  # repetição pode levar uma tela nova se houver
    restart: bool = False  # começa uma transmissão nova (recria o codificador)
    gen: int = 0
    max_qp: int = 0  # teto de QP da repetição de refino (0 = normal)
    tier: int = 0  # nível de resolução (0 = a da tela; ver TIERS)


@dataclass(slots=True)
class _Result:
    kind: str  # frame | none | unavailable | fallback | retry
    data: bytes = b""
    idr: bool = False
    fresh: bool = True  # imagem nova (False = repetição da mesma imagem)
    captured_at: float = 0.0
    stamp: int = 0  # µs no relógio do perf_counter
    cap: float | None = None  # ms da tela aparecer até começar a codificar
    enc: float = 0.0  # ms codificando
    size: tuple = (0, 0)  # tamanho do vídeo (pode ser menor que a tela)
    screen: tuple = (0, 0)  # tamanho da tela
    monitor: int = 0
    new_stream: bool = False
    msg: str = ""
    secure: bool = False


class _TestPattern:
    """Só para testes (PCONTROL_TEST_PATTERN=1): uma "tela" sintética que rola sozinha, no lugar da
    captura. Assim o teste de rede não depende do que está na tela do PC nem desenha nada nela."""

    _instance = None
    FRAMES = 8

    class _Dupl:
        hdr = False

        def __init__(self, device, texture, size):
            self.uid = ("padrão-de-teste",)
            self.device, self.gpu_frame, self.size = device, texture, size

    def __init__(self, width=1920, height=1080):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (width, height), (30, 30, 40))
        draw = ImageDraw.Draw(img)
        for i in range(0, width, 64):
            draw.rectangle((i, 0, i + 31, height), fill=((i * 7) % 256, (i * 3) % 256, 200 - (i % 150)))
        for y in range(0, height, 14):
            draw.text(((y * 13) % 300, y), "PControl padrão de teste 0123456789 " * 6, fill=(240, 240, 240))
        raw = img.convert("RGBA").tobytes("raw", "BGRA")
        self.device, self.context = dxgi.create_device()
        # Quadros prontos na placa (a "tela" rola 6 pixels por quadro e volta): trocar de quadro não
        # custa nada, como na captura de verdade.
        self.textures = []
        band = width * 4 * (height // 8)
        for i in range(self.FRAMES):
            shift = i * 6 * 4
            # Uma faixa de ruído diferente em cada quadro: o codificador sempre tem o que gastar
            # (como num jogo), senão o CBR economiza e a rede nunca enche.
            frame = os.urandom(band) + (raw[shift:] + raw[:shift])[band:]
            tex = dxgi.create_texture(self.device, width, height)
            dxgi.update_texture(self.context, tex, frame, width * 4)
            self.textures.append(tex)
        self.dupl = self._Dupl(self.device, self.textures[0], (width, height))
        self.gpu_seq = 0
        self.present_qpc = 0
        self.next_at = 0.0
        self.acquire(0)

    @classmethod
    def get(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def acquire(self, timeout_ms) -> bool:
        now = time.perf_counter()
        if now < self.next_at:
            wait = self.next_at - now
            if wait * 1000 > timeout_ms:
                return False
            time.sleep(wait)
        self.next_at = max(now, self.next_at) + 1 / 60
        self.gpu_seq += 1
        self.dupl.gpu_frame = self.textures[self.gpu_seq % self.FRAMES]
        return True


_settings = None  # Config do servidor (web.py chama configure); None nos testes
_streaming: set = set()  # sessões transmitindo agora (sem nenhuma, a GPU volta à prioridade normal)


def configure(config):
    global _settings
    _settings = config


def _raise_gpu_priority(device):
    """Na thread de captura, ao criar o codificador. Tempo real, menos: opção "gpu_realtime": false
    no config.json, ou placa NVIDIA com HAGS ligado (lá alta, como faz o Sunshine)."""
    if _settings is not None and _settings.get("gpu_realtime") is False:
        return
    want = "tempo real"
    if dxgi.gpu_vendor(device) == dxgi.VENDOR_NVIDIA and dxgi.hags_enabled():
        want = "alta"
    before = dxgi.gpu_priority()
    got = dxgi.set_gpu_priority(want)
    if got != before:
        log.info("vídeo: prioridade na placa de vídeo: %s", got)


def _restore_gpu_priority():
    if not _streaming and dxgi.gpu_priority() != "normal":
        log.info("vídeo: prioridade na placa de vídeo: %s", dxgi.set_gpu_priority("normal"))


def _test_pattern() -> bool:
    return os.environ.get("PCONTROL_TEST_PATTERN") == "1"


class _Pipe:
    """O codificador de uma sessão e o último quadro que ela mandou. Só roda em screen.executor."""

    def __init__(self):
        self.enc: amf.H264Encoder | None = None
        self.key = None  # (duplicação, tamanho) do codificador: mudou = recria
        self.rate = None
        self.last_seq = 0  # quadro do monitor (screen._Monitor.gpu_seq) codificado por último
        self.failures: collections.deque = collections.deque()
        self.lost = False

    def close(self):
        enc, self.enc = self.enc, None
        self.key = self.rate = None
        self.last_seq = 0
        if enc is not None:
            enc.close()

    def step(self, req: _Request) -> _Result:
        _watchdog.begin(req.action)
        try:
            return self._step_safe(req)
        finally:
            _watchdog.end()

    def _step_safe(self, req: _Request) -> _Result:
        for attempt in range(2):
            self.lost = False
            try:
                return self._step(req)
            except screen.SecureDesktopError:
                self.close()
                return _Result("unavailable", secure=True)
            except dxgi.UnsupportedError as exc:
                self.close()
                return _Result("fallback", msg=f"Tela não suportada pelo vídeo ({exc}).")
            except amf.AmfError as exc:
                self.close()
                return self._amf_failed(exc)
            except OSError as exc:
                self.close()
                if self.lost and attempt == 0:
                    continue  # a duplicação acabou de se perder (troca de resolução...): reabre já
                return _Result("unavailable", secure=screen.secure_desktop(), msg=str(exc))
            except Exception:
                log.exception("vídeo: erro inesperado na captura")
                self.close()
                return _Result("fallback", msg="Erro inesperado no vídeo.")
        return _Result("unavailable", msg="captura perdida")

    def _amf_failed(self, exc) -> _Result:
        now = time.monotonic()
        self.failures.append(now)
        while self.failures and now - self.failures[0] > AMF_FAIL_WINDOW:
            self.failures.popleft()
        log.info("vídeo: falha no codificador: %s", exc)
        if len(self.failures) >= AMF_FAILS:
            self.failures.clear()
            return _Result("fallback", msg="O codificador de vídeo da placa falhou várias vezes.")
        return _Result("retry")

    def _acquire(self, mon, timeout_ms) -> bool:
        try:
            if isinstance(mon, _TestPattern):
                return mon.acquire(timeout_ms)
            return screen.gpu_acquire(mon, timeout_ms)
        except OSError:
            self.lost = True
            raise

    def _step(self, req: _Request) -> _Result:
        if req.restart:
            self.close()
        index, mon = (0, _TestPattern.get()) if _test_pattern() else screen.gpu_monitor(req.monitor)
        dupl = mon.dupl
        if dupl.hdr:
            raise dxgi.UnsupportedError("tela em HDR")
        out = tier_size(dupl.size, req.tier)
        key = (dupl.uid, dupl.size, out)
        new_stream = self.enc is None or self.key != key
        captured = False
        if new_stream or req.action in ("start", "idr"):
            # Quadro-chave: a imagem mais nova que houver, sem esperar.
            captured = self._acquire(mon, 0)
            if mon.gpu_seq == 0 and not isinstance(mon, _TestPattern):
                screen.gpu_seed(mon)  # duplicação nova e tela parada: ainda sem imagem do DXGI
        elif req.action == "real":
            if mon.gpu_seq == self.last_seq:
                captured = self._acquire(mon, req.wait * 1000)
                if not captured:
                    return _Result("none")
        elif req.allow_new and mon.gpu_seq == self.last_seq:
            captured = self._acquire(mon, 0)
        out = tier_size(dupl.size, req.tier)  # a tela pode ter mudado no acquire
        key = (dupl.uid, dupl.size, out)
        if self.enc is None or self.key != key:
            self.close()
            new_stream = True
            _raise_gpu_priority(dupl.device)
            # Nível 0: a textura da tela vai direto (sem passo de redução).
            self.enc = amf.H264Encoder(dupl.device, out[0], out[1], req.fps, req.bitrate, source=dupl.size)
            self.key = key
            self.rate = (req.fps, req.bitrate)
        elif self.rate != (req.fps, req.bitrate):
            self.enc.set_rate(req.fps, req.bitrate)
            self.rate = (req.fps, req.bitrate)
        fresh = mon.gpu_seq != self.last_seq
        idr = new_stream or req.action in ("start", "idr")
        started = time.perf_counter()
        # O teto de QP vale só para repetição de refino; tela nova (corte de cena) volta ao normal,
        # para não estourar o buffer.
        max_qp = req.max_qp if req.action == "refine" and not fresh and not idr else 0
        data, is_idr = self.enc.encode(dupl.gpu_frame, idr=idr, max_qp=max_qp)
        done = time.perf_counter()
        if idr and not is_idr:
            raise amf.AmfError("o codificador não gerou o quadro-chave pedido")
        self.last_seq = mon.gpu_seq
        present = mon.present_qpc if fresh else 0
        return _Result(
            "frame",
            data=data,
            idr=is_idr,
            fresh=fresh,
            captured_at=started,
            # Repetição ou imagem do GDI: não há instante de tela; vale o da codificação.
            stamp=present * 1_000_000 // _QPF if present else int(started * 1_000_000),
            cap=(started - present / _QPF) * 1000 if present and captured else None,
            enc=(done - started) * 1000,
            size=out,
            screen=dupl.size,
            monitor=index,
            new_stream=new_stream,
        )


# --- medidas --------------------------------------------------------------------

class _MinWindow:
    """Mínimo dos valores dos últimos `span` segundos (fila monótona: O(1) por amostra)."""

    def __init__(self, span: float):
        self.span = span
        self.items: collections.deque = collections.deque()

    def add(self, now: float, value: float):
        items = self.items
        while items and items[-1][1] >= value:
            items.pop()
        items.append((now, value))
        self._trim(now)

    def _trim(self, now):
        while self.items and now - self.items[0][0] > self.span:
            self.items.popleft()

    def get(self, now: float) -> float | None:
        self._trim(now)
        return self.items[0][1] if self.items else None


class _Sent:
    __slots__ = ("size", "sent", "delivered", "delivered_at", "first_sent", "app_limited", "real", "big")

    def __init__(self, size, sent, delivered, delivered_at, first_sent, app_limited, real, big=True):
        self.size, self.sent, self.delivered, self.delivered_at = size, sent, delivered, delivered_at
        self.first_sent, self.app_limited, self.real = first_sent, app_limited, real
        self.big = big  # grande o bastante para a taxa dele dizer algo da capacidade


class RateControl:
    """Banda, fila e taxa-alvo de uma conexão. Não lê relógio: o tempo vem de fora (testes simulam).

    - fila: atraso de ida do primeiro byte de cada quadro (campo "a" do ack) menos o mínimo de 10 s;
      sem "a", o rtt menos o tempo de envio do próprio quadro (tamanho / banda).
    - banda (como o BBR): bytes confirmados por tempo, desde o envio de cada quadro; máximo de 2 s.
      Amostra com a conexão cheia (janela de quadros ou limite de bytes) ou com fila conta sempre;
      as outras ("app-limited") só podem aumentar a estimativa. Sem amostra cheia em 2 s, a
      estimativa cai para o máximo do que foi entregue (a rede pode ter piorado).
    - limite em bytes a caminho: banda x (rtt mínimo + 1 intervalo) x 1,25.
    - taxa: corta quando a fila passa de 25 ms por 80 ms; sobe 8% a cada 250 ms com a fila vazia.
    """

    def __init__(self, max_bitrate: int, fps: int, target: int):
        self.max_bitrate = max_bitrate
        self.fps = fps
        self.target = max(min(MIN_TARGET, max_bitrate), min(target, max_bitrate))
        self.owd_min = _MinWindow(OWD_WINDOW)
        self.rtt_min = _MinWindow(OWD_WINDOW)
        self.samples: collections.deque = collections.deque()  # (instante, bytes/s, cheia?) que valem
        self.recent: collections.deque = collections.deque()  # todas as amostras dos últimos 2 s
        self.btlbw: float | None = None  # bytes/s
        self.bw_loaded = False  # a estimativa vem de amostras com a conexão cheia (é a capacidade)
        self.bw_limited_until = -math.inf
        self.limited_at = -math.inf  # última vez que a rede limitou de verdade
        self.probe_until: float | None = None  # sondando a rede até esse instante
        self.probe_base = 0.0  # banda no começo da sondagem
        self.queue = 0.0
        self.high_since: float | None = None
        self.mid_since: float | None = None
        self.clean_since: float | None = None
        self.last_cut = -math.inf
        self.last_grow = -math.inf
        self.avg_real: float | None = None  # tamanho médio dos quadros com tela nova
        self.cuts = 0
        self.why = ""
        self.careful = False  # "internet ruim": sonda só depois de 10 s de fila limpa, passos pequenos
        self.low_delivery_at = -math.inf  # 1a janela de entrega abaixo da metade da banda
        self.reset_stream(0.0)

    def reset_stream(self, now: float):
        """Nova transmissão (seq recomeça): esquece o que estava a caminho, guarda o que sabe da rede."""
        self.frames: dict[int, _Sent] = {}
        self.acked_log: collections.deque = collections.deque()  # (entrega, bytes) dos últimos 0,5 s
        self.inflight_bytes = 0
        self.delivered = 0
        self.delivered_at = now
        self.first_sent = now  # envio do último quadro confirmado
        self.stalled = False

    def configure(self, fps: int | None = None, max_bitrate: int | None = None):
        if fps:
            self.fps = fps
        if max_bitrate:
            self.max_bitrate = max_bitrate
            self.target = min(self.target, max_bitrate)

    @property
    def bw_bps(self) -> int | None:
        return int(self.btlbw * 8) if self.btlbw else None

    def cap(self, now: float) -> int:
        """Quantos bytes podem estar a caminho (acima disso viram fila na rede)."""
        if self.btlbw:
            rtt = self.rtt_min.get(now) or 0.0
            cap = self.btlbw * (rtt + 1 / self.fps) * CAP_GAIN
        else:
            cap = self.target / 8 * 0.05
        if self.avg_real:
            cap = max(cap, 1.5 * self.avg_real)
        return int(cap)

    def can_send(self, now: float, extra: int = 0) -> bool:
        """Cabe mais um quadro? Com nada a caminho, sempre cabe um."""
        if self.inflight_bytes <= 0:
            return True
        if self.stalled:
            return False
        return self.inflight_bytes + extra < self.cap(now)

    def refine_budget(self) -> int | None:
        """Bytes que uma repetição de refino pode ter (~25 ms de envio). None = não refinar."""
        rate = self.btlbw or self.target / 8
        budget = rate * REFINE_BUDGET_TIME
        if budget < REFINE_SKIP_BELOW:
            return None
        return int(max(REFINE_BUDGET_MIN, budget))

    def on_send(self, seq: int, size: int, now: float, real: bool, window_full: bool = False):
        """window_full: com este quadro, a janela de quadros a caminho ficou cheia."""
        if self.inflight_bytes <= 0:
            # Conexão parada: o intervalo da banda recomeça agora.
            self.delivered_at = self.first_sent = now
        cap = self.cap(now)
        # Só a janela de quadros cheia diz "a rede não dá conta" na hora do envio. O limite de bytes
        # sai da própria banda estimada: contar ele como "cheio" faria a estimativa cair para a taxa
        # de cruzeiro, a taxa cair junto, e assim por diante (a espiral de "acima da banda medida").
        app_limited = not window_full
        self.frames[seq] = _Sent(size, now, self.delivered, self.delivered_at, self.first_sent, app_limited, real,
                                 size >= SAMPLE_MIN_CAP * cap)
        self.inflight_bytes += size
        if real:
            self.avg_real = size if self.avg_real is None else self.avg_real + (size - self.avg_real) / 8

    def on_ack(self, seq: int, p_ms: float, a_us: float | None, r_ms: float | None, now: float):
        """Ack cumulativo do quadro `seq`. Devolve o rtt (s) desse quadro ou None se não era conhecido."""
        frame = self.frames.get(seq)
        if frame is None:
            return None
        newly = 0
        for k in [k for k in self.frames if k <= seq]:
            done = self.frames.pop(k)
            self.inflight_bytes -= done.size
            newly += done.size
        self.delivered += newly
        if not self.frames:
            self.inflight_bytes = 0
        # O ack sai depois de decodificar: a entrega foi p ms antes.
        arrived = max(now - p_ms / 1000, frame.sent)
        log_ = self.acked_log
        # No relógio do celular, a chegada do último byte (a + r) é exata; no do servidor, o ack
        # pode chegar junto com outros e a taxa parecer maior.
        at_phone = a_us / 1e6 + r_ms / 1000 if a_us is not None and r_ms is not None and r_ms >= 0 else None
        log_.append((arrived, newly, at_phone, frame.sent))
        while log_ and arrived - log_[0][0] > RECENT_WINDOW:
            log_.popleft()
        self.delivered_at = max(self.delivered_at, arrived)
        # Como o BBR: o maior entre o tempo de envio e o de confirmação desses bytes (acks que
        # chegam juntos não fazem a banda parecer maior).
        ack_elapsed, send_elapsed = arrived - frame.delivered_at, frame.sent - frame.first_sent
        interval = max(ack_elapsed, send_elapsed)
        # A entrega demorou mais que o envio: quem limitou foi a rede (senão a amostra é só a nossa
        # taxa de envio, por exemplo esvaziando uma fila depois de um corte).
        net_bound = ack_elapsed >= send_elapsed
        self.first_sent = max(self.first_sent, frame.sent)
        rtt = max(0.0, now - frame.sent - p_ms / 1000)
        if a_us is not None and (r_ms is None or r_ms >= 0):
            owd = a_us / 1e6 - frame.sent  # relógios diferentes: só a diferença ao mínimo importa
            self.owd_min.add(now, owd)
            self.rtt_min.add(now, rtt)
            queue = owd - self.owd_min.get(now)
        else:
            own = frame.size / self.btlbw if self.btlbw else 0.0  # tempo de envio do próprio quadro
            corrected = max(0.0, rtt - own)
            self.rtt_min.add(now, corrected)
            queue = corrected - self.rtt_min.get(now)
        # O "a" às vezes é a hora em que a thread do celular leu, não a da chegada: um valor alto
        # isolado não corta nada (o corte pede fila alta por 80 ms seguidos).
        self.queue = max(0.0, queue)
        self._track_queue(now)
        if interval > 0.0005:
            self._bandwidth(now, (self.delivered - frame.delivered) / interval, frame.app_limited,
                            frame.big and net_bound)
        self._control(now)
        return rtt

    def delivery_rate(self) -> float | None:
        """Bytes/s entregues no último ~0,25 s. Com fila de verdade, é o que a rede aguenta agora."""
        log_ = self.acked_log
        if len(log_) < 3:
            return None
        phone = all(e[2] is not None for e in log_)
        col = 2 if phone else 0
        span = log_[-1][col] - log_[0][col]
        if span < 0.1:
            return None
        return sum(e[1] for e in list(log_)[1:]) / span

    def _track_queue(self, now: float):
        # Fila oscilando em volta do ponto de corte não zera a contagem de "fila parada".
        if self.queue >= QUEUE_GROW:
            if self.mid_since is None:
                self.mid_since = now
        else:
            self.mid_since = None

    def _queue_persists(self, now: float) -> bool:
        """Fila de verdade (seguida por 60 ms), não um ack atrasado sozinho (Wi-Fi, thread do celular)."""
        return self.mid_since is not None and now - self.mid_since >= QUEUE_PERSIST

    def _bandwidth(self, now: float, rate: float, app_limited: bool, big: bool = True):
        # Com fila de verdade a conexão estava cheia, mas só um quadro grande mede a capacidade:
        # quadros pequenos (tela parada, menu) com o atraso oscilando diriam "banda minúscula".
        queued = self._queue_persists(now)
        loaded = queued and big
        samples, recent = self.samples, self.recent
        recent.append((now, rate, loaded))
        if loaded or self.btlbw is None or rate > self.btlbw:
            samples.append((now, rate, loaded))
        for window in (samples, recent):
            while window and now - window[0][0] > BW_WINDOW:
                window.popleft()
        if loaded:
            # Conexão cheia E fila: a rede limitou de verdade há pouco (sem fila, o limite de bytes
            # só estava apertado por uma estimativa velha).
            self.bw_limited_until = now + LIMITED_HOLD
            self.limited_at = now
        if not samples:
            # Só quadros "app-limited" nos últimos 2 s: eles não dizem nada da capacidade; a
            # estimativa fica (rede que piorou de verdade dá fila, e o corte usa a entrega medida).
            return
        peak = max(r for _, r, _ in samples)
        self.bw_loaded = any(full for _, _, full in samples)
        self.btlbw = peak if self.btlbw is None else self.btlbw + (peak - self.btlbw) * 0.25

    def _trust_delivery(self, now: float):
        """Fila de verdade e a rede entregando bem menos que a banda estimada: a rede piorou. A
        estimativa velha vai fora; vale o que está sendo entregue agora. Janela com poucos quadros
        ou poucos bytes não conta; abaixo da metade da banda, só com 2 janelas seguidas assim."""
        log_ = self.acked_log
        if len(log_) < 4 or sum(e[1] for e in list(log_)[1:]) < self.cap(now):
            return False
        delivered = self.delivery_rate()
        if not delivered or not self.btlbw or delivered >= 0.8 * self.btlbw:
            return False
        since, (sooner, later) = now - self.low_delivery_at, DELIVERY_CONFIRM
        confirmed = sooner <= since <= later  # a janela anterior (0,25-1 s atrás) também estava baixa
        if since >= sooner:
            self.low_delivery_at = now
        if delivered < MAX_STEP_DOWN * self.btlbw and not confirmed:
            delivered = MAX_STEP_DOWN * self.btlbw  # uma janela só: no máximo até a metade
        self.samples.clear()
        self.samples.append((now, delivered, True))
        self.btlbw = delivered
        self.bw_loaded = True
        return True

    def _set(self, value: int, why: str):
        self.target = int(value)
        self.why = why

    def _cruise(self) -> int:
        """Taxa de cruzeiro numa rede que já limitou: 70% da banda medida (nunca abaixo do mínimo)."""
        return int(max(min(MIN_TARGET, self.max_bitrate), CRUISE * self.btlbw * 8))

    def _step_down(self, value: float, why: str):
        """Corte pela banda medida: no máximo à metade de uma vez (uma medida ruim não derruba tudo)."""
        self._set(max(value, MAX_STEP_DOWN * self.target, min(MIN_TARGET, self.max_bitrate)), why)

    def _control(self, now: float):
        queue = self.queue
        self._track_queue(now)
        # Um ack atrasado sozinho (Wi-Fi, thread do celular ocupada) não conta como rede suja: só
        # fila que dura QUEUE_PERSIST zera a contagem de "rede limpa" (que libera a sondagem).
        persists = self._queue_persists(now)
        if queue > max(QUEUE_CUT, 1.5 / self.fps):
            if self.high_since is None:
                self.high_since = now
            if persists or now - self.high_since >= QUEUE_PERSIST:
                self.clean_since = None
            if now - self.high_since >= CUT_HOLD and now - self.last_cut >= CUT_COOLDOWN:
                # A rede piorou de repente: a banda nova é uma medida curta (pode sair um pouco
                # alta), então o corte vai direto aos 80% dela.
                factor = CUT_TO_DELIVERY if self._trust_delivery(now) else CUT_FACTOR
                self.probe_until = None
                floor = max(MIN_TARGET, factor * self.btlbw * 8) if self.btlbw else MIN_TARGET
                new = max(min(MIN_TARGET, self.max_bitrate), min(self.target * CUT_FACTOR, floor))
                if new < self.target:
                    self._set(new, f"fila de {queue * 1000:.0f} ms")
                self.cuts += 1
                self.last_cut = now
                self.bw_limited_until = now + LIMITED_HOLD
                self.limited_at = now
        elif (self.btlbw and self.bw_loaded and now < self.bw_limited_until
              and self.target > ABOVE_BAND * self._cruise() and now - self.last_cut >= CUT_COOLDOWN):
            # Rede limitada há pouco e taxa bem acima dos 80% da banda medida: a fila não cresce só
            # porque o limite de bytes segura os quadros (e o fps cai), ou o corte mediu a banda
            # alta (acks juntos). Melhor baixar a qualidade que perder quadros.
            self.high_since = None
            self._step_down(self._cruise(), "acima da banda medida")
            self.cuts += 1
            self.last_cut = now
        elif queue >= QUEUE_GROW and self.btlbw and self.target > CRUISE * min(
                self.btlbw, self.delivery_rate() or self.btlbw) * 8:
            # Fila parada abaixo do ponto de corte: a taxa encostou na banda. Volta ao cruzeiro.
            self.high_since = None
            if persists:
                self.clean_since = None
            if now - self.mid_since >= STANDING_AFTER and now - self.last_cut >= CUT_COOLDOWN:
                self._trust_delivery(now)
                self.probe_until = None
                self._step_down(self._cruise(), f"fila parada de {queue * 1000:.0f} ms")
                self.cuts += 1
                self.last_cut = now
                self.bw_limited_until = now + LIMITED_HOLD
                self.limited_at = now
                self.mid_since = None
        else:
            self.high_since = None
            if queue < QUEUE_GROW:
                self.mid_since = None
                if self.clean_since is None:
                    self.clean_since = now
                if now - self.last_grow >= GROW_EVERY:
                    self.last_grow = now
                    limit = self.max_bitrate
                    if self.btlbw and now < self.bw_limited_until:
                        limit = min(limit, self._cruise())
                    elif self.btlbw and now - self.limited_at < PROBE_MEMORY:
                        # Rede que já limitou: fica no cruzeiro (70% da banda) e só sonda acima dele
                        # com a fila limpa há 10 s; a sondagem dura 2 s e vai até 1,1x a banda.
                        if self.probe_until is None and now - self.clean_since >= PROBE_CLEAN:
                            self.probe_until, self.probe_base = now + PROBE_TIME, self.btlbw
                        cap = PROBE_GAIN * self.btlbw * 8 if self.probe_until is not None else self._cruise()
                        limit = min(limit, cap)
                    if self.careful and now - self.clean_since < BAD_PROBE_AFTER:
                        limit = min(limit, self.target)  # internet ruim: nada de sondar antes de 10 s limpos
                    if self.target < limit:
                        fast = (not self.careful and now - self.clean_since >= GROW_FAST_AFTER
                                and now - self.bw_limited_until >= PROBE_SLOW)
                        step = GROW_FAST if fast else GROW_FACTOR
                        self._set(min(limit, self.target * step), "rede folgada")
            elif persists:
                self.clean_since = None
        if self.probe_until is not None and now >= self.probe_until:
            if self.btlbw and self.btlbw > self.probe_base * 1.05:
                self.probe_until, self.probe_base = now + PROBE_TIME, self.btlbw  # cresceu: sonda mais
            else:
                # Não cresceu: volta ao cruzeiro (70% da banda) e espera de novo a fila limpa.
                self.probe_until = None
                self.bw_limited_until = now + LIMITED_HOLD
                if self.btlbw and self.target > self._cruise():
                    self._set(self._cruise(), "fim da sondagem")
        if queue > STALL_HIGH:
            self.stalled = True
        elif queue < STALL_LOW or self.inflight_bytes <= 0:
            self.stalled = False


class _RefineQP:
    """Escolhe o teto de QP de cada repetição de refino para ela caber (mais ou menos) no orçamento.

    Modelo: bytes ~ k / 2^((QP-30)/6) (metade a cada +6 de QP). A primeira repetição usa o k das
    telas anteriores (ou uma tabela pelo orçamento); as seguintes descem pela folga que a anterior
    deixou (até 4 de QP) e só 1 se ela passou. O CBR também limita cada quadro, então o tamanho real varia em torno disso."""

    def __init__(self):
        self.first_k: float | None = None  # k da 1ª repetição das telas anteriores
        self.last_size = 0

    def reset(self):
        self.first_k = None

    @staticmethod
    def _model(k: float, budget: int) -> float:
        return 30 + 6 * math.log2(max(k, 1.0) / budget)

    def plan(self, index: int, budget: int, last_q: int | None) -> int | None:
        """QP da repetição `index` (0 = primeira), dado o QP da anterior. None = parar de refinar."""
        if index >= REFINES or (last_q is not None and last_q <= REFINE_QP_MIN):
            return None  # acabou ou já está no melhor QP
        if index == 0 or last_q is None:
            if self.first_k is not None:
                q = self._model(self.first_k, budget)
            else:
                q = next((q for size, q in ((150_000, 33), (60_000, 36), (25_000, 38), (12_000, 42))
                          if budget >= size), REFINE_FIRST_QP)
        elif self.last_size <= budget:
            # Coube: desce o QP pela folga (metade do orçamento = -6, limitado a -4).
            q = last_q - min(4, max(1, round(6 * math.log2(budget / max(self.last_size, 1)))))
        else:
            q = last_q - 1
        q = round(max(REFINE_QP_MIN, min(REFINE_QP_MAX, q)))
        if last_q is not None and q >= last_q:
            q = last_q - 1  # cada repetição melhora um pouco (senão não adianta mandar)
        if q >= REFINE_QP_MAX:
            return None  # orçamento pequeno demais para valer a pena
        return q

    def learn(self, index: int, q: int, size: int):
        self.last_size = size
        if index == 0:
            k = size * 2 ** ((q - 30) / 6)
            # Sobe na hora, desce devagar: melhor errar para menos bytes.
            old = self.first_k
            self.first_k = k if old is None or k > old else old * 0.7 + k * 0.3


def tier_size(screen_size: tuple, tier: int) -> tuple:
    """Tamanho do vídeo no nível `tier` (mesma proporção da tela, lados pares; nunca maior que ela)."""
    width, height = screen_size
    target = TIERS[max(0, min(tier, len(TIERS) - 1))]
    if not target or target >= height:
        return width, height
    return max(2, round(width * target / height / 2) * 2), target


def tier_for(target: int, current: int) -> int:
    """Nível de resolução imediato para a taxa (sem histerese)."""
    tier = 0
    for limit in TIER_LIMITS:
        if target < limit:
            tier += 1
    return tier


class _Stats:
    __slots__ = ("frames", "bytes", "repeats", "idrs", "cap", "cap_n", "enc", "enc_n", "rtt", "rtt_n", "dec", "dec_n",
                 "queue", "queue_n")

    def __init__(self):
        for name in self.__slots__:
            setattr(self, name, 0)


def _avg(total, n) -> str:
    return f"{total / n:.1f}" if n else "-"


_background: set = set()


def _spawn(coro):
    task = asyncio.ensure_future(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


# --- sessão (asyncio) -----------------------------------------------------------

# Taxa em que a última transmissão de cada IP terminou: a próxima começa dela, se for recente.
# ip -> (taxa, instante do fim, duração da transmissão)
_converged: dict = {}
CONVERGED_MAX_AGE = 600.0
CONVERGED_TRUST = 30.0  # transmissão curta: começa no máximo em START_TARGET


def _start_target(peer: str, now: float, net: str = "good") -> int:
    target = _known_target((peer, net), now)
    return min(target, BAD_START_TARGET) if net == "bad" else target


def _good_cap() -> int:
    mbps = _settings.get("video_max_mbps") if _settings is not None else None
    if isinstance(mbps, (int, float)) and not isinstance(mbps, bool) and 2 <= mbps <= 100:
        return int(mbps * 1_000_000)
    return GOOD_MAX_BITRATE


def _known_target(key: tuple, now: float) -> int:
    known = _converged.get(key)
    if known is None or now - known[1] > CONVERGED_MAX_AGE:
        return START_TARGET
    target, _ended, length = known
    return target if length >= CONVERGED_TRUST else min(target, START_TARGET)


class VideoSession:
    """Uma conexão /ws/video. O asyncio decide quando capturar (ritmo, bytes a caminho, repetições,
    quadros-chave, resolução) e manda os quadros; captura e codificação rodam em screen.executor."""

    def __init__(self, ws, sessions: list, watching, peer: str | None):
        self.ws = ws
        self.sessions = sessions  # sessões abertas (no máximo MAX_SESSIONS)
        self.watching = watching  # watching(True/False): mantém o monitor do PC aceso
        self.peer = peer or "?"
        self.pipe = _Pipe()
        self.wake = asyncio.Event()
        self.closing = False
        self.dead: str | None = None  # motivo de o vídeo não funcionar aqui (o celular usa imagens)
        self.bad = 0
        self.infos = 0
        self.watching_on = False
        self.pad_told = False  # já avisou que o driver do controle falta
        self.pad_pending: list | None = None  # lotes que chegaram enquanto o controle era criado
        self.pad_watch: asyncio.Task | None = None
        self.pad_freed = False  # já registrou no log que soltou os controles por silêncio
        self.last_msg_at = time.monotonic()  # última mensagem qualquer do celular
        # o que o celular pediu
        self.want = False
        self.monitor = 0
        self.req_fps = DEFAULT_FPS
        self.hz: float | None = None  # taxa de atualização da tela do celular (do "info")
        self.fps = DEFAULT_FPS  # efetivo: min(pedido, max(hz, 60))
        self.rc = RateControl(DEFAULT_BITRATE, DEFAULT_FPS, START_TARGET)
        self.req_bitrate = DEFAULT_BITRATE  # teto pedido (o efetivo, em rc, pode ser menor com net "bad")
        self.net = "good"
        self.restart = False
        # som
        # o celular quer som (cfg "audio"); só liga quando ele pede, então app antigo (sem som) não recebe pacotes que não conhece
        self.audio_on = False
        self.audio_rate = 0  # taxa inscrita na captura (0 = sem som agora)
        self.audio_q: collections.deque = collections.deque()
        self.audio_wake = asyncio.Event()
        self.audio_task: asyncio.Task | None = None
        self.audio_epoch = None  # (taxa, época) do último "audio" mandado
        self.audio_seq = 0
        self.audio_base: int | None = None
        self.audio_bytes = self.audio_drops = 0
        self.gen = 0
        self.idr_wanted = False
        self.amf_retry_at = 0.0
        # resolução
        self.tier = 0
        self.tier_low_since: float | None = None
        self.tier_high_since: float | None = None
        self.smooth_target: float | None = None
        self.tier_at: float | None = None
        self.refine_qp = _RefineQP()
        # transmissão atual
        self.streaming = False
        self.size = (0, 0)
        self.screen_size = (0, 0)
        self.unavailable = False
        self.retry_at = 0.0
        self.dxgi_fail_since: float | None = None
        self._reset_flow(time.perf_counter())
        # rede (vale entre reinícios da transmissão)
        self.acks = 0
        self.ack_min = _MinWindow(HISTORY)
        self.window = FIRST_WINDOW
        self.sec = _Stats()
        self.total = _Stats()
        self.diag = _Stats()
        self.started_at = self.sec_started = self.next_stats = self.diag_started = 0.0
        self.shown = {"cap": 0.0, "enc": 0.0, "rtt": 0.0, "dec": 0.0, "q": 0.0}

    # A taxa-alvo e o teto pedido moram no controle de taxa.
    @property
    def target(self) -> int:
        return self.rc.target

    @target.setter
    def target(self, value: int):
        self.rc.target = int(value)

    @property
    def max_bitrate(self) -> int:
        return self.rc.max_bitrate

    @max_bitrate.setter
    def max_bitrate(self, value: int):
        self.rc.configure(max_bitrate=int(value))

    def _reset_flow(self, now: float):
        # O seq recomeça em 1 a cada "started": um ack que o celular mandou antes de ver o "started"
        # fala de um quadro da transmissão anterior. Os seqs que ainda podiam ser confirmados lá
        # ficam suspeitos até chegar o primeiro ack que só pode ser desta transmissão.
        old_seq, old_acked = getattr(self, "seq", 0), getattr(self, "acked", 0)
        self.stale = (old_acked, old_seq) if old_seq > old_acked else None
        self.seq = 0  # último seq mandado
        self.acked = 0  # último seq confirmado (os acks são cumulativos)
        self.sent_at: dict[int, float] = {}
        self.last_ack_at = now
        self.last_real_at = -math.inf
        self.last_encode_at = now
        self.last_idr_at = -math.inf
        self.refining = False  # tela parada com repetições de refino ainda por mandar
        self.refine_index = 0
        self.refine_last_q: int | None = None
        self.refine_seq = 0  # seq da última repetição de refino (a próxima espera a confirmação dela)
        self.last_change_at = now  # último quadro com tela nova (ou quadro-chave)
        self.stuck_count = 0
        self.last_stuck_at = -math.inf
        self.rc.reset_stream(now)

    @property
    def inflight(self) -> int:
        return self.seq - self.acked

    # --- ciclo de vida -------------------------------------------------------

    async def run(self):
        loop = asyncio.get_running_loop()
        self._register()
        streamer = None
        try:
            # Já testado: responde na hora, sem entrar na fila da thread de captura.
            ok = amf.known()
            if ok is None:
                ok = await loop.run_in_executor(screen.executor, amf.available)
            await self._send({"t": "hello", "v": PROTOCOL, "encoder": "amf" if ok else None})
            if ok:
                streamer = asyncio.create_task(self._stream())
                streamer.add_done_callback(self._stream_done)
            else:
                await self._give_up(f"Codificador de vídeo indisponível: {amf.reason()}.")
            async for msg in self.ws:
                if msg.type == WSMsgType.TEXT:
                    self._on_text(msg.data)
                # Binário e outros: ignorados.
        except ConnectionError:
            pass
        except Exception:
            log.exception("vídeo: falha na conexão de %s", self.peer)
        finally:
            self.closing = True
            self.want = False
            gamepad.manager.release(self)  # solta só o que este celular segurava
            self._audio_update()
            if streamer is not None:
                streamer.cancel()
            self._unregister()
            self._end_stream("conexão fechada")
            self._release()

    def _register(self):
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(0).replace()
        self.sessions.append(self)

    def _unregister(self):
        if self in self.sessions:
            self.sessions.remove(self)

    def replace(self):
        """Chegou uma conexão nova e já há o máximo: esta (a mais antiga) sai."""
        log.info("vídeo: conexão de %s substituída por uma nova", self.peer)
        self.closing = True
        self.want = False
        self.wake.set()
        gamepad.manager.release(self)
        self._audio_update()
        self._end_stream("conexão substituída")
        self._release()
        _spawn(self._close(CLOSE_REPLACED, "substituída"))

    def _release(self):
        # O codificador é liberado na thread de captura, depois de qualquer quadro em andamento.
        try:
            screen.executor.submit(self.pipe.close)
        except RuntimeError:
            pass  # servidor fechando

    def _stream_done(self, task: asyncio.Task):
        if task.cancelled() or task.exception() is None:
            return
        log.error("vídeo: a transmissão para %s parou com erro", self.peer, exc_info=task.exception())
        self.closing = True
        self._end_stream("erro")
        if not self.ws.closed:
            _spawn(self._close(CLOSE_ERROR, "erro"))

    async def _close(self, code: int, text: str):
        try:
            await self.ws.close(code=code, message=text.encode())
        except ConnectionError:
            pass

    async def _send(self, obj: dict):
        if self.ws.closed:
            return
        try:
            await self.ws.send_json(obj)
        except ConnectionError:
            self.closing = True
            self.wake.set()

    def _watch(self, on: bool):
        if on != self.watching_on:
            self.watching_on = on
            try:
                self.watching(on)
            except Exception:
                log.exception("vídeo: falha ao manter o monitor aceso")

    # --- mensagens do celular -------------------------------------------------

    def _on_text(self, text: str):
        self.last_msg_at = time.monotonic()
        try:
            msg = parse(text)
        except ValueError as exc:
            self.bad += 1
            if self.bad <= 5:
                log.info("vídeo: mensagem inválida de %s: %s", self.peer, exc)
            return
        if msg is None:
            return
        kind = msg["t"]
        if kind == "ack":
            self._on_ack(msg["s"], msg["p"], msg.get("a"), msg.get("r"))
        elif kind == "start":
            self._on_start(msg)
        elif kind == "cfg":
            if "fps" in msg:
                self.req_fps = msg["fps"]
                self._apply_fps()
            if "bitrate" in msg:
                # Teto novo. Se subiu, o controle de taxa sobe até lá aos poucos.
                self.req_bitrate = msg["bitrate"]
            self._apply_net(msg)
            self.wake.set()
        elif kind == "idr":
            if self.want:
                self.idr_wanted = True
                self.wake.set()
        elif kind == "stop":
            self.want = False
            self.restart = False
            self.idr_wanted = False
            self.wake.set()
        elif kind == "pad":
            self._on_pad(msg["m"])
        elif kind == "pad-off":
            self.pad_pending = None
            gamepad.manager.release(self)
        elif kind == "pad-ka":
            pass  # "ainda estou segurando": só conta como mensagem (last_msg_at)
        elif kind == "info":
            self.infos += 1
            if self.infos <= 10:  # é reenviado quando muda: o bastante para o diagnóstico
                parts = [f"{k}={str(v)[:80]}" for k, v in msg.items() if k not in ("t", "wifi")]
                wifi = msg.get("wifi")
                if wifi:
                    parts.append("wifi " + " ".join(f"{wifi[k]:g} {unit}" for k, unit in
                                                    (("mhz", "MHz"), ("mbps", "Mbps"), ("rssi", "dBm")) if k in wifi))
                log.info("vídeo: celular %s: %s", self.peer, " ".join(parts))
            if "hz" in msg:
                hz = msg["hz"]
                ok = isinstance(hz, (int, float)) and not isinstance(hz, bool) and 1 <= hz <= 1000
                self.hz = float(hz) if ok else None
                self._apply_fps()

    def _apply_net(self, msg: dict):
        """Internet boa/ruim e som ligado/desligado valem na hora, sem reconectar: teto, fps, resolução
        máxima (troca = um quadro-chave), sondagem e taxa do som."""
        if "audio" in msg:
            self.audio_on = msg["audio"]
        if msg.get("net", self.net) != self.net:
            self.net = msg["net"]
            if self.streaming:
                log.info("vídeo: internet %s para %s", "ruim" if self.net == "bad" else "boa", self.peer)
        bad = self.net == "bad"
        self.rc.careful = bad
        self.rc.configure(max_bitrate=min(self.req_bitrate, BAD_MAX_BITRATE if bad else _good_cap()))
        self._apply_fps()
        if self.tier < self.min_tier:
            self._set_tier(self.min_tier, time.perf_counter())
        self._audio_update()

    @property
    def min_tier(self) -> int:
        return BAD_MIN_TIER if self.net == "bad" else 0

    def _apply_fps(self):
        """FPS efetivo: o pedido, mas não mais que a tela do celular mostra (mínimo 60); internet ruim: 60."""
        fps = self.req_fps
        if self.hz:
            fps = min(fps, max(round(self.hz), 60))
        if self.net == "bad":
            fps = min(fps, BAD_FPS)
        if fps != self.fps:
            if self.streaming:
                log.info("vídeo: %d fps para %s (pedido %d, tela do celular %.0f Hz)", fps, self.peer,
                         self.req_fps, self.hz or 0)
            self.fps = fps
            self.rc.configure(fps=fps)
            self.wake.set()

    def _on_pad(self, entries: list):
        """Controle físico do celular: o primeiro lote pluga (ou reaproveita) o controle virtual.
        Criar o controle roda na thread dele; os lotes que chegam enquanto isso esperam, em ordem."""
        manager = gamepad.manager
        if manager.holds(self):
            manager.apply(self, entries)
            return
        if self.pad_pending is not None:
            self.pad_pending.extend(entries)
            del self.pad_pending[:-256]
            return
        self.pad_pending = list(entries)
        _spawn(self._pad_acquire())

    async def _pad_acquire(self):
        manager = gamepad.manager
        ok = await manager.acquire_async(self, self._send)
        pending, self.pad_pending = self.pad_pending, None
        if self.closing or pending is None:  # fechou ou mandou pad-off enquanto isso
            if ok:
                manager.release(self)
            return
        if not ok:
            if not self.pad_told:
                self.pad_told = True
                await self._send({"t": "pad", "ok": False, "msg": gamepad.NO_DRIVER})
            return
        log.info("vídeo: controle físico de %s ligado ao controle virtual", self.peer)
        if pending:
            manager.apply(self, pending)
        if self.pad_watch is None or self.pad_watch.done():
            self.pad_watch = _spawn(self._pad_silence())

    async def _pad_silence(self):
        """Conexão meio aberta (Wi-Fi caiu): se o celular não manda NADA há 1,5 s enquanto segura
        algo, solta os controles dele (continua dono). Com algo apertado ele manda pad-ka a cada 500 ms."""
        manager = gamepad.manager
        while not self.closing and manager.holds(self):
            await asyncio.sleep(PAD_CHECK)
            if manager.active(self) and time.monotonic() - self.last_msg_at >= PAD_SILENCE:
                if manager.neutralize(self):
                    if not self.pad_freed:
                        self.pad_freed = True
                        log.info("vídeo: %s parou de responder segurando o controle: botões soltos", self.peer)
                    else:
                        log.debug("vídeo: controles de %s soltos por silêncio", self.peer)

    def _on_start(self, msg: dict):
        if self.dead:
            _spawn(self._send({"t": "error", "fallback": True, "msg": self.dead}))
            return
        count = screen.monitor_count()
        monitor = min(msg["monitor"], count - 1) if count else msg["monitor"]  # monitor que existe
        params = (monitor, msg["fps"], msg["bitrate"])
        if self.want and not self.restart and params == (self.monitor, self.req_fps, self.req_bitrate):
            switched = (msg.get("audio", self.audio_on) != self.audio_on) or (msg.get("net", self.net) != self.net)
            if not switched:
                self.idr_wanted = True  # "start" repetido igual: o celular quer um quadro-chave
            # Só ligou/desligou o som ou trocou a internet: vale na hora, sem quadro-chave (a troca de
            # resolução da internet ruim, se houver, já manda o dela).
            self._apply_net(msg)
        else:
            if "net" in msg:
                self.net = msg["net"]
            if not self.want and not self.streaming:
                # Começo: uma taxa sensata (não o teto pedido); o controle sobe se a rede deixar.
                self.rc.target = _start_target(self.peer, time.monotonic(), self.net)
            self.monitor = monitor
            self.req_fps = msg["fps"]
            self.req_bitrate = msg["bitrate"]
            self._apply_net(msg)
            self.rc.target = max(min(MIN_TARGET, self.max_bitrate), min(self.rc.target, self.max_bitrate))
            self.rc.configure(fps=self.fps)
            self.tier = max(self.min_tier, tier_for(self.rc.target, self.tier))
            self.tier_low_since = self.tier_high_since = None
            self.smooth_target = self.tier_at = None
            self.want = True
            self.restart = True
            self.gen += 1
            self.idr_wanted = False
            self.amf_retry_at = 0.0
        self.wake.set()

    def _on_ack(self, seq: int, p: float, a: float | None = None, r: float | None = None):
        if not self.streaming or seq <= self.acked or seq > self.seq:
            return  # repetido, velho (de antes de um reinício) ou impossível
        if self.stale is not None:
            if self.stale[0] < seq <= self.stale[1]:
                return  # pode ser da transmissão anterior: o próximo ack (cumulativo) cobre este
            self.stale = None
        now = time.perf_counter()
        sent = self.sent_at.get(seq)
        if sent is None:
            return
        for old in [k for k in self.sent_at if k <= seq]:
            del self.sent_at[old]
        self.acked = seq
        self.last_ack_at = now
        self.stuck_count = 0
        before = self.rc.target
        rtt = self.rc.on_ack(seq, p, a, r, now)
        if rtt is None:
            rtt = max(0.0, now - sent - p / 1000)
        delay = now - sent
        self.acks += 1
        self.ack_min.add(now, delay)
        for st in (self.sec, self.total, self.diag):
            st.rtt += rtt * 1000
            st.rtt_n += 1
            st.dec += p
            st.dec_n += 1
            st.queue += self.rc.queue * 1000
            st.queue_n += 1
        self._update_window(now)
        if self.rc.target != before:
            self._target_changed(before, self.rc.target)
        self.wake.set()

    def _target_changed(self, before: int, after: int):
        # Só quedas grandes vão para o log (troca de resolução tem a linha dela).
        if after < before * 0.7:
            log.info("vídeo: taxa para %s: %.1f -> %.1f Mbps (%s; banda %s)", self.peer, before / 1e6, after / 1e6,
                     self.rc.why, f"{self.rc.bw_bps / 1e6:.1f} Mbps" if self.rc.bw_bps else "?")
        else:
            log.debug("vídeo: taxa %.1f -> %.1f Mbps (%s)", before / 1e6, after / 1e6, self.rc.why)

    def _update_window(self, now: float):
        if self.acks < 10:
            self.window = FIRST_WINDOW
            return
        low = self.ack_min.get(now)
        if low is not None:
            self.window = max(MIN_WINDOW, min(MAX_WINDOW, math.ceil(low * self.fps) + 1))

    def _update_tier(self, now: float):
        """Resolução pela taxa, com histerese: desce depois de 2 s abaixo, sobe depois de 4 s bem acima.
        Vale a taxa suavizada (~2 s), não os picos curtos de quando o controle sonda a rede; para
        subir, a banda medida também tem de dar."""
        dt = max(0.0, now - self.tier_at) if self.tier_at is not None else 0.0
        self.tier_at = now
        if self.smooth_target is None or dt > 5:
            self.smooth_target = float(self.rc.target)
        else:
            self.smooth_target += (self.rc.target - self.smooth_target) * min(1.0, dt / TIER_SMOOTH)
        target, tier = self.smooth_target, self.tier
        up_target = min(target, self.rc.bw_bps) if self.rc.bw_bps and self.rc.bw_loaded else target
        if tier < self.min_tier:
            self._set_tier(self.min_tier, now)
        elif tier + 1 < len(TIERS) and target < TIER_LIMITS[tier]:
            self.tier_high_since = None
            if self.tier_low_since is None:
                self.tier_low_since = now
            elif now - self.tier_low_since >= TIER_DOWN_AFTER:
                self._set_tier(tier + 1, now)
        elif tier > self.min_tier and up_target >= TIER_LIMITS[tier - 1] * TIER_UP_MARGIN:
            self.tier_low_since = None
            if self.tier_high_since is None:
                self.tier_high_since = now
            elif now - self.tier_high_since >= TIER_UP_AFTER:
                self._set_tier(tier - 1, now)
        else:
            self.tier_low_since = self.tier_high_since = None

    def _set_tier(self, tier: int, now: float):
        old = self.tier
        self.tier = tier
        self.tier_low_since = self.tier_high_since = None
        self.refine_qp.reset()  # outro tamanho: o custo das repetições muda
        if self.screen_size[1]:
            w, h = tier_size(self.screen_size, tier)
            log.info("vídeo: resolução para %s: %s -> %dx%d (taxa %.1f Mbps)", self.peer,
                     "x".join(map(str, tier_size(self.screen_size, old))), w, h, self.rc.target / 1e6)

    # --- transmissão ----------------------------------------------------------

    def _plan(self, now: float) -> tuple[str | None, float]:
        """Próxima ação e, se nenhuma, quanto esperar (segundos)."""
        timers = [self.next_stats] if self.streaming else []
        if self.unavailable:
            if now < self.retry_at:
                return None, min([self.retry_at] + timers) - now
            return ("start" if self.restart else "idr"), 0.0
        if self.restart:
            if now < self.amf_retry_at:
                return None, self.amf_retry_at - now
            return "start", 0.0
        if self.streaming and tier_size(self.screen_size, self.tier) != self.size and self.screen_size[1]:
            return "idr", 0.0  # resolução nova: o próximo passo recria o codificador (quadro-chave)
        interval = 1.0 / self.fps
        inflight = self.inflight
        rc = self.rc
        ref = 0.0
        if inflight > 0:
            # Desde quando esperamos confirmação: o último ack ou o envio do quadro mais velho.
            ref = max(self.last_ack_at, self.sent_at.get(self.acked + 1, now))
            if now - ref >= NO_ACK_CLOSE:
                return "close", 0.0
            timers.append(ref + NO_ACK_CLOSE)
        if self.idr_wanted:
            at = self.last_idr_at + IDR_GAP
            if now >= at:
                return "idr", 0.0
            timers.append(at)
        if inflight > 0 and self.stuck_count < STUCK_MAX:
            at = max(ref, self.last_stuck_at) + STUCK_AFTER
            if now >= at:
                return "stuck", 0.0
            timers.append(at)
        # Refino: tela parada há REFINE_IDLE, um intervalo depois do último quadro, só depois de a
        # repetição anterior sair do decodificador e só se couber no limite de bytes a caminho.
        if self.refining and inflight < self.window + 1 and self.acked >= self.refine_seq and not rc.stalled:
            at = max(self.last_encode_at + interval, self.last_change_at + REFINE_IDLE)
            if now >= at:
                if self._refine_qp() is None:
                    self.refining = False
                elif rc.can_send(now, self._refine_budget() or 0):
                    return "refine", 0.0
            else:
                timers.append(at)
        # Quadro novo só com espaço na janela E no limite de bytes; fila de verdade: espera esvaziar.
        if inflight < self.window and rc.can_send(now):
            at = self.last_real_at + interval
            if now >= at:
                return "real", min(CAPTURE_WAIT, max(0.0, min(timers, default=math.inf) - now))
            timers.append(at)
        return None, max(0.0, min(timers, default=1.0) - now)

    def _refine_budget(self) -> int | None:
        return self.rc.refine_budget()

    def _refine_qp(self) -> int | None:
        budget = self.rc.refine_budget()
        if budget is None:
            return None
        return self.refine_qp.plan(self.refine_index, budget, self.refine_last_q)

    async def _stream(self):
        loop = asyncio.get_running_loop()
        while not self.closing:
            if not self.want or self.dead:
                if self.streaming:
                    self._end_stream("parada pelo celular" if not self.dead else "indisponível")
                if self.pipe.enc is not None:
                    await loop.run_in_executor(screen.executor, self.pipe.close)
                    continue
                self._watch(False)
                self.unavailable = False
                self.dxgi_fail_since = None
                self.wake.clear()
                await self.wake.wait()
                continue
            self._watch(True)
            now = time.perf_counter()
            if self.streaming and now >= self.next_stats:
                await self._send_stats(now)
                continue
            if self.streaming:
                self._update_tier(now)
            action, wait = self._plan(now)
            if action is None:
                self.wake.clear()
                if wait > 0:
                    try:
                        await asyncio.wait_for(self.wake.wait(), wait)
                    except TimeoutError:
                        pass
                continue
            if action == "close":
                log.info("vídeo: %s não confirma os quadros há %.0f s; fechando a conexão", self.peer, NO_ACK_CLOSE)
                self.closing = True
                self._end_stream("sem resposta do celular")
                await self._close(CLOSE_NO_ACK, "sem resposta")
                return
            req = _Request(action, self.monitor, self.fps, self._video_target(), wait=wait,
                           allow_new=self.inflight < self.window and self.rc.can_send(now),
                           restart=action == "start", gen=self.gen, tier=self.tier,
                           max_qp=(self._refine_qp() or 0) if action == "refine" else 0)
            began = time.perf_counter()
            res = await loop.run_in_executor(screen.executor, self.pipe.step, req)
            took = time.perf_counter() - began
            if took > SLOW_STEP:
                # Normal são poucos ms. Demora assim costuma ser o driver de vídeo se recuperando.
                log.info("vídeo: a captura (%s) demorou %.1f s; resultado: %s", action, took, res.kind)
            if self.closing:
                return
            await self._handle(res, req)

    async def _handle(self, res: _Result, req: _Request):
        if not self.want or req.gen != self.gen:
            return  # parou ou recomeçou enquanto a captura rodava: o próximo passo recria tudo
        now = time.perf_counter()
        kind = res.kind
        if kind == "none":
            return
        if kind == "retry":
            self.restart = True
            self.amf_retry_at = now + AMF_RETRY_DELAY
            return
        if kind == "fallback":
            await self._give_up(res.msg)
            return
        if kind == "unavailable":
            await self._unavailable(res, now)
            return
        self.dxgi_fail_since = None
        if self.unavailable:
            self.unavailable = False
            log.info("vídeo: a captura voltou")
            await self._send({"t": "status", "msg": "ok"})
        if res.new_stream:
            self.restart = False
            self.monitor = res.monitor  # o que a captura usou de fato (índice já ajustado)
            self._begin(res, now)
            await self._send({"t": "started", "monitor": res.monitor, "w": res.size[0], "h": res.size[1],
                              "fps": self.fps, "bitrate": self.max_bitrate})
        if self.closing or not self.want or req.gen != self.gen:
            return
        if res.idr:
            self.idr_wanted = False  # pedidos que chegaram até aqui são atendidos por este
            self.last_idr_at = now
        if req.action == "stuck":
            self.stuck_count += 1
            self.last_stuck_at = now
        refine = False
        if res.fresh or res.idr:
            if res.fresh:
                self.last_real_at = res.captured_at
            # Tela nova (ou quadro-chave, que sai borrado): as repetições de refino recomeçam.
            self.last_change_at = now
            self.refining = True
            self.refine_index = 0
            self.refine_last_q = None
        elif req.action == "refine" and req.max_qp:
            self.refine_qp.learn(self.refine_index, req.max_qp, len(res.data))
            self.refine_last_q = req.max_qp
            self.refine_index += 1
            refine = True
        self.last_encode_at = now
        self.seq = self.seq % 0xFFFFFFFF + 1
        if refine:
            self.refine_seq = self.seq
        self.sent_at[self.seq] = now
        self.rc.on_send(self.seq, len(res.data), now, real=res.fresh, window_full=self.inflight >= self.window)
        for st in (self.sec, self.total, self.diag):
            st.frames += 1
            st.bytes += len(res.data)
            st.enc += res.enc
            st.enc_n += 1
            st.repeats += not res.fresh
            st.idrs += res.idr
            if res.cap is not None:
                st.cap += res.cap
                st.cap_n += 1
        flags = (FLAG_IDR if res.idr else 0) | (0 if res.fresh else FLAG_REPEAT)
        if self.audio_q:
            await asyncio.sleep(0)  # som pronto sai antes deste quadro (o envio dele é inteiro)
        if self.ws.closed:
            return
        try:
            await self.ws.send_bytes(HEADER.pack(TYPE_VIDEO, flags, 0, self.seq, res.stamp) + res.data)
        except ConnectionError:
            self.closing = True

    async def _unavailable(self, res: _Result, now: float):
        if res.secure:
            self.dxgi_fail_since = None
        elif self.dxgi_fail_since is None:
            self.dxgi_fail_since = now
        elif now - self.dxgi_fail_since >= DXGI_GIVE_UP:
            await self._give_up("Não foi possível capturar a tela pela placa de vídeo.")
            return
        self.retry_at = now + RETRY_EVERY
        if not self.unavailable:
            self.unavailable = True
            log.info("vídeo: captura indisponível (%s)", "tela protegida do Windows" if res.secure else res.msg)
            await self._send({"t": "status", "msg": "unavailable"})

    async def _give_up(self, msg: str):
        if self.dead:
            return
        self.dead = msg
        self.want = False
        log.info("vídeo: %s vai usar o modo de imagens: %s", self.peer, msg)
        self._end_stream("indisponível")
        await self._send({"t": "error", "fallback": True, "msg": msg})
        self.wake.set()

    def _begin(self, res: _Result, now: float):
        if self.size != res.size:
            self.refine_qp.reset()
        self._reset_flow(now)
        self.size = res.size
        self.screen_size = res.screen
        _streaming.add(self)
        self._audio_update(streaming=True)
        if not self.streaming:
            self.streaming = True
            self.started_at = self.sec_started = self.diag_started = now
            self.next_stats = now + 1.0
            self.sec, self.total, self.diag = _Stats(), _Stats(), _Stats()
            self.target_sum = 0.0
            self.target_n = 0
        log.info("vídeo: transmitindo o monitor %d (%dx%d, %d fps, alvo %.1f Mbps, até %.0f Mbps) para %s",
                 res.monitor, res.size[0], res.size[1], self.fps, self.rc.target / 1e6, self.max_bitrate / 1e6,
                 self.peer)

    def _line(self, st: _Stats, secs: float) -> str:
        bw = self.rc.bw_bps
        return (f"{st.frames / secs:.0f} fps {self.size[0]}x{self.size[1]} alvo {self.rc.target / 1e6:.1f} Mbps "
                f"banda {f'{bw / 1e6:.0f}' if bw else '?'} Mbps fila {_avg(st.queue, st.queue_n)} ms "
                f"rtt {_avg(st.rtt, st.rtt_n)} ms dec {_avg(st.dec, st.dec_n)} ms cap {_avg(st.cap, st.cap_n)} ms "
                f"cod {_avg(st.enc, st.enc_n)} ms")

    def _end_stream(self, why: str):
        _streaming.discard(self)
        self._audio_update(streaming=False)
        if not _streaming:
            try:  # na thread de captura, depois do que estiver rodando lá (ordem com a próxima subida)
                screen.executor.submit(_restore_gpu_priority)
            except RuntimeError:
                pass  # servidor fechando
        if self.streaming:
            self.streaming = False
            t = self.total
            secs = max(0.001, time.perf_counter() - self.started_at)
            log.info(
                "vídeo: transmissão para %s encerrada (%s) após %.0f s: %d quadros (%d repetições, %d quadros-chave), "
                "%.0f kbps, alvo médio %.1f Mbps; médias: %s",
                self.peer, why, secs, t.frames, t.repeats, t.idrs, t.bytes * 8 / 1000 / secs,
                (self.target_sum / self.target_n if self.target_n else self.rc.target) / 1e6, self._line(t, secs),
            )
            if secs >= 5:
                _converged[(self.peer, self.net)] = (self.rc.target, time.monotonic(), secs)
                if len(_converged) > 64:
                    _converged.pop(next(iter(_converged)))
        self._watch(False)

    async def _send_stats(self, now: float):
        s = self.sec
        elapsed = max(0.001, now - self.sec_started)
        for name, total, n in (("cap", s.cap, s.cap_n), ("enc", s.enc, s.enc_n), ("rtt", s.rtt, s.rtt_n),
                               ("dec", s.dec, s.dec_n), ("q", s.queue, s.queue_n)):
            if n:
                self.shown[name] = round(total / n, 1)  # sem amostra neste segundo: mantém a anterior
        bw = self.rc.bw_bps
        msg = {"t": "stats", "fps": round(s.frames / elapsed, 1),
               **{k: self.shown[k] for k in ("cap", "enc", "rtt", "dec")},
               "kbps": round(s.bytes * 8 / 1000 / elapsed), "target": self.rc.target, "win": self.window,
               "w": self.size[0], "h": self.size[1],
               "bw": round(bw / 1000) if bw else 0, "q": self.shown["q"]}  # bw em kbps; target em bps
        if self.audio_on:
            msg["aud"] = {"kbps": round(self.audio_bytes * 8 / 1000 / elapsed), "drop": self.audio_drops}
            self.audio_bytes = self.audio_drops = 0  # os dois por segundo
        self.target_sum += self.rc.target
        self.target_n += 1
        self.sec = _Stats()
        self.sec_started = now
        self.next_stats = now + 1.0
        if now - self.diag_started >= LOG_EVERY:
            log.info("vídeo: %s", self._line(self.diag, now - self.diag_started))
            self.diag = _Stats()
            self.diag_started = now
        await self._send(msg)

    # --- som ------------------------------------------------------------------

    def _video_target(self) -> int:
        """Taxa do codificador de vídeo: a do controle menos a do som (que divide o mesmo enlace)."""
        target = self.rc.target
        return max(target // 2, target - self.audio_rate) if self.audio_rate else target

    def _audio_update(self, streaming: bool | None = None):
        """Inscreve (ou tira) esta conexão na captura de som: só transmitindo vídeo e com som ligado."""
        live = self.streaming if streaming is None else streaming
        rate = 0
        if live and self.audio_on and not self.closing:
            rate = audio.BITRATE_BAD if self.net == "bad" else audio.BITRATE_GOOD
        if rate == self.audio_rate:
            return
        self.audio_rate = rate
        self.audio_q.clear()
        if not rate:
            audio.hub.unsubscribe(self)
            self.audio_epoch = None
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # fora do asyncio (testes de unidade): sem som
            self.audio_rate = 0
            return
        try:
            audio.hub.subscribe(self, rate, self._on_audio, loop)
        except Exception:
            log.exception("vídeo: falha ao ligar o som")
            self.audio_rate = 0
            return
        if self.audio_task is None or self.audio_task.done():
            self.audio_task = _spawn(self._audio_writer())

    def _on_audio(self, packet):
        """Pacote novo da thread de som (já no asyncio)."""
        if packet.bitrate != self.audio_rate or self.closing:
            return  # taxa antiga (troca de internet boa/ruim) ou fechando
        if len(self.audio_q) >= AUDIO_QUEUE_MAX:
            self.audio_q.popleft()  # mais de 200 ms parado no socket: o mais velho não serve mais
            self.audio_drops += 1
        self.audio_q.append(packet)
        self.audio_wake.set()

    async def _audio_writer(self):
        """Manda o som assim que chega, sem esperar o vídeo: cada envio entra inteiro no socket, então
        um pacote de som espera no máximo o quadro de vídeo que já estava sendo escrito."""
        while not self.closing and not self.ws.closed:
            if not self.audio_q:
                self.audio_wake.clear()
                await self.audio_wake.wait()
                continue
            packet = self.audio_q.popleft()
            # Idade contada da captura (não de quando ficou pronto): se a própria captura atrasou, também é velho.
            if time.perf_counter() * 1e6 - packet.qpc_us > AUDIO_MAX_AGE * 1e6:
                self.audio_drops += 1  # ficou esperando o socket: chegaria tarde demais para tocar
                continue
            key = (packet.bitrate, packet.epoch)
            if key != self.audio_epoch:
                # Começo (ou codificador novo): o celular (re)cria o decodificador com isto.
                self.audio_epoch = key
                self.audio_seq = 0
                self.audio_base = packet.index
                await self._send({"t": "audio", "codec": "opus", "rate": audio.RATE, "ch": audio.CHANNELS,
                                  "frame": audio.FRAME, "pre": audio.hub.preskip})
            self.audio_seq = (self.audio_seq + 1) & 0xFFFF
            frames = (packet.index - self.audio_base) & 0xFFFFFFFF
            try:
                await self.ws.send_bytes(HEADER.pack(TYPE_AUDIO, 0, self.audio_seq, frames, int(packet.qpc_us))
                                         + packet.data)
            except ConnectionError:
                self.closing = True
                self.wake.set()
                return
            self.audio_bytes += len(packet.data) + HEADER.size
