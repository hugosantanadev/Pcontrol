package com.pcontrol.app;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTimestamp;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Handler;
import android.os.Process;
import android.util.Log;

import java.nio.ByteBuffer;
import java.util.Locale;

/**
 * Toca o som do PC: pacotes Opus de 10 ms (pelo /ws/video) -> AudioJitter -> MediaCodec
 * "audio/opus" -> AudioTrack de baixa latência (USAGE_GAME). Uma thread por sessão, com
 * prioridade de áudio urgente; o write bloqueante do AudioTrack dita o ritmo.
 *
 * Cada {"t":"audio"} cria uma sessão nova; stop() só avisa e volta na hora (a thread solta o
 * codec, o AudioTrack e o foco de áudio sozinha). Nada aqui derruba o app.
 */
final class AudioPlayer implements VideoStream.AudioSink {

    private static final String TAG = "PControl";
    private static final String OPUS = "audio/opus";

    /** Medidas do som, na principal, uma vez por segundo (latência chegada -> alto-falante e fila, em ms). */
    interface Stats {
        void onAudioStats(double latencyMs, int bufferMs, int targetMs, long underruns);
    }

    /**
     * Buffer do AudioTrack em múltiplos do mínimo: 1x quando o sistema dá a trilha rápida (baixa
     * latência); se mesmo assim faltar som no alto-falante, sobe para 2x e fica assim (vale para as
     * próximas sessões também).
     */
    private static volatile int bufferMult = 1;

    private final Context context;
    private final Handler main;
    private final Stats stats;
    private volatile Session session;

    AudioPlayer(Context context, Handler main, Stats stats) {
        this.context = context.getApplicationContext();
        this.main = main;
        this.stats = stats;
    }

    @Override
    public void configure(int token, int rate, int channels, int frameSamples, int preSkip) {
        Session s = new Session(token, rate, channels, frameSamples, preSkip);
        Session old = session;
        session = s;
        if (old != null) old.stop();
        s.start();
    }

    @Override
    public void packet(int token, long frameIndex, long captureUs, byte[] data, int off, int len, long arrivalNanos) {
        Session s = session;
        if (s == null || s.token != token || len <= 0 || len > 1500) return;
        byte[] copy = new byte[len];
        System.arraycopy(data, off, copy, 0, len);
        s.jitter.push(new AudioJitter.Packet(copy, frameIndex, captureUs, arrivalNanos));
    }

    @Override
    public void stop() {
        Session s = session;
        session = null;
        if (s != null) s.stop();
    }

    // --- uma sessão -------------------------------------------------------------------

    private final class Session implements Runnable, AudioManager.OnAudioFocusChangeListener {
        final int token, rate, channels, frameSamples, preSkip;
        final AudioJitter jitter = new AudioJitter();
        private volatile boolean stopped;
        private volatile boolean focusPaused;
        private volatile float volume = 1f;
        private volatile boolean focusChanged;
        private volatile AudioTrack track;  // a thread cria; stop() só pausa (destrava o write)

        // Só a thread.
        private MediaCodec codec;
        private AudioFocusRequest focus;
        private int trackEncoding = -1, trackChannels = -1, frameBytes;
        private long framesWritten;
        private final AudioTimestamp ts = new AudioTimestamp();
        private long tsAt;
        private boolean tsOk;
        private double latSum;
        private int latCount;
        private long lastStats = System.nanoTime();
        private long bytesIn;
        private long dropsIn, lastDropLog;
        private int minFrames;           // tamanho mínimo do buffer, em quadros
        private int lastTrackUnder = -1; // underruns do AudioTrack na última conferência

        Session(int token, int rate, int channels, int frameSamples, int preSkip) {
            this.token = token;
            this.rate = rate;
            this.channels = channels;
            this.frameSamples = frameSamples;
            this.preSkip = preSkip;
        }

        void start() {
            Thread t = new Thread(this, "PControl-audio");
            t.setDaemon(true);
            t.start();
        }

        /** Qualquer thread: marca e pausa o AudioTrack (um write bloqueado volta na hora). */
        void stop() {
            stopped = true;
            AudioTrack t = track;
            if (t != null) {
                try {
                    t.pause();
                    t.flush();
                } catch (RuntimeException ignored) {
                    // a thread solta de qualquer jeito
                }
            }
        }

