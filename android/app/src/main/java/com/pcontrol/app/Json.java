package com.pcontrol.app;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * JSON pequeno para o /ws/video, em Java puro (os testes rodam no PC, onde não há org.json).
 * Lê as mensagens do PC sem nunca estourar (texto quebrado vira null) e escreve as do celular sempre
 * válidas: só ASCII, sem NaN, sem depender do idioma do aparelho (vírgula decimal etc.).
 */
final class Json {

    private static final int MAX_DEPTH = 32;

    private Json() {
    }

    /** O objeto JSON do texto, ou null se não for um objeto válido. JSON null vira null do Java. */
    @SuppressWarnings("unchecked")
    static Map<String, Object> object(String text) {
        if (text == null) return null;
        try {
            Object v = new Parser(text).top();
            return v instanceof Map ? (Map<String, Object>) v : null;
        } catch (RuntimeException e) {
            return null;
        }
    }

    static String string(Map<String, Object> m, String key) {
        Object v = m.get(key);
        return v instanceof String ? (String) v : null;
    }

    /** Número finito do campo, ou def se faltar, não for número ou for NaN/infinito. */
    static double number(Map<String, Object> m, String key, double def) {
        Object v = m.get(key);
        if (!(v instanceof Number)) return def;
        double d = ((Number) v).doubleValue();
        return Double.isNaN(d) || Double.isInfinite(d) ? def : d;
    }

    static boolean bool(Map<String, Object> m, String key) {
        return Boolean.TRUE.equals(m.get(key));
    }

    static String write(Object v) {
        StringBuilder sb = new StringBuilder(64);
        write(sb, v);
        return sb.toString();
    }

    static void write(StringBuilder sb, Object v) {
        if (v == null) {
            sb.append("null");
        } else if (v instanceof String) {
            quote(sb, (String) v);
        } else if (v instanceof Boolean) {
            sb.append(((Boolean) v) ? "true" : "false");
        } else if (v instanceof Double || v instanceof Float) {
            number(sb, ((Number) v).doubleValue());
        } else if (v instanceof Number) {
            sb.append(((Number) v).longValue());
        } else if (v instanceof Map) {
            sb.append('{');
            boolean first = true;
            for (Map.Entry<?, ?> e : ((Map<?, ?>) v).entrySet()) {
                if (!first) sb.append(',');
                first = false;
                quote(sb, String.valueOf(e.getKey()));
                sb.append(':');
                write(sb, e.getValue());
            }
            sb.append('}');
        } else if (v instanceof List) {
            sb.append('[');
            boolean first = true;
            for (Object o : (List<?>) v) {
                if (!first) sb.append(',');
                first = false;
                write(sb, o);
            }
            sb.append(']');
        } else {
            quote(sb, v.toString());
        }
    }

    /** Número JSON válido: NaN e infinito viram null (JSON não tem). Não depende do idioma. */
    static void number(StringBuilder sb, double d) {
        if (Double.isNaN(d) || Double.isInfinite(d)) sb.append("null");
        else sb.append(Double.toString(d));
    }

