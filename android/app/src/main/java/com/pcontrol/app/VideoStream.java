package com.pcontrol.app;

import java.io.IOException;
import java.util.Arrays;
import java.util.List;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Vídeo rápido, lado do celular: fala o protocolo do /ws/video (versão 1), entrega o H.264 ao
 * decodificador, manda os acks e reconecta sozinho. Java puro (sem android.*): nos testes do PC
 * roda com um decodificador falso; no celular, o VideoDecoder (MediaCodec) faz o resto.
 *
 * Threads e estados:
 * - principal (a de UI no Android): start, config, stop, pause, resume e surfaceReady. Nunca
 *   espera rede. Cada início cria uma execução (Run) com um número novo (token). O fim (stop,
 *   pause, troca de PC) cancela a execução, desliga o decodificador na hora (deactivate, que é
 *   síncrono) e fecha o socket pela tx.
 * - rx (uma por execução): conecta (4 s de prazo), lê as mensagens (15 s sem nada = conexão morta;
 *   o PC manda PING a cada 8 s), responde PING, alimenta o decodificador e manda acks dos quadros
 *   descartados. Se a conexão cair, espera 0,5 s, 1 s, 2 s, 4 s, 5 s... e tenta de novo enquanto
 *   a execução não for cancelada. A cada conexão nova o decodificador recomeça do zero.
 * - saída (do decodificador): a cada lote de quadros prontos chama onOutput, que manda UM ack
 *   cumulativo com o seq mais novo e o tempo p (chegada do último byte até sair do decodificador).
 * - tx (uma só, fixa): manda o que nasce na principal (start, cfg, idr), fecha o socket com calma
 *   e roda o vigia que repete o pedido de IDR enquanto ele não chega.
 * - pad (uma só, nasce no primeiro uso): manda o controle físico direto ({"t":"pad","m":[...]})
 *   pela fila do Pad (botões na ordem; analógicos só o último valor). A principal só põe na fila.
 * - timer (uma só, fixa): NUNCA escreve no socket, só chama abort(). Derruba o socket 1 s depois
 *   de um stop que não fechou educadamente, e derruba qualquer escrita parada há mais de 3 s (o
 *   PC parou de ler, buffer cheio). Assim uma escrita travada (na tx, na rx ou na saída) nunca
 *   segura um stop nem uma reconexão: abort() faz a escrita falhar e a rx reconecta.
 * Conexão meio morta: a leitura tem prazo de 15 s; o PC manda PING a cada 8 s, então 15 s sem
 * nada já são quase dois PINGs perdidos. A escrita tem o vigia de 3 s acima.
 * A principal nunca escreve no socket e nunca espera uma trava que uma escrita possa segurar.
 *
 * Fluxo de uma conexão: conecta -> hello -> manda start -> started (tamanho, seq volta a 1) ->
 * IDR -> quadros. Antes do primeiro IDR, e depois de qualquer configuração nova, troca de
 * superfície ou erro, os quadros que não são IDR são descartados (com ack) e o IDR é pedido.
 *
 * Corridas: tudo o que vem de uma execução velha é ignorado. O decodificador recusa quadros de
 * token antigo (STALE), os avisos de saída conferem o token, e os avisos para a página só rodam
 * se a execução ainda for a atual quando chegam na principal. Os acks são enviados sob ackLock,
 * então saem em ordem crescente mesmo vindo de duas threads.
 */
final class VideoStream {

    /** Decodificador: MediaCodec no celular, um falso nos testes do PC. */
    interface Decoder {
        int FED = 0;         // o quadro entrou no decodificador
        int FED_NEW = 1;     // configurou um decodificador novo e o quadro entrou
        int NEED_IDR = 2;    // não há decodificador e o quadro não é IDR
        int NO_SURFACE = 3;  // não há superfície onde desenhar
        int DROPPED = 4;     // não coube a tempo (50 ms): descartado
        int ERROR = 5;       // o decodificador deu erro (já foi liberado)
        int FATAL = 6;       // nenhum decodificador aceitou este vídeo
        int STALE = 7;       // execução velha: ignorar

        void setOutput(Output output);

        /** Principal: passa a aceitar quadros deste token. */
        void activate(int token);

        /** Principal: libera o codec agora (síncrono) e recusa qualquer quadro até o próximo activate. */
        void deactivate();

        /** Qualquer thread: libera o codec se ainda for deste token (o próximo quadro precisa ser IDR). */
        void reset(int token);

        boolean hasSurface();

        /** rx: entrega uma unidade de acesso. Devolve um dos códigos acima. */
        int feed(int token, Frame frame);

        /** Nome do último decodificador configurado. */
        String name();

        /** Se o último decodificador configurado está no modo de baixa latência. */
        boolean lowLatency();

        /** Opções usadas na última configuração (só para diagnóstico). */
        String options();
    }

    /** Avisos da thread de saída do decodificador. */
    interface Output {
        void onOutput(int token, long ptsUs, long releasedNanos);

        void onError(int token);
    }

    /** O que vem do Android (ou do teste). */
    interface Platform {
        /** Roda na thread principal. */
        void post(Runnable task);

        /** Prioridade de vídeo para a thread atual. */
        void boostThread();

        void log(String msg);

        String cookie(String url);

        /** Taxa real da tela agora (Hz). Qualquer thread. */
        double refreshRate();

        String model();

        int sdk();

        /** Acrescenta ao info o que só a plataforma sabe (ex.: "wifi"). Qualquer thread; nunca lança. */
        void extraInfo(Map<String, Object> info);
    }