        @Override
        public void run() {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
            } catch (RuntimeException ignored) {
                // sem prioridade: toca do mesmo jeito
            }
            try {
                if (!openCodec()) return;
                requestFocus();
                loop();
            } catch (Throwable t) {
                Log.w(TAG, "som: falha", t);  // nunca derruba o app
            } finally {
                release();
            }
        }

        private boolean openCodec() {
            try {
                MediaFormat f = MediaFormat.createAudioFormat(OPUS, rate, channels);
                f.setByteBuffer("csd-0", ByteBuffer.wrap(Opus.head(channels, preSkip, rate)));
                f.setByteBuffer("csd-1", ByteBuffer.wrap(Opus.le64(Opus.preSkipNs(preSkip))));
                f.setByteBuffer("csd-2", ByteBuffer.wrap(Opus.le64(Opus.SEEK_PREROLL_NS)));
                f.setInteger(MediaFormat.KEY_PCM_ENCODING, AudioFormat.ENCODING_PCM_16BIT);
                MediaCodec c = MediaCodec.createDecoderByType(OPUS);
                try {
                    c.configure(f, null, null, 0);
                    c.start();
                } catch (RuntimeException e) {
                    c.release();
                    throw e;
                }
                codec = c;
                Log.i(TAG, "som: decodificador " + c.getName() + " " + rate + " Hz " + channels + " canais, pre-skip " + preSkip);
                return true;
            } catch (Exception e) {
                Log.w(TAG, "som: não abriu o decodificador Opus: " + e);
                return false;
            }
        }

        private void loop() {
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            byte[] silence = null;
            while (!stopped) {
                if (focusChanged) applyFocus();
                if (focusPaused) {
                    jitter.reset();  // na volta junta de novo (nada de som velho)
                    sleepMs(20);
                    continue;
                }
                AudioJitter.Packet p = jitter.pop(System.nanoTime());
                if (p == null) {
                    if (track == null) {  // ainda sem formato de saída: espera o primeiro som
                        sleepMs(5);
                        continue;
                    }
                    if (silence == null || silence.length != frameBytes * frameSamples) silence = new byte[frameBytes * frameSamples];
                    write(silence, 0, silence.length, -1);
                    continue;
                }
                bytesIn += p.data.length;
                decode(p, info);
                maybeStats();
            }
        }

        private void decode(AudioJitter.Packet p, MediaCodec.BufferInfo info) {
            MediaCodec c = codec;
            int in = c.dequeueInputBuffer(5_000);
            if (in < 0) {
                dropsIn++;
                return;
            }
            ByteBuffer b = c.getInputBuffer(in);
            if (b == null || b.capacity() < p.data.length) {
                c.queueInputBuffer(in, 0, 0, 0, 0);
                dropsIn++;
                return;
            }
            b.clear();
            b.put(p.data);
            c.queueInputBuffer(in, 0, p.data.length, p.frameIndex * 10_000L, 0);
            long timeout = 10_000;  // a primeira saída pode demorar um pouco; o resto já está pronto
            while (!stopped) {
                int out = c.dequeueOutputBuffer(info, timeout);
                timeout = 0;
                if (out == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    openTrack(c.getOutputFormat());
                    continue;
                }
                if (out < 0) break;
                try {
                    ByteBuffer ob = c.getOutputBuffer(out);
                    if (ob != null && info.size > 0) {
                        if (track == null) openTrack(c.getOutputFormat());
                        ob.position(info.offset);
                        ob.limit(info.offset + info.size);
                        writeBuffer(ob, info.size, p.arrivalNanos);
                    }
                } finally {
                    c.releaseOutputBuffer(out, false);
                }
            }
        }

