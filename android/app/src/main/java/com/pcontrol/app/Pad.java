package com.pcontrol.app;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * Controle físico (Bluetooth/USB) ligado no celular: o que está apertado, por onde mandar
 * (pelo /ws/video direto ou pela página, como antes) e a fila do envio direto.
 * Java puro (sem android.*), para testar no PC.
 *
 * Formato das entradas (o mesmo do /ws): {"btn":"a","down":true}, {"stick":"left","x":0.5,"y":-1},
 * {"trigger":"right","v":0.25}. No /ws/video vão em lote: {"t":"pad","m":[...]}; cada lote é um
 * update() do controle virtual no PC.
 */
final class Pad {

    static final int BTN = 0, STICK = 1, TRIGGER = 2, OFF = 3;
    static final int MAX_BATCH = 32;  // o PC aceita até 32 entradas por mensagem
    static final int MAX_PENDING = 1024;  // fila parada (escrita travada): o vigia derruba antes disso
    static final String OFF_MESSAGE = "{\"t\":\"pad-off\"}";
    /**
     * Enquanto algo está apertado, a thread pad manda isto a cada 500 ms de silêncio. Se o
     * socket do vídeo ficar meio aberto (Wi-Fi caiu), o PC solta o controle deste dono depois de
     * 1,5 s sem nada, em vez de segurar o botão até o socket morrer.
     */
    static final String KA_MESSAGE = "{\"t\":\"pad-ka\"}";
    static final long KA_MS = 500;

    private Pad() {
    }

    /** Uma mudança de um controle. Imutável. */
    static final class Entry {
        final int kind;
        final String name;   // botão, ou "left"/"right" do analógico/gatilho
        final boolean down;
        final double x, y;   // analógico: -1..1; gatilho: x = 0..1

        private Entry(int kind, String name, boolean down, double x, double y) {
            this.kind = kind;
            this.name = name;
            this.down = down;
            this.x = x;
            this.y = y;
        }

        static Entry button(String name, boolean down) {
            return new Entry(BTN, name, down, 0, 0);
        }

        static Entry stick(String side, double x, double y) {
            return new Entry(STICK, side, false, round(clamp(x, -1, 1)), round(clamp(y, -1, 1)));
        }

        static Entry trigger(String side, double v) {
            return new Entry(TRIGGER, side, false, round(clamp(v, 0, 1)), 0);
        }

        static final Entry OFF_ENTRY = new Entry(OFF, "", false, 0, 0);

        /** Mesmo controle (para juntar valores de analógico e para não repetir botão num lote). */
        String key() {
            return kind + name;
        }

        void write(StringBuilder sb) {
            switch (kind) {
                case BTN:
                    sb.append("{\"btn\":");
                    Json.quote(sb, name);
                    sb.append(",\"down\":").append(down ? "true" : "false").append('}');
                    break;
                case STICK:
                    sb.append("{\"stick\":");
                    Json.quote(sb, name);
                    sb.append(",\"x\":");
                    Json.number(sb, x);
                    sb.append(",\"y\":");
                    Json.number(sb, y);
                    sb.append('}');
                    break;
                case TRIGGER:
                    sb.append("{\"trigger\":");
                    Json.quote(sb, name);
                    sb.append(",\"v\":");
                    Json.number(sb, x);
                    sb.append('}');
                    break;
                default:
                    sb.append(OFF_MESSAGE);
            }
        }

        @Override
        public String toString() {
            StringBuilder sb = new StringBuilder(48);
            write(sb);
            return sb.toString();
        }
    }

    private static double clamp(double v, double lo, double hi) {
        if (Double.isNaN(v)) return 0;
        return Math.max(lo, Math.min(hi, v));
    }

    /** 3 casas bastam (o PC usa 16 bits) e deixam a mensagem curta. Nunca devolve -0. */
    private static double round(double v) {
        double r = Math.round(v * 1000) / 1000.0;
        return r == 0 ? 0 : r;
    }

    /** Lista JSON das entradas (o caminho antigo: window.pcontrolPad(...)). */
    static String array(List<Entry> entries) {
        StringBuilder sb = new StringBuilder(16 + entries.size() * 40);
        sb.append('[');
        boolean first = true;
        for (Entry e : entries) {
            if (e.kind == OFF) continue;
            if (!first) sb.append(',');
            first = false;
            e.write(sb);
        }
        return sb.append(']').toString();
    }

    /** Uma mensagem do /ws/video com um lote. */
    static String message(List<Entry> entries) {
        return "{\"t\":\"pad\",\"m\":" + array(entries) + "}";
    }

    // --- o que está apertado agora ------------------------------------------------

    static final class State {
        final Set<String> buttons = new LinkedHashSet<>();
        double lx, ly, rx, ry, lt, rt;