    /** Avisos para a tela; sempre chamados na thread principal. */
    interface Listener {
        void onActive(boolean active);

        void onState(String state);

        void onSize(int width, int height);

        void onStats(String json);

        void onFallback(String msg);

        /** O PC mandou vibrar o controle (0..1 cada motor; 0 e 0 = parar). */
        void onRumble(double left, double right);

        /** Aviso do PC sobre o controle (ex.: {"t":"pad","ok":false,"msg":...}), JSON válido. */
        void onPad(String json);

        /** O caminho do controle mudou (conexão do vídeo pronta ou caiu): veja padEpoch(). */
        void onPadPath();
    }

    /**
     * Som do PC (Opus) que chega pelo mesmo socket. Opcional: sem ele, o áudio é ignorado.
     * configure/packet vêm da rx; stop de qualquer thread e nunca espera.
     */
    interface AudioSink {
        /** {"t":"audio"} chegou: (re)cria o decodificador. token = execução atual. */
        void configure(int token, int rate, int channels, int frameSamples, int preSkip);

        /** Um pacote Opus (os bytes são do socket: copiar). arrivalNanos = primeiro byte. */
        void packet(int token, long frameIndex, long captureUs, byte[] data, int off, int len, long arrivalNanos);

        /** Para de tocar e solta tudo (vídeo parou, conexão caiu, app em pausa, áudio desligado). */
        void stop();
    }

    /** Uma unidade de acesso a caminho do decodificador (objeto reaproveitado pela rx). */
    static final class Frame {
        byte[] data;
        int off, len;
        long seq;
        boolean key;
        long rxNanos;
        long ptsUs;
        int width, height;
        byte[] sps, pps;  // com código de início; só em IDR
    }

    /** O que a página pediu: monitor, quadros por segundo e taxa máxima (já nos limites). */
    static final class Params {
        final int monitor, fps, bitrate;
        final boolean audio;  // o PC manda o som junto
        final String net;     // "good" ou "bad" (Internet boa/ruim)

        Params(int monitor, int fps, int bitrate) {
            this(monitor, fps, bitrate, true, "good");
        }

        Params(int monitor, int fps, int bitrate, boolean audio, String net) {
            this.monitor = Math.max(0, Math.min(monitor, 63));
            this.fps = Math.max(10, Math.min(fps, 240));
            this.bitrate = Math.max(1_000_000, Math.min(bitrate, 80_000_000));
            this.audio = audio;
            this.net = "bad".equals(net) ? "bad" : "good";
        }

        /** Campos comuns do start e do cfg (sem chaves, para emendar). */
        String fields() {
            return "\"fps\":" + fps + ",\"bitrate\":" + bitrate + ",\"audio\":" + audio + ",\"net\":\"" + net + "\"";
        }

        @Override
        public boolean equals(Object o) {
            if (!(o instanceof Params)) return false;
            Params p = (Params) o;
            return monitor == p.monitor && fps == p.fps && bitrate == p.bitrate && audio == p.audio && net.equals(p.net);
        }

        @Override
        public int hashCode() {
            return ((monitor * 31 + fps) * 31 + bitrate) * 31 + (audio ? 1 : 0) + net.hashCode();
        }
    }

    private static final class Fallback extends Exception {
        private static final long serialVersionUID = 1L;

        Fallback(String msg) {
            super(msg);
        }
    }

    static final String PATH = "/ws/video";
    private static final long MS = 1_000_000L;
    private static final long[] BACKOFF_MS = {500, 1000, 2000, 4000, 5000};
    private static final int RING = 64;
    private static final long WRITE_STALL_MS = 3000;
    private static final String NO_ENCODER = "O PC não conseguiu ligar o codificador de vídeo.";
    private static final String NO_DECODER = "Este celular não conseguiu abrir o decodificador de vídeo.";

    private final Decoder decoder;
    private final Platform platform;
    private final Listener listener;
    private final ScheduledThreadPoolExecutor tx;
    private final ScheduledThreadPoolExecutor timer;  // só abort(): nunca escreve, nunca trava

    // Só na principal.
    private Run run;
    private boolean wanted, paused;
    private String host, cookieUrl;
    private int port;
    private int nextToken = 1;
    private String lastState;

    private volatile Params params = new Params(0, 60, 20_000_000);
    private volatile Run current;  // a mesma execução, para as outras threads

    private volatile AudioSink audio;  // som do PC (null = ignora)

    // Controle físico pelo /ws/video.
    private final Pad.Queue padQueue = new Pad.Queue();
    private final AtomicInteger connections = new AtomicInteger();
    private Thread padThread;  // só na principal
    private volatile boolean padHeld;  // algo apertado pelo vídeo: pad-ka a cada 500 ms de silêncio

    VideoStream(Decoder decoder, Platform platform, Listener listener) {
        this.decoder = decoder;
        this.platform = platform;
        this.listener = listener;
        tx = new ScheduledThreadPoolExecutor(1, r -> {
            Thread t = new Thread(r, "PControl-video-tx");
            t.setDaemon(true);
            return t;
        });
        tx.setRemoveOnCancelPolicy(true);
        timer = new ScheduledThreadPoolExecutor(1, r -> {
            Thread t = new Thread(r, "PControl-video-timer");
            t.setDaemon(true);
            return t;
        });
        timer.setRemoveOnCancelPolicy(true);
        decoder.setOutput(new Output() {
            @Override
            public void onOutput(int token, long ptsUs, long releasedNanos) {
                Run r = current;
                if (r != null && r.token == token) r.output(ptsUs, releasedNanos);
            }

            @Override
            public void onError(int token) {
                Run r = current;
                if (r != null && r.token == token) r.decoderError();
            }
        });
    }

