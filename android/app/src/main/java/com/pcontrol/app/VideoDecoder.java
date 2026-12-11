package com.pcontrol.app;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.os.Build;
import android.util.Log;
import android.view.Surface;

import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.locks.Lock;
import java.util.concurrent.locks.ReentrantReadWriteLock;

/**
 * Decodificador H.264 com MediaCodec no modo de menor atraso, desenhando direto na SurfaceView.
 *
 * Threads e trava:
 * - rx (VideoStream): feed() põe os quadros na entrada (espera no máximo 50 ms por um buffer).
 *   Quando precisa criar o codec (primeiro IDR, tamanho ou SPS novo), cria ali mesmo.
 * - saída (uma por codec): dequeueOutputBuffer(10 ms), junta o que mais estiver pronto, devolve os
 *   velhos sem desenhar e desenha SÓ o mais novo; depois avisa o VideoStream (ack).
 * - principal: setSurface, activate e deactivate.
 * Toda chamada ao MediaCodec acontece com a trava de leitura (entrada e saída rodam juntas); criar,
 * liberar e trocar a superfície usam a de escrita, que espera as chamadas em andamento acabarem
 * (no máximo ~50 ms). Assim parar no meio da configuração, a superfície morrer no meio de um
 * quadro, reconectar durante um stop ou parar duas vezes nunca usa um codec já liberado. A saída
 * nunca é esperada (join) com a trava presa: ela só percebe que o codec mudou e termina sozinha.
 */
final class VideoDecoder implements VideoStream.Decoder {

    private static final String TAG = "PControl";
    private static final String AVC = "video/avc";

    private final ReentrantReadWriteLock lock = new ReentrantReadWriteLock();
    private final Lock rd = lock.readLock();
    private final Lock wr = lock.writeLock();

    private volatile VideoStream.Output output;
    // Protegidos pela trava (mudar só com wr).
    private volatile Surface surface;
    private int token;
    private MediaCodec codec;
    private int gen;
    private int width, height;
    private byte[] sps;
    // Reprodução adaptativa: o codec aceita outro tamanho (até max) no meio, sem reiniciar.
    private boolean adaptive;
    private int maxW, maxH;
    private int seenW, seenH;  // maior tamanho visto nesta execução (para o próximo codec já caber)
    // Só a rx mexe.
    private int minInput;
    private volatile String name;
    private volatile boolean lowLatency;
    private volatile String options = "";
    private volatile String outFormat = "";  // formato de saída real (tamanho codificado e recorte)

    @Override
    public void setOutput(VideoStream.Output output) {
        this.output = output;
    }

    @Override
    public void activate(int tk) {
        wr.lock();
        try {
            if (codec != null) releaseLocked("execução nova");
            token = tk;
            seenW = seenH = 0;
        } finally {
            wr.unlock();
        }
    }

    @Override
    public void deactivate() {
        wr.lock();
        try {
            token = 0;
            if (codec != null) releaseLocked("vídeo parado");
        } finally {
            wr.unlock();
        }
    }

    @Override
    public void reset(int tk) {
        wr.lock();
        try {
            if (tk == token && codec != null) releaseLocked("conexão nova");
        } finally {
            wr.unlock();
        }
    }

    /** Principal. Com null (surfaceDestroyed) libera o codec ANTES de voltar, como o Android exige. */
    void setSurface(Surface s) {
        wr.lock();
        try {
            if (s == surface) return;
            if (codec != null) releaseLocked(s == null ? "superfície destruída" : "superfície nova");
            surface = s;
        } finally {
            wr.unlock();
        }
    }

    @Override
    public boolean hasSurface() {
        return surface != null;
    }

    @Override
    public String name() {
        return name;
    }

    @Override
    public boolean lowLatency() {
        return lowLatency;
    }

    @Override
    public String options() {
        String o = outFormat;
        return o.isEmpty() ? options : options + " | " + o;
    }

    /**
     * A escala pode voltar ao padrão quando os buffers de saída mudam: reaplica. SCALE_TO_FIT
     * estica o recorte até o retângulo inteiro da SurfaceView (que já vem na proporção pedida pela
     * página), sem barras nem corte por conta própria.
     */
    private static void rescale(MediaCodec c) {
        try {
            c.setVideoScalingMode(MediaCodec.VIDEO_SCALING_MODE_SCALE_TO_FIT);
        } catch (RuntimeException ignored) {
            // codec em erro: o laço trata
        }
    }