        void apply(List<Entry> entries) {
            for (Entry e : entries) {
                switch (e.kind) {
                    case BTN:
                        if (e.down) buttons.add(e.name);
                        else buttons.remove(e.name);
                        break;
                    case STICK:
                        if ("left".equals(e.name)) {
                            lx = e.x;
                            ly = e.y;
                        } else {
                            rx = e.x;
                            ry = e.y;
                        }
                        break;
                    case TRIGGER:
                        if ("left".equals(e.name)) lt = e.x;
                        else rt = e.x;
                        break;
                    default:
                        break;
                }
            }
        }

        /** Entradas que soltam tudo o que está apertado. */
        List<Entry> neutral() {
            List<Entry> out = new ArrayList<>();
            for (String b : buttons) out.add(Entry.button(b, false));
            if (lx != 0 || ly != 0) out.add(Entry.stick("left", 0, 0));
            if (rx != 0 || ry != 0) out.add(Entry.stick("right", 0, 0));
            if (lt != 0) out.add(Entry.trigger("left", 0));
            if (rt != 0) out.add(Entry.trigger("right", 0));
            return out;
        }

        /** Entradas que recriam o estado atual num controle zerado. */
        List<Entry> snapshot() {
            List<Entry> out = new ArrayList<>();
            for (String b : buttons) out.add(Entry.button(b, true));
            if (lx != 0 || ly != 0) out.add(Entry.stick("left", lx, ly));
            if (rx != 0 || ry != 0) out.add(Entry.stick("right", rx, ry));
            if (lt != 0) out.add(Entry.trigger("left", lt));
            if (rt != 0) out.add(Entry.trigger("right", rt));
            return out;
        }

        boolean isNeutral() {
            return buttons.isEmpty() && lx == 0 && ly == 0 && rx == 0 && ry == 0 && lt == 0 && rt == 0;
        }

        void clear() {
            buttons.clear();
            lx = ly = rx = ry = lt = rt = 0;
        }
    }

    // --- por onde mandar (só na principal) ----------------------------------------

    interface Out {
        /** Pela página (window.pcontrolPad), o caminho de antes. */
        void web(List<Entry> entries);

        /** Direto pelo /ws/video (fila do VideoStream). */
        void video(List<Entry> entries);

        /** Solta o controle no PC pelo /ws/video. */
        void videoOff();

        /** Há (ou não há mais) algo apertado pelo /ws/video: liga/desliga o pad-ka. */
        void videoHeld(boolean held);
    }

    /**
     * Escolhe o caminho a cada evento. videoEpoch: 0 = sem vídeo pronto (vai pela página); senão
     * um número diferente a cada conexão do vídeo. Ao trocar de caminho (ou de conexão: o PC
     * soltou tudo quando a velha caiu), solta o que estava apertado no caminho velho e recria o
     * estado no novo: nenhum botão fica preso de um lado nem some do outro.
     */
    static final class Router {
        final State state = new State();
        private final Out out;
        private int epoch;
        private boolean videoUsed;  // mandou algo nesta conexão do vídeo
        private boolean held;       // último videoHeld avisado

        Router(Out out) {
            this.out = out;
        }

        int epoch() {
            return epoch;
        }

        void input(List<Entry> entries, int videoEpoch) {
            if (entries.isEmpty()) return;
            if (videoEpoch != epoch) {
                List<Entry> old = state.neutral();
                state.apply(entries);
                switchTo(videoEpoch, old);
            } else {
                state.apply(entries);
                deliver(entries);
            }
            updateHeld();
        }

        /** O vídeo conectou ou caiu sem evento novo do controle: leva o estado para o caminho certo. */
        void sync(int videoEpoch) {
            if (videoEpoch == epoch) return;
            switchTo(videoEpoch, state.neutral());
            updateHeld();
        }

        /**
         * Controle desligado, app em pausa, tela do PC fechada: solta tudo. Chamar ANTES de
         * mudar o estado da tela (a página ainda aceita a entrada).
         */
        void reset() {
            List<Entry> n = state.neutral();
            state.clear();
            if (epoch == 0) {
                if (!n.isEmpty()) out.web(n);
            } else if (videoUsed) {
                out.videoOff();
                videoUsed = false;
            }
            updateHeld();
        }

        private void switchTo(int videoEpoch, List<Entry> oldNeutral) {
            if (epoch == 0) {
                if (!oldNeutral.isEmpty()) out.web(oldNeutral);
            } else if (videoUsed && videoEpoch == 0) {
                // Saindo do vídeo (ex.: o Wi-Fi caiu): solta lá também, sem esperar. O socket pode
                // estar meio aberto; se não der, o PC solta sozinho sem o pad-ka.
                out.videoOff();
            }
            epoch = videoEpoch;
            videoUsed = false;
            deliver(state.snapshot());
        }

        private void updateHeld() {
            boolean h = epoch != 0 && !state.isNeutral();
            if (h == held) return;
            held = h;
            out.videoHeld(h);
        }

        private void deliver(List<Entry> entries) {
            if (entries.isEmpty()) return;
            if (epoch == 0) {
                out.web(entries);
            } else {
                videoUsed = true;
                out.video(entries);
            }
        }
    }