    // --- principal -------------------------------------------------------------

    /** Liga (ou ajusta) o vídeo. Os mesmos parâmetros duas vezes não fazem nada. */
    void start(String host, int port, String cookieUrl, int monitor, int fps, int bitrate) {
        Params old = params;
        start(host, port, cookieUrl, monitor, fps, bitrate, old.audio, old.net);
    }

    void start(String host, int port, String cookieUrl, int monitor, int fps, int bitrate, boolean audio, String net) {
        Params p = new Params(monitor, fps, bitrate, audio, net);
        boolean sameServer = host.equals(this.host) && port == this.port;
        if (wanted && sameServer && p.equals(params)) return;
        if (!sameServer) {
            endRun();
            this.host = host;
            this.port = port;
        }
        this.cookieUrl = cookieUrl;
        params = p;
        wanted = true;
        if (paused) return;  // volta no resume
        Run r = run;
        if (r != null) send(r::syncStart);
        else beginRun();
    }

    /** Muda os quadros por segundo e a taxa máxima sem reiniciar (manda cfg). */
    void config(int fps, int bitrate) {
        Params old = params;
        config(fps, bitrate, old.audio, old.net);
    }

    /** Também liga/desliga o som e troca Internet boa/ruim, ao vivo (cfg). */
    void config(int fps, int bitrate, boolean audio, String net) {
        Params old = params;
        Params p = new Params(old.monitor, fps, bitrate, audio, net);
        if (p.equals(old)) return;
        params = p;
        if (!p.audio) stopAudio();
        else if (!old.audio && run != null) run.audioReopen = true;  // o PC pode não repetir o {"t":"audio"}
        Run r = run;
        if (r != null) send(r::syncConfig);
    }

    void stop() {
        wanted = false;
        if (run != null) {
            endRun();
            state("stopped");
        }
    }

    /** O app saiu da frente: para, mas lembra o que a página queria. */
    void pause() {
        if (paused) return;
        paused = true;
        if (run != null) {
            endRun();
            state("stopped");
        }
    }

    void resume() {
        if (!paused) return;
        paused = false;
        if (wanted && run == null) beginRun();
    }

    /** A superfície (re)nasceu: o decodificador vai precisar de um IDR. */
    void surfaceReady() {
        Run r = run;
        if (r != null) send(r::surfaceReady);
    }

    boolean active() {
        return run != null;
    }

    Params currentParams() {
        return params;
    }

    /** Quem toca o som do PC (antes do start). */
    void setAudio(AudioSink sink) {
        audio = sink;
    }

    private void stopAudio() {
        AudioSink a = audio;
        if (a == null) return;
        try {
            a.stop();
        } catch (RuntimeException e) {
            platform.log("vídeo: erro ao parar o som: " + e);
        }
    }

    /** A tela (Hz) ou o Wi-Fi mudou: manda o info de novo se algo mudou (pela tx). */
    void infoChanged() {
        Run r = run;
        if (r != null) send(r::sendInfo);
    }

    /** 0 se o vídeo não está pronto para o controle; senão um número diferente por conexão. */
    int padEpoch() {
        Run r = run;
        return r != null && r.ready && !r.cancelled ? r.connEpoch : 0;
    }

    /** Entradas do controle físico (já filtradas pelo Pad.Router): vão pela thread pad. */
    void pad(List<Pad.Entry> entries) {
        if (entries.isEmpty()) return;
        padQueue.add(entries);
        startPadThread();
    }

    /** O Router avisa se há algo apertado pelo vídeo (liga o pad-ka). Principal. */
    void padHeld(boolean held) {
        padHeld = held;
        if (held) startPadThread();
        padQueue.wake();
    }

    /** Solta o controle no PC (o controle físico foi desligado, ou a tela saiu). */
    void padOff() {
        padQueue.addOff();
        startPadThread();
    }

    private void startPadThread() {
        if (padThread != null) return;
        Thread t = new Thread(this::padLoop, "PControl-video-pad");
        t.setDaemon(true);
        padThread = t;
        t.start();
    }

    /** pad: manda o que a fila juntou pelo socket da conexão pronta; sem conexão, descarta. */
    /**
     * pad: manda o que a fila juntou pelo socket da conexão pronta; sem conexão, descarta (o
     * Router recria o estado na próxima). Com algo apertado, 500 ms de silêncio viram um pad-ka.
     * Um pad-off sem conexão pronta ainda vai, se der, para o último socket usado (meio aberto).
     */
    private void padLoop() {
        try {
            platform.boostThread();
        } catch (Throwable ignored) {
            // prioridade é só uma ajuda
        }
        long lastSent = System.nanoTime();
        Run lastRun = null;
        VideoSocket lastSocket = null;
        while (true) {
            List<String> msgs;
            try {
                long wait = 0;
                if (padHeld) wait = Math.max(1, Pad.KA_MS - (System.nanoTime() - lastSent) / MS);
                msgs = padQueue.take(wait);
            } catch (InterruptedException e) {
                return;
            }
            if (msgs == null) return;  // shutdown
            Run r = current;
            VideoSocket s = r == null ? null : r.socket;
            boolean ok = s != null && r.ready && !r.cancelled;
            try {
                if (msgs.isEmpty()) {  // prazo do pad-ka
                    if (padHeld && ok && System.nanoTime() - lastSent >= (Pad.KA_MS - 20) * MS) {
                        s.sendText(Pad.KA_MESSAGE);
                        lastSent = System.nanoTime();
                    }
                    continue;
                }
                if (!ok) {
                    if (lastSocket != null && lastRun != null && msgs.contains(Pad.OFF_MESSAGE)
                            && lastSocket.isOpen() && lastRun.padUsed.getAndSet(false)) {
                        lastSocket.sendText(Pad.OFF_MESSAGE);  // melhor esforço: travar aqui não prende ninguém
                    }
                    continue;
                }
                for (String m : msgs) {
                    s.sendText(m);
                    r.padUsed.set(!Pad.OFF_MESSAGE.equals(m));
                    lastSent = System.nanoTime();
                }
                lastRun = r;
                lastSocket = s;
            } catch (IOException e) {
                // a rx vê a mesma falha e reconecta
            } catch (Throwable t) {
                platform.log("vídeo: erro ao mandar o controle: " + t);
            }
        }
    }