        private void openTrack(MediaFormat f) {
            int ch = f.containsKey(MediaFormat.KEY_CHANNEL_COUNT) ? f.getInteger(MediaFormat.KEY_CHANNEL_COUNT) : channels;
            int enc = f.containsKey(MediaFormat.KEY_PCM_ENCODING) ? f.getInteger(MediaFormat.KEY_PCM_ENCODING) : AudioFormat.ENCODING_PCM_16BIT;
            int outRate = f.containsKey(MediaFormat.KEY_SAMPLE_RATE) ? f.getInteger(MediaFormat.KEY_SAMPLE_RATE) : rate;
            if (track != null && ch == trackChannels && enc == trackEncoding) return;
            closeTrack();
            int mask = ch == 1 ? AudioFormat.CHANNEL_OUT_MONO : AudioFormat.CHANNEL_OUT_STEREO;
            int min = AudioTrack.getMinBufferSize(outRate, mask, enc);
            if (min <= 0) throw new IllegalStateException("formato de saída sem AudioTrack: " + outRate + " Hz enc " + enc);
            int fb = ch * (enc == AudioFormat.ENCODING_PCM_FLOAT ? 4 : 2);
            AudioTrack t = buildTrack(outRate, mask, enc, min * bufferMult);
            if (bufferMult == 1 && t.getPerformanceMode() != AudioTrack.PERFORMANCE_MODE_LOW_LATENCY) {
                // Sem a trilha rápida, 1x o mínimo costuma falhar: 2x (só nesta sessão).
                t.release();
                t = buildTrack(outRate, mask, enc, min * 2);
            }
            minFrames = min / fb;
            lastTrackUnder = -1;
            t.setVolume(volume);
            t.play();
            trackChannels = ch;
            trackEncoding = enc;
            frameBytes = fb;
            framesWritten = 0;
            tsOk = false;
            track = t;
            if (stopped) stop();  // stop() chegou durante a criação
            Log.i(TAG, String.format(Locale.ROOT, "som: AudioTrack %d Hz %d canais, buffer %d bytes (%.1f ms), baixa latência %s",
                    outRate, ch, t.getBufferSizeInFrames() * frameBytes, t.getBufferSizeInFrames() * 1000.0 / outRate,
                    t.getPerformanceMode() == AudioTrack.PERFORMANCE_MODE_LOW_LATENCY ? "sim" : "não"));
        }

        private AudioTrack buildTrack(int outRate, int mask, int enc, int bytes) {
            return new AudioTrack.Builder()
                    .setAudioAttributes(attributes())
                    .setAudioFormat(new AudioFormat.Builder().setSampleRate(outRate).setChannelMask(mask).setEncoding(enc).build())
                    .setBufferSizeInBytes(bytes)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                    .build();
        }

