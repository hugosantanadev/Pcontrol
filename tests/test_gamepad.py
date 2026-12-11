"""Controle virtual compartilhado: lotes, donos, desplugar depois de 15 s, vibração, /ws/video e /ws
de ponta a ponta, e a visibilidade do cursor."""

import asyncio
import ctypes
import json
import statistics
import threading
import time
import unittest
import unittest.mock
from ctypes import wintypes

from tests import _support as sup
from pcontrol import gamepad, inputs


# --- controle falso (sem driver) ------------------------------------------------

class _Buttons:
    def __getattr__(self, name):
        return name


class FakeVg:
    XUSB_BUTTON = _Buttons()


class FakePad:
    instances = []

    def __init__(self):
        self.buttons, self.sticks, self.triggers = set(), {}, {}
        self.updates, self.callback, self.closed = 0, None, False
        self.history = []
        FakePad.instances.append(self)

    def press_button(self, button):
        self.buttons.add(button)

    def release_button(self, button):
        self.buttons.discard(button)

    def left_joystick_float(self, x_value_float, y_value_float):
        self.sticks["left"] = (x_value_float, y_value_float)

    def right_joystick_float(self, x_value_float, y_value_float):
        self.sticks["right"] = (x_value_float, y_value_float)

    def left_trigger_float(self, value_float):
        self.triggers["left"] = value_float

    def right_trigger_float(self, value_float):
        self.triggers["right"] = value_float

    def update(self):
        self.updates += 1
        self.history.append(frozenset(self.buttons))

    def reset(self):
        self.buttons.clear()

    def register_notification(self, callback_function):
        self.callback = callback_function


class SyncExecutor:
    """Roda na hora (os testes com o controle falso conferem o estado logo depois do apply)."""

    def submit(self, fn, *args):
        import concurrent.futures
        future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def manager(clock=None, fail=False):
    def factory():
        if fail:
            raise OSError("sem ViGEmBus")
        return FakeVg, FakePad()
    return gamepad.Manager(factory=factory, clock=clock or Clock(), executor=SyncExecutor())


def entries(*msgs):
    return gamepad.parse_message({"t": "pad", "m": list(msgs)})


class Parsing(unittest.TestCase):
    def test_entries(self):
        got = entries({"btn": "A", "down": True}, {"btn": "nada", "down": True}, {"stick": "left", "x": 2, "y": 0.5},
                      {"stick": "meio", "x": 0, "y": 0}, {"stick": "right", "x": float("nan"), "y": 0},
                      {"trigger": "right", "v": -3}, {"trigger": "left", "v": True}, {"btn": "b", "down": "sim"},
                      {"btn": "x", "down": 0}, "lixo", None, {"stick": "left", "x": "1", "y": 0})
        self.assertEqual(got, [("btn", "a", True), ("stick", "left", 1.0, -0.5), ("trigger", "right", 0.0),
                               ("btn", "x", False)])

    def test_batch_limits_and_old_form(self):
        self.assertIsNone(gamepad.parse_message({"t": "pad", "m": [{"btn": "a", "down": True}] * 33}))
        self.assertIsNone(gamepad.parse_message({"t": "pad", "m": {"btn": "a"}}))
        self.assertEqual(len(gamepad.parse_message({"t": "pad", "m": [{"btn": "a", "down": True}] * 32})), 32)
        self.assertEqual(gamepad.parse_message({"t": "pad", "btn": "y", "down": True}), [("btn", "y", True)])
        self.assertEqual(gamepad.parse_message({"t": "pad", "x": 1}), [])

    def test_video_parse(self):
        from pcontrol import video
        msg = video.parse('{"t":"pad","m":[{"btn":"lb","down":true},{"stick":"right","x":0.5,"y":-1}]}')
        self.assertEqual(msg, {"t": "pad", "m": [("btn", "lb", True), ("stick", "right", 0.5, 1.0)]})
        self.assertEqual(video.parse('{"t":"pad-off"}'), {"t": "pad-off"})
        with self.assertRaises(ValueError):
            video.parse(json.dumps({"t": "pad", "m": [{"btn": "a"}] * 40}))