    void shutdown() {
        padQueue.close();
        stop();
        tx.shutdown();  // ainda roda os fechamentos já agendados
        timer.shutdown();  // idem: o abort de 1 s ainda acontece
    }

    private void beginRun() {
        Run r = new Run(nextToken++, host, port, cookieUrl);
        run = r;
        current = r;
        lastState = null;
        decoder.activate(r.token);
        listener.onActive(true);
        state("connecting");
        try {
            r.watch = tx.scheduleWithFixedDelay(guarded(r::watchdog), 250, 250, TimeUnit.MILLISECONDS);
            r.stallWatch = timer.scheduleWithFixedDelay(guarded(r::stallCheck), 500, 500, TimeUnit.MILLISECONDS);
        } catch (RejectedExecutionException ignored) {
            // tx encerrada: o app está fechando
        }
        Thread t = new Thread(r, "PControl-video-rx");
        t.setDaemon(true);
        t.start();
    }

    private void endRun() {
        Run r = run;
        if (r == null) return;
        run = null;
        current = null;
        r.cancel();
        stopAudio();
        decoder.deactivate();
        listener.onActive(false);
    }

    private void state(String s) {
        if (s.equals(lastState)) return;
        lastState = s;
        listener.onState(s);
    }

    /** Roda na principal só se a execução ainda for a atual (avisos atrasados de uma velha somem). */
    private void post(Run r, Runnable action) {
        platform.post(() -> {
            if (run != r) return;
            try {
                action.run();
            } catch (RuntimeException e) {
                platform.log("vídeo: erro ao avisar a página: " + e);
            }
        });
    }

    private Runnable guarded(Runnable task) {
        return () -> {
            try {
                task.run();
            } catch (Throwable t) {
                platform.log("vídeo: erro na tx: " + t);
            }
        };
    }

    private void send(Runnable task) {
        try {
            tx.execute(guarded(task));
        } catch (RejectedExecutionException ignored) {
            // tx encerrada: o app está fechando
        }
    }

    private void closeSoon(VideoSocket s, Run r) {
        // Primeiro o prazo, no timer: mesmo se a tx estiver presa numa escrita, o abort acontece.
        try {
            timer.schedule(s::abort, 1, TimeUnit.SECONDS);  // o PC não respondeu ao fechamento
        } catch (RejectedExecutionException e) {
            s.abort();
            return;
        }
        try {
            tx.execute(() -> {
                try {
                    if (s.isOpen()) {
                        if (r.padUsed.getAndSet(false)) s.sendText(Pad.OFF_MESSAGE);  // solta o controle antes de fechar
                        s.sendClose(1000);
                    } else {
                        s.abort();
                    }
                } catch (Throwable t) {
                    s.abort();
                }
            });
        } catch (RejectedExecutionException e) {
            s.abort();
        }
    }

    /**
     * Retângulo da página (px CSS relativos ao WebView) em px da tela: {esquerda, topo, largura,
     * altura}. Arredonda as BORDAS (não o tamanho): dois retângulos vizinhos nunca deixam fresta.
     * Largura/altura 0 = esconder. Aceita bordas negativas e maior que a tela (zoom, Preencher).
     */
    static int[] pixelRect(double x, double y, double w, double h, double dpr) {
        int[] r = new int[4];
        if (!finite(x) || !finite(y) || !finite(w) || !finite(h) || !finite(dpr) || dpr <= 0 || w <= 0 || h <= 0) return r;
        r[0] = clampPx(Math.round(x * dpr));
        r[1] = clampPx(Math.round(y * dpr));
        r[2] = clampPx(Math.round((x + w) * dpr)) - r[0];
        r[3] = clampPx(Math.round((y + h) * dpr)) - r[1];
        if (r[2] <= 0 || r[3] <= 0) r[0] = r[1] = r[2] = r[3] = 0;
        return r;
    }

    private static boolean finite(double v) {
        return !Double.isNaN(v) && !Double.isInfinite(v);
    }

    private static int clampPx(long v) {
        return (int) Math.max(-32768, Math.min(32768, v));
    }

    private static double unit(double v) {
        return Math.round(Math.max(0, Math.min(1, v)) * 100) / 100.0;
    }

    private static boolean permanent(int status) {
        // 4xx não melhora tentando de novo (sem login, servidor antigo...); 5xx, 408 e 429 talvez.
        return status < 500 && status != 408 && status != 429;
    }

    private static String httpMessage(int status) {
        switch (status) {
            case 401: return "O PC pediu login de novo.";
            case 403: return "O PC recusou o vídeo.";
            case 404: return "Este PC ainda não tem o vídeo rápido.";
            default: return "O PC recusou o vídeo (HTTP " + status + ").";
        }
    }