        private AudioAttributes attributes() {
            return new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_GAME)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build();
        }

        /** Escreve (bloqueando) e mede a latência chegada -> alto-falante do começo deste pedaço. */
        private void writeBuffer(ByteBuffer b, int size, long arrivalNanos) {
            AudioTrack t = track;
            if (t == null) return;
            measure(t, arrivalNanos);
            int left = size;
            while (left > 0 && !stopped) {
                int n = t.write(b, left, AudioTrack.WRITE_BLOCKING);
                if (n <= 0) break;
                left -= n;
                framesWritten += n / frameBytes;
            }
        }

        private void write(byte[] pcm, int off, int len, long arrivalNanos) {
            AudioTrack t = track;
            if (t == null) return;
            if (arrivalNanos > 0) measure(t, arrivalNanos);
            while (len > 0 && !stopped) {
                int n = t.write(pcm, off, len, AudioTrack.WRITE_BLOCKING);
                if (n <= 0) break;
                off += n;
                len -= n;
                framesWritten += n / frameBytes;
            }
        }

        /** Quando o primeiro quadro deste pedaço (framesWritten) vai tocar, pelo timestamp do AudioTrack. */
        private void measure(AudioTrack t, long arrivalNanos) {
            long now = System.nanoTime();
            if (now - tsAt > 200_000_000L) {
                tsAt = now;
                tsOk = t.getTimestamp(ts);
            }
            double playAt;
            if (tsOk) {
                playAt = ts.nanoTime + (framesWritten - ts.framePosition) * 1e9 / rate;
            } else {
                long head = t.getPlaybackHeadPosition() & 0xFFFFFFFFL;
                playAt = now + (framesWritten - head) * 1e9 / rate;
            }
            double ms = (playAt - arrivalNanos) / 1e6;
            if (ms > 0 && ms < 2000) {
                latSum += ms;
                latCount++;
            }
        }

        private void maybeStats() {
            long now = System.nanoTime();
            if (now - lastStats < 1_000_000_000L) return;
            double secs = (now - lastStats) / 1e9;
            lastStats = now;
            checkTrackUnderruns();
            long[] c = jitter.counters();
            double lat = latCount > 0 ? latSum / latCount : 0.0;
            int buf = jitter.depthMs(), target = jitter.targetMs();
            long under = c[2];
            if (c[3] + dropsIn != lastDropLog) {  // descartes (deriva/rajada) só no log; o PC conta os dele
                lastDropLog = c[3] + dropsIn;
                Log.d(TAG, String.format(Locale.ROOT, "som: %.1f ms, fila %d/%d ms, %.0f kbps, %d faltas, %d descartes",
                        lat, buf, target, bytesIn * 8 / 1000.0 / secs, under, lastDropLog));
            }
            latSum = 0;
            latCount = 0;
            bytesIn = 0;
            main.post(() -> {
                if (session == this) stats.onAudioStats(lat, buf, target, under);
            });
        }

        /**
         * Faltou som no alto-falante (o AudioTrack esvaziou) com o buffer pequeno: sobe para 2x
         * agora, se couber, e nas próximas sessões. A primeira leitura só marca o ponto de partida.
         */
        private void checkTrackUnderruns() {
            AudioTrack t = track;
            if (t == null || focusPaused) return;
            int u;
            try {
                u = t.getUnderrunCount();
            } catch (RuntimeException e) {
                return;
            }
            int before = lastTrackUnder;
            lastTrackUnder = u;
            if (before < 0 || u <= before) return;
            Log.i(TAG, "som: o alto-falante ficou sem dados " + (u - before) + "x");
            if (t.getBufferSizeInFrames() >= minFrames * 2) return;
            bufferMult = 2;
            int got = t.setBufferSizeInFrames(minFrames * 2);
            Log.i(TAG, "som: buffer do AudioTrack sobe para " + got + " quadros (pedido " + minFrames * 2
                    + ", capacidade " + t.getBufferCapacityInFrames() + ")");
        }

        // --- foco de áudio -----------------------------------------------------------

        private void requestFocus() {
            try {
                AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
                if (am == null) return;
                focus = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                        .setAudioAttributes(attributes())
                        .setWillPauseWhenDucked(false)
                        .setOnAudioFocusChangeListener(this, main)
                        .build();
                int r = am.requestAudioFocus(focus);
                if (r != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) Log.i(TAG, "som: foco de áudio negado (" + r + "): toca assim mesmo");
            } catch (RuntimeException e) {
                Log.w(TAG, "som: sem foco de áudio: " + e);
            }
        }

        /** Principal: outro app pediu o som. Perda = pausa; "pode abaixar" = volume baixo. */
        @Override
        public void onAudioFocusChange(int change) {
            switch (change) {
                case AudioManager.AUDIOFOCUS_LOSS:
                case AudioManager.AUDIOFOCUS_LOSS_TRANSIENT:
                    focusPaused = true;
                    volume = 1f;
                    break;
                case AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK:
                    focusPaused = false;
                    volume = 0.25f;
                    break;
                case AudioManager.AUDIOFOCUS_GAIN:
                    focusPaused = false;
                    volume = 1f;
                    break;
                default:
                    return;
            }
            focusChanged = true;
            AudioTrack t = track;
            if (t != null && focusPaused) {
                try {
                    t.pause();  // destrava o write na hora; a thread aplica o resto
                } catch (RuntimeException ignored) {
                    // a thread tenta de novo
                }
            }
        }

        private void applyFocus() {
            focusChanged = false;
            AudioTrack t = track;
            if (t == null) return;
            try {
                t.setVolume(volume);
                if (focusPaused) {
                    t.pause();
                    t.flush();
                } else if (t.getPlayState() != AudioTrack.PLAYSTATE_PLAYING) {
                    t.play();
                }
            } catch (RuntimeException e) {
                Log.w(TAG, "som: foco: " + e);
            }
        }

        // --- fim ----------------------------------------------------------------------

        private void closeTrack() {
            AudioTrack t = track;
            track = null;
            if (t == null) return;
            try {
                t.pause();
                t.flush();
            } catch (RuntimeException ignored) {
                // já parado
            }
            t.release();
        }

        private void release() {
            try {
                closeTrack();
            } catch (RuntimeException e) {
                Log.w(TAG, "som: erro ao fechar o AudioTrack: " + e);
            }
            MediaCodec c = codec;
            codec = null;
            if (c != null) {
                try {
                    c.stop();
                } catch (RuntimeException ignored) {
                    // já em erro
                }
                try {
                    c.release();
                } catch (RuntimeException ignored) {
                    // nada a fazer
                }
            }
            if (focus != null) {
                try {
                    AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
                    if (am != null) am.abandonAudioFocusRequest(focus);
                } catch (RuntimeException ignored) {
                    // nada a fazer
                }
                focus = null;
            }
            Log.i(TAG, "som: parado");
        }

        private void sleepMs(long ms) {
            try {
                Thread.sleep(ms);
            } catch (InterruptedException e) {
                stopped = true;
            }
        }
    }
}