class Sharing(unittest.TestCase):
    def setUp(self):
        FakePad.instances.clear()

    def test_batch_is_one_update(self):
        m = manager()
        self.assertTrue(m.acquire("a", None))
        m.apply("a", entries({"btn": "a", "down": True}, {"stick": "left", "x": 0.3, "y": -0.2},
                             {"trigger": "right", "v": 0.7}, {"btn": "start", "down": True}))
        pad = FakePad.instances[0]
        self.assertEqual(pad.updates, 1)
        self.assertEqual(pad.buttons, {"XUSB_GAMEPAD_A", "XUSB_GAMEPAD_START"})
        self.assertEqual(pad.sticks["left"], (0.3, 0.2))
        self.assertEqual(pad.triggers["right"], 0.7)
        self.assertFalse(m.apply("ninguem", entries({"btn": "b", "down": True})))  # sem acquire: ignora
        self.assertEqual(pad.updates, 1)

    def test_two_owners_one_controller_release_only_own(self):
        m = manager()
        m.acquire("tela", None)
        m.acquire("fisico", None)
        self.assertEqual(len(FakePad.instances), 1, "os dois donos usam o MESMO controle")
        pad = FakePad.instances[0]
        m.apply("tela", entries({"btn": "a", "down": True}, {"stick": "left", "x": 0.5, "y": 0},
                                {"trigger": "left", "v": 0.4}))
        m.apply("fisico", entries({"btn": "b", "down": True}, {"btn": "a", "down": True},
                                  {"stick": "left", "x": -0.9, "y": 0}))
        self.assertEqual(pad.sticks["left"], (-0.9, 0.0))  # o mais recente vale
        m.release("fisico")
        self.assertEqual(pad.buttons, {"XUSB_GAMEPAD_A"}, "o A da tela continua apertado")
        self.assertEqual(pad.sticks["left"], (0.5, 0.0), "volta para a alavanca de quem ficou")
        self.assertEqual(pad.triggers["left"], 0.4)
        m.release("tela")
        self.assertEqual(pad.buttons, set())
        self.assertEqual(pad.sticks, {"left": (0.0, 0.0), "right": (0.0, 0.0)})
        self.assertEqual(pad.triggers, {"left": 0.0, "right": 0.0})

    def test_idle_destroy_after_15s(self):
        clock = Clock()
        m = manager(clock)
        m.acquire("a", None)
        m.release("a")
        clock.t += 14.9
        m.expire()
        self.assertIsNotNone(m.pad)
        m.acquire("b", None)  # voltou antes dos 15 s: mesmo controle
        self.assertEqual(len(FakePad.instances), 1)
        m.release("b")
        clock.t += 15.0
        m.expire()
        self.assertIsNone(m.pad)
        m.acquire("c", None)
        self.assertEqual(len(FakePad.instances), 2)  # depois disso pluga um novo

    def test_idle_timer_on_loop(self):
        async def go():
            m = gamepad.Manager(factory=lambda: (FakeVg, FakePad()), idle=0.2)
            m.acquire("a", None)
            m.release("a")
            await asyncio.sleep(0.4)
            return m.pad

        self.assertIsNone(asyncio.run(go()))

    def test_driver_missing(self):
        clock = Clock()
        m = manager(clock, fail=True)
        self.assertFalse(m.acquire("a", None))
        self.assertFalse(m.holds("a"))
        m._factory = lambda: (FakeVg, FakePad())
        self.assertFalse(m.acquire("a", None))  # não tenta de novo a cada mensagem
        clock.t += gamepad.RETRY_CREATE
        self.assertTrue(m.acquire("a", None))


class BatchesAndSafety(unittest.TestCase):
    def setUp(self):
        FakePad.instances.clear()

    def test_press_and_release_in_one_batch_is_seen(self):
        m = manager()
        m.acquire("a", None)
        m.apply("a", entries({"btn": "a", "down": True}, {"stick": "left", "x": 0.5, "y": 0},
                             {"btn": "a", "down": False}, {"btn": "b", "down": True}))
        pad = FakePad.instances[0]
        self.assertEqual(pad.updates, 2)  # o mesmo botão de novo: manda o que havia antes
        self.assertEqual(pad.history, [frozenset({"XUSB_GAMEPAD_A"}), frozenset({"XUSB_GAMEPAD_B"})])
        m.apply("a", entries({"btn": "x", "down": True}, {"btn": "y", "down": True}))
        self.assertEqual(pad.updates, 3)  # sem repetição: um update só

    def test_neutralize_keeps_owner(self):
        m = manager()
        m.acquire("a", None)
        self.assertFalse(m.active("a"))
        m.apply("a", entries({"btn": "a", "down": True}, {"trigger": "left", "v": 0.5}))
        self.assertTrue(m.active("a"))
        self.assertTrue(m.neutralize("a"))
        self.assertFalse(m.active("a"))
        self.assertTrue(m.holds("a"))
        self.assertEqual(FakePad.instances[0].buttons, set())
        self.assertFalse(m.neutralize("a"))

    def test_async_acquire_does_not_block_and_unplugs_late_pad(self):
        import concurrent.futures
        release = threading.Event()
        made = []

        def slow():
            release.wait(5)
            pad = FakePad()
            made.append(pad)
            return FakeVg, pad

        pool = concurrent.futures.ThreadPoolExecutor(1)
        m = gamepad.Manager(factory=slow, executor=pool)

        async def go():
            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1
            t = asyncio.ensure_future(ticker())
            with unittest.mock.patch.object(gamepad, "CREATE_TIMEOUT", 0.3):
                ok = await m.acquire_async("a", None)
            t.cancel()
            return ok, ticks

        ok, ticks = asyncio.run(go())
        self.assertFalse(ok)
        self.assertGreater(ticks, 5)  # o asyncio seguiu rodando enquanto esperava
        release.set()
        m.flush()
        pool.shutdown(wait=True)
        self.assertEqual(len(made), 1)
        self.assertIsNone(m.pad)  # o controle criado tarde foi desplugado, não ficou órfão
        self.assertTrue(made[0].history)  # _unplug: reset + update

    def test_async_acquire_ok(self):
        m = manager()
        self.assertTrue(asyncio.run(m.acquire_async("a", None)))
        self.assertTrue(asyncio.run(m.acquire_async("b", None)))
        self.assertEqual(len(FakePad.instances), 1)