    private static String message(Map<String, Object> m, String def) {
        String msg = Json.string(m, "msg");
        if (msg == null || msg.trim().isEmpty()) return def;
        msg = msg.trim();
        return msg.length() > 200 ? msg.substring(0, 200) : msg;
    }

    // --- uma execução ------------------------------------------------------------

    private final class Run implements Runnable {
        final int token;
        final String host;
        final int port;
        final String cookieUrl;
        volatile boolean cancelled;
        private final Object sleepLock = new Object();  // só a espera entre tentativas (a principal usa)
        volatile VideoSocket socket;
        volatile ScheduledFuture<?> watch;
        volatile ScheduledFuture<?> stallWatch;
        volatile boolean finished;  // a rx acabou: o vigia de escrita pode parar
        volatile int connEpoch;     // número desta conexão para o controle (vale com ready)
        // O controle mandou algo nesta conexão: quem fechar (tx ou rx) manda pad-off antes, uma vez.
        final AtomicBoolean padUsed = new AtomicBoolean();
        private boolean rumbling;   // só rx: o último rumble não era zero

        // Estado da conexão atual (zerado a cada conexão).
        volatile boolean ready;      // hello válido recebido
        volatile boolean streaming;  // started recebido
        volatile boolean needIdr = true;
        volatile long lastIdrNanos;
        volatile boolean playing;
        private Params sent;          // sob "this": o que o PC já recebeu nesta conexão
        private boolean noEncoder;    // só rx: hello sem codificador, o próximo erro explica
        private boolean gotFrames;    // só rx
        private int fatal;            // só rx: falhas seguidas ao abrir o decodificador
        private int width, height;    // só rx: tamanho do último started
        private long lastPts;         // só rx
        private final Frame frame = new Frame();
        private final H264.Scan scan = new H264.Scan();

        // Acks: tudo sob ackLock. O anel liga o pts de cada quadro ao seq e à hora de chegada.
        private final Object ackLock = new Object();
        private int epoch;
        private long lastAck;
        private final long[] ringPts = new long[RING];
        private final long[] ringSeq = new long[RING];
        private final long[] ringRx = new long[RING];
        private final long[] ringFirst = new long[RING];
        private final int[] ringEpoch = new int[RING];
        private int ringNext;

        private final Object infoLock = new Object();
        private String lastInfo;  // sob infoLock: o último info desta conexão

        Run(int token, String host, int port, String cookieUrl) {
            this.token = token;
            this.host = host;
            this.port = port;
            this.cookieUrl = cookieUrl;
            Arrays.fill(ringPts, Long.MIN_VALUE);
        }

        /** Principal: marca, acorda a espera entre tentativas e fecha o socket pela tx. */
        void cancel() {
            // Trava própria da espera: "this" é segurada pela tx enquanto escreve (syncStart), e
            // uma escrita travada nunca pode prender a principal.
            synchronized (sleepLock) {
                cancelled = true;
                sleepLock.notifyAll();
            }
            ScheduledFuture<?> w = watch;
            if (w != null) w.cancel(false);
            // O vigia de escrita fica até o fim da rx (ele próprio se cancela): cobre o fechamento.
            VideoSocket s = socket;
            if (s != null) closeSoon(s, this);
        }

        /** timer, a cada 500 ms: escrita parada há mais de 3 s = o PC parou de ler. Derruba. */
        void stallCheck() {
            VideoSocket s = socket;
            if (s != null && s.writeStalledNanos() > WRITE_STALL_MS * MS) {
                platform.log("vídeo: o PC parou de ler (escrita parada há 3 s); reconectando");
                s.abort();
            }
            if (finished) {
                ScheduledFuture<?> w = stallWatch;
                if (w != null) w.cancel(false);
            }
        }

        @Override
        public void run() {
            try {
                platform.boostThread();
                loop();
            } catch (Throwable t) {
                platform.log("vídeo: falha inesperada: " + t);  // nunca derruba o app
            } finally {
                decoder.reset(token);
                finished = true;
                ScheduledFuture<?> w = stallWatch;
                if (w != null) w.cancel(false);
            }
        }

        private void loop() {
            int failures = 0;
            while (!cancelled) {
                if (failures > 0 && !sleep(BACKOFF_MS[Math.min(failures, BACKOFF_MS.length) - 1])) return;
                VideoSocket s = new VideoSocket();
                socket = s;
                if (cancelled) {  // cancel() pode não ter visto este socket
                    s.abort();
                    return;
                }
                beginConnection();
                try {
                    s.connect(host, port, PATH, cookie(), VideoSocket.CONNECT_TIMEOUT_MS, VideoSocket.READ_TIMEOUT_MS);
                    platform.log("vídeo: conectado em " + host + ":" + port);
                    session(s);
                } catch (VideoSocket.HttpStatusException e) {
                    if (!cancelled) {
                        platform.log("vídeo: o PC respondeu " + e.getMessage());
                        if (permanent(e.status)) {
                            fallback(httpMessage(e.status));
                            return;
                        }
                    }
                } catch (Fallback e) {
                    fallback(e.getMessage());
                    return;
                } catch (IOException | RuntimeException e) {
                    if (!cancelled) platform.log("vídeo: conexão caiu: " + e);
                } finally {
                    ready = false;  // o controle volta para a página até a próxima conexão
                    if (current == this) stopAudio();  // o som da conexão que caiu para junto
                    s.abort();
                    decoder.reset(token);  // decodificador novo na próxima conexão (destrava um que travou)
                }
                if (cancelled) return;
                if (rumbling) {
                    rumbling = false;
                    post(this, () -> listener.onRumble(0, 0));
                }
                post(this, listener::onPadPath);
                if (noEncoder) {
                    fallback(NO_ENCODER);
                    return;
                }
                failures = gotFrames ? 1 : failures + 1;
                post(this, () -> state("connecting"));
            }
        }

