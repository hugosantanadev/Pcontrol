"""/ws/video de ponta a ponta: servidor de verdade (porta 8790-8794, config e senha temporárias),
acesso, protocolo, controle de fluxo, atraso medido com uma janela piscando e vazamentos."""

import asyncio
import json
import statistics
import subprocess
import time
import unittest
from pathlib import Path

from tests import _support as sup
from pcontrol import video

HAVE_AMF = sup.amf_available()


def _monitor0():
    import mss
    with mss.MSS() as sct:
        return sct.monitors[1]


GAME = sup.game_running()


class Flasher:
    """Janela Tk pequena trocando de cor ~20x/s: tela mudando de verdade, como num uso normal."""

    def __init__(self, seconds):
        if GAME:
            # A janela ficaria por cima do jogo (e poderia tirar o foco dele).
            raise unittest.SkipTest(f"teste que desenha na tela pulado: {GAME}")
        mon = _monitor0()
        self.proc = subprocess.Popen([sup.PYTHON, str(Path(__file__).with_name("_flash.py")),
                                      str(mon["left"] + 60), str(mon["top"] + 60), str(seconds)])

    def __enter__(self):
        # Sem esperar aqui: dentro do asyncio um sleep travaria o cliente (e viraria atraso falso).
        # Quem mede descarta o primeiro ~1 s, enquanto a janela aparece.
        return self

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.wait(5)


def run(coro):
    return asyncio.run(coro)