class VideoPadSilence(unittest.TestCase):
    """/ws/video meio aberto: sem mensagem nenhuma por 1,5 s segurando algo, os controles soltam."""

    def setUp(self):
        FakePad.instances.clear()

    def test_silence_neutralizes_and_pad_ka_keeps(self):
        from pcontrol import video

        class WS:
            closed = False

            async def send_json(self, obj):
                pass

        fake = manager()

        async def go():
            with unittest.mock.patch.object(video.gamepad, "manager", fake), \
                    unittest.mock.patch.object(video, "PAD_SILENCE", 0.3), \
                    unittest.mock.patch.object(video, "PAD_CHECK", 0.02):
                s = video.VideoSession(WS(), [], lambda on: None, "teste")
                s._on_text('{"t":"pad","m":[{"btn":"a","down":true}]}')
                s._on_text('{"t":"pad","m":[{"btn":"b","down":true}]}')  # chegou enquanto criava
                await asyncio.sleep(0.05)
                self.assertEqual(FakePad.instances[0].buttons, {"XUSB_GAMEPAD_A", "XUSB_GAMEPAD_B"})
                for _ in range(10):  # pad-ka a cada 100 ms: continua apertado
                    await asyncio.sleep(0.1)
                    s._on_text('{"t":"pad-ka"}')
                self.assertTrue(fake.active(s))
                await asyncio.sleep(0.6)  # silêncio
                self.assertFalse(fake.active(s))
                self.assertTrue(fake.holds(s))  # continua dono
                self.assertEqual(FakePad.instances[0].buttons, set())
                s.closing = True
                await asyncio.sleep(0.05)

        asyncio.run(go())
        self.assertEqual(video.parse('{"t":"pad-ka","x":1}'), {"t": "pad-ka"})


class Rumble(unittest.TestCase):
    def test_rumble_goes_to_last_input_owner_on_change(self):
        async def go():
            sent = {"tela": [], "fisico": []}

            async def sender(name, obj):
                sent[name].append(obj)

            m = gamepad.Manager(factory=lambda: (FakeVg, FakePad()), executor=SyncExecutor())
            m.acquire("tela", lambda obj: sender("tela", obj))
            m.acquire("fisico", lambda obj: sender("fisico", obj))
            m.apply("tela", entries({"btn": "a", "down": True}))
            m.apply("fisico", entries({"btn": "b", "down": True}))
            callback = m.pad.callback

            def vigem_thread(*values):
                t = threading.Thread(target=callback, args=(None, None, *values, 1, None))
                t.start()
                t.join()

            vigem_thread(0, 0)  # igual ao atual: nada
            vigem_thread(255, 128)
            vigem_thread(255, 128)  # repetido: nada
            await asyncio.sleep(0.05)
            m.apply("tela", entries({"btn": "a", "down": False}))
            vigem_thread(0, 0)
            await asyncio.sleep(0.05)
            m.close()
            return sent

        sent = asyncio.run(go())
        self.assertEqual(sent["fisico"], [{"t": "rumble", "l": 1.0, "r": 0.5}])
        self.assertEqual(sent["tela"], [{"t": "rumble", "l": 0.0, "r": 0.0}])


class Cursor(unittest.TestCase):
    def test_visibility(self):
        self.assertIsInstance(inputs.cursor_visible(), bool)