        /** Espera entre tentativas; false se a execução foi cancelada no meio. */
        private boolean sleep(long ms) {
            long end = System.nanoTime() + ms * MS;
            synchronized (sleepLock) {
                while (!cancelled) {
                    long left = end - System.nanoTime();
                    if (left <= 0) return true;
                    try {
                        sleepLock.wait(Math.max(1, left / MS));
                    } catch (InterruptedException e) {
                        return false;
                    }
                }
            }
            return false;
        }

        private String cookie() {
            try {
                return platform.cookie(cookieUrl);
            } catch (RuntimeException e) {
                return null;
            }
        }

        private void beginConnection() {
            ready = false;
            streaming = false;
            padUsed.set(false);
            rumbling = false;
            audioOn = false;
            needIdr = true;
            playing = false;
            noEncoder = false;
            gotFrames = false;
            fatal = 0;
            width = height = 0;
            synchronized (this) {
                sent = null;
            }
            synchronized (ackLock) {
                epoch++;
                lastAck = 0;
            }
            synchronized (infoLock) {
                lastInfo = null;
            }
        }

        private void session(VideoSocket s) throws IOException, Fallback {
            while (true) {
                int type = s.readMessage();
                if (type == VideoSocket.CLOSE) {
                    if (!cancelled) platform.log("vídeo: o PC fechou a conexão (" + s.closeCode() + ")");
                    return;
                }
                if (cancelled) {
                    closePolitely(s);
                    return;
                }
                if (type == VideoSocket.TEXT) text(s.text());
                else frame(s.data(), s.length(), s.firstByteNanos(), s.receivedNanos());
            }
        }

        /** Fecha educadamente: manda close e espera o eco do PC por até 1 s. */
        private void closePolitely(VideoSocket s) {
            try {
                if (padUsed.getAndSet(false)) s.sendText(Pad.OFF_MESSAGE);  // solta o controle antes de fechar
                s.sendClose(1000);
                s.setReadTimeout(1000);
                long end = System.nanoTime() + 1000 * MS;
                while (System.nanoTime() < end) {
                    if (s.readMessage() == VideoSocket.CLOSE) return;
                }
            } catch (IOException ignored) {
                // já fechou
            }
        }

        // --- mensagens de texto --------------------------------------------------

        private void text(String t) throws Fallback {
            Map<String, Object> m = Json.object(t);
            String kind = m == null ? null : Json.string(m, "t");
            if (kind == null) {
                platform.log("vídeo: mensagem inválida do PC");
                return;
            }
            if (noEncoder && !"error".equals(kind)) throw new Fallback(NO_ENCODER);
            switch (kind) {
                case "hello":
                    hello(m);
                    break;
                case "started":
                    started(m);
                    break;
                case "status":
                    status(m);
                    break;
                case "error":
                    if (noEncoder || Json.bool(m, "fallback")) throw new Fallback(message(m, NO_ENCODER));
                    platform.log("vídeo: erro do PC: " + message(m, "?"));
                    break;
                case "stats":
                    String json = Json.write(m);  // reescrito: vai para a página sempre como JSON válido
                    post(this, () -> listener.onStats(json));
                    break;
                case "rumble":
                    rumble(m);
                    break;
                case "audio":
                    audioConfig(m);
                    break;
                case "pad":
                    String pad = Json.write(m);
                    platform.log("vídeo: controle: " + message(m, "?"));
                    post(this, () -> listener.onPad(pad));
                    break;
                default:
                    break;  // tipo novo: ignora
            }
        }

        private void rumble(Map<String, Object> m) {
            double l = unit(Json.number(m, "l", 0));
            double r = unit(Json.number(m, "r", 0));
            rumbling = l > 0 || r > 0;
            post(this, () -> listener.onRumble(l, r));
        }

        // --- som ---------------------------------------------------------------------

        private boolean audioOn;  // só rx: o último {"t":"audio"} foi aceito
        private int aCh, aFrame, aPre;  // só rx: o formato aceito
        volatile boolean audioReopen;  // som religado: reabre com o último formato no próximo pacote

        private void audioConfig(Map<String, Object> m) {
            audioOn = false;
            AudioSink a = audio;
            if (a == null || !params.audio) return;
            String codec = Json.string(m, "codec");
            int rate = (int) Json.number(m, "rate", 0);
            int ch = (int) Json.number(m, "ch", 0);
            int frameSamples = (int) Json.number(m, "frame", 0);
            int pre = (int) Json.number(m, "pre", 0);
            if (!"opus".equals(codec) || rate != Opus.RATE || ch < 1 || ch > 2 || frameSamples < 120
                    || frameSamples > 5760 || pre < 0 || pre > 65535) {
                platform.log("vídeo: formato de som não suportado: " + Json.write(m));
                return;
            }
            platform.log("vídeo: som Opus " + rate + " Hz, " + ch + " canais, " + frameSamples + " amostras, pre-skip " + pre);
            try {
                a.configure(token, rate, ch, frameSamples, pre);
                audioOn = true;
                audioReopen = false;
                aCh = ch;
                aFrame = frameSamples;
                aPre = pre;
            } catch (RuntimeException e) {
                platform.log("vídeo: erro ao abrir o som: " + e);
            }
        }

