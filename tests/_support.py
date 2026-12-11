"""Ferramentas comuns dos testes: caminhos, FFmpeg, servidor de teste, cliente de vídeo, H.264."""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PYTHON = sys.executable
# Pasta dos arquivos temporários e do resumo das medidas (results.json).
OUT = Path(os.environ.get("PCONTROL_TEST_DIR") or Path(tempfile.gettempdir()) / "pcontrol-tests")
OUT.mkdir(parents=True, exist_ok=True)
# Portas do servidor de teste. NUNCA a 8765 (a do servidor de verdade).
PORTS = range(8790, 8795)
PASSWORD = "senha-de-teste-123"
HEADER = struct.Struct(">BBHIQ")

_FFMPEG_DIRS = [
    os.environ.get("PCONTROL_FFMPEG_DIR", ""),
    str(Path.home() / r"AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
                     r"\ffmpeg-9.0.2-full_build\bin"),
]


def tool(name: str) -> str | None:
    """Caminho do ffmpeg/ffprobe (só para os testes), ou None."""
    for folder in _FFMPEG_DIRS:
        if folder and (Path(folder) / f"{name}.exe").exists():
            return str(Path(folder) / f"{name}.exe")
    return shutil.which(name)


FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")


def amf_available() -> bool:
    from pcontrol import amf, screen
    return screen.executor.submit(amf.available).result()


def record(section: str, values: dict):
    """Guarda medidas em OUT/results.json (lidas no relatório) e as mostra no console."""
    path = OUT / "results.json"
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    data[section] = values
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    print(f"\n  [{section}] {json.dumps(values, ensure_ascii=False)}", flush=True)


# --- segurança dos testes com o controle de verdade ---------------------------

KNOWN_GAME_HINTS = ("steamapps", "epic games", "riot games", "battle.net", "ubisoft", "ea games", "xboxgames",
                    r"gog galaxy\games", "\\games\\")


def game_running() -> str | None:
    """Motivo para NÃO plugar o controle virtual de verdade (um jogo receberia os botões), ou None.

    Olha processos que usam mais de 20% da placa de vídeo (3D) e executáveis em pastas de jogos."""
    import psutil
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        exe = (proc.info.get("exe") or "").lower()
        if any(hint in exe for hint in KNOWN_GAME_HINTS):
            return f"jogo aberto: {proc.info.get('name')}"
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             r"(Get-Counter '\GPU Engine(*engtype_3D)\Utilization Percentage' -ErrorAction SilentlyContinue)"
             ".CounterSamples | Where-Object {$_.CookedValue -gt 20} | ForEach-Object {$_.InstanceName}"],
            capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "não deu para conferir o uso da placa de vídeo"
    for line in out.split():
        if line.startswith("pid_"):
            pid = int(line.split("_")[1])
            try:
                name = psutil.Process(pid).name()
            except psutil.Error:
                name = str(pid)
            return f"{name} usando mais de 20% da placa de vídeo"
    return None


# --- H.264 -------------------------------------------------------------------

def nal_types(au: bytes) -> list[int]:
    out, i = [], 0
    while True:
        j = au.find(b"\x00\x00\x01", i)
        if j < 0 or j + 3 >= len(au):
            return out
        out.append(au[j + 3] & 0x1F)
        i = j + 3


def ffprobe_frames(path) -> dict:
    """Decodifica o arquivo inteiro: {"frames": n, "width", "height", "profile", "errors": texto}."""
    r = subprocess.run([FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name,profile,width,height,nb_read_frames,has_b_frames", "-of", "json",
                        str(path)], capture_output=True, text=True, timeout=120)
    info = json.loads(r.stdout or "{}").get("streams", [{}])[0]
    return {"frames": int(info.get("nb_read_frames", 0) or 0), "width": info.get("width"),
            "height": info.get("height"), "profile": info.get("profile"), "codec": info.get("codec_name"),
            "has_b_frames": info.get("has_b_frames"), "errors": r.stderr.strip()}


def ffmpeg_decode_errors(path) -> str:
    r = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True,
                       timeout=120)
    return r.stderr.strip()


# --- servidor de teste --------------------------------------------------------

LIVE_PORTS = {8765, 8766}  # servidor do usuário (HTTP e descoberta UDP): nunca


def free_port() -> int:
    for port in PORTS:
        if port in LIVE_PORTS:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("nenhuma porta livre entre 8790 e 8794")


