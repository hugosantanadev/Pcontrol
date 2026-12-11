"""Simulador de rede para o controle de taxa do vídeo (sem servidor, sem relógio de verdade).

Um enlace com fila (FIFO, banda que pode mudar no tempo) entre o servidor e o celular. O servidor
segue as mesmas regras do VideoSession: quadro real a cada intervalo se couber na janela e no
limite de bytes; repetições de refino opcionais. O celular confirma cada quadro com "a" (chegada do
1º byte, no relógio dele) e "r"."""

import math
import random

from pcontrol import video


class Sim:
    def __init__(self, link_bps, fps=60, max_bitrate=50_000_000, target=10_000_000, delay=0.003,
                 decode_ms=3.0, with_a=True, noise=0.0, seed=1, scale=None):
        self.link = link_bps if callable(link_bps) else (lambda t, v=link_bps: v)
        self.fps = fps
        self.rc = video.RateControl(max_bitrate, fps, target)
        self.delay = delay  # ida (e volta) sem fila
        self.decode = decode_ms
        self.with_a = with_a
        self.noise = noise  # fração de acks cujo "a" atrasa 5-30 ms (thread do celular ocupada)
        self.rand = random.Random(seed)
        self.link_free = 0.0
        self.acks = []  # (instante de chegada ao servidor, seq, a, r)
        self.seq = 0
        self.acked = 0
        self.last_real = -1.0
        self.offset = 1234.5  # relógio do celular != do servidor
        self.log = []  # (t, target, queue_real_ms, inflight, cap)
        self.queue_real = []  # (t, fila de verdade no enlace em ms, do 1º byte)
        self.violations = 0
        self.refine_size = 0
        self.refine_every = 0.0
        self.next_refine = 0.0
        # Janela de quadros como a do servidor: ceil(atraso mínimo dos acks x fps) + 1, entre 2 e 6.
        self.sent_at = {}
        self.ack_delay = video._MinWindow(video.HISTORY)
        self.n_acks = 0
        self.window = video.FIRST_WINDOW
        # scale(t): fração do tamanho normal dos quadros (tela parada, menu: quadros minúsculos)
        self.scale = scale
        self.now = 0.0
        self.events = []  # (t, de, para, motivo, banda) de cada redução da taxa
        rc, orig = self.rc, self.rc._set

        def spy(value, why):
            if value < rc.target:
                self.events.append((self.now, rc.target, value, why, rc.btlbw * 8 if rc.btlbw else 0))
            orig(value, why)
        rc._set = spy

    def _transmit(self, now, size):
        """Quando o 1º e o último byte chegam ao celular."""
        start = max(now, self.link_free)
        t, left = start, size * 8.0
        step = 0.0005
        while left > 0:  # banda pode mudar no meio do quadro
            rate = self.link(t)
            chunk = rate * step
            if chunk >= left:
                t += left / rate
                break
            left -= chunk
            t += step
        self.link_free = t
        self.queue_real.append((now, (start - now) * 1000))
        return start + self.delay, t + self.delay

    def _send(self, now, size, real):
        if real and self.scale is not None:
            size = max(400, int(size * self.scale(now)))
        cap = self.rc.cap(now)
        if self.rc.inflight_bytes > 0 and self.rc.inflight_bytes >= cap:
            self.violations += 1
        self.seq += 1
        self.sent_at[self.seq] = now
        self.rc.on_send(self.seq, size, now, real, window_full=self.seq - self.acked >= self.window)
        first, last = self._transmit(now, size)
        a = first + self.offset
        if self.noise and self.rand.random() < self.noise:
            a += self.rand.uniform(0.005, 0.030)
        ack_at = last + self.decode / 1000 + self.delay
        self.acks.append((ack_at, self.seq, a * 1e6, (last - first) * 1000))

    def run(self, seconds, until=None, start=0.0):
        now = start
        dt = 0.001
        interval = 1.0 / self.fps
        end = start + seconds
        while now < end:
            # acks que chegaram
            self.acks.sort()
            while self.acks and self.acks[0][0] <= now:
                _, seq, a, r = self.acks.pop(0)
                if seq > self.acked:
                    self.acked = seq
                    self.n_acks += 1
                    self.ack_delay.add(now, now - self.sent_at.pop(seq))
                    if self.n_acks >= 10:
                        low = self.ack_delay.get(now)
                        self.window = max(video.MIN_WINDOW, min(video.MAX_WINDOW, math.ceil(low * self.fps) + 1))
                    self.rc.on_ack(seq, self.decode, a if self.with_a else None, r if self.with_a else None, now)
            inflight = self.seq - self.acked
            if self.refine_size and now >= self.next_refine and inflight == 0:
                self._send(now, self.refine_size, False)
                self.next_refine = now + self.refine_every
            elif now - self.last_real >= interval - 1e-9 and inflight < self.window and self.rc.can_send(now):
                size = max(500, int(self.rc.target / 8 / self.fps * self.rand.uniform(0.7, 1.3)))
                self._send(now, size, True)
                self.last_real = now
            self.log.append((now, self.rc.target))
            self.now = now
            if until and until(self):
                return now
            now += dt
        return None


def summary(sim, after=0.0):
    """(taxa média, fila real p95 em ms) depois de `after` segundos."""
    targets = [t for tt, t in sim.log if tt > after]
    queue = sorted(q for tt, q in sim.queue_real if tt > after)
    return sum(targets) / len(targets), queue[int(len(queue) * 0.95)] if queue else 0.0