    /**
     * Saída: largura/altura codificadas (ex.: 1920x1088) e o recorte que vale (1920x1080). O
     * recorte vai junto de cada quadro para a superfície; isto só registra (vai no info).
     */
    private void noteFormat(MediaCodec c) {
        rescale(c);
        try {
            MediaFormat f = c.getOutputFormat();
            int w = f.containsKey(MediaFormat.KEY_WIDTH) ? f.getInteger(MediaFormat.KEY_WIDTH) : -1;
            int h = f.containsKey(MediaFormat.KEY_HEIGHT) ? f.getInteger(MediaFormat.KEY_HEIGHT) : -1;
            String crop = "";
            if (f.containsKey("crop-left") && f.containsKey("crop-right") && f.containsKey("crop-top") && f.containsKey("crop-bottom")) {
                int l = f.getInteger("crop-left"), r = f.getInteger("crop-right");
                int t = f.getInteger("crop-top"), b = f.getInteger("crop-bottom");
                crop = " recorte " + (r - l + 1) + "x" + (b - t + 1) + "+" + l + "+" + t;
            }
            if (crop.isEmpty() && h % 16 == 0 && h != 0 && (h == 1088 || h == 544 || h == 736)) crop = " SEM RECORTE";
            outFormat = "saída " + w + "x" + h + crop;
            Log.i(TAG, "vídeo: " + outFormat);
        } catch (RuntimeException e) {
            Log.w(TAG, "vídeo: formato de saída: " + e);
        }
    }

    @Override
    public int feed(int tk, VideoStream.Frame f) {
        int g;
        int r;
        rd.lock();
        try {
            if (tk != token) return STALE;
            if (surface == null) return NO_SURFACE;
            if (codec == null || (f.key && mustReconfigure(f))) {
                if (!f.key || f.sps == null || f.pps == null) return NEED_IDR;
                g = -1;
                r = -1;  // precisa configurar: com a trava de escrita, logo abaixo
            } else {
                g = gen;
                r = queue(codec, f);
            }
        } finally {
            rd.unlock();
        }
        if (g >= 0) {
            if (r == ERROR) releaseIf(g, "erro ao enviar quadro");
            return r;
        }
        return configureAndQueue(tk, f);
    }

    private boolean mustReconfigure(VideoStream.Frame f) {
        return f.width != width || f.height != height || (f.sps != null && !Arrays.equals(f.sps, sps));
    }

    private int configureAndQueue(int tk, VideoStream.Frame f) {
        wr.lock();
        try {
            if (tk != token) return STALE;
            if (surface == null) return NO_SURFACE;
            boolean fresh = false;
            if (codec != null && mustReconfigure(f)) {
                if (adaptive && f.width <= maxW && f.height <= maxH) {
                    // O PC trocou a resolução (faixa nova): o IDR com o SPS novo entra no mesmo codec.
                    // Sem liberar nada, o último quadro continua na tela até o novo aparecer.
                    Log.i(TAG, "vídeo: tamanho novo " + f.width + "x" + f.height + " sem reiniciar o decodificador");
                    width = f.width;
                    height = f.height;
                    sps = f.sps;
                    seenW = Math.max(seenW, f.width);
                    seenH = Math.max(seenH, f.height);
                } else {
                    releaseLocked("formato novo");
                }
            }
            if (codec == null) {
                if (!configureLocked(f)) return FATAL;
                fresh = true;
            }
            int r = queue(codec, f);
            if (r == ERROR) releaseLocked("erro no primeiro quadro");
            return r == FED && fresh ? FED_NEW : r;
        } finally {
            wr.unlock();
        }
    }

    /** Chamar com a trava (leitura ou escrita). */
    private int queue(MediaCodec c, VideoStream.Frame f) {
        try {
            int idx = c.dequeueInputBuffer(50_000);
            if (idx < 0) return DROPPED;
            ByteBuffer b = c.getInputBuffer(idx);
            if (b == null || b.capacity() < f.len) {
                // Não coube: recria com buffer maior (o índice pego some junto com o codec).
                minInput = Math.min(f.len * 2, 32 << 20);
                Log.w(TAG, "vídeo: quadro de " + f.len + " bytes não coube na entrada");
                return ERROR;
            }
            b.clear();
            b.put(f.data, f.off, f.len);
            c.queueInputBuffer(idx, 0, f.len, f.ptsUs, f.key ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0);
            return FED;
        } catch (RuntimeException e) {  // CodecException, IllegalStateException...
            Log.w(TAG, "vídeo: erro na entrada do decodificador", e);
            return ERROR;
        }
    }