@unittest.skipUnless(HAVE_AMF, "AMF indisponível neste PC")
class VideoEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = sup.TestServer("e2e").start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def client(self, http, **kw):
        return sup.VideoClient.open(http, self.srv, **kw)

    async def started(self, http, fps=60, bitrate=20_000_000, monitor=0):
        c = await self.client(http)
        hello = await c.until_text("hello")
        self.assertEqual(hello, {"t": "hello", "v": 1, "encoder": "amf"})
        await c.send({"t": "start", "monitor": monitor, "fps": fps, "bitrate": bitrate})
        started = await c.until_text("started")
        return c, started

    # --- acesso ----------------------------------------------------------------

    def test_access_rules(self):
        import aiohttp

        async def go():
            url = self.srv.base.replace("http", "ws") + "/ws/video"
            async with aiohttp.ClientSession() as http:
                with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                    await http.ws_connect(url)
                self.assertEqual(cm.exception.status, 401)
                with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                    await http.ws_connect(url, headers={**self.srv.cookie(), "Origin": "http://site-malvado.com"})
                self.assertEqual(cm.exception.status, 403)
                with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                    await http.ws_connect(url, headers={"Cookie": "pc_session=errado"})
                self.assertEqual(cm.exception.status, 401)
                # Origin da própria página: aceito.
                ws = await http.ws_connect(url, headers={**self.srv.cookie(), "Origin": self.srv.base})
                await ws.close()
                async with http.get(self.srv.base + "/ws/qualquer") as resp:
                    self.assertEqual(resp.status, 401)  # o guard cobre /ws/*
                async with http.get(self.srv.base + "/api/info", headers=self.srv.cookie()) as resp:
                    self.assertEqual((await resp.json())["video"], {"v": 1})
        run(go())

    # --- transmissão -----------------------------------------------------------

    def test_stream_decodes_and_header(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, started = await self.started(http)
                self.assertEqual(started, {"t": "started", "monitor": 0, "w": started["w"], "h": started["h"],
                                           "fps": 60, "bitrate": 20_000_000})
                with Flasher(4):
                    frames = await c.collect(3.5)
                await c.ws.close()
            return c, frames, started

        c, frames, started = run(go())
        self.assertGreater(len(frames), 20)
        self.assertEqual([f["seq"] for f in frames], list(range(1, len(frames) + 1)))
        self.assertTrue(all(f["kind"] == 1 and f["zero"] == 0 for f in frames))
        self.assertTrue(frames[0]["flags"] & 1)
        self.assertEqual(sup.nal_types(frames[0]["data"])[:4], [9, 7, 8, 5])
        for f in frames:
            self.assertEqual(bool(f["flags"] & 1), 5 in sup.nal_types(f["data"]), "bit IDR = fatia IDR")
        stats = [t for t in c.texts if t["t"] == "stats"]
        self.assertTrue(stats)
        self.assertEqual(list(stats[-1]), ["t", "fps", "cap", "enc", "rtt", "dec", "kbps", "target", "win", "w", "h", "bw", "q"])
        if sup.FFPROBE:
            path = sup.OUT / "e2e_stream.h264"
            path.write_bytes(b"".join(f["data"] for f in frames))
            info = sup.ffprobe_frames(path)
            path.unlink()
            self.assertEqual((info["frames"], info["width"], info["height"]),
                             (len(frames), started["w"], started["h"]), info["errors"])
            self.assertEqual(info["errors"], "")

    def test_static_screen_refines_after_idle(self):
        """Tela parada: no máximo 6 repetições de refino seguidas, cada uma só 120 ms depois da última
        tela nova (e depois da confirmação da anterior). Animação contínua não gera refino."""
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                frames = await c.collect(0.6)
                flasher = Flasher(0.6)
                for _ in range(100):  # até a janela fechar (o Python dela demora a abrir)
                    frames += await c.collect(0.1)
                    if flasher.proc.poll() is not None:
                        break
                frames += await c.collect(1.5)  # tela parada: vêm as repetições de refino
                flasher.proc.kill()
                await c.ws.close()
                return frames

        frames = run(go())
        runs, gaps, last_real, count = [], [], None, 0
        for f in frames:
            if f["flags"] & 2:
                self.assertIsNotNone(last_real)
                if count == 0:
                    gaps.append(f["recv"] - last_real["recv"])
                count += 1
            else:
                if count:
                    runs.append(count)
                last_real, count = f, 0
        if count:
            runs.append(count)
        if not runs:
            self.skipTest("a tela deste PC não ficou parada por 120 ms durante o teste")
        sup.record("refino_tela_parada", {"ms_ate_1o_refino": [round(g * 1000, 1) for g in gaps],
                                          "refinos_seguidos": runs})
        self.assertTrue(all(g >= 0.110 for g in gaps), gaps)
        self.assertTrue(all(n <= video.REFINES for n in runs), runs)
        self.assertGreaterEqual(max(runs), 2, runs)

    def test_idr_on_request_merged(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                await c.collect(0.6)
                await c.send({"t": "idr"})
                t0 = time.perf_counter()
                first = None
                while first is None and time.perf_counter() - t0 < 1:
                    got = await c.collect(0.05)
                    first = next((f for f in got if f["flags"] & 1), None)
                self.assertIsNotNone(first, "o IDR pedido não chegou")
                delay = first["recv"] - t0
                await c.collect(0.4)
                for _ in range(10):  # rajada: vira no máximo 2 IDRs (um já, outro 200 ms depois)
                    await c.send({"t": "idr"})
                burst = await c.collect(1.0)
                await c.ws.close()
                return delay, sum(1 for f in burst if f["flags"] & 1)

        delay, idrs = run(go())
        sup.record("idr_pedido", {"ms_ate_chegar": round(delay * 1000, 1), "idrs_depois_de_10_pedidos": idrs})
        self.assertLess(delay, 0.3)
        self.assertGreaterEqual(idrs, 1)
        self.assertLessEqual(idrs, 2)

    def test_flow_control_without_acks(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                t0 = time.monotonic()
                frames, code = [], None
                with Flasher(8):
                    while time.monotonic() - t0 < 8:
                        try:
                            what, data = await c.next(8)
                        except asyncio.TimeoutError:
                            break
                        if what == "frame":
                            frames.append(data)
                        elif what == "closed":
                            code = data
                            break
                return frames, code, time.monotonic() - t0

        frames, code, secs = run(go())
        real = [f for f in frames if not f["flags"] & 2]
        sup.record("fluxo_sem_ack", {"quadros": len(frames), "reais": len(real), "fechou_codigo": code,
                                     "fechou_em_s": round(secs, 1)})
        # Janela inicial 4 (+1 de refino) + no máximo 5 repetições de segurança.
        self.assertLessEqual(len(frames), 4 + 1 + 5)
        self.assertLessEqual(len(real), 4)
        self.assertEqual(code, 4001)
        self.assertLess(secs, 7)

    def test_stop_start_cfg_and_monitor(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                with Flasher(6):
                    await c.collect(0.8)
                    await c.send({"t": "stop"})
                    await c.collect(0.3)  # quadros que já estavam a caminho
                    quiet = await c.collect(0.8)
                    # Monitor que não existe mais: usa o mais próximo (nunca fallback).
                    await c.send({"t": "start", "monitor": 9, "fps": 60, "bitrate": 20_000_000})
                    started = await c.until_text("started")
                    after = await c.collect(0.8)
                    # Mesmos parâmetros: só um IDR, sem "started".
                    n_started = sum(1 for t in c.texts if t["t"] == "started")
                    await c.send({"t": "start", "monitor": 9, "fps": 60, "bitrate": 20_000_000})
                    same = await c.collect(0.6)
                    # cfg: muda fps/taxa sem reiniciar e sem IDR.
                    await c.send({"t": "cfg", "fps": 120, "bitrate": 8_000_000})
                    cfg = await c.collect(1.2)
                    n_started2 = sum(1 for t in c.texts if t["t"] == "started")
                await c.ws.close()
                return quiet, started, after, same, cfg, n_started, n_started2, c.texts

        quiet, started, after, same, cfg, n1, n2, texts = run(go())
        self.assertEqual(quiet, [])
        self.assertFalse(any(t["t"] == "error" for t in texts))
        self.assertEqual(started["monitor"], len(_all_monitors()) - 1)
        self.assertEqual(after[0]["seq"], 1)
        self.assertTrue(after[0]["flags"] & 1)
        self.assertEqual(n1, n2)
        self.assertTrue(any(f["flags"] & 1 for f in same))
        self.assertGreater(len(cfg), 10)
        self.assertFalse(any(f["flags"] & 1 for f in cfg), "cfg não pode gerar IDR")
        self.assertEqual(cfg[-1]["seq"], cfg[0]["seq"] + len(cfg) - 1, "cfg não reinicia a sequência")

    def test_invalid_messages(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                for text in ("lixo", "[]", '{"t":"start","fps":"x"}', '{"t":"ack","s":999999}', '{"t":"ack","s":-5}',
                             '{"t":"desconhecido"}', "{" * 3000, json.dumps({"t": "info", "x": "y" * 3000})):
                    await c.send_raw(text) if hasattr(c, "send_raw") else await c.ws.send_str(text)
                await c.ws.send_bytes(b"\x00" * 100)
                with Flasher(2):
                    alive = await c.collect(1.2)
                await c.ws.send_str("x" * (70 * 1024))  # acima de 64 KB: o servidor fecha
                closed = None
                for _ in range(50):
                    what, data = await c.next(3)
                    if what == "closed":
                        closed = data
                        break
                return alive, closed

        alive, closed = run(go())
        self.assertTrue(alive, "a conexão morreu com mensagens inválidas")
        self.assertEqual(closed, 1009)

    def test_session_cap_replaces_oldest(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                a, _ = await self.started(http)
                b, _ = await self.started(http)
                c, _ = await self.started(http)
                code = None
                for _ in range(500):
                    what, data = await a.next(3)
                    if what == "closed":
                        code = data
                        break
                frames_b = await b.collect(0.5)
                frames_c = await c.collect(0.5)
                for x in (b, c):
                    await x.ws.close()
                return code, a.ws.close_code, frames_b, frames_c

        code, close_code, fb, fc = run(go())
        self.assertEqual(code, 4000)
        self.assertTrue(fb or fc)

    # --- medidas ------------------------------------------------------------------

    def measure_latency(self, fps):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http, fps=fps)
                with Flasher(12):
                    await c.collect(1.2)  # janela aparecendo
                    frames = await c.collect(10)
                await c.send({"t": "stop"})
                await c.ws.close()
                return frames, [t for t in c.texts if t["t"] == "stats"]

        frames, stats = run(go())
        real = [f for f in frames if not f["flags"] & 2 and f["seq"] > 1]
        lat = [(f["recv"] - f["stamp"] / 1e6) * 1000 for f in real]
        result = {
            "quadros": len(frames), "reais": len(real), "repeticoes": len(frames) - len(real),
            "atraso_ms_p50": round(statistics.median(lat), 2), "atraso_ms_p95": round(sup.percentile(lat, 0.95), 2),
            "atraso_ms_max": round(max(lat), 2),
            "codificacao_ms_media": round(statistics.mean(s["enc"] for s in stats[1:] or stats), 2),
            "captura_ms_media": round(statistics.mean(s["cap"] for s in stats[1:] or stats), 2),
            "bytes_por_quadro_media": round(statistics.mean(len(f["data"]) for f in real)),
            "bytes_por_quadro_p95": sup.percentile([len(f["data"]) for f in real], 0.95),
            "kbps_media": round(statistics.mean(s["kbps"] for s in stats[1:] or stats)),
        }
        sup.record(f"atraso_{fps}fps", result)
        self.assertGreater(len(real), 100)
        # Animação pequena (20 trocas/s): a tela nunca fica 120 ms parada, então quase não há refino.
        self.assertLess(result["repeticoes"], max(10, len(real) // 10), "repetições demais com a tela mexendo")
        self.assertLess(result["atraso_ms_p50"], 20)
        return result

    def test_latency_060fps(self):
        self.measure_latency(60)

    def test_latency_120fps(self):
        self.measure_latency(120)

    def test_zz_soak_and_log(self):
        """Muitas conexões, inícios e paradas: handles e memória do servidor não crescem; log sem erros."""
        import aiohttp
        proc = self.srv.process()

        async def cycle(seconds):
            async with aiohttp.ClientSession() as http:
                c, _ = await self.started(http)
                await c.collect(seconds)
                await c.send({"t": "stop"})
                await c.collect(0.2)
                await c.ws.close()

        def snapshot():
            time.sleep(1.0)  # codificador liberado na thread de captura
            return proc.num_handles(), proc.memory_info().private

        with Flasher(40):
            time.sleep(1)
            run(cycle(2))
            h0, m0 = snapshot()
            for _ in range(10):
                run(cycle(1))
            run(cycle(10))
            h1, m1 = snapshot()
        sup.record("servidor_soak", {"handles_antes_depois": [h0, h1],
                                     "privado_MB_antes_depois": [round(m0 / 2**20, 1), round(m1 / 2**20, 1)]})
        self.assertLessEqual(h1 - h0, 30)
        self.assertLess(m1 - m0, 10 * 2**20)
        log = self.srv.log_text()
        bad = [line for line in log.splitlines() if " ERROR " in line or "Traceback" in line or " WARNING " in line]
        self.assertEqual(bad, [], log[-3000:])


def _all_monitors():
    import mss
    with mss.MSS() as sct:
        return sct.monitors[1:]


if __name__ == "__main__":
    unittest.main()
