package com.pcontrol.app;

import java.util.ArrayDeque;
import java.util.Arrays;

/**
 * Buffer de jitter do áudio: pacotes Opus de 10 ms chegam do PC pela rede (com rajadas e
 * buracos) e saem para o alto-falante no ritmo do celular. Java puro, com o relógio passado de
 * fora (testes simulam o tempo).
 *
 * - Alvo: 20 ms com rede boa; vai de 20 a 80 ms pelo p95 do jitter de chegada dos últimos 2 s.
 *   Sobe na hora; com o p95 abaixo de alvo - 10 por 1 s, desce 10 ms por segundo. Os primeiros
 *   0,5 s de cada fala não contam (o começo costuma chegar em rajada e não é jitter da rede).
 * - Ao terminar de juntar, sobra no máximo alvo + 10 ms (o excesso de uma rajada sai na hora; os
 *   10 ms a mais são o pacote que toca agora, senão a próxima rajada chega um tique atrasada).
 * - Fila acima de alvo + 10 ms o tempo TODO por 1 s (o mínimo da janela; relógios diferentes ou
 *   rajada): descarta um pacote de 10 ms, no máximo um a cada 100 ms, até voltar.
 * - Faltou pacote: silêncio, sem esticar o som, e junta o alvo de novo antes de voltar a tocar.
 * - Mais de 150 ms sem chegar nada (o PC parou de mandar no silêncio): o próximo som é uma
 *   fala nova e só começa a tocar depois de juntar o alvo.
 */
final class AudioJitter {

    static final int FRAME_MS = 10;
    static final int MIN_TARGET_MS = 20, MAX_TARGET_MS = 80, DROP_ABOVE_MS = 10;
    static final long MS = 1_000_000L;
    static final long DROP_EVERY_NS = 100 * MS, GAP_NS = 150 * MS, WINDOW_NS = 2000 * MS;
    static final long LOWER_EVERY_NS = 1000 * MS;   // desce 10 ms por segundo com jitter baixo
    static final long DEPTH_WINDOW_NS = 1000 * MS;  // mínimo da fila em 1 s decide o descarte
    static final long SPURT_IGNORE_NS = 500 * MS;   // começo da fala: não mede jitter
    static final int MAX_PACKETS = 50;  // 500 ms: além disso (app parado), o mais velho sai
    private static final int RING = 256;  // 2 s a 100 pacotes/s cabem

    /** Um pacote recebido (bytes próprios: o buffer do socket é reaproveitado). */
    static final class Packet {
        final byte[] data;
        final long frameIndex;
        final long captureUs;
        final long arrivalNanos;

        Packet(byte[] data, long frameIndex, long captureUs, long arrivalNanos) {
            this.data = data;
            this.frameIndex = frameIndex;
            this.captureUs = captureUs;
            this.arrivalNanos = arrivalNanos;
        }
    }

    private final ArrayDeque<Packet> queue = new ArrayDeque<>();
    // Janela do jitter: chegada e "trânsito" (chegada - índice x 10 ms) dos últimos 2 s.
    private final long[] winAt = new long[RING];
    private final long[] winTransit = new long[RING];
    private final long[] scratch = new long[RING];
    private int winStart, winSize;
    private boolean any;
    private long lastArrival;
    private boolean priming = true;
    private int target = MIN_TARGET_MS;
    private long lowSince = -1;  // desde quando o p95 pede menos que o alvo (-1 = não pede)
    private long spurtStart;     // chegada do primeiro pacote da fala atual
    private long lastDrop = Long.MIN_VALUE / 2;
    // Mínimo da fila (ms, no momento de tocar) no último 1 s: fila monotônica (hora, fila).
    private final long[] minAt = new long[RING];
    private final int[] minDepth = new int[RING];
    private int minStart, minSize;
    private long depthSince = -1;  // desde quando a janela da fila é contínua (-1 = vazia)

    // Contadores (sob a trava).
    private long received, played, underruns, drops, talkspurts, silences;

    synchronized void push(Packet p) {
        long now = p.arrivalNanos;
        if (!any || now - lastArrival > GAP_NS) {
            // Fala nova: junta o alvo antes de tocar. O índice pode ter pulado: zera a janela.
            if (any) talkspurts++;
            priming = true;
            winStart = winSize = 0;
            spurtStart = now;
        }
        any = true;
        lastArrival = now;
        received++;
        if (now - spurtStart >= SPURT_IGNORE_NS) {
            addWindow(now, now - p.frameIndex * FRAME_MS * MS);
            updateTarget(now);
        }
        queue.addLast(p);
        if (queue.size() > MAX_PACKETS) {
            queue.pollFirst();
            drops++;
        }
    }

