package com.pcontrol.app;

import java.util.Arrays;

/**
 * H.264 em Annex-B e o cabeçalho de 16 bytes dos quadros do /ws/video. Java puro (sem android.*):
 * os testes rodam no PC com o JDK.
 */
final class H264 {

    private H264() {
    }

    /** Cabeçalho de cada quadro binário: tipo, flags, 2 zeros, seq (u32) e hora em µs (u64). */
    static final int HEADER = 16;
    static final int TYPE_VIDEO = 1;
    static final int TYPE_AUDIO = 2;  // pacote Opus: u16 = seq do áudio, u32 = quadros de 10 ms, Q = captura (µs)
    static final int FLAG_IDR = 1;
    static final int FLAG_REPEAT = 2;

    static final int NAL_SLICE = 1;
    static final int NAL_IDR = 5;
    static final int NAL_SPS = 7;
    static final int NAL_PPS = 8;
    static final int NAL_AUD = 9;

    // --- cabeçalho do quadro ---------------------------------------------------

    static int type(byte[] b, int off) {
        return b[off] & 0xFF;
    }

    static int flags(byte[] b, int off) {
        return b[off + 1] & 0xFF;
    }

    /** Número do quadro (u32 big-endian): começa em 1 a cada "started". */
    static long seq(byte[] b, int off) {
        return ((b[off + 4] & 0xFFL) << 24) | ((b[off + 5] & 0xFFL) << 16)
                | ((b[off + 6] & 0xFFL) << 8) | (b[off + 7] & 0xFFL);
    }

    /** Hora do quadro no relógio do PC, em µs (u64 big-endian). O celular só usa nos testes. */
    static long timestampUs(byte[] b, int off) {
        long v = 0;
        for (int i = 8; i < 16; i++) v = (v << 8) | (b[off + i] & 0xFFL);
        return v;
    }

    // --- NALs ----------------------------------------------------------------------

    /** Começo do próximo NAL (o byte logo depois de 00 00 01) a partir de from, ou -1. */
    static int nextNal(byte[] b, int from, int end) {
        int i = Math.max(from, 0);
        while (i + 2 < end) {
            int c = b[i + 2] & 0xFF;
            if (c > 1) {
                i += 3;  // nenhum código de início pode começar em i, i+1 ou i+2
            } else if (c == 1 && b[i] == 0 && b[i + 1] == 0) {
                return i + 3;
            } else {
                i++;
            }
        }
        return -1;
    }

    /** O que interessa de uma unidade de acesso; reaproveitado a cada quadro (não aloca nada). */
    static final class Scan {
        /** Tipo do primeiro NAL de imagem (1 a 5), ou 0 se a unidade não tem imagem. */
        int firstSlice;
        /** SPS e PPS sem o código de início; tamanho 0 = não veio. */
        int spsOff, spsLen, ppsOff, ppsLen;

        boolean idr() {
            return firstSlice == NAL_IDR;
        }
    }

    /**
     * Lê os NALs até o primeiro de imagem: diz se é IDR e onde estão o SPS e o PPS. Para no primeiro
     * NAL de imagem, então custa só algumas dezenas de bytes por quadro.
     */
    static void scan(byte[] b, int off, int len, Scan s) {
        s.firstSlice = 0;
        s.spsOff = s.spsLen = s.ppsOff = s.ppsLen = 0;
        int end = off + len;
        int p = nextNal(b, off, end);
        while (p >= 0 && p < end) {
            int type = b[p] & 0x1F;
            if (type >= NAL_SLICE && type <= NAL_IDR) {
                s.firstSlice = type;
                return;
            }
            int next = nextNal(b, p + 1, end);
            int stop = next < 0 ? end : next - 3;
            // Zeros no fim são do próximo código de início (00 00 00 01) ou enchimento, não do NAL.
            while (stop > p && b[stop - 1] == 0) stop--;
            if (type == NAL_SPS && s.spsLen == 0) {
                s.spsOff = p;
                s.spsLen = stop - p;
            } else if (type == NAL_PPS && s.ppsLen == 0) {
                s.ppsOff = p;
                s.ppsLen = stop - p;
            }
            p = next;
        }
    }

    /** Cópia do NAL com o código de início 00 00 00 01 na frente (o formato do csd-0/csd-1). */
    static byte[] withStartCode(byte[] b, int off, int len) {
        byte[] out = new byte[len + 4];
        out[3] = 1;
        System.arraycopy(b, off, out, 4, len);
        return out;
    }

