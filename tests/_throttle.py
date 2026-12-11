"""Proxy TCP que limita a banda servidor -> celular (balde de fichas, fila sem limite, como um Wi-Fi
com buffer grande). Só para testes, em 127.0.0.1 numa porta da faixa de teste.

Ele também lê os cabeçalhos WebSocket que passam para marcar quando o 1º e o último byte de cada
mensagem binária (quadro) saíram dele, isto é, chegaram ao "celular", e quanto tempo cada quadro
esperou na fila."""

import socket
import threading
import time
from collections import deque

from tests import _support as sup

CHUNK = 1460


class ThrottleProxy:
    def __init__(self, target_port: int, bps: float):
        self.target_port = target_port
        self.bps = bps
        self.port = sup.free_port()
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen(4)
        self.closed = False
        self.socks = []
        self.lock = threading.Lock()
        self.frames = []  # por mensagem binária: [entrada no proxy, saída do 1º byte, saída do último]
        self.ready = threading.Condition(self.lock)
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.closed = True
        for s in [self.listener] + self.socks:
            try:
                s.close()
            except OSError:
                pass

    def frame_times(self, index: int, timeout=1.0):
        """(1º byte, último byte) da mensagem binária `index` (0 = primeira), em perf_counter."""
        end = time.perf_counter() + timeout
        with self.ready:
            while len(self.frames) <= index or self.frames[index][2] is None:
                left = end - time.perf_counter()
                if left <= 0:
                    return None
                self.ready.wait(left)
            f = self.frames[index]
            return f[1], f[2]

    def queue_delays(self, since: float = 0.0):
        with self.lock:
            return [(f[1] - f[0]) * 1000 for f in self.frames if f[1] is not None and f[0] >= since]

    def _accept(self):
        while not self.closed:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            server = socket.create_connection(("127.0.0.1", self.target_port))
            for s in (client, server):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.socks += [client, server]
            queue = deque()
            cond = threading.Condition()
            threading.Thread(target=self._pipe, args=(client, server), daemon=True).start()
            threading.Thread(target=self._read, args=(server, queue, cond), daemon=True).start()
            threading.Thread(target=self._write, args=(client, queue, cond), daemon=True).start()

    def _pipe(self, src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _read(self, server, queue, cond):
        try:
            while True:
                data = server.recv(65536)
                with cond:
                    queue.append((time.perf_counter(), data))
                    cond.notify()
                if not data:
                    return
        except OSError:
            with cond:
                queue.append((time.perf_counter(), b""))
                cond.notify()

    def _write(self, client, queue, cond):
        """Sai no ritmo do enlace; acompanha os cabeçalhos WebSocket (servidor -> cliente, sem máscara)."""
        buf = bytearray()
        msgs = deque()  # (início, fim, índice ou None) no fluxo, das mensagens ainda não mandadas por inteiro
        pos = sent = 0
        hdr = bytearray()
        body_left = 0
        http = bytearray()  # resposta HTTP do upgrade (antes dos quadros WebSocket)
        in_http = True
        link_free = time.perf_counter()
        while True:
            with cond:
                while not queue:
                    cond.wait()
                t_in, data = queue.popleft()
            if not data:
                try:
                    client.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            buf += data
            i = 0
            if in_http:
                http += data
                end = http.find(b"\r\n\r\n")
                if end < 0:
                    i = len(data)
                else:
                    in_http = False
                    i = len(data) - (len(http) - end - 4)
                pos += i
            while i < len(data):
                if body_left:
                    take = min(body_left, len(data) - i)
                    body_left -= take
                    i += take
                    pos += take
                    continue
                hdr.append(data[i])
                i += 1
                pos += 1
                if len(hdr) < 2:
                    continue
                code = hdr[1] & 0x7F
                need = 2 + (2 if code == 126 else 8 if code == 127 else 0)
                if len(hdr) < need:
                    continue
                length = code if need == 2 else int.from_bytes(hdr[2:need], "big")
                index = None
                if hdr[0] & 0x0F == 2:  # binária = quadro de vídeo
                    with self.lock:
                        index = len(self.frames)
                        self.frames.append([t_in, None, None])
                msgs.append((pos - need, pos + length, index))
                body_left = length
                hdr.clear()
            while buf:  # manda o que há, no ritmo do enlace
                n = min(CHUNK, len(buf))
                link_free = max(link_free, time.perf_counter()) + n * 8 / self.bps
                while True:  # espera fina (o time.sleep sozinho é grosso para 1-2 ms)
                    left = link_free - time.perf_counter()
                    if left <= 0:
                        break
                    if left > 0.002:
                        time.sleep(left - 0.0015)
                at = time.perf_counter()
                try:
                    client.sendall(bytes(buf[:n]))
                except OSError:
                    return
                del buf[:n]
                sent += n
                with self.ready:
                    while msgs and msgs[0][0] < sent:
                        start, end, index = msgs[0]
                        if index is not None and self.frames[index][1] is None:
                            self.frames[index][1] = at
                        if end > sent:
                            break
                        if index is not None:
                            self.frames[index][2] = at
                        msgs.popleft()
                    self.ready.notify_all()
