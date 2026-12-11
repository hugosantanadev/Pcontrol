"""Regras do /ws/video sem servidor: validação das mensagens, janela, controle de taxa (simulado),
repetições, resolução e quadros-chave."""

import json
import math
import random
import unittest
from unittest import mock

from tests import _support  # noqa: F401  (põe a raiz do projeto no sys.path)
from tests._ratesim import Sim, summary
from pcontrol import video


class Parse(unittest.TestCase):
    def test_start_defaults_and_clamps(self):
        self.assertEqual(video.parse('{"t":"start"}'),
                         {"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000})
        msg = video.parse('{"t":"start","monitor":1,"fps":1000,"bitrate":1}')
        self.assertEqual((msg["monitor"], msg["fps"], msg["bitrate"]), (1, 240, 1_000_000))
        msg = video.parse('{"t":"start","fps":2.4,"bitrate":9e99}')
        self.assertEqual((msg["fps"], msg["bitrate"]), (10, 80_000_000))

    def test_monitor_out_of_range_is_clamped_not_rejected(self):
        self.assertEqual(video.parse('{"t":"start","monitor":7}')["monitor"], 7)  # a captura usa o mais próximo
        self.assertEqual(video.parse('{"t":"start","monitor":-3}')["monitor"], 0)
        self.assertEqual(video.parse('{"t":"start","monitor":100000}')["monitor"], 63)
        self.assertEqual(video.parse('{"t":"start","monitor":2.0}')["monitor"], 2)

    def test_invalid(self):
        bad = ['nada', '[]', '{"x":1}', '{"t":5}', '{"t":"start","fps":"60"}', '{"t":"start","fps":true}',
               '{"t":"start","fps":NaN}', '{"t":"start","bitrate":Infinity}', '{"t":"start","monitor":"0"}',
               '{"t":"start","monitor":1.5}', '{"t":"ack"}', '{"t":"ack","s":-1}', '{"t":"ack","s":true}',
               '{"t":"ack","s":4294967296}', '{"t":"ack","s":1,"p":"x"}', '{"t":"cfg","fps":null}',
               '[' * 3000 + ']' * 3000, '{"t":"info","x":"' + 'a' * 5000 + '"}']
        for text in bad:
            with self.subTest(text=text[:40]), self.assertRaises(ValueError):
                video.parse(text)

    def test_unknown_is_ignored(self):
        self.assertIsNone(video.parse('{"t":"novidade","x":1}'))

    def test_ack_cfg_info(self):
        self.assertEqual(video.parse('{"t":"ack","s":5,"p":99999}'), {"t": "ack", "s": 5, "p": 10000.0})
        self.assertEqual(video.parse('{"t":"cfg","bitrate":5e6}'), {"t": "cfg", "bitrate": 5_000_000})
        info = video.parse(json.dumps({"t": "info", "decoder": "c2.x\n\x1b[31m" + "y" * 200, "hz": 120.0,
                                       "lista": [1, 2], "big": 10 ** 400}))
        self.assertEqual(len(info["decoder"]), 80)
        self.assertTrue(info["decoder"].isprintable())
        self.assertNotIn("lista", info)
        self.assertEqual(info["hz"], 120.0)

    def test_ack_arrival_fields(self):
        msg = video.parse('{"t":"ack","s":5,"p":2.5,"a":123456789012,"r":3.4}')
        self.assertEqual((msg["a"], msg["r"]), (123456789012.0, 3.4))
        self.assertNotIn("r", video.parse('{"t":"ack","s":5,"r":3}'))  # "r" sem "a" não serve
        for bad in ('"a":-1', '"a":"x"', '"a":true', '"a":1e300'):
            self.assertNotIn("a", video.parse('{"t":"ack","s":5,%s}' % bad))  # só o campo é descartado
        self.assertEqual(video.parse('{"t":"ack","s":5,"a":10,"r":-2}')["r"], -2.0)  # negativo: o controle ignora

    def test_info_wifi_and_null_hz(self):
        info = video.parse(json.dumps({"t": "info", "hz": None, "rxmbps": 41.5,
                                       "wifi": {"mhz": 5180, "mbps": 866, "rssi": -55, "ssid": "casa", "x": 1}}))
        self.assertEqual(info["wifi"], {"mhz": 5180, "mbps": 866, "rssi": -55})
        self.assertIsNone(info["hz"])
        self.assertEqual(info["rxmbps"], 41.5)
        info = video.parse(json.dumps({"t": "info", "wifi": {"mhz": "5180", "rssi": 40}}))
        self.assertNotIn("wifi", info)
        self.assertNotIn("wifi", video.parse('{"t":"info","wifi":[1,2]}'))


class MinWindow(unittest.TestCase):
    def test_sliding_minimum(self):
        w = video._MinWindow(10)
        for t, v in [(0, 5), (1, 3), (2, 4), (3, 9)]:
            w.add(t, v)
        self.assertEqual(w.get(3), 3)
        self.assertEqual(w.get(11.5), 4)  # o 3 (t=1) saiu da janela
        self.assertEqual(w.get(13.5), None)


class FakeWS:
    closed = False


def session():
    s = video.VideoSession(FakeWS(), [], lambda on: None, "teste")
    s.want = True
    s.streaming = True
    s.next_stats = math.inf
    return s


def send(s, now, n=1):
    for _ in range(n):
        s.seq += 1
        s.sent_at[s.seq] = now
    s.last_encode_at = now


class Flow(unittest.TestCase):
    def test_first_window_then_measured(self):
        s = session()
        self.assertEqual(s.window, 4)
        now = 100.0
        for _ in range(12):
            send(s, now)
            # o ack chega 30 ms depois do envio: janela = ceil(0,030 * 60) + 1 = 3
            with mock.patch("pcontrol.video.time.perf_counter", return_value=now + 0.030):
                s._on_ack(s.seq, 1.0)
            if s.acks < 10:
                self.assertEqual(s.window, 4)
            now += 1 / 60
        self.assertEqual(s.acks, 12)
        self.assertEqual(s.window, 3)

    def test_plan_respects_window_and_stuck(self):
        s = session()
        s.last_ack_at = 0.0
        now = 10.0
        send(s, now, 4)  # janela inicial cheia
        action, _ = s._plan(now + 0.01)
        self.assertIsNone(action)  # não captura quadro real com 4 a caminho
        action, _ = s._plan(now + 0.25)
        self.assertEqual(action, "stuck")  # 200 ms sem ack: uma repetição
        s.stuck_count, s.last_stuck_at = 1, now + 0.25
        action, wait = s._plan(now + 0.30)
        self.assertIsNone(action)
        self.assertAlmostEqual(wait, 0.15, places=3)  # próxima no mínimo 200 ms depois
        s.stuck_count = video.STUCK_MAX
        self.assertIsNone(s._plan(now + 1.0)[0])  # no máximo 5 seguidas
        self.assertEqual(s._plan(now + 5.01)[0], "close")  # 5 s sem ack: fecha

    def test_refine_and_idr(self):
        s = session()
        now = 10.0
        s.last_real_at = s.last_change_at = now
        s.refining = True
        send(s, now, 1)
        s.acked = 1
        action, wait = s._plan(now + 0.005)
        self.assertIsNone(action)  # quadros reais ficam no mínimo 1/fps separados
        self.assertAlmostEqual(wait, 1 / 60 - 0.005, places=4)
        # Tela mudou há só 1 intervalo: ainda não refina (procura tela nova).
        self.assertEqual(s._plan(now + 1 / 60 + 0.001)[0], "real")
        self.assertEqual(s._plan(now + 0.119)[0], "real")
        self.assertEqual(s._plan(now + 0.121)[0], "refine")  # parada há 120 ms
        s.idr_wanted = True
        s.last_idr_at = now
        self.assertNotEqual(s._plan(now + 0.1)[0], "idr")  # no máximo 1 a cada 200 ms
        self.assertEqual(s._plan(now + 0.21)[0], "idr")
        s.unavailable, s.retry_at = True, now + 1
        self.assertIsNone(s._plan(now + 0.5)[0])
        self.assertEqual(s._plan(now + 1.01)[0], "idr")

    def test_refine_waits_for_previous_ack(self):
        s = session()
        now = 10.0
        s.last_real_at = s.last_change_at = now
        s.refining = True
        send(s, now + 0.13, 1)
        s.refine_seq = s.seq  # a 1ª repetição ainda não saiu do decodificador
        s.last_real_at = now + 5  # sem quadro real para planejar neste teste
        self.assertIsNone(s._plan(now + 0.2)[0])
        s.acked = s.seq
        self.assertEqual(s._plan(now + 0.2)[0], "refine")

    def test_refine_skipped_on_slow_link(self):
        s = session()
        now = 10.0
        s.last_real_at = s.last_change_at = s.last_encode_at = now
        s.refining = True
        s.rc.btlbw = 1_500_000 / 8  # 1,5 Mbps: 25 ms = 4,7 KB < 6 KB
        s.rc.target = 1_000_000
        self.assertNotEqual(s._plan(now + 0.2)[0], "refine")
        self.assertFalse(s.refining)


class RefineQP(unittest.TestCase):
    def test_budget_picks_qp_and_improves(self):
        r = video._RefineQP()
        self.assertEqual(r.plan(0, 90_000, None), 36)  # sem histórico: tabela pelo orçamento
        self.assertEqual(r.plan(0, 15_000, None), 42)
        self.assertEqual(r.plan(0, 10_000, None), video.REFINE_FIRST_QP)
        r.learn(0, 36, 40_000)  # coube: a próxima desce 4
        self.assertEqual(r.plan(1, 90_000, 36), 32)
        r.learn(1, 32, 150_000)  # passou: desce só 1
        self.assertEqual(r.plan(2, 90_000, 32), 31)
        self.assertLess(r.plan(0, 90_000, None), 36)  # a tela anterior coube folgada: começa melhor
        self.assertIsNone(r.plan(1, 90_000, video.REFINE_QP_MIN))  # já está no melhor
        self.assertIsNone(r.plan(video.REFINES, 90_000, 40))
        r.learn(0, 40, 2_000_000)  # tela pesadíssima: com orçamento minúsculo não vale mandar
        self.assertIsNone(r.plan(0, 8_000, None))

    def test_budget_from_bandwidth(self):
        rc = video.RateControl(50_000_000, 60, 10_000_000)
        self.assertEqual(rc.refine_budget(), int(10_000_000 / 8 * 0.025))  # sem banda medida: a taxa-alvo
        rc.btlbw = 30_000_000 / 8
        self.assertEqual(rc.refine_budget(), 93_750)
        rc.btlbw = 2_200_000 / 8
        self.assertEqual(rc.refine_budget(), video.REFINE_BUDGET_MIN)
        rc.btlbw = 1_500_000 / 8
        self.assertIsNone(rc.refine_budget())


class Acks(unittest.TestCase):
    def test_stale_ack_after_restart_ignored(self):
        s = session()
        send(s, 1.0, 8)
        s.acked = 5
        s._reset_flow(2.0)  # novo "started": 6..8 ainda podiam ser confirmados pela transmissão velha
        send(s, 2.0, 7)
        s._on_ack(7, 0.0)  # ack velho (seq 7 da transmissão anterior)
        self.assertEqual(s.acked, 0)
        s._on_ack(3, 0.0)  # fora da faixa suspeita: só pode ser desta transmissão
        self.assertEqual(s.acked, 3)
        s._on_ack(7, 0.0)  # depois do primeiro ack bom, vale normalmente
        self.assertEqual(s.acked, 7)

    def test_cfg_keeps_lower_target(self):
        s = session()
        s.max_bitrate, s.target = 20_000_000, 9_000_000
        s._on_text('{"t":"cfg","bitrate":30000000}')
        self.assertEqual((s.max_bitrate, s.target), (30_000_000, 9_000_000))
        s._on_text('{"t":"cfg","bitrate":5000000}')
        self.assertEqual((s.max_bitrate, s.target), (5_000_000, 5_000_000))


class RateSimulation(unittest.TestCase):
    """O controle de taxa contra um enlace simulado (o mesmo laço do servidor, sem relógio)."""

    def test_big_refines_on_fast_link_do_not_cut(self):
        for with_a in (True, False):
            with self.subTest(with_a=with_a):
                sim = Sim(30e6, max_bitrate=20_000_000, with_a=with_a, noise=0.1)
                sim.refine_size, sim.refine_every = 300_000, 0.5
                sim.run(20)
                self.assertEqual(sim.rc.cuts, 0)
                self.assertEqual(sim.rc.target, 20_000_000)

    def test_real_queue_cuts_fast(self):
        sim = Sim(lambda t: 30e6 if t < 10 else 5e6, target=15_000_000, max_bitrate=15_000_000)
        sim.run(10)
        self.assertEqual(sim.rc.cuts, 0)
        seen = []

        def cut(x):
            if x.rc.queue > video.QUEUE_CUT and not seen:
                seen.append(x.log[-1][0])
            return x.rc.cuts > 0
        t = sim.run(2, until=cut, start=10.0)
        self.assertIsNotNone(t)
        self.assertLessEqual(t - seen[0], 0.150)  # do primeiro ack com fila ao corte
        sim.run(10, start=t)
        self.assertLess(sim.rc.target, 5e6)

    def test_inflight_never_exceeds_cap(self):
        sim = Sim(lambda t: 30e6 if t < 5 else 6e6)
        sim.refine_size, sim.refine_every = 200_000, 1.0
        sim.run(15)
        self.assertEqual(sim.violations, 0)

    def test_recovery_two_to_fifteen(self):
        sim = Sim(30e6, target=2_000_000)
        t = sim.run(10, until=lambda x: x.rc.target >= 15_000_000)
        self.assertIsNotNone(t)
        self.assertLessEqual(t, 3.0)

    def test_limited_link_converges_below_limit(self):
        sim = Sim(8e6)
        sim.run(40)
        targets = [g for t, g in sim.log if t > 10]
        queue = sorted(ms for t, ms in sim.queue_real if t > 10)
        self.assertTrue(0.7 <= sum(targets) / len(targets) / 8e6 <= 0.95)
        self.assertLess(queue[int(0.95 * len(queue))], 25)  # inclui a sobreposição de quadros de ~15 ms

    def test_link_step_down_recovers_fast(self):
        """O enlace cai de 25 para 4 Mbps: a estimativa velha de banda não pode prender a taxa alta."""
        sim = Sim(lambda t: 25e6 if t < 10 else 4e6)
        sim.run(10)
        self.assertGreater(sim.rc.target, 15e6)
        sim.run(2, start=10.0)
        # Até 2 s depois do degrau: taxa abaixo do enlace e fila curta no 2º segundo (no 1º, o que
        # já estava a caminho ainda escoa: ~200 ms até o ack mostrar a fila e o corte acontecer).
        queue = sorted(ms for t, ms in sim.queue_real if 11 <= t <= 12)
        self.assertLessEqual(sim.rc.target, 0.95 * 4e6)
        self.assertLess(queue[int(0.95 * len(queue))], 40)
        self.assertLess(sim.rc.bw_bps, 6e6)
        sim.run(10, start=12.0)
        late = sorted(ms for t, ms in sim.queue_real if t > 14)
        self.assertLess(late[int(0.95 * len(late))], 25)

    def test_probe_stays_near_measured_bandwidth(self):
        """Depois de a rede limitar, a sondagem não passa de 1,1x a banda medida."""
        sim = Sim(8e6)
        sim.run(40)
        peak = max(g for t, g in sim.log if t > 10)
        self.assertLessEqual(peak, 1.1 * 1.1 * 8e6)

    def test_stall_stops_capture(self):
        rc = video.RateControl(50_000_000, 60, 10_000_000)
        rc.on_send(1, 10_000, 0.0, True)
        rc.on_send(2, 10_000, 0.01, True)
        rc.on_ack(1, 1.0, 1_000_000.0, 1.0, 0.02)  # base
        rc.on_send(3, 10_000, 0.03, True)
        rc.on_ack(2, 1.0, 1_000_000.0 + 0.01e6 + 0.2e6, 1.0, 0.25)  # 200 ms a mais de ida: fila
        self.assertTrue(rc.stalled)
        self.assertFalse(rc.can_send(0.25))
        rc.on_ack(3, 1.0, 1_000_000.0 + 0.03e6 + 0.01e6, 1.0, 0.26)
        self.assertFalse(rc.stalled)


class RateRegressions(unittest.TestCase):
    """QA pass 3: a taxa não pode desabar numa rede boa (sessão real 16:01-16:17: 35 -> 2,2 -> 1 Mbps)."""

    def test_static_screen_after_cut_does_not_collapse(self):
        # Interferência de 300 ms e logo depois 2,5 s de tela quase parada (quadros de 2% do normal).
        for noise in (0.0, 0.1):
            with self.subTest(noise=noise):
                sim = Sim(lambda t: 12e6 if 6.0 <= t < 6.3 else 100e6, max_bitrate=40_000_000, target=8_000_000,
                          delay=0.002, decode_ms=8.0, seed=4, noise=noise,
                          scale=lambda t: 0.02 if 7.0 <= t < 9.5 else 1.0)
                sim.run(16)
                self.assertEqual(len(sim.events), 1, sim.events)  # só o corte da interferência
                self.assertGreaterEqual(min(t for tt, t in sim.log if tt > 6.5), 15e6)
                self.assertEqual(sim.rc.target, 40_000_000)

    def test_ack_jitter_on_steady_link(self):
        # 2-5% dos acks com "a" atrasado 5-30 ms (Wi-Fi, thread do celular): antes a média ficava em 15,5.
        for noise in (0.02, 0.05):
            with self.subTest(noise=noise):
                sim = Sim(30e6, target=8_000_000, noise=noise, seed=3)
                sim.run(30)
                mean, q95 = summary(sim, after=10)
                self.assertGreater(mean, 0.65 * 30e6)
                self.assertLess(q95, 5)
                self.assertLessEqual(len(sim.events), 5)  # 1 ao achar a banda + 1 por sondagem (~10 s)
                self.assertGreaterEqual(min(t for tt, t in sim.log if tt > 5), 0.6 * 30e6)

    def test_steps_down(self):
        for (a, b) in ((25e6, 4e6), (60e6, 8e6)):
            with self.subTest(step=(a, b)):
                sim = Sim(lambda t, a=a, b=b: a if t < 10 else b, target=8_000_000, noise=0.05, seed=2)
                sim.run(20)
                mean, q95 = summary(sim, after=12)
                self.assertTrue(0.6 * b <= mean <= 0.85 * b, mean)
                self.assertLess(q95, 5)
                self.assertGreaterEqual(sim.rc.target, 0.6 * b)  # nada de espiral para baixo

    def test_wifi_probing_is_rare(self):
        rnd = random.Random(9)
        seg = {}

        def wifi(t):  # 2,4 GHz: 45-63 Mbps, muda a cada 0,5 s
            return seg.setdefault(int(t * 2), rnd.uniform(45e6, 63e6))
        sim = Sim(wifi, max_bitrate=50_000_000, target=40_000_000, noise=0.03, seed=5)
        sim.run(60)
        mean, q95 = summary(sim, after=5)
        self.assertGreater(mean, 30e6)
        self.assertLess(q95, 10)
        cuts = [e for e in sim.events if e[3] != "fim da sondagem"]
        self.assertLessEqual(len(cuts), 8)  # sondagem só depois de 10 s limpos: poucas, e voltam ao cruzeiro
        # Com o teto padrão da internet boa (30 Mbps) esse Wi-Fi não corta nunca.
        seg.clear()
        sim = Sim(wifi, max_bitrate=video.GOOD_MAX_BITRATE, target=8_000_000, noise=0.03, seed=5)
        sim.run(60)
        self.assertEqual(sim.events, [])
        self.assertEqual(sim.rc.target, video.GOOD_MAX_BITRATE)


class Tiers(unittest.TestCase):
    def test_sizes_keep_aspect_and_even(self):
        self.assertEqual(video.tier_size((1920, 1080), 0), (1920, 1080))
        self.assertEqual(video.tier_size((1920, 1080), 1), (1280, 720))
        self.assertEqual(video.tier_size((1920, 1080), 2), (960, 540))
        self.assertEqual(video.tier_size((2560, 1080), 1), (1706, 720))
        self.assertEqual(video.tier_size((1280, 720), 1), (1280, 720))  # nunca maior que a tela
        w, h = video.tier_size((1366, 768), 2)
        self.assertEqual((w % 2, h), (0, 540))

    def test_hysteresis(self):
        s = session()
        s.screen_size = s.size = (1920, 1080)
        s.rc.target = 5_000_000
        s._update_tier(0.0)
        s._update_tier(1.9)
        self.assertEqual(s.tier, 0)
        s._update_tier(2.01)
        self.assertEqual(s.tier, 1)  # 2 s abaixo de 7 Mbps: 720p
        self.assertEqual(s._plan(2.02)[0], "idr")  # o próximo passo recria o codificador
        s.size = (1280, 720)
        s.rc.target = 8_000_000  # acima de 7, mas abaixo de 1,3 x 7: fica
        for t in range(3, 12):
            s._update_tier(float(t))
        self.assertEqual(s.tier, 1)
        s.rc.target = 9_500_000  # acima de 1,3 x 7: sobe depois de 4 s (pela taxa suavizada)
        switched = None
        for i in range(25):
            t = 12.0 + i * 0.5
            s._update_tier(t)
            if s.tier == 0 and switched is None:
                switched = t
        self.assertIsNotNone(switched)
        self.assertTrue(16.0 <= switched <= 19.0, switched)

    def test_probe_spike_does_not_switch(self):
        s = session()
        s.screen_size = s.size = (1920, 1080)
        s.rc.target = 6_000_000
        for i in range(10):
            s._update_tier(i * 0.5)
        self.assertEqual(s.tier, 1)
        s.size = (1280, 720)
        for i in range(30):  # picos de sondagem de 0,5 s a cada 3 s não sobem a resolução
            s.rc.target = 12_000_000 if i % 6 == 0 else 6_000_000
            s._update_tier(5 + i * 0.5)
        self.assertEqual(s.tier, 1)


class GpuPriority(unittest.TestCase):
    def run_with(self, config, vendor, hags):
        calls = []
        with mock.patch.object(video, "_settings", config), \
                mock.patch.object(video.dxgi, "gpu_vendor", return_value=vendor), \
                mock.patch.object(video.dxgi, "hags_enabled", return_value=hags), \
                mock.patch.object(video.dxgi, "gpu_priority", return_value="normal"), \
                mock.patch.object(video.dxgi, "set_gpu_priority", side_effect=lambda lv: calls.append(lv) or lv):
            video._raise_gpu_priority(None)
        return calls

    def test_rules(self):
        class Cfg(dict):
            pass
        self.assertEqual(self.run_with(None, 0x1002, True), ["tempo real"])  # AMD
        self.assertEqual(self.run_with(None, video.dxgi.VENDOR_NVIDIA, True), ["alta"])  # NVIDIA + HAGS
        self.assertEqual(self.run_with(None, video.dxgi.VENDOR_NVIDIA, False), ["tempo real"])
        self.assertEqual(self.run_with(Cfg(gpu_realtime=False), 0x1002, False), [])  # desligado no config
        self.assertEqual(self.run_with(Cfg(), 0x1002, False), ["tempo real"])  # padrão: ligado

    def test_start_target_per_ip(self):
        with mock.patch.dict(video._converged, clear=True):
            self.assertEqual(video._start_target("1.2.3.4", 1000.0), video.START_TARGET)
            video._converged[("1.2.3.4", "good")] = (20_000_000, 900.0, 40.0)
            self.assertEqual(video._start_target("1.2.3.4", 1000.0), 20_000_000)
            self.assertEqual(video._start_target("5.6.7.8", 1000.0), video.START_TARGET)  # outro celular
            self.assertEqual(video._start_target("1.2.3.4", 1600.0), video.START_TARGET)  # mais de 10 min
            video._converged[("1.2.3.4", "good")] = (20_000_000, 900.0, 10.0)  # sessão curta: no máximo o início padrão
            self.assertEqual(video._start_target("1.2.3.4", 1000.0), video.START_TARGET)
            video._converged[("1.2.3.4", "bad")] = (2_000_000, 950.0, 60.0)  # internet ruim não vale para a boa
            self.assertEqual(video._start_target("1.2.3.4", 1000.0, "good"), video.START_TARGET)
            self.assertEqual(video._start_target("1.2.3.4", 1000.0, "bad"), 2_000_000)


class StartMessages(unittest.TestCase):
    @mock.patch("pcontrol.video.screen.monitor_count", return_value=2)
    def test_same_params_only_idr_and_change_restarts(self, _count):
        s = video.VideoSession(FakeWS(), [], lambda on: None, "teste")
        s._on_start({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000})
        self.assertTrue(s.restart)
        gen = s.gen
        s.restart = False  # transmissão começou
        s._on_start({"t": "start", "monitor": 0, "fps": 60, "bitrate": 20_000_000})
        self.assertFalse(s.restart)
        self.assertTrue(s.idr_wanted)
        s._on_start({"t": "start", "monitor": 1, "fps": 60, "bitrate": 20_000_000})
        self.assertTrue(s.restart)
        self.assertEqual(s.gen, gen + 1)

    def test_clamped_monitor_same_as_current_no_restart(self):
        s = video.VideoSession(FakeWS(), [], lambda on: None, "teste")
        with mock.patch("pcontrol.video.screen.monitor_count", return_value=1):
            s._on_start({"t": "start", "monitor": 3, "fps": 60, "bitrate": 20_000_000})
            self.assertEqual(s.monitor, 0)
            s.restart = False
            gen = s.gen
            s._on_start({"t": "start", "monitor": 5, "fps": 60, "bitrate": 20_000_000})
            self.assertEqual(s.gen, gen)  # mesmo monitor depois de ajustar: só IDR
            self.assertTrue(s.idr_wanted)

    def test_fps_cap_from_phone_refresh(self):
        s = video.VideoSession(FakeWS(), [], lambda on: None, "teste")
        with mock.patch("pcontrol.video.screen.monitor_count", return_value=1):
            s._on_start({"t": "start", "monitor": 0, "fps": 120, "bitrate": 50_000_000})
        self.assertEqual(s.fps, 120)
        self.assertEqual(s.rc.target, video.START_TARGET)  # "Automática": começa em ~10 Mbps
        s._on_text('{"t":"info","hz":60.0}')
        self.assertEqual(s.fps, 60)
        s._on_text('{"t":"info","hz":30}')
        self.assertEqual(s.fps, 60)  # nunca abaixo de 60 por causa da tela
        s._on_text('{"t":"info","hz":null}')
        self.assertEqual(s.fps, 120)  # desconhecida: vale o pedido

    def test_header(self):
        raw = video.HEADER.pack(1, video.FLAG_IDR | video.FLAG_REPEAT, 0, 7, 123456789)
        self.assertEqual(len(raw), 16)
        self.assertEqual(raw[:8], bytes([1, 3, 0, 0, 0, 0, 0, 7]))


if __name__ == "__main__":
    unittest.main()


class LoopNoise(unittest.TestCase):
    def test_connection_reset_noise_is_debug(self):
        from pcontrol import web
        seen = []
        handler = web._quiet_resets(None, lambda loop, ctx: seen.append(ctx))
        handler(None, {"message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)",
                       "exception": ConnectionResetError(10054, "reset")})
        self.assertEqual(seen, [])
        other = {"message": "outra coisa", "exception": ConnectionResetError()}
        handler(None, other)
        handler(None, {"message": "Exception in callback x._call_connection_lost", "exception": ValueError()})
        self.assertEqual(len(seen), 2)


class Watchdog(unittest.TestCase):
    def test_stalled_step_logs_stack(self):
        import time as _time
        dog = video._Watchdog()
        with mock.patch.object(video, "STALL_LOG", 0.2), self.assertLogs("pcontrol", "WARNING") as logs:
            dog.begin("real")
            _time.sleep(0.5)
            dog.end()
            dog.begin("real")
            dog.end()
            _time.sleep(0.1)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("test_stalled_step_logs_stack", logs.output[0])