    // --- fila do envio direto (qualquer thread) -----------------------------------

    /**
     * Botões e pad-off entram na ordem e nunca somem; analógico e gatilho guardam só o último
     * valor (se a rede atrasar, o PC recebe a posição atual, não o caminho todo).
     */
    static final class Queue {
        private final ArrayList<Entry> pending = new ArrayList<>();
        private boolean closed;

        synchronized void add(List<Entry> entries) {
            for (Entry e : entries) addLocked(e);
            notifyAll();
        }

        synchronized void addOff() {
            pending.add(Entry.OFF_ENTRY);
            notifyAll();
        }

        private void addLocked(Entry e) {
            if (e.kind == STICK || e.kind == TRIGGER) {
                // Troca o valor pendente do mesmo controle só se ele vem DEPOIS do último botão e do
                // último pad-off: o analógico nunca passa na frente de um botão que veio antes dele.
                String key = e.key();
                for (int i = pending.size() - 1; i >= 0; i--) {
                    Entry p = pending.get(i);
                    if (p.kind == OFF || p.kind == BTN) break;
                    if (p.key().equals(key)) {
                        pending.set(i, e);
                        return;
                    }
                }
            }
            if (pending.size() >= MAX_PENDING) collapseLocked();
            pending.add(e);
        }

        /**
         * Fila grande demais (escrita parada): resume sem perder o que importa. Fica o último
         * pad-off, cada soltar de botão (nunca some), o último valor de cada analógico/gatilho e,
         * por último, os botões que terminam apertados.
         */
        private void collapseLocked() {
            int start = 0;
            boolean off = false;
            for (int i = pending.size() - 1; i >= 0; i--) {
                if (pending.get(i).kind == OFF) {
                    start = i + 1;
                    off = true;
                    break;
                }
            }
            java.util.LinkedHashMap<String, Entry> released = new java.util.LinkedHashMap<>();
            java.util.LinkedHashMap<String, Entry> axes = new java.util.LinkedHashMap<>();
            java.util.LinkedHashMap<String, Boolean> finalDown = new java.util.LinkedHashMap<>();
            for (int i = start; i < pending.size(); i++) {
                Entry e = pending.get(i);
                if (e.kind == BTN) {
                    if (!e.down) released.putIfAbsent(e.name, e);
                    finalDown.remove(e.name);
                    finalDown.put(e.name, e.down);
                } else {
                    axes.remove(e.key());
                    axes.put(e.key(), e);
                }
            }
            pending.clear();
            if (off) pending.add(Entry.OFF_ENTRY);
            pending.addAll(released.values());
            pending.addAll(axes.values());
            for (java.util.Map.Entry<String, Boolean> b : finalDown.entrySet()) {
                if (b.getValue()) pending.add(Entry.button(b.getKey(), true));
            }
        }

        synchronized void clear() {
            pending.clear();
        }

        synchronized void close() {
            closed = true;
            pending.clear();
            notifyAll();
        }

        synchronized int size() {
            return pending.size();
        }

        /**
         * Espera algo pendente e devolve as mensagens prontas, na ordem. Um botão repetido abre
         * outra mensagem (apertar e soltar no mesmo update() o jogo nunca veria). null = fechada.
         */
        synchronized List<String> take() throws InterruptedException {
            return take(0);
        }

        /** Como take(), mas com prazo (ms; 0 = sem prazo): no prazo devolve lista vazia. */
        synchronized List<String> take(long timeoutMs) throws InterruptedException {
            long end = System.nanoTime() + timeoutMs * 1_000_000L;
            while (pending.isEmpty() && !closed) {
                if (timeoutMs <= 0) {
                    wait();
                } else {
                    long left = (end - System.nanoTime()) / 1_000_000L;
                    if (left <= 0) return Collections.emptyList();
                    wait(left);
                }
            }
            if (closed) return null;
            List<String> out = drainLocked();
            pending.clear();
            return out;
        }

        /** Acorda um take() com prazo (o prazo mudou). */
        synchronized void wake() {
            notifyAll();
        }

        /** Sem esperar (teste). */
        synchronized List<String> poll() {
            List<String> out = drainLocked();
            pending.clear();
            return out;
        }

        private List<String> drainLocked() {
            if (pending.isEmpty()) return Collections.emptyList();
            List<String> out = new ArrayList<>(2);
            List<Entry> batch = new ArrayList<>();
            Set<String> keys = new HashSet<>();
            for (Entry e : pending) {
                if (e.kind == OFF) {
                    if (!batch.isEmpty()) out.add(message(batch));
                    batch.clear();
                    keys.clear();
                    out.add(OFF_MESSAGE);
                    continue;
                }
                if (batch.size() >= MAX_BATCH || !keys.add(e.key())) {
                    out.add(message(batch));
                    batch.clear();
                    keys.clear();
                    keys.add(e.key());
                }
                batch.add(e);
            }
            if (!batch.isEmpty()) out.add(message(batch));
            return out;
        }
    }
}
