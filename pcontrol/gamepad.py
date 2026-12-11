"""Controle virtual de Xbox 360 (precisa do driver ViGEmBus), compartilhado.

Um controle só para o PC inteiro: a tela de controle do celular (/ws) e o controle físico ligado
no celular (/ws/video) mexem no MESMO controle, então o jogo vê um jogador. Cada conexão é um
"dono": o gerenciador lembra o que cada um está segurando (botões, alavancas fora do centro,
gatilhos) e, quando um dono sai, solta só o que era dele. O controle some 15 s depois que o último
dono saiu (jogos não gostam de controle sendo desplugado e plugado de novo a cada reconexão).

Todas as chamadas ao vgamepad acontecem numa thread só dela ("gamepad"), em ordem: o asyncio
junta o estado de todos os donos e manda para lá (nada se perde nem troca de ordem). Um update()
leva ~0,1 ms, mas às vezes vários ms; fora do asyncio, isso não atrasa o vídeo.
A vibração pedida pelo jogo chega numa thread do ViGEm e é passada ao asyncio.
"""

import asyncio
import collections
import concurrent.futures
import logging
import math
import time

log = logging.getLogger("pcontrol")

BUTTONS = {
    "a": "XUSB_GAMEPAD_A", "b": "XUSB_GAMEPAD_B", "x": "XUSB_GAMEPAD_X", "y": "XUSB_GAMEPAD_Y",
    "lb": "XUSB_GAMEPAD_LEFT_SHOULDER", "rb": "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "l3": "XUSB_GAMEPAD_LEFT_THUMB", "r3": "XUSB_GAMEPAD_RIGHT_THUMB",
    "start": "XUSB_GAMEPAD_START", "back": "XUSB_GAMEPAD_BACK", "guide": "XUSB_GAMEPAD_GUIDE",
    "up": "XUSB_GAMEPAD_DPAD_UP", "down": "XUSB_GAMEPAD_DPAD_DOWN",
    "left": "XUSB_GAMEPAD_DPAD_LEFT", "right": "XUSB_GAMEPAD_DPAD_RIGHT",
}
SIDES = ("left", "right")
MAX_BATCH = 32
IDLE_DESTROY = 15.0  # segundos sem nenhum dono até desplugar o controle
RETRY_CREATE = 5.0  # driver faltando: tenta criar de novo no máximo a cada 5 s
NO_DRIVER = "O driver ViGEmBus não está instalado no PC."
CREATE_TIMEOUT = 3.0


# --- validação -----------------------------------------------------------------

def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    return max(low, min(high, value))


def parse_entry(entry):
    """Uma entrada {btn,down} | {stick,x,y} | {trigger,v} normalizada numa tupla, ou None (ignorar).

    ("btn", nome, apertado) | ("stick", lado, x, y) com y para cima | ("trigger", lado, v)."""
    if not isinstance(entry, dict):
        return None
    if "btn" in entry:
        name = entry["btn"]
        down = entry.get("down", False)
        if not isinstance(name, str) or name.lower() not in BUTTONS:
            return None
        if not isinstance(down, bool):
            if not isinstance(down, int) or down not in (0, 1):
                return None
        return ("btn", name.lower(), bool(down))
    if "stick" in entry:
        side = entry["stick"]
        x, y = _number(entry.get("x"), -1.0, 1.0), _number(entry.get("y"), -1.0, 1.0)
        if side not in SIDES or x is None or y is None:
            return None
        return ("stick", side, x, -y)  # na tela, y cresce para baixo; no controle, para cima
    if "trigger" in entry:
        side = entry["trigger"]
        v = _number(entry.get("v"), 0.0, 1.0)
        if side not in SIDES or v is None:
            return None
        return ("trigger", side, v)
    return None


def parse_message(msg: dict) -> list | None:
    """Entradas válidas de uma mensagem "pad": o lote {"m":[...]} ou a forma antiga de uma entrada só.
    None = mensagem inválida (lote que não é lista ou com mais de 32)."""
    if "m" in msg:
        batch = msg["m"]
        if not isinstance(batch, list) or len(batch) > MAX_BATCH:
            return None
        return [e for e in map(parse_entry, batch) if e is not None]
    entry = parse_entry(msg)
    return [entry] if entry else []


# --- estado de cada dono -----------------------------------------------------------

class _Owner:
    __slots__ = ("send", "buttons", "sticks", "triggers")

    def __init__(self, send):
        self.send = send  # send(dict): manda a vibração para a conexão deste dono
        self.buttons: set[str] = set()
        self.sticks: dict[str, tuple] = {}  # lado -> (x, y, ordem) só se fora do centro
        self.triggers: dict[str, tuple] = {}  # lado -> (v, ordem) só se > 0


def _vgamepad_factory():
    import vgamepad  # o import já conecta no ViGEmBus: sem driver, falha aqui
    return vgamepad, vgamepad.VX360Gamepad()