    /** Tira os bytes de prevenção de emulação (00 00 03 vira 00 00). */
    static byte[] unescape(byte[] b, int off, int len) {
        byte[] out = new byte[len];
        int n = 0;
        int zeros = 0;
        for (int i = off; i < off + len; i++) {
            int v = b[i] & 0xFF;
            if (zeros >= 2 && v == 3) {
                zeros = 0;
                continue;
            }
            out[n++] = (byte) v;
            zeros = v == 0 ? zeros + 1 : 0;
        }
        return n == len ? out : Arrays.copyOf(out, n);
    }

    // --- SPS -----------------------------------------------------------------------

    /** Campos do SPS que importam para o decodificador (e para conferir nos testes). */
    static final class Sps {
        int profile, constraints, level, chromaFormat = 1, pocType, maxRefFrames;
        int width, height, codedWidth, codedHeight;
        boolean frameMbsOnly = true, fullRange, vui;
        int colourPrimaries = 2;  // 2 = não informado
        long unitsInTick, timeScale;
        int maxReorder = -1, maxDecBuffering = -1;  // -1 = não informado
    }

    /** Lê o SPS (NAL sem o código de início). Devolve null se estiver quebrado. */
    static Sps parseSps(byte[] b, int off, int len) {
        try {
            if (len < 4 || (b[off] & 0x1F) != NAL_SPS) return null;
            byte[] r = unescape(b, off, len);
            Bits in = new Bits(r, 1);
            Sps s = new Sps();
            s.profile = in.u(8);
            s.constraints = in.u(8);
            s.level = in.u(8);
            in.ue();  // seq_parameter_set_id
            boolean separatePlanes = false;
            switch (s.profile) {
                case 100: case 110: case 122: case 244: case 44: case 83: case 86:
                case 118: case 128: case 138: case 139: case 134: case 135:
                    s.chromaFormat = in.ue();
                    if (s.chromaFormat > 3) return null;
                    if (s.chromaFormat == 3) separatePlanes = in.u(1) == 1;
                    in.ue();  // bit_depth_luma_minus8
                    in.ue();  // bit_depth_chroma_minus8
                    in.u(1);  // qpprime_y_zero_transform_bypass_flag
                    if (in.u(1) == 1) {  // seq_scaling_matrix_present_flag
                        int lists = s.chromaFormat != 3 ? 8 : 12;
                        for (int i = 0; i < lists; i++) {
                            if (in.u(1) == 1) skipScalingList(in, i < 6 ? 16 : 64);
                        }
                    }
                    break;
                default:
                    break;
            }
            in.ue();  // log2_max_frame_num_minus4
            s.pocType = in.ue();
            if (s.pocType == 0) {
                in.ue();  // log2_max_pic_order_cnt_lsb_minus4
            } else if (s.pocType == 1) {
                in.u(1);  // delta_pic_order_always_zero_flag
                in.se();  // offset_for_non_ref_pic
                in.se();  // offset_for_top_to_bottom_field
                int n = in.ue();
                if (n > 255) return null;
                for (int i = 0; i < n; i++) in.se();
            } else if (s.pocType != 2) {
                return null;
            }
            s.maxRefFrames = in.ue();
            in.u(1);  // gaps_in_frame_num_value_allowed_flag
            int widthMbs = in.ue() + 1;
            int heightUnits = in.ue() + 1;
            s.frameMbsOnly = in.u(1) == 1;
            if (!s.frameMbsOnly) in.u(1);  // mb_adaptive_frame_field_flag
            in.u(1);  // direct_8x8_inference_flag
            int cropL = 0, cropR = 0, cropT = 0, cropB = 0;
            if (in.u(1) == 1) {
                cropL = in.ue();
                cropR = in.ue();
                cropT = in.ue();
                cropB = in.ue();
            }
            int frameFactor = s.frameMbsOnly ? 1 : 2;
            int chromaType = separatePlanes ? 0 : s.chromaFormat;
            int unitX = 1, unitY = frameFactor;
            if (chromaType != 0) {
                int subW = chromaType == 3 ? 1 : 2;
                int subH = chromaType == 1 ? 2 : 1;
                unitX = subW;
                unitY = subH * frameFactor;
            }
            s.codedWidth = widthMbs * 16;
            s.codedHeight = heightUnits * 16 * frameFactor;
            s.width = s.codedWidth - unitX * (cropL + cropR);
            s.height = s.codedHeight - unitY * (cropT + cropB);
            if (s.width <= 0 || s.height <= 0 || s.width > 16384 || s.height > 16384) return null;
            if (in.u(1) == 1) {
                s.vui = true;
                try {
                    parseVui(in, s);
                } catch (RuntimeException ignored) {
                    // VUI cortado: o tamanho já está certo, o resto é só informação.
                }
            }
            return s;
        } catch (RuntimeException e) {
            return null;
        }
    }