    /** Texto entre aspas, só com ASCII (o resto vira \\uXXXX): seguro no socket e no evaluateJavascript. */
    static void quote(StringBuilder sb, String s) {
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                default:
                    if (c < 0x20 || c > 0x7E) {
                        sb.append("\\u");
                        String h = Integer.toHexString(c);
                        for (int k = h.length(); k < 4; k++) sb.append('0');
                        sb.append(h);
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
    }

    static String quote(String s) {
        StringBuilder sb = new StringBuilder(s.length() + 2);
        quote(sb, s);
        return sb.toString();
    }

    /** Leitor recursivo com limite de profundidade. Aceita NaN/Infinity, que o json do Python escreve. */
    private static final class Parser {
        private final String s;
        private int i;
        private int depth;

        Parser(String s) {
            this.s = s;
        }

        Object top() {
            space();
            Object v = value();
            space();
            if (i != s.length()) throw error();
            return v;
        }

        private IllegalArgumentException error() {
            return new IllegalArgumentException("JSON inválido na posição " + i);
        }

        private void space() {
            while (i < s.length()) {
                char c = s.charAt(i);
                if (c != ' ' && c != '\t' && c != '\n' && c != '\r') return;
                i++;
            }
        }

        private Object value() {
            if (i >= s.length()) throw error();
            char c = s.charAt(i);
            switch (c) {
                case '{': return object();
                case '[': return array();
                case '"': return string();
                case 't': literal("true"); return Boolean.TRUE;
                case 'f': literal("false"); return Boolean.FALSE;
                case 'n': literal("null"); return null;
                case 'N': literal("NaN"); return Double.NaN;
                case 'I': literal("Infinity"); return Double.POSITIVE_INFINITY;
                default:
                    if (c == '-' || (c >= '0' && c <= '9')) return number();
                    throw error();
            }
        }

        private void literal(String word) {
            if (!s.startsWith(word, i)) throw error();
            i += word.length();
        }

        private Map<String, Object> object() {
            if (++depth > MAX_DEPTH) throw error();
            i++;
            Map<String, Object> m = new LinkedHashMap<>();
            space();
            if (i < s.length() && s.charAt(i) == '}') {
                i++;
                depth--;
                return m;
            }
            while (true) {
                space();
                if (i >= s.length() || s.charAt(i) != '"') throw error();
                String key = string();
                space();
                if (i >= s.length() || s.charAt(i) != ':') throw error();
                i++;
                space();
                m.put(key, value());
                space();
                if (i >= s.length()) throw error();
                char c = s.charAt(i++);
                if (c == '}') break;
                if (c != ',') throw error();
            }
            depth--;
            return m;
        }

        private List<Object> array() {
            if (++depth > MAX_DEPTH) throw error();
            i++;
            List<Object> list = new ArrayList<>();
            space();
            if (i < s.length() && s.charAt(i) == ']') {
                i++;
                depth--;
                return list;
            }
            while (true) {
                space();
                list.add(value());
                space();
                if (i >= s.length()) throw error();
                char c = s.charAt(i++);
                if (c == ']') break;
                if (c != ',') throw error();
            }
            depth--;
            return list;
        }

        private String string() {
            i++;  // aspas
            StringBuilder sb = new StringBuilder();
            while (true) {
                if (i >= s.length()) throw error();
                char c = s.charAt(i++);
                if (c == '"') return sb.toString();
                if (c < 0x20) throw error();
                if (c != '\\') {
                    sb.append(c);
                    continue;
                }
                if (i >= s.length()) throw error();
                char e = s.charAt(i++);
                switch (e) {
                    case '"': sb.append('"'); break;
                    case '\\': sb.append('\\'); break;
                    case '/': sb.append('/'); break;
                    case 'b': sb.append('\b'); break;
                    case 'f': sb.append('\f'); break;
                    case 'n': sb.append('\n'); break;
                    case 'r': sb.append('\r'); break;
                    case 't': sb.append('\t'); break;
                    case 'u':
                        if (i + 4 > s.length()) throw error();
                        int code = 0;
                        for (int k = 0; k < 4; k++) {
                            int d = Character.digit(s.charAt(i++), 16);
                            if (d < 0) throw error();
                            code = code * 16 + d;
                        }
                        sb.append((char) code);
                        break;
                    default:
                        throw error();
                }
            }
        }

        private Object number() {
            int start = i;
            if (s.charAt(i) == '-') {
                i++;
                if (s.startsWith("Infinity", i)) {
                    i += 8;
                    return Double.NEGATIVE_INFINITY;
                }
            }
            int digits = digits();
            if (digits == 0) throw error();
            boolean integer = true;
            if (i < s.length() && s.charAt(i) == '.') {
                i++;
                integer = false;
                if (digits() == 0) throw error();
            }
            if (i < s.length() && (s.charAt(i) == 'e' || s.charAt(i) == 'E')) {
                i++;
                integer = false;
                if (i < s.length() && (s.charAt(i) == '+' || s.charAt(i) == '-')) i++;
                if (digits() == 0) throw error();
            }
            String t = s.substring(start, i);
            if (integer && digits <= 18) return Long.parseLong(t);
            return Double.parseDouble(t);
        }

        private int digits() {
            int n = 0;
            while (i < s.length() && s.charAt(i) >= '0' && s.charAt(i) <= '9') {
                i++;
                n++;
            }
            return n;
        }
    }
}