class Manager:
    def __init__(self, factory=_vgamepad_factory, clock=time.monotonic, idle=IDLE_DESTROY, executor=None):
        self._factory = factory
        self._clock = clock
        self._idle = idle
        # A thread de todas as chamadas ao vgamepad (criada no primeiro uso).
        self._executor = executor
        self.write_ms: collections.deque = collections.deque(maxlen=2000)  # duração de cada envio
        self._vg = None
        self.pad = None
        self.owners: dict[object, _Owner] = {}
        self._order = 0
        self.last_owner = None  # quem mandou a entrada mais recente: recebe a vibração
        self.rumble = (0.0, 0.0)
        self.idle_since: float | None = None
        self._failed_at = -math.inf
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer = None
        self._creating: asyncio.Future | None = None
        self.updates = 0  # chamadas a update() (os testes conferem: uma por lote)

    # --- donos ---

    def acquire(self, owner, send) -> bool:
        """Registra o dono (cria o controle se preciso, ESPERANDO). False se o driver não está
        disponível. No asyncio use acquire_async: criar o controle pode levar centenas de ms."""
        if owner in self.owners:
            return True
        if self.pad is None and not self._create():
            return False
        self._add(owner, send)
        return True

    async def acquire_async(self, owner, send) -> bool:
        """Como acquire, mas sem travar o asyncio enquanto o controle é criado na thread dele."""
        if owner in self.owners:
            return True
        if self.pad is None:
            if self._creating is None:
                self._creating = asyncio.ensure_future(self._create_async())
            creating = self._creating
            try:
                ok = await asyncio.shield(creating)
            finally:
                if self._creating is creating and creating.done():
                    self._creating = None
            if not ok or self.pad is None:
                return False
        self._add(owner, send)
        return True

    def _add(self, owner, send):
        if owner not in self.owners:
            self.owners[owner] = _Owner(send)
        self.idle_since = None
        self._cancel_timer()

    def active(self, owner) -> bool:
        """O dono está segurando algo (botão, alavanca fora do centro, gatilho)?"""
        state = self.owners.get(owner)
        return bool(state and (state.buttons or state.sticks or state.triggers))

    def neutralize(self, owner) -> bool:
        """Solta tudo o que o dono segura, mas ele continua dono. True se havia algo apertado."""
        state = self.owners.get(owner)
        if state is None or not (state.buttons or state.sticks or state.triggers):
            return False
        state.buttons.clear()
        state.sticks.clear()
        state.triggers.clear()
        if self.pad is not None:
            self._push()
        return True

    def release(self, owner):
        """Solta só o que esse dono segurava. O controle continua plugado por mais 15 s."""
        state = self.owners.pop(owner, None)
        if state is None:
            return
        if self.last_owner is owner:
            self.last_owner = None
        if state.buttons or state.sticks or state.triggers:
            self._push()
        if not self.owners:
            self.idle_since = self._clock()
            self._schedule_expire()

    def holds(self, owner) -> bool:
        return owner in self.owners

    def apply(self, owner, entries: list) -> bool:
        """Aplica um lote inteiro e chama update() uma vez só, a não ser que o mesmo botão apareça de
        novo no lote (apertou e soltou): aí manda o que havia antes, senão o jogo nunca veria o toque."""
        state = self.owners.get(owner)
        if state is None or self.pad is None or not entries:
            return False
        touched: set = set()
        for entry in entries:
            self._order += 1
            kind = entry[0]
            if kind == "btn":
                _, name, down = entry
                if name in touched:
                    self._push()
                    touched.clear()
                touched.add(name)
                (state.buttons.add if down else state.buttons.discard)(name)
            elif kind == "stick":
                _, side, x, y = entry
                if x or y:
                    state.sticks[side] = (x, y, self._order)
                else:
                    state.sticks.pop(side, None)
            else:
                _, side, v = entry
                if v:
                    state.triggers[side] = (v, self._order)
                else:
                    state.triggers.pop(side, None)
        self.last_owner = owner
        self._push()
        return True

    # --- controle (as chamadas ao vgamepad rodam na thread "gamepad") ---

    def _run(self, fn, *args):
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="gamepad")
        return self._executor.submit(fn, *args)

    def warm(self):
        """Carrega o vgamepad na thread dele já na partida (o primeiro import leva ~130 ms)."""
        if self._factory is _vgamepad_factory:
            self._run(_warm_import)

    def _create(self) -> bool:
        now = self._clock()
        if now - self._failed_at < RETRY_CREATE:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._loop = loop
        future = self._run(self._plug)
        try:
            self._vg, self.pad = future.result(CREATE_TIMEOUT)
        except Exception as exc:
            self._fail(now, exc, future)
            return False
        self.rumble = (0.0, 0.0)
        log.info("controle virtual de Xbox 360 plugado")
        return True

    async def _create_async(self) -> bool:
        now = self._clock()
        if now - self._failed_at < RETRY_CREATE:
            return False
        self._loop = asyncio.get_running_loop()
        future = self._run(self._plug)
        try:
            vg, pad = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), CREATE_TIMEOUT)
        except Exception as exc:
            self._fail(now, exc, future)
            return False
        if self.pad is None:
            self._vg, self.pad = vg, pad
            self.rumble = (0.0, 0.0)
            log.info("controle virtual de Xbox 360 plugado")
        elif self.pad is not pad:
            self._run(_unplug, [pad])  # já havia um (criado por outro caminho): esse sobra
        return True

    def _fail(self, now, exc, future):
        self._failed_at = now
        self._vg = self.pad = None
        log.info("controle virtual indisponível: %r", exc)
        # Demorou mas pode terminar depois: um controle criado tarde não pode ficar plugado sem dono.
        future.add_done_callback(self._orphan)

    def _orphan(self, future):
        if future.cancelled() or future.exception() is not None:
            return
        _vg, pad = future.result()
        if pad is not self.pad:
            log.info("controle virtual criado tarde demais: desplugando")
            try:
                self._run(_unplug, [pad])
            except RuntimeError:
                pass  # servidor fechando

    def _plug(self):
        vg, pad = self._factory()
        try:
            pad.register_notification(callback_function=self._notification)
        except Exception as exc:
            log.info("controle virtual sem vibração: %r", exc)
        return vg, pad

    def _push(self):
        """Junta o estado de todos os donos e manda para o controle (um update por lote)."""
        held = frozenset().union(*(o.buttons for o in self.owners.values())) if self.owners else frozenset()
        axes = []
        for side in SIDES:
            # Duas fontes na mesma alavanca: vale a mais recente que ainda está fora do centro.
            stick = max((o.sticks[side] for o in self.owners.values() if side in o.sticks),
                        key=lambda s: s[2], default=(0.0, 0.0, 0))
            trigger = max((o.triggers[side] for o in self.owners.values() if side in o.triggers),
                          key=lambda t: t[1], default=(0.0, 0))
            axes.append((stick[0], stick[1], trigger[0]))
        self.updates += 1
        self._run(self._write, self.pad, self._vg, held, axes)

    def _write(self, pad, vg, held, axes):
        started = time.perf_counter()
        try:
            xb = vg.XUSB_BUTTON
            for name, attr in BUTTONS.items():
                if name in held:
                    pad.press_button(button=getattr(xb, attr))
                else:
                    pad.release_button(button=getattr(xb, attr))
            (lx, ly, lt), (rx, ry, rt) = axes
            pad.left_joystick_float(x_value_float=lx, y_value_float=ly)
            pad.right_joystick_float(x_value_float=rx, y_value_float=ry)
            pad.left_trigger_float(value_float=lt)
            pad.right_trigger_float(value_float=rt)
            pad.update()
        except Exception:
            log.info("controle virtual: falha ao atualizar", exc_info=True)
        self.write_ms.append((time.perf_counter() - started) * 1000)

    def flush(self, timeout=2.0):
        """Espera os envios na fila (testes e fechamento)."""
        if self._executor is not None:
            self._run(lambda: None).result(timeout)

    def _schedule_expire(self):
        self._cancel_timer()
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._timer = self._loop.call_later(self._idle + 0.05, self.expire)
            except RuntimeError:
                self._timer = None

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def expire(self):
        """Desconecta o controle se ninguém o usa há 15 s."""
        self._timer = None
        if self.pad is not None and not self.owners and self.idle_since is not None \
                and self._clock() - self.idle_since >= self._idle:
            self.close()
        elif self.pad is not None and not self.owners:
            self._schedule_expire()

    def close(self, wait: bool = False):
        """Desconecta o controle (servidor fechando ou 15 s sem uso)."""
        self._cancel_timer()
        pad, self.pad = self.pad, None
        self.owners.clear()
        self.last_owner = None
        self.idle_since = None
        if pad is None:
            return
        holder = [pad]
        del pad
        done = self._run(_unplug, holder)
        log.info("controle virtual desplugado")
        if wait:
            try:
                done.result(2.0)
            except Exception:
                pass

    # --- vibração ---

    def _notification(self, client, target, large_motor, small_motor, led_number, user_data):
        # Thread do ViGEm: só passa para o asyncio.
        loop = self._loop
        if loop is None:
            self._on_rumble(large_motor, small_motor)
            return
        try:
            loop.call_soon_threadsafe(self._on_rumble, large_motor, small_motor)
        except RuntimeError:
            pass  # servidor fechando

    def _on_rumble(self, large, small):
        value = (round(int(large) / 255, 2), round(int(small) / 255, 2))
        if value == self.rumble:
            return
        self.rumble = value
        state = self.owners.get(self.last_owner)
        if state is None or state.send is None:
            return
        try:
            result = state.send({"t": "rumble", "l": value[0], "r": value[1]})
            if asyncio.iscoroutine(result):
                task = asyncio.ensure_future(result)
                _pending.add(task)
                task.add_done_callback(_pending.discard)
        except Exception:
            log.debug("vibração não enviada", exc_info=True)


def _warm_import():
    try:
        import vgamepad  # noqa: F401
    except Exception as exc:
        log.debug("vgamepad indisponível: %r", exc)


def _unplug(holder: list):
    pad = holder.pop()
    try:
        pad.reset()
        pad.update()
    except Exception:
        pass
    del pad  # o vgamepad tira o controle do ViGEmBus ao ser apagado (aqui, na thread dele)


_pending: set = set()
manager = Manager()