    /**
     * Próximo pacote para tocar agora, ou null = tocar 10 ms de silêncio. Chamado pela thread do
     * áudio a cada 10 ms de saída.
     */
    synchronized Packet pop(long now) {
        if (priming) {
            if (queue.isEmpty() || queue.size() * FRAME_MS < target) {
                silences++;
                return null;
            }
            priming = false;
            // Juntou: o que passou do alvo (rajada) só somaria atraso. Sai o mais velho.
            while (queue.size() * FRAME_MS > target + DROP_ABOVE_MS) {
                queue.pollFirst();
                drops++;
            }
            clearDepth();
        }
        if (queue.isEmpty()) {
            // Um pacote era esperado (chegou algo há pouco)? Então foi falta: junta o alvo de
            // novo (senão o alvo maior nunca vira fila). Senão é o silêncio do PC.
            if (any && now - lastArrival < GAP_NS) {
                underruns++;
                priming = true;
            } else {
                silences++;
            }
            clearDepth();
            return null;
        }
        int depth = queue.size() * FRAME_MS;
        addDepth(now, depth);
        if (depthSince >= 0 && now - depthSince >= DEPTH_WINDOW_NS && minDepth[minStart] > target + DROP_ABOVE_MS
                && now - lastDrop >= DROP_EVERY_NS && queue.size() > 1) {
            // A fila ficou acima do alvo o segundo inteiro: é atraso parado, não colchão.
            queue.pollFirst();
            drops++;
            lastDrop = now;
            addDepth(now, depth - FRAME_MS);
        }
        played++;
        return queue.pollFirst();
    }

    /** Recomeço (app voltou, foco de áudio de volta, configuração nova): esvazia e junta de novo. */
    synchronized void reset() {
        queue.clear();
        priming = true;
        any = false;
        winStart = winSize = 0;
        lowSince = -1;
        clearDepth();
    }

    synchronized int depthMs() {
        return queue.size() * FRAME_MS;
    }

    synchronized int targetMs() {
        return target;
    }

    synchronized boolean priming() {
        return priming;
    }

    /** {recebidos, tocados, faltas, descartes, falas novas, silêncios} */
    synchronized long[] counters() {
        return new long[]{received, played, underruns, drops, talkspurts, silences};
    }

    // --- mínimo da fila no último 1 s --------------------------------------------------------

    private void clearDepth() {
        minStart = minSize = 0;
        depthSince = -1;
    }

    private void addDepth(long at, int depth) {
        if (depthSince < 0) depthSince = at;
        while (minSize > 0 && at - minAt[minStart] > DEPTH_WINDOW_NS) {
            minStart = (minStart + 1) & (RING - 1);
            minSize--;
        }
        // Monotônica: quem é maior que o novo nunca mais será o mínimo.
        while (minSize > 0 && minDepth[(minStart + minSize - 1) & (RING - 1)] >= depth) minSize--;
        if (minSize == RING) {
            minStart = (minStart + 1) & (RING - 1);
            minSize--;
        }
        int i = (minStart + minSize) & (RING - 1);
        minAt[i] = at;
        minDepth[i] = depth;
        minSize++;
    }

    // --- jitter ------------------------------------------------------------------------

    private void addWindow(long at, long transit) {
        while (winSize > 0 && at - winAt[winStart] > WINDOW_NS) {
            winStart = (winStart + 1) & (RING - 1);
            winSize--;
        }
        if (winSize == RING) {
            winStart = (winStart + 1) & (RING - 1);
            winSize--;
        }
        int i = (winStart + winSize) & (RING - 1);
        winAt[i] = at;
        winTransit[i] = transit;
        winSize++;
    }

    /** p95 do atraso de chegada (trânsito - menor trânsito da janela), em ns. */
    long jitterP95Nanos() {
        if (winSize < 2) return 0;
        long min = Long.MAX_VALUE;
        for (int k = 0; k < winSize; k++) min = Math.min(min, winTransit[(winStart + k) & (RING - 1)]);
        for (int k = 0; k < winSize; k++) scratch[k] = winTransit[(winStart + k) & (RING - 1)] - min;
        Arrays.sort(scratch, 0, winSize);
        return scratch[Math.min(winSize - 1, (int) Math.ceil(winSize * 0.95) - 1)];
    }

    private void updateTarget(long now) {
        long p95ms = (jitterP95Nanos() + MS - 1) / MS;
        // Múltiplo de 10 ms (é o tamanho do pacote): com jitter de 23 ms, o alvo é 30 ms.
        int want = (int) Math.min(MAX_TARGET_MS, Math.max(MIN_TARGET_MS, ((p95ms + FRAME_MS - 1) / FRAME_MS) * FRAME_MS));
        if (want > target) {
            target = want;
            lowSince = -1;
        } else if (want < target) {
            // p95 abaixo de alvo - 10 (múltiplos de 10) por 1 s: desce 10 ms; e de novo a cada 1 s.
            if (lowSince < 0) {
                lowSince = now;
            } else if (now - lowSince >= LOWER_EVERY_NS) {
                target -= FRAME_MS;
                lowSince = now;
            }
        } else {
            lowSince = -1;
        }
    }
}
