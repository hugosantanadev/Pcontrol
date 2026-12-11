"""Regressão do modo imagens (JPEG, o modo reserva): captura direta e o /ws de sempre."""

import asyncio
import io
import json
import unittest
from unittest import mock

from tests import _support as sup
from pcontrol import screen


def _run(fn, *args):
    return screen.executor.submit(fn, *args).result(30)


class Grab(unittest.TestCase):
    def test_grab_jpeg(self):
        from PIL import Image
        monitors = _run(screen.list_monitors)
        self.assertTrue(monitors)
        jpeg, seq, size = _run(screen.grab, 0, 0.5, 60, 0)
        self.assertIsNotNone(jpeg)
        self.assertGreater(seq, 0)
        img = Image.open(io.BytesIO(jpeg))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(img.size, (round(size[0] * 0.5), round(size[1] * 0.5)))
        # Mesmo quadro de novo com last_seq=0: o atual (do cache, sem recodificar).
        jpeg2, seq2, _ = _run(screen.grab, 0, 0.5, 60, 0)
        self.assertIsNotNone(jpeg2)
        # Monitor que não existe: o primeiro, sem erro.
        self.assertIsNotNone(_run(screen.grab, 99, 0.3, 50, 0)[0])

    def test_gdi_fallback(self):
        """Sem a captura pela placa (DXGI falhando), o GDI continua entregando imagens."""
        def broken(*a, **k):
            raise screen.dxgi.DxgiError("teste: placa indisponível")

        def run():
            for mon in screen._monitors:
                mon.close()
            with mock.patch.object(screen, "_open_dxgi", side_effect=broken):
                for mon in screen._monitors:
                    mon.dxgi_retry_at = 0
                return screen.grab(0, 0.4, 50, 0)

        try:
            jpeg, seq, size = _run(run)
            self.assertIsNotNone(jpeg)
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        finally:
            def reset():
                for mon in screen._monitors:
                    mon.close()
                    mon.dxgi_retry_at = 0
            _run(reset)

    def test_display_signature(self):
        sig = screen.display_signature()
        self.assertEqual(len(sig), 5)
        self.assertGreater(sig[2], 0)
        self.assertGreaterEqual(sig[4], 1)


class JpegWebSocket(unittest.TestCase):
    def test_ws_frames_and_cursor(self):
        import aiohttp

        async def go(srv):
            async with aiohttp.ClientSession() as http:
                ws = await http.ws_connect(srv.base.replace("http", "ws") + "/ws", headers=srv.cookie())
                hello = await ws.receive_json(timeout=5)
                self.assertEqual(hello["t"], "hello")
                self.assertTrue(hello["monitors"])
                await ws.send_str(json.dumps({"t": "cfg", "monitor": 5, "scale": 0.5, "quality": 60, "fps": 30}))
                await ws.send_str(json.dumps({"t": "frame", "n": 3}))
                jpegs, texts = [], []
                loop = asyncio.get_running_loop()
                end = loop.time() + 4
                while loop.time() < end and not jpegs:
                    msg = await ws.receive(timeout=4)
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        jpegs.append(msg.data)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        texts.append(json.loads(msg.data))
                    else:
                        break
                await ws.close()
                return jpegs, texts

        with sup.server("jpeg") as srv:
            jpegs, texts = asyncio.run(go(srv))
            log = srv.log_text()
        self.assertTrue(jpegs, f"nenhum JPEG; mensagens: {texts[:5]}")
        self.assertTrue(jpegs[0].startswith(b"\xff\xd8"))
        self.assertFalse(any(t.get("t") == "status" and t.get("state") == "unavailable" for t in texts))
        self.assertNotIn("Traceback", log)


if __name__ == "__main__":
    unittest.main()
