package com.pcontrol.app;

/**
 * O que o decodificador Opus do Android (MediaCodec "audio/opus") precisa e uma conferência
 * simples dos pacotes. Java puro, para testar no PC.
 *
 * csd-0 = OpusHead (RFC 7845 §5.1), csd-1 = pre-skip em ns e csd-2 = pré-rolagem de busca em ns,
 * os dois como long de 8 bytes little-endian (é o que o MediaCodec espera).
 */
final class Opus {

    static final int RATE = 48000;
    static final long SEEK_PREROLL_NS = 80_000_000L;  // 80 ms, o valor recomendado

    private Opus() {
    }

    /** Cabeçalho OpusHead de 19 bytes (família de mapeamento 0: mono ou estéreo). */
    static byte[] head(int channels, int preSkip, int inputRate) {
        byte[] h = new byte[19];
        byte[] magic = {'O', 'p', 'u', 's', 'H', 'e', 'a', 'd'};
        System.arraycopy(magic, 0, h, 0, 8);
        h[8] = 1;                       // versão
        h[9] = (byte) channels;
        h[10] = (byte) preSkip;         // pre-skip (amostras a 48 kHz), LE16
        h[11] = (byte) (preSkip >> 8);
        h[12] = (byte) inputRate;       // taxa original, LE32 (só informativa)
        h[13] = (byte) (inputRate >> 8);
        h[14] = (byte) (inputRate >> 16);
        h[15] = (byte) (inputRate >> 24);
        h[16] = 0;                      // ganho de saída, LE16
        h[17] = 0;
        h[18] = 0;                      // família de mapeamento 0
        return h;
    }

    /** long de 8 bytes little-endian (csd-1 e csd-2). */
    static byte[] le64(long v) {
        byte[] b = new byte[8];
        for (int i = 0; i < 8; i++) b[i] = (byte) (v >>> (8 * i));
        return b;
    }

    /** Pre-skip (amostras a 48 kHz) em ns. */
    static long preSkipNs(int preSkip) {
        return preSkip * 1_000_000_000L / RATE;
    }

    /**
     * Amostras (a 48 kHz) de um pacote, pelo TOC (RFC 6716 §3.1); -1 se o pacote for inválido.
     * Serve para conferir que o PC manda o que anunciou (10 ms = 480).
     */
    static int samples(byte[] p, int off, int len) {
        if (len < 1) return -1;
        int toc = p[off] & 0xFF;
        int config = toc >> 3;
        int perFrame;
        if (config < 12) {          // SILK: 10, 20, 40, 60 ms
            perFrame = new int[]{480, 960, 1920, 2880}[config & 3];
        } else if (config < 16) {   // híbrido: 10, 20 ms
            perFrame = (config & 1) == 0 ? 480 : 960;
        } else {                    // CELT: 2,5, 5, 10, 20 ms
            perFrame = new int[]{120, 240, 480, 960}[config & 3];
        }
        int frames;
        switch (toc & 3) {
            case 0:
                frames = 1;
                break;
            case 1:
            case 2:
                frames = 2;
                break;
            default:
                if (len < 2) return -1;
                frames = p[off + 1] & 0x3F;
                if (frames == 0) return -1;
        }
        int total = frames * perFrame;
        return total > 5760 ? -1 : total;  // no máximo 120 ms por pacote
    }

    /** Canais pelo TOC (bit s). */
    static int channels(byte[] p, int off, int len) {
        if (len < 1) return -1;
        return (p[off] & 0x04) != 0 ? 2 : 1;
    }
}