# --- controle de verdade (ViGEmBus) ----------------------------------------------

def _vigem():
    # Nunca plugar o controle de verdade com um jogo aberto: ele receberia os botões do teste.
    reason = sup.game_running()
    if reason:
        print(f"\n  [controle] testes com o ViGEmBus pulados: {reason}", flush=True)
        return False
    try:
        import vgamepad
        pad = vgamepad.VX360Gamepad()
    except Exception:
        return False
    del pad
    return True


HAVE_VIGEM = _vigem()
SKIP_VIGEM = "ViGEmBus indisponível ou um jogo/app pesado aberto (o teste apertaria botões nele)"


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", XINPUT_GAMEPAD)]


class XINPUT_VIBRATION(ctypes.Structure):
    _fields_ = [("wLeftMotorSpeed", wintypes.WORD), ("wRightMotorSpeed", wintypes.WORD)]


XI_A, XI_B, XI_Y = 0x1000, 0x2000, 0x8000


class XInput:
    def __init__(self):
        self.dll = ctypes.WinDLL("xinput1_4")

    def state(self, slot):
        st = XINPUT_STATE()
        return st.Gamepad if self.dll.XInputGetState(slot, ctypes.byref(st)) == 0 else None

    def find(self, mask, timeout=3.0):
        """O slot do XInput em que o botão `mask` está apertado (acha o controle virtual)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for slot in range(4):
                st = self.state(slot)
                if st is not None and st.wButtons & mask:
                    return slot
            time.sleep(0.02)
        return None

    def vibrate(self, slot, left, right):
        self.dll.XInputSetState(slot, ctypes.byref(XINPUT_VIBRATION(left, right)))


def _wait(fn, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


@unittest.skipUnless(HAVE_VIGEM, SKIP_VIGEM)
class RealController(unittest.TestCase):
    def test_update_cost_and_rumble(self):
        async def go():
            sent = []

            async def send(obj):
                sent.append(obj)

            m = gamepad.Manager()
            self.assertTrue(m.acquire("t", send))
            m.apply("t", entries({"btn": "y", "down": True}))
            xi = XInput()
            slot = await asyncio.to_thread(xi.find, XI_Y)
            self.assertIsNotNone(slot, "o controle virtual não apareceu no XInput")
            times = []
            for i in range(2000):
                batch = entries({"stick": "left", "x": (i % 50) / 50, "y": 0.0}, {"trigger": "right", "v": (i % 7) / 7})
                t0 = time.perf_counter()
                m.apply("t", batch)
                times.append((time.perf_counter() - t0) * 1e6)
                if i % 2:
                    await asyncio.sleep(0.002)  # ~1 lote/ms: 8x mais que a tela do celular manda
            m.flush(10)
            raw = [ms * 1000 for ms in m.write_ms]  # o update() de verdade, na thread "gamepad"
            xi.vibrate(slot, 65535, 32768)
            for _ in range(100):
                if sent:
                    break
                await asyncio.sleep(0.02)
            xi.vibrate(slot, 0, 0)
            await asyncio.sleep(0.2)
            m.close()
            return slot, times, raw, sent

        slot, times, raw, sent = asyncio.run(go())
        times.sort()
        raw.sort()
        sup.record("controle_update", {
            "apply_no_asyncio_us_p50": round(times[len(times) // 2]),
            "apply_no_asyncio_us_p99": round(times[int(len(times) * .99)]), "apply_no_asyncio_us_max": round(times[-1]),
            "update_us_p50": round(raw[len(raw) // 2]), "update_us_p95": round(raw[int(len(raw) * .95)]),
            "update_us_p99": round(raw[int(len(raw) * .99)]), "update_us_max": round(raw[-1]),
            "update_us_media": round(statistics.mean(raw)), "lotes": len(raw), "slot_xinput": slot})
        self.assertLess(times[int(len(times) * .99)], 1000, "o apply não pode pesar no asyncio")
        self.assertEqual(sent[:2], [{"t": "rumble", "l": 1.0, "r": 0.5}, {"t": "rumble", "l": 0.0, "r": 0.0}])


@unittest.skipUnless(HAVE_VIGEM, SKIP_VIGEM)
class PadEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = sup.TestServer("pad").start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_video_pad_shared_with_ws_and_rumble(self):
        import aiohttp
        xi = XInput()

        async def go():
            async with aiohttp.ClientSession() as http:
                v = await sup.VideoClient.open(http, self.srv)
                await v.until_text("hello")
                # Sem "pad-on": o primeiro lote já pluga o controle. Entrada inválida no meio é ignorada.
                await v.send({"t": "pad", "m": [{"btn": "a", "down": True}, {"btn": "nada", "down": True},
                                                {"stick": "left", "x": 1, "y": 0}]})
                slot = await asyncio.to_thread(xi.find, XI_A)
                self.assertIsNotNone(slot, "o controle virtual não apareceu no XInput")
                st = xi.state(slot)
                self.assertGreater(st.sThumbLX, 30000)
                # A tela de controle (/ws) usa o MESMO controle.
                ws = await http.ws_connect(self.srv.base.replace("http", "ws") + "/ws", headers=self.srv.cookie())
                await ws.receive_json(timeout=5)  # hello
                await ws.send_str(json.dumps({"t": "pad-on", "on": True}))
                await ws.send_str(json.dumps({"t": "pad", "btn": "b", "down": True}))  # forma antiga
                await ws.send_str(json.dumps({"t": "pad", "m": [{"trigger": "right", "v": 1}]}))
                ok = await asyncio.to_thread(_wait, lambda: (xi.state(slot).wButtons & XI_B)
                                             and xi.state(slot).bRightTrigger == 255)
                self.assertTrue(ok, "a tela de controle não mexeu no mesmo controle")
                cursor = None
                for _ in range(200):
                    msg = await ws.receive(timeout=5)
                    data = json.loads(msg.data)
                    if data.get("t") == "cursor":
                        cursor = data
                        break
                # Vibração: vai para quem mandou a entrada mais recente (a tela, pelo /ws).
                xi.vibrate(slot, 65535, 0)
                rumble = None
                for _ in range(200):
                    msg = await ws.receive(timeout=5)
                    data = json.loads(msg.data)
                    if data.get("t") == "rumble":
                        rumble = data
                        break
                xi.vibrate(slot, 0, 0)
                # Agora o físico manda algo: a próxima vibração vai para o /ws/video.
                await v.send({"t": "pad", "m": [{"btn": "x", "down": True}]})
                await asyncio.sleep(0.1)
                xi.vibrate(slot, 0, 65535)
                video_rumble = await v.until_text("rumble", timeout=5)
                xi.vibrate(slot, 0, 0)
                # Fechar o vídeo solta só o que era dele (A, X, alavanca); o B e o gatilho da tela ficam.
                await v.ws.close()
                released = await asyncio.to_thread(
                    _wait, lambda: not xi.state(slot).wButtons & XI_A and abs(xi.state(slot).sThumbLX) < 100)
                st = xi.state(slot)
                still_b = bool(st.wButtons & XI_B) and st.bRightTrigger == 255
                await ws.send_str(json.dumps({"t": "pad-on", "on": False}))
                await asyncio.sleep(0.3)
                st = xi.state(slot)
                neutral = st is not None and st.wButtons == 0 and st.bRightTrigger == 0
                await ws.close()
                return cursor, rumble, video_rumble, released, still_b, neutral, slot

        cursor, rumble, video_rumble, released, still_b, neutral, slot = asyncio.run(go())
        self.assertIn(cursor.get("v"), (0, 1))
        self.assertEqual(rumble, {"t": "rumble", "l": 1.0, "r": 0.0})
        self.assertEqual(video_rumble, {"t": "rumble", "l": 0.0, "r": 1.0})
        self.assertTrue(released, "fechar o vídeo não soltou o A/alavanca")
        self.assertTrue(still_b, "fechar o vídeo soltou o que era da tela")
        self.assertTrue(neutral)
        # O controle continua plugado (15 s) para o jogo não ver um desplugar.
        self.assertIsNotNone(XInput().state(slot))
        log = self.srv.log_text()
        self.assertNotIn("Traceback", log)

    def test_invalid_pad_messages_keep_connection(self):
        import aiohttp

        async def go():
            async with aiohttp.ClientSession() as http:
                v = await sup.VideoClient.open(http, self.srv)
                await v.until_text("hello")
                for text in ('{"t":"pad","m":"x"}', json.dumps({"t": "pad", "m": [{"btn": "a"}] * 50}),
                             '{"t":"pad","m":[{"stick":"left","x":NaN,"y":0}]}', '{"t":"pad-off"}'):
                    await v.ws.send_str(text)
                await v.send({"t": "start"})
                started = await v.until_text("started", timeout=5)
                await v.send({"t": "pad-off"})
                await v.ws.close()
                return started

        started = asyncio.run(go())
        self.assertEqual(started["t"], "started")  # a conexão seguiu viva depois das mensagens ruins
        self.assertNotIn("Traceback", self.srv.log_text())


if __name__ == "__main__":
    unittest.main()