        private void audioPacket(byte[] data, int len, long firstNanos) {
            AudioSink a = audio;
            if (!audioOn || a == null || !params.audio) return;
            try {
                if (audioReopen) {
                    audioReopen = false;
                    a.configure(token, Opus.RATE, aCh, aFrame, aPre);
                }
                a.packet(token, H264.seq(data, 0), H264.timestampUs(data, 0), data, H264.HEADER, len - H264.HEADER, firstNanos);
            } catch (RuntimeException e) {
                platform.log("vídeo: erro no som: " + e);
            }
        }

        private void hello(Map<String, Object> m) throws Fallback {
            if (Json.number(m, "v", 0) != 1) throw new Fallback("Versão do vídeo diferente no PC.");
            if (m.containsKey("encoder") && m.get("encoder") == null) {
                noEncoder = true;  // vem um "error" com o motivo
                return;
            }
            connEpoch = connections.incrementAndGet();
            ready = true;
            syncStart();
            post(this, listener::onPadPath);
        }

        private void started(Map<String, Object> m) {
            int w = (int) Json.number(m, "w", 0);
            int h = (int) Json.number(m, "h", 0);
            if (w < 16 || h < 16 || w > 16384 || h > 16384) {
                platform.log("vídeo: tamanho inválido no started: " + w + "x" + h);
                return;
            }
            width = w;
            height = h;
            streaming = true;
            needIdr = true;  // o próximo quadro é o IDR do começo
            lastIdrNanos = System.nanoTime();  // o vigia só pede outro se esse não vier
            synchronized (ackLock) {
                epoch++;
                lastAck = 0;
            }
            platform.log("vídeo: começou " + w + "x" + h + " (monitor " + (int) Json.number(m, "monitor", -1)
                    + ", " + (int) Json.number(m, "fps", 0) + " fps)");
            post(this, () -> listener.onSize(w, h));
        }

        private void status(Map<String, Object> m) {
            String msg = Json.string(m, "msg");
            if ("unavailable".equals(msg)) {
                playing = false;
                post(this, () -> state("unavailable"));
            } else if ("ok".equals(msg)) {
                lastIdrNanos = System.nanoTime();  // o PC manda um IDR em seguida
            }
        }

        // --- quadros ---------------------------------------------------------------

        private void frame(byte[] data, int len, long firstNanos, long rxNanos) throws Fallback {
            if (len <= H264.HEADER) return;
            int kind = H264.type(data, 0);
            if (kind == H264.TYPE_AUDIO) {
                audioPacket(data, len, firstNanos);
                return;
            }
            if (kind != H264.TYPE_VIDEO) return;  // tipo novo: ignora
            gotFrames = true;
            long seq = H264.seq(data, 0);
            int off = H264.HEADER;
            int n = len - H264.HEADER;
            H264.scan(data, off, n, scan);
            if (scan.firstSlice == 0) {  // sem imagem: só confirma
                ackNow(seq, firstNanos, rxNanos);
                return;
            }
            boolean key = scan.idr();
            long now = System.nanoTime();
            if (needIdr && !key) {
                ackNow(seq, firstNanos, rxNanos);
                if (now - lastIdrNanos >= 500 * MS) sendIdr();
                return;
            }
            Frame f = frame;
            f.data = data;
            f.off = off;
            f.len = n;
            f.seq = seq;
            f.key = key;
            f.rxNanos = rxNanos;
            f.ptsUs = lastPts = Math.max(rxNanos / 1000, lastPts + 1);
            f.width = width;
            f.height = height;
            f.sps = f.pps = null;
            if (key && scan.spsLen > 0 && scan.ppsLen > 0) {
                f.sps = H264.withStartCode(data, scan.spsOff, scan.spsLen);
                f.pps = H264.withStartCode(data, scan.ppsOff, scan.ppsLen);
                H264.Sps sps = H264.parseSps(data, scan.spsOff, scan.spsLen);
                if (sps != null) {
                    if (width > 0 && (sps.width != width || sps.height != height)) {
                        platform.log("vídeo: o SPS diz " + sps.width + "x" + sps.height + ", o started dizia " + width + "x" + height);
                    }
                    f.width = sps.width;
                    f.height = sps.height;
                }
            }
            remember(f.ptsUs, seq, firstNanos, rxNanos);
            int r = decoder.feed(token, f);
            switch (r) {
                case Decoder.FED:
                    if (key) {
                        needIdr = false;
                        fatal = 0;
                    }
                    break;
                case Decoder.FED_NEW:
                    needIdr = false;
                    fatal = 0;
                    sendInfo();
                    break;
                case Decoder.NO_SURFACE:
                    needIdr = true;  // surfaceReady pede o IDR quando a superfície voltar
                    ackNow(seq, firstNanos, rxNanos);
                    break;
                case Decoder.NEED_IDR:
                    needIdr = true;
                    ackNow(seq, firstNanos, rxNanos);
                    if (now - lastIdrNanos >= 500 * MS) sendIdr();
                    break;
                case Decoder.DROPPED:
                case Decoder.ERROR:
                    needIdr = true;
                    ackNow(seq, firstNanos, rxNanos);
                    sendIdr();
                    break;
                case Decoder.FATAL:
                    needIdr = true;
                    ackNow(seq, firstNanos, rxNanos);
                    if (++fatal >= 3) throw new Fallback(NO_DECODER);
                    sendIdr();
                    break;
                default:
                    break;  // STALE: a execução está acabando
            }
        }

        // --- acks ---------------------------------------------------------------------

        private void remember(long pts, long seq, long firstNanos, long rxNanos) {
            synchronized (ackLock) {
                int i = ringNext++ & (RING - 1);
                ringPts[i] = pts;
                ringSeq[i] = seq;
                ringFirst[i] = firstNanos;
                ringRx[i] = rxNanos;
                ringEpoch[i] = epoch;
            }
        }