    private void releaseIf(int g, String why) {
        wr.lock();
        try {
            if (codec != null && gen == g) releaseLocked(why);
        } finally {
            wr.unlock();
        }
    }

    /** Chamar com wr. Ninguém está dentro do codec agora; a saída termina sozinha ao ver codec != o dela. */
    private void releaseLocked(String why) {
        MediaCodec c = codec;
        codec = null;
        sps = null;
        width = height = 0;
        adaptive = false;
        try {
            c.stop();
        } catch (RuntimeException ignored) {
            // já estava em erro: o release resolve
        }
        try {
            c.release();
        } catch (RuntimeException e) {
            Log.w(TAG, "vídeo: erro ao liberar o decodificador", e);
        }
        Log.i(TAG, "vídeo: decodificador liberado (" + why + ")");
    }

    /** Chamar com wr. Tenta cada decodificador com o formato completo, reduzido e simples. */
    private boolean configureLocked(VideoStream.Frame f) {
        if (f.width <= 0 || f.height <= 0) return false;
        List<String> names = candidates(f.width, f.height);
        if (names.isEmpty()) {
            Log.w(TAG, "vídeo: nenhum decodificador H.264 aceita " + f.width + "x" + f.height);
            return false;
        }
        seenW = Math.max(seenW, f.width);
        seenH = Math.max(seenH, f.height);
        for (String n : names) {
            // Tamanho máximo para a troca de faixa (540p/720p/1080p) não reiniciar o codec.
            int mw = Math.max(seenW, 1920), mh = Math.max(seenH, 1080);
            boolean canAdapt = supportsAdaptive(n) && sizeOk(n, mw, mh);
            for (int level = 0; level < 3; level++) {
                MediaCodec c;
                try {
                    c = MediaCodec.createByCodecName(n);
                } catch (Exception e) {
                    Log.w(TAG, "vídeo: não abriu " + n + ": " + e);
                    break;  // próximo decodificador
                }
                StringBuilder opts = new StringBuilder();
                boolean ll = false;
                try {
                    MediaFormat fmt = MediaFormat.createVideoFormat(AVC, f.width, f.height);
                    fmt.setByteBuffer("csd-0", ByteBuffer.wrap(f.sps));
                    fmt.setByteBuffer("csd-1", ByteBuffer.wrap(f.pps));
                    boolean adapt = canAdapt && level < 2;
                    if (adapt) {
                        fmt.setInteger(MediaFormat.KEY_MAX_WIDTH, mw);
                        fmt.setInteger(MediaFormat.KEY_MAX_HEIGHT, mh);
                        opts.append("adaptativo ");
                    }
                    int area = adapt ? mw * mh : f.width * f.height;
                    fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Math.max(Math.max(area, 1 << 20), minInput));
                    if (level < 2) {
                        if (Build.VERSION.SDK_INT >= 30 && supportsLowLatency(n)) {
                            fmt.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
                            ll = true;
                            opts.append("low-latency ");
                        }
                        fmt.setInteger(MediaFormat.KEY_PRIORITY, 0);
                        opts.append("prioridade ");
                    }
                    if (level == 0) {
                        fmt.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE);
                        opts.append("operating-rate ");
                        opts.append(vendorKeys(n, fmt));
                    }
                    if (level == 2) opts.append("formato simples");
                    c.configure(fmt, surface, null, 0);
                    // Escala o recorte (nunca o tamanho codificado) para a superfície; o retângulo da
                    // página já tem a proporção certa (ou a que o modo de ajuste pediu).
                    c.setVideoScalingMode(MediaCodec.VIDEO_SCALING_MODE_SCALE_TO_FIT);
                    c.start();
                } catch (Exception e) {
                    Log.w(TAG, "vídeo: " + n + " recusou a configuração " + level + ": " + e);
                    try {
                        c.release();
                    } catch (RuntimeException ignored) {
                        // nada a fazer
                    }
                    continue;
                }
                codec = c;
                outFormat = "";
                gen++;
                width = f.width;
                height = f.height;
                adaptive = canAdapt && level < 2;
                maxW = mw;
                maxH = mh;
                sps = f.sps;
                name = n;
                lowLatency = ll || n.endsWith(".low_latency");
                options = opts.toString().trim();
                Log.i(TAG, "vídeo: decodificador " + n + " " + f.width + "x" + f.height + " (" + opts.toString().trim() + ")");
                startOutput(c, gen, token);
                return true;
            }
        }
        return false;
    }

    private static String vendorKeys(String codecName, MediaFormat fmt) {
        String n = codecName.toLowerCase(Locale.ROOT);
        if (n.startsWith("c2.qti") || n.startsWith("omx.qcom")) {
            fmt.setInteger("vendor.qti-ext-dec-low-latency.enable", 1);
            fmt.setInteger("vendor.qti-ext-dec-picture-order.enable", 1);
            return "qti";
        }
        if (n.startsWith("c2.exynos") || n.startsWith("omx.exynos")) {
            fmt.setInteger("vendor.rtc-ext-dec-low-latency.enable", 1);
            return "exynos";
        }
        if (n.startsWith("c2.amlogic") || n.startsWith("omx.amlogic")) {
            fmt.setInteger("vendor.low-latency.enable", 1);
            return "amlogic";
        }
        if (n.startsWith("c2.hisi") || n.startsWith("omx.hisi")) {
            fmt.setInteger("vendor.hisi-ext-low-latency-video-dec.video-scene-for-low-latency-req", 1);
            fmt.setInteger("vendor.hisi-ext-low-latency-video-dec.video-scene-for-low-latency-rdy", -1);
            return "hisi";
        }
        return "";
    }

    private void startOutput(MediaCodec c, int g, int tk) {
        Thread t = new Thread(() -> {
            try {
                boost();
                outputLoop(c, g, tk);
            } catch (Throwable e) {
                Log.w(TAG, "vídeo: falha na saída", e);  // nunca derruba o app
            }
        }, "PControl-video-out");
        t.setDaemon(true);
        t.start();
    }

    private void outputLoop(MediaCodec c, int g, int tk) {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (true) {
            long pts = -1;
            long released = 0;
            boolean failed = false;
            rd.lock();
            try {
                if (codec != c) return;  // liberado ou trocado
                int idx = c.dequeueOutputBuffer(info, 10_000);
                if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) noteFormat(c);
                else if (idx == -3) rescale(c);  // INFO_OUTPUT_BUFFERS_CHANGED (antigo)
                if (idx >= 0) {
                    int last = idx;
                    long lastPts = info.presentationTimeUs;
                    for (int guard = 0; guard < 64; guard++) {  // junta o que mais já está pronto
                        int j = c.dequeueOutputBuffer(info, 0);
                        if (j >= 0) {
                            c.releaseOutputBuffer(last, false);  // velho: não desenha
                            last = j;
                            lastPts = info.presentationTimeUs;
                        } else if (j == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                            noteFormat(c);
                        } else if (j == -3) {
                            rescale(c);
                        } else {
                            break;  // nada pronto; -3 (buffers novos, antigo) segue acima
                        }
                    }
                    // O pts é a hora de chegada (relógio monotônico): se dois quadros esperarem a
                    // tela, o SurfaceFlinger mostra só o mais novo.
                    c.releaseOutputBuffer(last, true);
                    released = System.nanoTime();
                    pts = lastPts;
                }
            } catch (RuntimeException e) {
                Log.w(TAG, "vídeo: erro na saída do decodificador", e);
                failed = true;
            } finally {
                rd.unlock();
            }
            VideoStream.Output out = output;
            if (failed) {
                releaseIf(g, "erro na saída");
                if (out != null) out.onError(tk);
                return;
            }
            if (pts >= 0 && out != null) out.onOutput(tk, pts, released);
        }
    }

    static void boost() {
        try {
            android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_URGENT_DISPLAY);
        } catch (RuntimeException e) {
            try {
                android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_DISPLAY);
            } catch (RuntimeException ignored) {
                // fica na prioridade normal
            }
        }
    }

    // --- lista de decodificadores (consultada uma vez) ----------------------------

    private static final class Codecs {
        final List<MediaCodecInfo> regular;
        final Map<String, MediaCodecInfo> all;

        Codecs(List<MediaCodecInfo> regular, Map<String, MediaCodecInfo> all) {
            this.regular = regular;
            this.all = all;
        }
    }

    private static volatile Codecs codecs;

    private static Codecs codecs() {
        Codecs c = codecs;
        if (c != null) return c;
        synchronized (VideoDecoder.class) {
            if (codecs != null) return codecs;
            List<MediaCodecInfo> regular = new ArrayList<>();
            Map<String, MediaCodecInfo> all = new HashMap<>();
            try {
                for (MediaCodecInfo i : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
                    if (isAvcDecoder(i)) regular.add(i);
                }
                for (MediaCodecInfo i : new MediaCodecList(MediaCodecList.ALL_CODECS).getCodecInfos()) {
                    if (isAvcDecoder(i)) all.put(i.getName(), i);
                }
            } catch (RuntimeException e) {
                Log.w(TAG, "vídeo: não consegui listar os decodificadores", e);
            }
            codecs = c = new Codecs(Collections.unmodifiableList(regular), Collections.unmodifiableMap(all));
            return c;
        }
    }

    private static boolean isAvcDecoder(MediaCodecInfo i) {
        if (i.isEncoder()) return false;
        if (Build.VERSION.SDK_INT >= 29 && i.isAlias()) return false;  // o mesmo codec com outro nome
        if (i.getName().toLowerCase(Locale.ROOT).endsWith(".secure")) return false;
        for (String t : i.getSupportedTypes()) {
            if (t.equalsIgnoreCase(AVC)) return true;
        }
        return false;
    }

    private static boolean isHardware(MediaCodecInfo i) {
        if (Build.VERSION.SDK_INT >= 29) return i.isHardwareAccelerated();
        String n = i.getName().toLowerCase(Locale.ROOT);
        return !n.startsWith("omx.google.") && !n.startsWith("c2.android.");
    }

    private static MediaCodecInfo.VideoCapabilities video(MediaCodecInfo i) {
        try {
            return i.getCapabilitiesForType(AVC).getVideoCapabilities();
        } catch (RuntimeException e) {
            return null;
        }
    }

    private static boolean sizeOk(MediaCodecInfo i, int w, int h) {
        MediaCodecInfo.VideoCapabilities v = video(i);
        try {
            return v != null && v.isSizeSupported(w, h);
        } catch (RuntimeException e) {
            return false;
        }
    }

    /** Hardware primeiro (com a variante .low_latency da Qualcomm na frente, como o Parsec), depois software. */
    static List<String> candidates(int w, int h) {
        Codecs c = codecs();
        List<String> hw = new ArrayList<>();
        List<String> sw = new ArrayList<>();
        for (MediaCodecInfo i : c.regular) {
            if (!sizeOk(i, w, h)) continue;
            List<String> dst = isHardware(i) ? hw : sw;
            MediaCodecInfo ll = c.all.get(i.getName() + ".low_latency");
            if (ll != null && sizeOk(ll, w, h) && !dst.contains(ll.getName())) dst.add(ll.getName());
            if (!dst.contains(i.getName())) dst.add(i.getName());
        }
        hw.addAll(sw);
        return hw;
    }

    /** O codec troca de resolução no meio do fluxo (com KEY_MAX_WIDTH/HEIGHT) sem reiniciar. */
    static boolean supportsAdaptive(String codecName) {
        MediaCodecInfo i = codecs().all.get(codecName);
        if (i == null) return false;
        try {
            return i.getCapabilitiesForType(AVC).isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_AdaptivePlayback);
        } catch (RuntimeException e) {
            return false;
        }
    }

    private static boolean sizeOk(String codecName, int w, int h) {
        MediaCodecInfo i = codecs().all.get(codecName);
        return i != null && sizeOk(i, w, h);
    }

    static boolean supportsLowLatency(String codecName) {
        if (Build.VERSION.SDK_INT < 30) return false;
        MediaCodecInfo i = codecs().all.get(codecName);
        if (i == null) return false;
        try {
            return i.getCapabilitiesForType(AVC).isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency);
        } catch (RuntimeException e) {
            return false;
        }
    }

    /** Existe algum decodificador H.264? (rápido depois da primeira vez) */
    static boolean supported() {
        return !codecs().regular.isEmpty();
    }

    static boolean rateOk(String codecName, int w, int h, int fps) {
        MediaCodecInfo i = codecs().all.get(codecName);
        MediaCodecInfo.VideoCapabilities v = i == null ? null : video(i);
        try {
            return v != null && v.areSizeAndRateSupported(w, h, fps);
        } catch (RuntimeException e) {
            return false;
        }
    }
}