    private static void parseVui(Bits in, Sps s) {
        if (in.u(1) == 1) {  // aspect_ratio_info_present_flag
            if (in.u(8) == 255) {  // Extended_SAR
                in.u(16);
                in.u(16);
            }
        }
        if (in.u(1) == 1) in.u(1);  // overscan_info_present_flag / overscan_appropriate_flag
        if (in.u(1) == 1) {  // video_signal_type_present_flag
            in.u(3);  // video_format
            s.fullRange = in.u(1) == 1;
            if (in.u(1) == 1) {  // colour_description_present_flag
                s.colourPrimaries = in.u(8);
                in.u(8);  // transfer_characteristics
                in.u(8);  // matrix_coefficients
            }
        }
        if (in.u(1) == 1) {  // chroma_loc_info_present_flag
            in.ue();
            in.ue();
        }
        if (in.u(1) == 1) {  // timing_info_present_flag
            s.unitsInTick = in.u32();
            s.timeScale = in.u32();
            in.u(1);  // fixed_frame_rate_flag
        }
        boolean nalHrd = in.u(1) == 1;
        if (nalHrd) skipHrd(in);
        boolean vclHrd = in.u(1) == 1;
        if (vclHrd) skipHrd(in);
        if (nalHrd || vclHrd) in.u(1);  // low_delay_hrd_flag
        in.u(1);  // pic_struct_present_flag
        if (in.u(1) == 1) {  // bitstream_restriction_flag
            in.u(1);  // motion_vectors_over_pic_boundaries_flag
            in.ue();  // max_bytes_per_pic_denom
            in.ue();  // max_bits_per_mb_denom
            in.ue();  // log2_max_mv_length_horizontal
            in.ue();  // log2_max_mv_length_vertical
            s.maxReorder = in.ue();
            s.maxDecBuffering = in.ue();
        }
    }

    private static void skipHrd(Bits in) {
        int count = in.ue() + 1;
        if (count > 32) throw new IllegalArgumentException("hrd");
        in.u(4);  // bit_rate_scale
        in.u(4);  // cpb_size_scale
        for (int i = 0; i < count; i++) {
            in.ue();
            in.ue();
            in.u(1);
        }
        in.u(5);
        in.u(5);
        in.u(5);
        in.u(5);
    }

    private static void skipScalingList(Bits in, int size) {
        int last = 8, next = 8;
        for (int j = 0; j < size; j++) {
            if (next != 0) next = (last + in.se() + 256) % 256;
            if (next != 0) last = next;
        }
    }

    /** Leitor de bits com limite: passar do fim lança exceção em vez de ler lixo. */
    private static final class Bits {
        private final byte[] d;
        private final long end;
        private long pos;

        Bits(byte[] d, int startByte) {
            this.d = d;
            this.pos = startByte * 8L;
            this.end = d.length * 8L;
        }

        int bit() {
            if (pos >= end) throw new IllegalArgumentException("SPS curto");
            int v = (d[(int) (pos >> 3)] >> (7 - (int) (pos & 7))) & 1;
            pos++;
            return v;
        }

        int u(int n) {
            int v = 0;
            for (int i = 0; i < n; i++) v = (v << 1) | bit();
            return v;
        }

        long u32() {
            long v = 0;
            for (int i = 0; i < 32; i++) v = (v << 1) | bit();
            return v;
        }

        int ue() {
            int zeros = 0;
            while (bit() == 0) {
                if (++zeros > 31) throw new IllegalArgumentException("exp-Golomb inválido");
            }
            long v = (1L << zeros) - 1;
            for (int i = 0; i < zeros; i++) v += (long) bit() << (zeros - 1 - i);
            if (v > Integer.MAX_VALUE) throw new IllegalArgumentException("exp-Golomb grande");
            return (int) v;
        }

        int se() {
            int k = ue();
            return (k & 1) != 0 ? (k + 1) / 2 : -(k / 2);
        }
    }
}