        /** rx: quadro descartado também "saiu do decodificador" (senão a janela do PC enche). */
        private void ackNow(long seq, long firstNanos, long rxNanos) {
            synchronized (ackLock) {
                if (seq <= lastAck) return;
                lastAck = seq;
                sendAck(seq, System.nanoTime() - rxNanos, firstNanos, rxNanos);
            }
        }

        /** Saída do decodificador: UM ack cumulativo para o quadro mais novo do lote. */
        void output(long ptsUs, long releasedNanos) {
            synchronized (ackLock) {
                for (int k = 1; k <= RING; k++) {
                    int i = (ringNext - k) & (RING - 1);
                    if (ringPts[i] != ptsUs) continue;
                    if (ringEpoch[i] == epoch && ringSeq[i] > lastAck) {
                        lastAck = ringSeq[i];
                        sendAck(ringSeq[i], releasedNanos - ringRx[i], ringFirst[i], ringRx[i]);
                    }
                    break;
                }
            }
            if (!playing && streaming && !cancelled) {
                playing = true;
                post(this, () -> state("playing"));
            }
        }

        /**
         * Chamar com ackLock: assim os acks saem em ordem mesmo vindo da rx e da saída.
         * p = do último byte até sair do decodificador; a = chegada do primeiro byte (µs, relógio
         * monotônico do celular: o PC só usa a diferença); r = do primeiro ao último byte (ms).
         * Com o primeiro byte o PC mede a fila da rede sem contar o tempo do próprio quadro passar.
         */
        private void sendAck(long seq, long nanos, long firstNanos, long rxNanos) {
            StringBuilder sb = new StringBuilder(80);
            sb.append("{\"t\":\"ack\",\"s\":").append(seq).append(",\"p\":");
            tenths(sb, nanos);
            if (firstNanos > 0 && rxNanos >= firstNanos) {
                sb.append(",\"a\":").append(firstNanos / 1000).append(",\"r\":");
                tenths(sb, rxNanos - firstNanos);
            }
            sendText(sb.append('}').toString());
        }

        /** ms com uma casa, sem depender do idioma. */
        private void tenths(StringBuilder sb, long nanos) {
            long t = Math.max(0, (nanos + 50_000) / 100_000);
            sb.append(t / 10).append('.').append(t % 10);
        }

        void decoderError() {
            if (streaming && !cancelled) sendIdr();
        }

        // --- envios ---------------------------------------------------------------------

        /** rx (depois do hello) ou tx: manda start se o PC ainda não tem os parâmetros atuais. */
        synchronized void syncStart() {
            if (!ready || cancelled) return;
            Params p = params;
            if (p.equals(sent)) return;
            if (sendText("{\"t\":\"start\",\"monitor\":" + p.monitor + "," + p.fields() + "}")) {
                sent = p;
            }
        }

        /** tx: só fps/taxa mudaram: manda cfg (sem reiniciar). Monitor novo vira start. */
        synchronized void syncConfig() {
            if (!ready || cancelled || sent == null) return;
            Params p = params;
            if (p.equals(sent)) return;
            if (p.monitor != sent.monitor) {
                syncStart();
                return;
            }
            if (sendText("{\"t\":\"cfg\"," + p.fields() + "}")) sent = p;
        }

        void surfaceReady() {
            if (streaming && !cancelled) sendIdr();
        }

        /** tx, a cada 250 ms: se o IDR pedido não veio em 1 s, pede de novo. */
        void watchdog() {
            if (cancelled) {
                ScheduledFuture<?> w = watch;
                if (w != null) w.cancel(false);
                return;
            }
            if (!streaming || !needIdr || !decoder.hasSurface()) return;
            if (System.nanoTime() - lastIdrNanos >= 1000 * MS) sendIdr();
        }

        private void sendIdr() {
            lastIdrNanos = System.nanoTime();
            sendText("{\"t\":\"idr\"}");
        }

        /**
         * rx (decodificador novo) ou tx (infoChanged): manda o info se mudou desde o último desta
         * conexão. Antes do primeiro decodificador não manda (o PC quer o nome dele).
         */
        void sendInfo() {
            if (!ready || cancelled || decoder.name() == null) return;
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("t", "info");
            m.put("decoder", decoder.name());
            m.put("lowLatency", decoder.lowLatency());
            m.put("opts", decoder.options());
            double hz = platform.refreshRate();
            m.put("hz", hz > 0 && hz < 1000 ? Math.round(hz * 100) / 100.0 : null);
            m.put("model", platform.model());
            m.put("sdk", platform.sdk());
            try {
                platform.extraInfo(m);
            } catch (RuntimeException e) {
                platform.log("vídeo: info extra falhou: " + e);
            }
            String json = Json.write(m);
            synchronized (infoLock) {
                if (json.equals(lastInfo)) return;
                if (!sendText(json)) return;
                lastInfo = json;
            }
            platform.log("vídeo: " + json);
        }

        /** Manda texto; se a conexão caiu, a rx percebe e reconecta (aqui só ignora). */
        private boolean sendText(String json) {
            VideoSocket s = socket;
            if (s == null || cancelled) return false;
            try {
                s.sendText(json);
                return true;
            } catch (IOException e) {
                return false;
            }
        }

        private void fallback(String msg) {
            platform.log("vídeo: voltando ao modo de imagens: " + msg);
            post(this, () -> {
                wanted = false;
                endRun();
                listener.onFallback(msg);
            });
        }
    }
}
