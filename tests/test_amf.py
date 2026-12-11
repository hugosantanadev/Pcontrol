"""Codificador AMF direto (sem servidor): quadros sintéticos, IDR sob pedido, set_rate, vazamentos e a
qualidade das repetições numa captura real da área de trabalho."""

import os
import re
import statistics
import subprocess
import time
import unittest

from tests import _support as sup
from pcontrol import amf, dxgi

HAVE_AMF = sup.amf_available()


def _device():
    """Dispositivo D3D11 na placa da primeira tela (a mesma que a captura usaria)."""
    items = dxgi.outputs()
    try:
        adapter = items[0][0] if items else None
        return dxgi.create_device(adapter)
    finally:
        dxgi.close_outputs(items)


class _Canvas:
    """Textura BGRA na placa, com uma faixa que muda a cada quadro (como uma tela em uso)."""

    def __init__(self, device, context, w, h):
        self.context, self.w, self.h = context, w, h
        self.texture = dxgi.create_texture(device, w, h)
        self.pixels = bytearray(os.urandom(w * 4 * 64) * (h // 64 + 1))[: w * h * 4]
        dxgi.update_texture(context, self.texture, self.pixels, w * 4)

    def step(self, i):
        row = (i * 37) % (self.h - 40)
        start = row * self.w * 4
        band = self.pixels[start:start + self.w * 4 * 40]
        self.pixels[start:start + len(band)] = bytes((b + 97) & 0xFF for b in band[:4096]) + band[4096:]
        dxgi.update_texture(self.context, self.texture, self.pixels, self.w * 4)

    def close(self):
        dxgi._release(self.texture)


@unittest.skipUnless(HAVE_AMF, "AMF indisponível neste PC")
class Encoder(unittest.TestCase):
    def setUp(self):
        self.device, self.context = _device()
        self.objects = []

    def tearDown(self):
        for obj in reversed(self.objects):
            obj.close()
        dxgi._release(self.context)
        dxgi._release(self.device)

    def make(self, w=1280, h=720, fps=60, bitrate=10_000_000):
        canvas = _Canvas(self.device, self.context, w, h)
        enc = amf.H264Encoder(self.device, w, h, fps, bitrate)
        self.objects += [canvas, enc]
        return canvas, enc

    @unittest.skipUnless(sup.FFPROBE, "ffprobe não encontrado")
    def test_synthetic_stream_decodes(self):
        canvas, enc = self.make()
        path = sup.OUT / "amf_synthetic.h264"
        kinds, times = [], []
        with open(path, "wb") as fh:
            for i in range(120):
                canvas.step(i)
                t0 = time.perf_counter()
                data, is_idr = enc.encode(canvas.texture, idr=i in (0, 60))
                times.append((time.perf_counter() - t0) * 1000)
                kinds.append(is_idr)
                fh.write(data)
                nals = sup.nal_types(data)
                self.assertEqual(nals[0], 9, "cada quadro começa com AUD")
                if i in (0, 60):
                    self.assertEqual(nals[:4], [9, 7, 8, 5], "IDR com SPS e PPS")
        self.assertEqual([i for i, k in enumerate(kinds) if k], [0, 60])
        info = sup.ffprobe_frames(path)
        self.assertEqual((info["frames"], info["width"], info["height"], info["profile"]), (120, 1280, 720, "High"))
        self.assertEqual(info["has_b_frames"], 0)
        self.assertEqual(info["errors"], "")
        sup.record("amf_sintetico_720p", {"enc_ms_p50": round(statistics.median(times[5:]), 2),
                                          "enc_ms_max": round(max(times[5:]), 2)})

    def test_odd_size_and_1080p(self):
        for w, h in ((1366, 768), (1920, 1080)):
            canvas, enc = self.make(w, h)
            data, is_idr = enc.encode(canvas.texture, idr=True)
            self.assertTrue(is_idr)
            canvas.step(1)
            data, is_idr = enc.encode(canvas.texture)
            self.assertFalse(is_idr)
            self.assertGreater(len(data), 0)

    def test_idr_on_demand_and_set_rate_without_idr(self):
        canvas, enc = self.make()
        enc.encode(canvas.texture, idr=True)
        for i in range(1, 6):
            canvas.step(i)
            self.assertFalse(enc.encode(canvas.texture)[1])
        self.assertTrue(enc.encode(canvas.texture, idr=True)[1])
        # Mudar taxa e FPS no meio não pode soltar quadro-chave (o "cfg" promete isso).
        for fps, bitrate in ((60, 4_000_000), (120, 4_000_000), (30, 20_000_000), (240, 80_000_000)):
            enc.set_rate(fps, bitrate)
            for i in range(3):
                canvas.step(i)
                data, is_idr = enc.encode(canvas.texture)
                self.assertFalse(is_idr, f"IDR inesperado depois de set_rate({fps}, {bitrate})")
        enc.close()
        enc.close()  # segunda vez não faz nada
        self.assertTrue(enc.closed)
        with self.assertRaises(amf.AmfError):
            enc.encode(canvas.texture)
        enc.set_rate(60, 1_000_000)  # fechado: ignora

    def test_soak_no_leaks(self):
        import psutil
        proc = psutil.Process()
        canvas, enc = self.make(1920, 1080, 60, 20_000_000)

        def snapshot():
            return proc.num_handles(), proc.memory_info().private

        for i in range(60):  # aquecimento
            canvas.step(i)
            enc.encode(canvas.texture, idr=i == 0)
        h0, m0 = snapshot()
        t0 = time.perf_counter()
        for i in range(600):
            canvas.step(i)
            enc.encode(canvas.texture, idr=i % 100 == 0)
        secs = time.perf_counter() - t0
        h1, m1 = snapshot()
        # Criar e fechar o codificador várias vezes também não pode vazar.
        for _ in range(10):
            amf.H264Encoder(self.device, 1920, 1080, 60, 20_000_000).close()
        h2, m2 = snapshot()
        for _ in range(10):
            amf.H264Encoder(self.device, 1920, 1080, 60, 20_000_000).close()
        h3, m3 = snapshot()
        sup.record("amf_soak", {"quadros": 600, "segundos": round(secs, 1),
                                "handles_antes_depois": [h0, h1], "privado_MB_antes_depois": [round(m0 / 2**20, 1), round(m1 / 2**20, 1)],
                                "recriacoes_10_handles": h3 - h2, "recriacoes_10_MB": round((m3 - m2) / 2**20, 2)})
        self.assertLess(m1 - m0, 5 * 2**20)
        self.assertLessEqual(h1 - h0, 10)
        self.assertLess(m3 - m2, 5 * 2**20)
        self.assertLessEqual(h3 - h2, 10)


def _text_screen(w, h):
    """Tela sintética de editor de código: texto pequeno colorido em painéis escuro e claro (o caso
    em que o CBR com buffer de 2 quadros mais borra)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), (30, 30, 30))
    draw = ImageDraw.Draw(img)
    draw.rectangle((w // 2, 0, w, h), fill=(245, 245, 245))
    colors = [(220, 220, 170), (156, 220, 254), (206, 145, 120), (106, 153, 85), (40, 40, 40), (0, 0, 160)]
    words = "def encode(self, texture, idr=False): return self._query(deadline) # comentário 0x887A0026".split()
    y, n = 4, 0
    while y < h - 12:
        x = 4 + (n % 5) * 14
        while x < w - 60:
            word = words[(n * 7 + x) % len(words)]
            fill = colors[(n + x // 50) % 3] if x < w // 2 else colors[3 + (n + x // 50) % 3]
            draw.text((x, y), word, fill=fill)
            x += 8 + 6 * len(word)
        y += 13
        n += 1
    return img.convert("RGBA").tobytes("raw", "BGRA")


@unittest.skipUnless(HAVE_AMF and sup.FFPROBE, "AMF ou ffprobe indisponível")
class Tiers(unittest.TestCase):
    """Resoluções menores: a placa reduz (AMFVideoConverter, BGRA -> NV12) e o vídeo decodifica no
    tamanho pedido. Mede redução + codificação por nível."""

    def test_scaled_tiers_decode(self):
        import statistics
        from pcontrol import video
        w, h = 1920, 1080
        raw = _text_screen(w, h)
        device, context = _device()
        tex = dxgi.create_texture(device, w, h)
        result = {}
        try:
            for tier in range(len(video.TIERS)):
                size = video.tier_size((w, h), tier)
                enc = amf.H264Encoder(device, size[0], size[1], 60, 6_000_000, source=(w, h))
                path = sup.OUT / f"tier_{size[1]}.h264"
                times = []
                try:
                    self.assertEqual(bool(enc._conv), tier > 0, "nível 0 não pode ter passo de redução")
                    with open(path, "wb") as fh:
                        for i in range(60):
                            shift = (i * 8 * 4) % len(raw)
                            dxgi.update_texture(context, tex, raw[shift:] + raw[:shift], w * 4)
                            t0 = time.perf_counter()
                            data, _ = enc.encode(tex, idr=i == 0)
                            times.append((time.perf_counter() - t0) * 1000)
                            fh.write(data)
                finally:
                    enc.close()
                info = sup.ffprobe_frames(path)
                path.unlink()
                self.assertEqual((info["frames"], info["width"], info["height"], info["errors"]),
                                 (60, size[0], size[1], ""))
                result[f"{size[1]}p_ms_p50_max"] = [round(statistics.median(times[5:]), 2), round(max(times[5:]), 2)]
        finally:
            dxgi._release(tex)
            dxgi._release(context)
            dxgi._release(device)
        sup.record("niveis_reducao_codificacao", result)


@unittest.skipUnless(HAVE_AMF and sup.FFMPEG, "AMF ou ffmpeg indisponível")
class RefineQuality(unittest.TestCase):
    """Tela parada: o IDR sai borrado pelo CBR; as repetições (teto de QP escolhido pelo orçamento de
    ~25 ms do enlace, como o servidor faz) têm de deixá-la nítida. Depois, uma tela nova (corte de
    cena) tem de continuar dentro do buffer."""

    def run_case(self, name, raw, w, h, fps, bitrate, link=None, strict=True):
        from pcontrol import video
        rc = video.RateControl(bitrate, fps, bitrate)
        rc.btlbw = (link or bitrate) / 8
        budget = rc.refine_budget()
        planner = video._RefineQP()
        device, context = _device()
        tex = dxgi.create_texture(device, w, h)
        enc = None
        tag = f"{name}_{fps}fps_{bitrate // 1_000_000}M"
        src, stream, stats = (sup.OUT / f"refine_{tag}.bgra", sup.OUT / f"refine_{tag}.h264",
                              sup.OUT / f"refine_{tag}.log")
        try:
            dxgi.update_texture(context, tex, raw, w * 4)
            enc = amf.H264Encoder(device, w, h, fps, bitrate)
            sizes, times, qps = [], [], []
            with open(stream, "wb") as fh:
                last_q = None
                for i in range(1 + video.REFINES):  # IDR + repetições de refino, como o servidor faz
                    qp = planner.plan(i - 1, budget, last_q) if i else 0
                    if i and qp is None:
                        break
                    t0 = time.perf_counter()
                    data, is_idr = enc.encode(tex, idr=i == 0, max_qp=qp)
                    if i:
                        planner.learn(i - 1, qp, len(data))
                        last_q = qp
                        qps.append(qp)
                    times.append((time.perf_counter() - t0) * 1000)
                    self.assertEqual(is_idr, i == 0)
                    self.assertNotIn(7, sup.nal_types(data)[1:] if i else [], "o SPS não pode mudar")
                    sizes.append(len(data))
                    fh.write(data)
                # Corte de cena: imagem toda diferente, quadro normal (sem teto de QP).
                dxgi.update_texture(context, tex, raw.translate(bytes(255 - i for i in range(256))), w * 4)
                cut, is_idr = enc.encode(tex)
                self.assertFalse(is_idr)
                fh.write(cut)
            src.write_bytes(raw)
            # Referência: a imagem convertida para YUV 4:2:0 BT.709 de faixa limitada (o que o AMF gera).
            n = len(sizes)
            graph = (f"[1:v]loop=loop={n - 1}:size=1,setpts=N,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[ref];"
                     f"[0:v]format=yuv420p,setpts=N[dec];[dec][ref]psnr=shortest=1:stats_file={stats.name}")
            r = subprocess.run([sup.FFMPEG, "-v", "error", "-i", stream.name, "-f", "rawvideo", "-pix_fmt", "bgra",
                                "-s", f"{w}x{h}", "-i", src.name, "-lavfi", graph, "-f", "null", "-"],
                               cwd=sup.OUT, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            psnr = [float(re.search(r"psnr_y:([\d.inf]+)", line).group(1))
                    for line in stats.read_text().splitlines() if "psnr_y" in line][:n]  # o último é o corte
            decoded = sup.ffprobe_frames(stream) if sup.FFPROBE else {"frames": n + 1, "errors": ""}
        finally:
            if enc:
                enc.close()
            dxgi._release(tex)
            dxgi._release(context)
            dxgi._release(device)
            for f in (src, stats, stream):
                f.unlink(missing_ok=True)  # não deixar a captura da tela do usuário no disco
        self.assertEqual(len(psnr), n)
        self.assertEqual((decoded["frames"], decoded["errors"]), (n + 1, ""))
        self.assertGreaterEqual(n, 2, "nenhuma repetição de refino")
        vbv = bitrate * 2 // fps // 8  # bytes do buffer (2 quadros)
        # O orçamento é aproximado (o driver ignora o MaxAUSize; vale o teto de QP + o CBR). Texto denso
        # em 1080p não cabe: lá só se registra o tamanho.
        refines = sorted(sizes[1:])
        if strict:
            self.assertLessEqual(refines[len(refines) // 2], 1.6 * budget, f"repetições grandes demais: {sizes}")
        sup.record(f"refino_{tag}", {"psnr_y_dB_idr_e_repeticoes": [round(p, 2) for p in psnr],
                                     "KB_idr_e_repeticoes": [round(x / 1000, 1) for x in sizes],
                                     "qp_repeticoes": qps, "orcamento_KB": round(budget / 1000, 1),
                                     "corte_de_cena_KB": round(len(cut) / 1000, 1), "buffer_KB": round(vbv / 1000, 1),
                                     "codificacao_ms": [round(t, 1) for t in times]})
        # Limite do modelo HRD do CBR: depois de quadros parados o buffer (2 quadros) está cheio e o
        # quadro ainda recebe 1 intervalo de bits antes de sair: buffer + taxa/fps = 1,5 x buffer.
        # Não é o teto de QP do refino: o mesmo corte depois de 6 repetições SEM teto dá o mesmo
        # tamanho (18,4 KB a 4 Mbps; 14,8 KB sem nenhuma repetição antes).
        self.assertLessEqual(len(cut), vbv + bitrate // fps // 8, "o corte de cena depois do refino estourou o buffer")
        return psnr

    def test_refine_desktop(self):
        import mss
        with mss.MSS() as sct:
            shot = sct.grab(sct.monitors[1])
        raw, w, h = bytes(shot.raw), shot.width, shot.height
        high = self.run_case("tela", raw, w, h, 60, 20_000_000, link=30_000_000)
        self.assertGreaterEqual(high[-1], 38.0, f"última repetição ainda borrada: {high}")
        self.assertGreater(high[-1], high[0])
        low = self.run_case("tela", raw, w, h, 60, 4_000_000, link=5_000_000)
        self.assertGreaterEqual(low[-1], low[0] + 3.0, f"repetições não melhoraram: {low}")

    def test_refine_dense_text(self):
        w, h = 1920, 1080
        raw = _text_screen(w, h)
        high = self.run_case("texto", raw, w, h, 60, 20_000_000, link=30_000_000, strict=False)
        self.assertGreaterEqual(high[-1], high[0] + 6.0, f"texto ainda borrado: {high}")
        low = self.run_case("texto", raw, w, h, 60, 7_000_000, link=8_000_000, strict=False)
        self.assertGreater(low[-1], low[0], f"texto não melhorou: {low}")


if __name__ == "__main__":
    unittest.main()