class TestServer:
    """server.py num processo separado, com config e senha temporárias, só em 127.0.0.1."""

    def __init__(self, name: str, env: dict | None = None):
        self.extra_env = env or {}
        self.port = free_port()
        self.dir = OUT / f"server-{name}-{self.port}"
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.log_path = self.dir / "server.log"
        self.proc = None
        self.token = None

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        from pcontrol.config import Config
        config = Config(self.dir / "config.json")
        config.data["port"] = self.port
        config.data["discovery_port"] = self.port  # UDP na mesma faixa de teste (nunca a 8766 do usuário)
        config.data["keep_awake"] = False
        config.set_password(PASSWORD)
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **self.extra_env)
        self.log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            # Pela entrada de teste: a linha de comando não tem "<raiz>\\server.py" (o parar.ps1 do
            # usuário não confunde os dois). Sem supervisor: nenhum processo além dos nossos.
            [PYTHON, str(ROOT / "tests" / "_srv_entry.py"), "--sem-supervisor", "--porta", str(self.port), "--config",
             str(self.dir / "config.json"), "--endereco", "127.0.0.1"],
            cwd=str(ROOT), stdout=self.log, stderr=subprocess.STDOUT, env=env,
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"o servidor de teste saiu: {self.log_text()}")
            with socket.socket() as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    break
            time.sleep(0.2)
        else:
            raise RuntimeError("o servidor de teste não abriu a porta")
        self.token = asyncio.run(self._login())
        return self

    async def _login(self):
        import aiohttp
        async with aiohttp.ClientSession() as http:
            async with http.post(self.base + "/api/login", json={"password": PASSWORD},
                                 headers={"X-PControl-App": "1"}) as resp:
                body = await resp.json()
                assert resp.status == 200, body
                return body["token"]

    def process(self):
        """O processo Python de verdade (o python.exe do venv é só um lançador)."""
        import psutil
        proc = psutil.Process(self.proc.pid)
        for child in proc.children(recursive=True):
            if "_srv_entry.py" in " ".join(child.cmdline()):
                return child
        return proc

    def log_text(self) -> str:
        try:
            return self.log_path.read_text("utf-8", errors="replace")
        except OSError:
            return ""

    def stop(self):
        """Mata só o que este objeto abriu (o processo e os filhos dele), nunca por nome."""
        if self.proc is None:
            return
        import psutil
        try:
            for child in psutil.Process(self.proc.pid).children(recursive=True):
                child.kill()
        except psutil.Error:
            pass
        self.proc.kill()
        self.proc.wait(10)
        self.log.close()
        self.proc = None

    def cookie(self):
        return {"Cookie": f"pc_session={self.token}"}


@contextlib.contextmanager
def server(name):
    srv = TestServer(name)
    try:
        yield srv.start()
    finally:
        srv.stop()


# --- cliente de vídeo ---------------------------------------------------------

class VideoClient:
    """Cliente mínimo do /ws/video, como o app: guarda quadros e mensagens com o instante de chegada."""

    def __init__(self, ws):
        self.ws = ws
        self.texts: list[dict] = []
        self.frames: list[dict] = []
        self.audio: list[dict] = []

    @classmethod
    async def open(cls, http, srv: TestServer, **kw):
        ws = await http.ws_connect(srv.base.replace("http", "ws") + "/ws/video", headers=srv.cookie(),
                                   max_msg_size=0, autoping=True, **kw)
        return cls(ws)

    async def send(self, obj):
        await self.ws.send_str(json.dumps(obj))

    async def next(self, timeout=5.0):
        """('text', dict) | ('frame', dict) | ('closed', código)."""
        import aiohttp
        msg = await self.ws.receive(timeout=timeout)
        now = time.perf_counter()
        if msg.type == aiohttp.WSMsgType.TEXT:
            data = json.loads(msg.data)
            self.texts.append(data)
            return "text", data
        if msg.type == aiohttp.WSMsgType.BINARY:
            kind, flags, seq16, seq, stamp = HEADER.unpack_from(msg.data)
            if kind == 2:  # som: nunca é confirmado
                packet = {"kind": kind, "flags": flags, "seq": seq16, "frame": seq, "stamp": stamp, "recv": now,
                          "data": msg.data[HEADER.size:]}
                self.audio.append(packet)
                return "audio", packet
            frame = {"kind": kind, "flags": flags, "zero": seq16, "seq": seq, "stamp": stamp, "recv": now,
                     "data": msg.data[HEADER.size:]}
            self.frames.append(frame)
            return "frame", frame
        if msg.type == aiohttp.WSMsgType.CLOSE:
            return "closed", msg.data  # código mandado pelo servidor
        return "closed", self.ws.close_code

    async def until_text(self, kind, timeout=5.0, ack=False):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"não chegou {kind}")
            what, data = await self.next(left)
            if what == "text" and data.get("t") == kind:
                return data
            if what == "frame" and ack:
                await self.ack(data)
            if what == "closed":
                raise ConnectionError(f"conexão fechada ({data}) esperando {kind}")

    async def ack(self, frame, p=0.0):
        await self.send({"t": "ack", "s": frame["seq"], "p": p})

    async def collect(self, seconds, ack=True):
        """Recebe por `seconds` segundos, confirmando cada quadro na hora (decodificador instantâneo)."""
        end = time.monotonic() + seconds
        got = []
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return got
            try:
                what, data = await self.next(left)
            except asyncio.TimeoutError:
                return got
            if what == "frame":
                got.append(data)
                if ack:
                    await self.ack(data)
            elif what == "closed":
                return got


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    k = min(len(values) - 1, max(0, round(q * (len(values) - 1))))
    return values[k]
