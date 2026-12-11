"""Inicia o PControl no PC.

    python server.py            inicia o servidor (e o reinicia sozinho se ele cair)
    python server.py --senha    define (ou troca) a senha de acesso
"""

import argparse
import asyncio
import getpass
import logging
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "pcontrol.log"

# Códigos de saída do servidor. Nestes o supervisor não reinicia: reiniciar não resolveria.
EXIT_OK = 0
EXIT_CONFIG = 2  # sem senha ou config.json estragado
EXIT_PORT = 3  # porta em uso (outro PControl rodando)
NO_RESTART = {EXIT_OK, EXIT_CONFIG, EXIT_PORT}


class _LogStream:
    """Substitui stdout/stderr no pythonw: prints e tracebacks vão para o log (que tem rotação)."""

    def __init__(self, level):
        self.level = level
        self.buffer = ""
        self.busy = threading.local()

    def write(self, text):
        if getattr(self.busy, "on", False):
            return len(text)  # erro dentro do próprio log: não entrar em laço
        self.busy.on = True
        try:
            self.buffer += text
            while "\n" in self.buffer:
                line, self.buffer = self.buffer.split("\n", 1)
                if line.strip():
                    logging.getLogger("pcontrol.saida").log(self.level, line.rstrip())
        finally:
            self.busy.on = False
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def _setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if sys.stdout is None or sys.stderr is None:
        # Sem console (pythonw, inicialização automática): log em arquivo, no máximo ~6 MB no total.
        handler = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
        sys.stdout = _LogStream(logging.INFO)
        sys.stderr = _LogStream(logging.ERROR)
    else:
        handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def _ask_password(config):
    print("Escolha a senha que o celular vai pedir para entrar (mínimo 6 caracteres).")
    while True:
        first = getpass.getpass("Senha: ")
        if len(first) < 6:
            print("Muito curta, tente de novo.")
            continue
        if getpass.getpass("Repita a senha: ") != first:
            print("As senhas não batem, tente de novo.")
            continue
        config.set_password(first)
        print("Senha salva. Aparelhos que já estavam conectados vão precisar entrar de novo.")
        return


# --- supervisor --------------------------------------------------------------

def _supervisor_log(msg: str):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} SUPERVISOR {msg}"
    if sys.stdout is not None:
        print(line, flush=True)
        return
    try:
        # Abre e fecha a cada linha: quem gira o arquivo de log é o servidor.
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _supervise(argv: list[str]) -> int:
    """Roda o servidor num processo filho e o reinicia se ele cair (erro, falha de driver...)."""
    crashes: list[float] = []
    while True:
        child = subprocess.Popen([sys.executable, str(ROOT / "server.py"), *argv, "--filho"])
        try:
            code = child.wait()
        except KeyboardInterrupt:
            try:
                child.wait(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                child.kill()
            return EXIT_OK
        if code in NO_RESTART:
            return code
        now = time.monotonic()
        crashes = [t for t in crashes if now - t < 120] + [now]
        # Caindo sem parar: espera mais entre as tentativas, para não ficar em laço.
        delay = 60 if len(crashes) >= 5 else 2
        _supervisor_log(f"o servidor parou (código {code}); reiniciando em {delay} s")
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            return EXIT_OK


# --- servidor ----------------------------------------------------------------

async def _serve(state, host, port, discovery_port):
    from aiohttp import web as aioweb

    from pcontrol import discovery, system, web

    app = web.create_app(state)
    runner = aioweb.AppRunner(app, access_log=None)
    await runner.setup()
    site = aioweb.TCPSite(runner, host, port)
    try:
        await site.start()
    except OSError:
        logging.error("A porta %s já está em uso. O PControl já está rodando?", port)
        await runner.cleanup()
        return EXIT_PORT
    try:
        await discovery.start(port, discovery_port)
    except OSError as exc:
        logging.warning("Busca automática na rede desativada (porta UDP %s): %s", discovery_port, exc)

    print()
    print("  PControl rodando.")
    lan, ts = system.lan_ip(), system.tailscale_ip()
    if lan:
        print(f"  Wi-Fi de casa:        http://{lan}:{port}")
    if ts:
        print(f"  De qualquer lugar:    http://{ts}:{port}  (Tailscale)")
    else:
        print("  De qualquer lugar:    instale o Tailscale no PC e no celular (veja o README).")
    print(f"  QR code para o celular: abra http://localhost:{port}/conectar neste PC")
    print()
    await asyncio.Event().wait()


def main():
    parser = argparse.ArgumentParser(description="PControl: controle o PC pelo celular")
    parser.add_argument("--senha", action="store_true", help="define a senha de acesso")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--porta", type=int)
    parser.add_argument("--endereco", default="0.0.0.0", help=argparse.SUPPRESS)
    parser.add_argument("--sem-supervisor", action="store_true", help="não reinicia sozinho se cair")
    parser.add_argument("--filho", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not args.senha and not args.filho and not args.sem_supervisor:
        return _supervise(sys.argv[1:])

    _setup_logging()

    from pcontrol import system
    from pcontrol.config import Config, ConfigError
    from pcontrol.web import State

    try:
        config = Config(args.config)
    except ConfigError as exc:
        logging.error("%s", exc)
        return EXIT_CONFIG
    if args.senha:
        _ask_password(config)
        return EXIT_OK
    if not config.has_password:
        logging.error("Nenhuma senha definida. Rode configurar.bat (ou: python server.py --senha).")
        return EXIT_CONFIG

    system.enable_dpi_awareness()
    logging.info("ajustes do Windows: %s", system.tune_process())
    if config.get("keep_awake"):
        system.keep_awake(True)

    port = args.porta or config.get("port")
    config.data["port"] = port
    state = State(config, ROOT)
    try:
        return asyncio.run(_serve(state, args.endereco, port, config.get("discovery_port")))
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main() or 0)
