"""Controle de taxa de ponta a ponta numa rede lenta de mentira: servidor de verdade (porta de
teste, "tela" sintética, nada é desenhado na tela do PC) atrás de um proxy que limita a banda com
fila grande. O cliente confirma cada quadro com "a"/"r" como o app."""

import asyncio
import statistics
import time
import unittest

from tests import _support as sup
from tests._throttle import ThrottleProxy

HAVE_AMF = sup.amf_available()


@unittest.skipUnless(HAVE_AMF, "AMF indisponível neste PC")
class ThrottledLink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = sup.TestServer("rede", env={"PCONTROL_TEST_PATTERN": "1"}).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def stream(self, link, seconds, step=None):
        """Transmite por `seconds` com o enlace em `link` bps; step=(instante, nova banda).
        Devolve (início, proxy, [(t, started)], [(t, stats)])."""
        import aiohttp
        proxy = ThrottleProxy(self.srv.port, link)

        async def go():
            async with aiohttp.ClientSession() as http:
                ws = await http.ws_connect(f"ws://127.0.0.1:{proxy.port}/ws/video", headers=self.srv.cookie(),
                                           max_msg_size=0, compress=0)
                c = sup.VideoClient(ws)
                await c.until_text("hello")
                await c.send({"t": "info", "hz": 60.0, "wifi": {"mhz": 5180, "mbps": 866, "rssi": -55}})
                await c.send({"t": "start", "monitor": 0, "fps": 60, "bitrate": 50_000_000,
                              "audio": False})  # "Automática"; sem som: o proxy conta só quadros de vídeo
                began = time.perf_counter()
                count = 0
                started, stats = [], []
                while time.perf_counter() - began < seconds:
                    if step and proxy.bps != step[1] and time.perf_counter() - began >= step[0]:
                        proxy.bps = step[1]
                    what, data = await c.next(5)
                    if what == "closed":
                        break
                    if what == "text":
                        if data["t"] == "started":
                            started.append((time.perf_counter() - began, data))
                        elif data["t"] == "stats":
                            stats.append((time.perf_counter() - began, data))
                        continue
                    first, last = proxy.frame_times(count, timeout=0.2)  # já saiu do proxy: é imediato
                    count += 1
                    # Decodificador instantâneo (um sleep de 2 ms no asyncio do Windows dura ~15 ms e
                    # seguraria o cliente inteiro).
                    await c.send({"t": "ack", "s": data["seq"], "p": 0.0, "a": int(first * 1e6),
                                  "r": round((last - first) * 1000, 1)})
                await ws.close()
                return began, started, stats

        try:
            began, started, stats = asyncio.run(go())
        finally:
            proxy.close()
        return began, proxy, started, stats

    @staticmethod
    def p95(proxy, since, until=float("inf")):
        q = [(f[1] - f[0]) * 1000 for f in proxy.frames if f[1] is not None and since <= f[0] <= until]
        return sup.percentile(q, 0.95)

    def test_converges_below_link_with_short_queue_and_lower_resolution(self):
        link = 8_000_000
        began, proxy, started, stats = self.stream(link, 30)
        late = [s for t, s in stats if t > 15]
        mean_target = statistics.mean(s["target"] for s in late)
        p95 = self.p95(proxy, began + 8)
        sup.record("rede_8mbps", {
            "fila_ms_p95": round(p95, 1), "alvo_sobre_enlace": round(mean_target / link, 2),
            "alvo_max_Mbps": round(max(s["target"] for t, s in stats if t > 8) / 1e6, 2),
            "banda_kbps": [s["bw"] for s in late][-3:], "entregue_sobre_enlace": round(
                statistics.mean(s["kbps"] for s in late) * 1000 / link, 2),
            "fps": round(statistics.mean(s["fps"] for s in late), 1),
            "resolucoes": [(round(t, 1), s["h"]) for t, s in started]})
        self.assertLess(p95, 40, f"fila p95 {p95:.1f} ms")
        self.assertTrue(0.65 <= mean_target / link <= 0.95, f"alvo médio {mean_target / 1e6:.2f} Mbps")
        self.assertIn(720, [s["h"] for _t, s in started], f"não desceu para 720p: {started}")
        self.assertTrue(all(isinstance(s["bw"], int) and isinstance(s["target"], int) for _t, s in stats))
        self.assertTrue(all(abs(s["bw"] - link / 1000) < link / 1000 for s in late), "banda medida (kbps) fora")
        # A sondagem não passa muito da banda (o 1,1x da banda medida, que pode sair um pouco acima).
        self.assertLess(max(s["target"] for t, s in stats if t > 8), 1.25 * link)

    def test_link_step_down(self):
        """25 -> 4 Mbps: em 2 s a taxa fica abaixo do enlace e a fila curta (a estimativa velha de
        banda não pode prender a taxa)."""
        link, at = 4_000_000, 10.0
        began, proxy, started, stats = self.stream(25_000_000, 18, step=(at, link))
        after = [s for t, s in stats if at + 2 <= t <= at + 3]
        p95 = self.p95(proxy, began + at, began + at + 2)
        sup.record("rede_25_para_4mbps", {
            "fila_ms_p95_0a2s": round(p95, 1), "fila_ms_p95_2a8s": round(self.p95(proxy, began + at + 2), 1),
            "alvo_2s_depois_Mbps": round(after[0]["target"] / 1e6, 2) if after else None,
            "alvos": [(round(t, 1), round(s["target"] / 1e6, 2)) for t, s in stats if t > at - 2]})
        self.assertTrue(after, "sem estatística 2 s depois do degrau")
        self.assertLessEqual(after[0]["target"], 0.95 * link)
        # 50 ms: com a máquina ocupada (outras suítes rodando) o p95 chega a ~44 ms; antes da correção eram centenas.
        self.assertLess(p95, 50, f"fila p95 {p95:.1f} ms nos 2 s depois do degrau")


if __name__ == "__main__":
    unittest.main()
