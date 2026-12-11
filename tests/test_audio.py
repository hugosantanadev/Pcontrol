"""Som do PC: Opus (ida e volta com SNR), conversão de formato, a thread de captura com uma fonte
sintética (nada toca nos alto-falantes), pacotes tipo 2 no /ws/video de ponta a ponta e teclado."""

import array
import asyncio
import json
import math
import statistics
import struct
import time
import unittest
from unittest import mock

from tests import _support as sup
from pcontrol import audio, inputs, video

try:
    import av  # noqa: F401
    HAVE_AV = True
except ImportError:
    HAVE_AV = False


def sine(n, start=0, freq=440.0, amp=0.25):
    k = 2 * math.pi * freq / audio.RATE
    return [amp * math.sin(k * (start + i)) for i in range(n)]


def stereo_f32(values):
    return struct.pack(f"<{2 * len(values)}f", *(v for v in values for _ in (0, 1)))


def decode(packets):
    """Pacotes Opus -> amostras do canal esquerdo (float, -1..1)."""
    import av
    dec = av.CodecContext.create("libopus", "r")
    dec.sample_rate = audio.RATE
    dec.layout = "stereo"
    out = []
    for data in packets:
        for frame in dec.decode(av.Packet(data)):
            fmt = frame.format.name
            raw = bytes(frame.planes[0])
            if fmt.startswith("s16"):
                vals = array.array("h", raw[:frame.samples * (2 if fmt == "s16p" else 4)])
                scale = 32768.0
            else:
                vals = array.array("f", raw[:frame.samples * (4 if fmt == "fltp" else 8)])
                scale = 1.0
            step = 1 if fmt.endswith("p") else 2
            out.extend(v / scale for v in vals[::step])
    return out


def snr(ref, got, lag):
    sig = noise = 0.0
    for i, r in enumerate(ref):
        sig += r * r
        noise += (got[i + lag] - r) ** 2
    return 10 * math.log10(sig / max(noise, 1e-12))


@unittest.skipUnless(HAVE_AV, "PyAV (libopus) não instalado")
class OpusRoundTrip(unittest.TestCase):
    def encode(self, bitrate, seconds=1.0, freq=440.0):
        enc = audio.OpusEncoder(bitrate)
        packets = []
        frames = int(seconds * 100)
        for n in range(frames):
            data = enc.encode(stereo_f32(sine(audio.FRAME, n * audio.FRAME, freq)))
            self.assertIsNotNone(data, "o codificador segurou um quadro (atraso extra)")
            packets.append(data)
        return enc, packets

    def test_sine_snr_and_cbr_sizes(self):
        for bitrate, size, min_snr in ((audio.BITRATE_GOOD, 160, 20.0), (audio.BITRATE_BAD, 80, 12.0)):
            with self.subTest(bitrate=bitrate):
                enc, packets = self.encode(bitrate)
                self.assertEqual(len(packets), 100)  # um pacote por quadro de 10 ms, na hora
                self.assertEqual({len(p) for p in packets}, {size})  # CBR: kbps x 10 ms
                self.assertEqual(enc.preskip, 120)  # RESTRICTED_LOWDELAY: 2,5 ms
                pcm = decode(packets)
                self.assertEqual(len(pcm), 100 * audio.FRAME)
                # O decodificador entrega com o atraso do pre-skip; procura o melhor alinhamento perto dele.
                ref = sine(24_000, 12_000)
                best = max(snr(ref, pcm, 12_000 + enc.preskip + d) for d in range(-8, 9))
                self.assertGreater(best, min_snr, f"SNR {best:.1f} dB")

    def test_toc_is_10ms_celt(self):
        _enc, packets = self.encode(audio.BITRATE_GOOD, 0.1)
        toc = packets[5][0]
        config = toc >> 3
        self.assertGreaterEqual(config, 16)  # CELT (baixo atraso), não SILK/híbrido
        self.assertEqual((config - 16) % 4, 2)  # 2,5 / 5 / 10 / 20 ms: 10 ms
        self.assertTrue(toc & 0x4)  # estéreo


@unittest.skipUnless(HAVE_AV, "PyAV (libopus) não instalado")
class Converter(unittest.TestCase):
    def test_direct_chunks_and_timestamps(self):
        conv = audio._Converter("flt", 2, 48000)
        conv.push(stereo_f32(sine(700)), 700, 1_000_000)
        conv.push(stereo_f32(sine(300, 700)), 300, 1_000_000 + 700 * 1e6 / 48000)
        chunks = list(conv.chunks())
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][1], 1_000_000)
        self.assertEqual(chunks[1][1], 1_010_000)

    def test_gap_restarts_timeline(self):
        conv = audio._Converter("flt", 2, 48000)
        self.assertEqual(conv.push(stereo_f32(sine(300)), 300, 1_000_000), 0)
        skipped = conv.push(stereo_f32(sine(480)), 480, 2_000_000)  # 1 s depois: nada tocou no meio
        self.assertEqual(skipped, 99)  # a contagem de blocos segue o tempo parado
        chunks = list(conv.chunks())
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0][1], 2_000_000)  # o resto de antes do buraco saiu

    def test_clock_drift_does_not_drop_audio(self):
        conv = audio._Converter("flt", 2, 48000)
        at, total = 1_000_000.0, 0
        for _n in range(3000):  # 30 s com a placa 400 ppm mais lenta que o QPC: nada se perde
            self.assertEqual(conv.push(stereo_f32([0.1] * 480), 480, int(at)), 0)
            at += 10_000 * 1.0004
            total += len(list(conv.chunks()))
        self.assertEqual(total, 3000)

    def test_resample_44100_s16(self):
        conv = audio._Converter("s16", 2, 44100)
        pcm = struct.pack("<8820h", *(int(8000 * math.sin(i // 2 * 0.06)) for i in range(8820)))
        for n in range(10):
            conv.push(pcm, 4410, 1_000_000 + n * 100_000)
        chunks = list(conv.chunks())
        self.assertGreaterEqual(len(chunks), 98)  # 1 s a 44,1 kHz -> ~100 blocos de 10 ms a 48 kHz
        self.assertLessEqual(len(chunks), 100)


class _Silent(audio.SineSource):
    def __init__(self):
        super().__init__(amp=0.0)


class _Gap(audio.SineSource):
    """Nada tocando de 0,3 a 0,6 s: o Windows não entrega dados nenhum nesse tempo."""

    def read(self):
        out = super().read()
        return [p for p in out if not 0.3e6 <= p[3] - self.start * 1e6 < 0.6e6]


@unittest.skipUnless(HAVE_AV, "PyAV (libopus) não instalado")
class HubThread(unittest.TestCase):
    def run_hub(self, source, rates, seconds):
        hub = audio.Hub(source)
        got = {r: [] for r in rates}

        async def go():
            loop = asyncio.get_running_loop()
            for r in rates:
                hub.subscribe(("t", r), r, got[r].append, loop)
            await asyncio.sleep(seconds)
            for r in rates:
                hub.unsubscribe(("t", r))
            for _ in range(50):
                if not hub.active():
                    break
                await asyncio.sleep(0.02)
        asyncio.run(go())
        return hub, got

    def test_packets_realtime_latency_and_stop(self):
        hub, got = self.run_hub(audio.SineSource, (audio.BITRATE_GOOD,), 1.5)
        packets = got[audio.BITRATE_GOOD]
        self.assertGreaterEqual(len(packets), 130)
        self.assertLessEqual(len(packets), 152)
        idx = [p.index for p in packets]
        self.assertEqual(idx, list(range(idx[0], idx[0] + len(idx))))
        steps = [b.qpc_us - a.qpc_us for a, b in zip(packets, packets[1:])]
        self.assertTrue(all(abs(s - 10_000) < 2 for s in steps))
        lat = sorted(hub.stats["cap_ms"])
        sup.record("áudio: captura -> pacote (fonte sintética)", {
            "p50 ms": round(statistics.median(lat), 2), "p95 ms": round(lat[int(len(lat) * 0.95)], 2)})
        # 10 ms do período (o bloco só existe inteiro) + codificação; folga para PC carregado
        self.assertLess(lat[int(len(lat) * 0.95)], 25)
        self.assertFalse(hub.active(), "a thread de som continuou sem ninguém inscrito")

    def test_frame_count_keeps_running_through_gaps(self):
        _hub, got = self.run_hub(_Gap, (audio.BITRATE_GOOD,), 1.0)
        idx = [p.index for p in got[audio.BITRATE_GOOD]]
        jumps = [b - a for a, b in zip(idx, idx[1:]) if b - a != 1]
        self.assertEqual(len(jumps), 1)
        self.assertTrue(29 <= jumps[0] <= 32, jumps)  # ~300 ms sem dados = ~30 blocos contados

    def test_two_rates_two_encoders(self):
        _hub, got = self.run_hub(audio.SineSource, (audio.BITRATE_GOOD, audio.BITRATE_BAD), 0.6)
        good, bad = got[audio.BITRATE_GOOD], got[audio.BITRATE_BAD]
        self.assertTrue(good and bad)
        self.assertEqual({len(p.data) for p in good}, {160})
        self.assertEqual({len(p.data) for p in bad}, {80})

    def test_true_silence_stops_after_200ms(self):
        _hub, got = self.run_hub(_Silent, (audio.BITRATE_GOOD,), 1.0)
        self.assertEqual(len(got[audio.BITRATE_GOOD]), audio.SILENCE_FRAMES)

    def test_source_failure_retries_without_crash(self):
        calls = []

        def broken():
            calls.append(1)
            raise audio.AudioError(0, "sem dispositivo")
        hub = audio.Hub(broken)

        async def go():
            hub.subscribe("x", 64000, lambda p: None, asyncio.get_running_loop())
            await asyncio.sleep(0.5)
            hub.close(wait=3)
        asyncio.run(go())
        self.assertGreaterEqual(len(calls), 1)
        self.assertFalse(hub.active())


class ParseNet(unittest.TestCase):
    def test_audio_and_net_fields(self):
        msg = video.parse(json.dumps({"t": "cfg", "audio": False, "net": "bad"}))
        self.assertEqual(msg, {"t": "cfg", "audio": False, "net": "bad"})
        msg = video.parse(json.dumps({"t": "start", "net": "good", "audio": True}))
        self.assertEqual((msg["net"], msg["audio"]), ("good", True))
        for bad in ({"t": "cfg", "net": "ótima"}, {"t": "cfg", "audio": 1}, {"t": "start", "net": None}):
            with self.assertRaises(ValueError):
                video.parse(json.dumps(bad))


class FakeWS:
    closed = False


class NetPreset(unittest.TestCase):
    def session(self, msg):
        s = video.VideoSession(FakeWS(), [], lambda on: None, "net-teste")
        with mock.patch("pcontrol.video.screen.monitor_count", return_value=1):
            s._on_start(msg)
        return s

    def test_bad_start_caps(self):
        s = self.session({"t": "start", "monitor": 0, "fps": 120, "bitrate": 50_000_000, "net": "bad"})
        self.assertEqual(s.rc.target, video.BAD_START_TARGET)
        self.assertEqual(s.max_bitrate, video.BAD_MAX_BITRATE)
        self.assertEqual(s.fps, 60)
        self.assertGreaterEqual(s.tier, video.BAD_MIN_TIER)  # 2,5 Mbps: 540p; nunca 1080p
        self.assertTrue(s.rc.careful)

    def test_live_switch_both_ways(self):
        s = self.session({"t": "start", "monitor": 0, "fps": 120, "bitrate": 50_000_000})
        s.restart = False
        gen = s.gen
        self.assertEqual((s.fps, s.max_bitrate, s.tier), (120, video.GOOD_MAX_BITRATE, 0))
        s._on_text('{"t":"cfg","net":"bad"}')
        self.assertEqual((s.fps, s.max_bitrate, s.tier), (60, video.BAD_MAX_BITRATE, 1))
        self.assertEqual(s.gen, gen)  # sem reiniciar a transmissão (só a troca de resolução)
        self.assertFalse(s.restart)
        s._on_text('{"t":"cfg","net":"good"}')
        self.assertEqual((s.fps, s.max_bitrate), (120, video.GOOD_MAX_BITRATE))
        self.assertFalse(s.rc.careful)

    def test_audio_toggle_in_repeated_start_is_not_an_idr(self):
        s = self.session({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000})
        s.restart = False
        with mock.patch("pcontrol.video.screen.monitor_count", return_value=1):
            s._on_start({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000, "audio": True})
            self.assertFalse(s.idr_wanted)
            self.assertTrue(s.audio_on)
            s._on_start({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000, "audio": True})
            self.assertTrue(s.idr_wanted)  # igualzinho: é pedido de quadro-chave

    def test_tier_never_above_720_when_bad(self):
        s = self.session({"t": "start", "monitor": 0, "fps": 60, "bitrate": 50_000_000, "net": "bad"})
        s.rc.target = 6_000_000
        s.rc.btlbw, s.rc.bw_loaded = 50e6 / 8, True
        for i in range(100):
            s._update_tier(i * 0.1)
        self.assertEqual(s.tier, 1)

    def test_careful_probing(self):
        rc = video.RateControl(6_000_000, 60, 2_500_000)
        rc.careful = True
        rc.queue = 0.0
        t, seen = 0.0, []
        while t < 9.9:
            rc._control(t)
            seen.append(rc.target)
            t += 0.05
        self.assertEqual(set(seen), {2_500_000})  # nada de subir antes de 10 s de fila limpa
        before = rc.target
        while t < 10.3:
            rc._control(t)
            t += 0.05
        self.assertGreater(rc.target, before)
        self.assertLessEqual(rc.target, before * 1.10 + 1)  # passo de no máximo 10%


class AudioInSession(unittest.TestCase):
    """O que a conexão faz com os pacotes que a thread de som entrega (sem rede)."""

    def test_queue_drops_oldest_and_video_target(self):
        s = video.VideoSession(FakeWS(), [], lambda on: None, "aud-teste")
        s.audio_rate = audio.BITRATE_GOOD
        for i in range(video.AUDIO_QUEUE_MAX + 5):
            s._on_audio(audio.Packet(audio.BITRATE_GOOD, 1, i, i * 10_000, b"x" * 160, 0))
        self.assertEqual(len(s.audio_q), video.AUDIO_QUEUE_MAX)
        self.assertEqual(s.audio_drops, 5)
        self.assertEqual(s.audio_q[0].index, 5)
        s._on_audio(audio.Packet(audio.BITRATE_BAD, 1, 99, 0, b"x", 0))  # taxa antiga: ignora
        self.assertEqual(s.audio_q[-1].index, video.AUDIO_QUEUE_MAX + 4)
        s.rc.target = 4_000_000
        self.assertEqual(s._video_target(), 4_000_000 - audio.BITRATE_GOOD)


@unittest.skipUnless(HAVE_AV and sup.amf_available(), "PyAV ou AMF indisponível")
class AudioEndToEnd(unittest.TestCase):
    """Servidor de verdade com a fonte sintética (PCONTROL_TEST_AUDIO=1) e a tela de teste."""

    @classmethod
    def setUpClass(cls):
        cls.srv = sup.TestServer("audio", env={"PCONTROL_TEST_AUDIO": "1", "PCONTROL_TEST_PATTERN": "1"}).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_audio_packets_protocol_and_switches(self):
        import aiohttp

        async def gather(c, seconds):
            end = time.monotonic() + seconds
            texts, packets = [], []
            while time.monotonic() < end:
                try:
                    what, data = await c.next(max(0.01, end - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if what == "frame":
                    await c.ack(data)
                elif what == "audio":
                    packets.append(data)
                elif what == "text":
                    texts.append(data)
                    if data["t"] == "audio":
                        packets.append({"hello": data, "recv": time.perf_counter()})
            return texts, packets

        async def go():
            async with aiohttp.ClientSession() as http:
                c = await sup.VideoClient.open(http, self.srv)
                await c.until_text("hello")
                await c.send({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000, "audio": True})
                # Servidor recém-aberto: a 1ª captura (tela sintética) e o aquecimento do som disputam o
                # processador por ~1 s; 3,5 s dão folga para os ~2 s de som medidos abaixo.
                good = await gather(c, 3.5)
                await c.send({"t": "cfg", "net": "bad"})
                bad = await gather(c, 2.0)
                await c.send({"t": "cfg", "audio": False})
                await gather(c, 0.3)
                off = await gather(c, 1.0)
                await c.send({"t": "cfg", "audio": True, "net": "good"})
                back = await gather(c, 1.0)
                await c.send({"t": "stop"})
                await gather(c, 0.3)
                stopped = await gather(c, 0.8)
                return good, bad, off, back, stopped

        good, bad, off, back, stopped = asyncio.run(go())
        texts, packets = good
        self.assertIn("hello", packets[0], "o 'audio' tem de vir antes do primeiro pacote")
        self.assertEqual(packets[0]["hello"], {"t": "audio", "codec": "opus", "rate": 48000, "ch": 2,
                                               "frame": 480, "pre": 120})
        pk = [p for p in packets if "data" in p]
        self.assertGreater(len(pk), 150)  # ~2 s depois do "started"
        self.assertEqual({p["flags"] for p in pk}, {0})
        self.assertEqual([p["seq"] for p in pk], list(range(1, len(pk) + 1)))
        self.assertEqual([p["frame"] for p in pk], list(range(len(pk))))
        self.assertEqual({len(p["data"]) for p in pk}, {160})
        # carimbo = QPC da 1ª amostra; o cliente roda no mesmo PC (perf_counter = QPC)
        # latência em regime: ignora o 1º meio segundo de som (partida a frio do servidor de teste)
        lat = sorted(p["recv"] * 1e6 - p["stamp"] for p in pk[50:])
        p50, p95 = lat[len(lat) // 2] / 1000, lat[int(len(lat) * 0.95)] / 1000
        sup.record("áudio: captura -> cliente local (ponta a ponta)", {"p50 ms": round(p50, 2), "p95 ms": round(p95, 2)})
        self.assertLess(p95, 40)
        pcm = decode([p["data"] for p in pk])
        ref = sine(4800, pk[0]["frame"] * 480 + 9600)
        self.assertGreater(max(snr(ref, pcm, 9600 + 120 + d) for d in range(-8, 9)), 18)
        stats = [t for t in texts if t["t"] == "stats"]
        self.assertTrue(stats and "aud" in stats[-1])
        self.assertTrue(120 <= stats[-1]["aud"]["kbps"] <= 160, stats[-1]["aud"])
        self.assertEqual(stats[-1]["aud"]["drop"], 0)
        # internet ruim: novo "audio" e pacotes de 64 kbps; vídeo em 720p
        texts, packets = bad
        hello = [i for i, p in enumerate(packets) if "hello" in p]
        self.assertTrue(hello)
        after = [p for p in packets[hello[0]:] if "data" in p]
        self.assertTrue(after and {len(p["data"]) for p in after} == {80})
        self.assertEqual([p["frame"] for p in after[:3]], [0, 1, 2])
        started = [t for t in texts if t["t"] == "started"]
        self.assertTrue(started and started[-1]["h"] == 720, started)
        # som desligado: nada; ligado de novo: "audio" e pacotes; parado: nada
        self.assertFalse([p for p in off[1] if "data" in p])
        self.assertTrue([p for p in back[1] if "hello" in p])
        self.assertTrue([p for p in back[1] if "data" in p and len(p["data"]) == 160])
        self.assertFalse(stopped[1])
        self.assertNotIn("Traceback", self.srv.log_text())


class FakeKeys:
    """Grava o que iria para o SendInput (nada chega ao PC)."""

    def __init__(self):
        self.sent = []

    def __call__(self, seq):
        for inp in seq:
            ki = inp.ki
            self.sent.append((ki.wVk, ki.wScan, ki.dwFlags))


def _vk(ch):
    return inputs.user32.VkKeyScanExW(ch, inputs._layout()) & 0xFF


class Keyboard(unittest.TestCase):
    """Layout do PC de verdade (letras e números saem como tecla em qualquer layout latino);
    o SendInput é trocado por um gravador: nenhuma tecla chega ao Windows."""

    def test_letters_are_real_keys_with_scancode(self):
        fake = FakeKeys()
        with mock.patch("pcontrol.inputs._send", fake), mock.patch("pcontrol.inputs.user32.GetKeyState", return_value=0):
            inputs.type_text("wA1")
        U, SC, UP = inputs.KEYEVENTF_UNICODE, inputs.KEYEVENTF_SCANCODE, inputs.KEYEVENTF_KEYUP
        w = _vk("w")
        scan = inputs._scan(w) & 0xFF
        self.assertTrue(scan)
        self.assertEqual(fake.sent[:2], [(w, scan, SC), (w, scan, SC | UP)])
        self.assertEqual([s[0] for s in fake.sent[2:6]], [0x10, _vk("A"), _vk("A"), 0x10])  # Shift+A
        self.assertEqual(len(fake.sent), 8)
        self.assertTrue(all(f & SC and not f & U for _vk_, _sc, f in fake.sent))

    def test_unmapped_chars_go_unicode(self):
        fake = FakeKeys()
        with mock.patch("pcontrol.inputs._send", fake):
            inputs.type_text("á😀")
        U = inputs.KEYEVENTF_UNICODE
        self.assertTrue(all(f & U for _vk, _sc, f in fake.sent))
        self.assertEqual(len(fake.sent), 6)  # á (1 unidade) + emoji (2 unidades), desce e sobe

    def test_arrows_are_extended(self):
        k = inputs._key(inputs.VK["left"])
        self.assertTrue(k.ki.dwFlags & inputs.KEYEVENTF_EXTENDEDKEY)
        self.assertEqual(k.ki.wScan, 0x4B)

    def test_keystate_held_and_released_on_close(self):
        from pcontrol import web
        fake = FakeKeys()
        sess = web.ScreenSession(None)
        with mock.patch("pcontrol.inputs._send", fake):
            web._keystate(sess, {"t": "keystate", "k": "W", "down": True})
            web._keystate(sess, {"t": "keystate", "k": "w", "down": True})  # repetido: nada
            web._keystate(sess, {"t": "keystate", "k": "shift", "down": True})
            web._keystate(sess, {"t": "keystate", "k": "nada-disso", "down": True})
            self.assertEqual(set(sess.held_keys), {"w", "shift"})
            flush()
            self.assertEqual(len(fake.sent), 2)
            for bad in ({"k": 5, "down": True}, {"k": "w", "down": 1}, {"k": "", "down": True}):
                with self.assertRaises(ValueError):
                    web._keystate(sess, {"t": "keystate", **bad})
            web._release_all(sess)
            flush()
        ups = [s for s in fake.sent if s[2] & inputs.KEYEVENTF_KEYUP]
        self.assertEqual(sorted(u[0] for u in ups), sorted([0x10, _vk("w")]))
        self.assertEqual(sess.held_keys, {})

    def test_keystate_flood_is_limited_but_ups_pass(self):
        from pcontrol import web
        fake = FakeKeys()
        sess = web.ScreenSession(None)
        with mock.patch("pcontrol.inputs._send", fake):
            for _ in range(500):  # 1000 mensagens de uma vez
                web._keystate(sess, {"t": "keystate", "k": "w", "down": True})
                web._keystate(sess, {"t": "keystate", "k": "w", "down": False})
            flush()
            downs = [s for s in fake.sent if not s[2] & inputs.KEYEVENTF_KEYUP]
            ups = [s for s in fake.sent if s[2] & inputs.KEYEVENTF_KEYUP]
        self.assertLessEqual(len(downs), web.KEYSTATE_BURST + 2)
        self.assertEqual(len(downs), len(ups))  # toda tecla que desceu subiu
        self.assertEqual(sess.held_keys, {})

    def test_single_char_held_briefly_then_released(self):
        from pcontrol import web
        fake = FakeKeys()
        sess = web.ScreenSession(None)
        w, a = _vk("w"), _vk("a")

        async def go():
            with mock.patch("pcontrol.inputs._send", fake), \
                    mock.patch("pcontrol.inputs.user32.GetKeyState", return_value=0):
                web._type(sess, "w")
                flush()
                self.assertEqual(len(fake.sent), 1)  # só desceu
                web._type(sess, "a")  # a anterior sobe antes
                flush()
                self.assertEqual([s[0] for s in fake.sent], [w, w, a])
                await asyncio.sleep(web.TAP_HOLD + 0.05)
                flush()
                self.assertEqual(len(fake.sent), 4)
        asyncio.run(go())
        self.assertTrue(fake.sent[-1][2] & inputs.KEYEVENTF_KEYUP)

    def test_typing_does_not_release_held_game_keys(self):
        from pcontrol import web
        fake = FakeKeys()
        sess = web.ScreenSession(None)

        async def go():
            with mock.patch("pcontrol.inputs._send", fake), \
                    mock.patch("pcontrol.inputs.user32.GetKeyState", return_value=0):
                web._keystate(sess, {"t": "keystate", "k": "w", "down": True})
                web._keystate(sess, {"t": "keystate", "k": "shift", "down": True})
                web._type(sess, "wW")  # W segurada: nem desce nem sobe; Shift segurado: não é mexido
                web._type(sess, "A")
                await asyncio.sleep(web.TAP_HOLD + 0.05)
                flush()
        asyncio.run(go())
        keys = [s[0] for s in fake.sent]
        self.assertEqual(keys.count(_vk("w")), 1)  # só o "down" da tecla de jogo
        self.assertEqual(keys.count(0x10), 1)
        self.assertEqual(keys.count(_vk("a")), 2)

    def test_long_text_runs_off_the_loop_quickly(self):
        from pcontrol import web
        fake = FakeKeys()
        sess = web.ScreenSession(None)
        text = ("Olá, mundo! Teste de digitação 123. " * 140)[:5000]
        with mock.patch("pcontrol.inputs._send", fake):
            began = time.perf_counter()
            web._handle_input(sess, {"t": "text", "s": text})
            on_loop = time.perf_counter() - began
            began = time.perf_counter()
            flush()
            queued = time.perf_counter() - began
        self.assertLess(on_loop, 0.005)  # o asyncio só põe na fila
        sup.record("teclado: 5000 caracteres", {"no asyncio ms": round(on_loop * 1000, 2),
                                                 "na fila ms": round(queued * 1000, 1)})
        self.assertGreater(len(fake.sent), 8000)


def flush():
    """Espera a fila do teclado esvaziar."""
    inputs.run(lambda: None).result(5)


if __name__ == "__main__":
    unittest.main()
