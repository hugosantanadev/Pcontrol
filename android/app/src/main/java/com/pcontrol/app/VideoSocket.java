package com.pcontrol.app;

import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.util.Base64;
import java.util.Locale;

/**
 * Cliente WebSocket mínimo (RFC 6455), só para o /ws/video. Java puro, sem android.*: os testes
 * rodam no PC com o JDK.
 *
 * Uma única thread lê (connect e readMessage). Qualquer thread pode escrever (sendText e sendClose
 * são sincronizados entre si e com o PONG automático), e abort() derruba tudo de qualquer thread,
 * até no meio do connect. Os buffers de leitura são reaproveitados: um quadro de vídeo não aloca
 * memória (sem pausas do coletor de lixo no meio do vídeo).
 */
final class VideoSocket {

    /** Tipos devolvidos por readMessage. */
    static final int TEXT = 1;
    static final int BINARY = 2;
    static final int CLOSE = 8;

    static final int CONNECT_TIMEOUT_MS = 4000;
    static final int READ_TIMEOUT_MS = 15000;

    private static final int MAX_MESSAGE = 16 * 1024 * 1024;
    private static final int MAX_HEADERS = 16 * 1024;
    private static final String MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

    /** O PC respondeu outro código HTTP em vez de 101 (401 sem login, 404 servidor antigo...). */
    static final class HttpStatusException extends IOException {
        private static final long serialVersionUID = 1L;
        final int status;

        HttpStatusException(int status, String line) {
            super("HTTP " + status + " (" + line + ")");
            this.status = status;
        }
    }

    // Criado já aqui para o abort() conseguir interromper um connect em andamento.
    private final Socket socket = new Socket();
    private final SecureRandom random = new SecureRandom();
    private volatile boolean aborted;
    private volatile boolean open;
    private InputStream in;
    private OutputStream out;

    // Leitura: só a thread que lê mexe aqui.
    private final byte[] rbuf = new byte[64 * 1024];
    private int rpos, rend;
    private byte[] msg = new byte[256 * 1024];
    private int msgLen;
    private final byte[] ctl = new byte[125];
    private final byte[] mask = new byte[4];
    private long receivedNanos;
    private long firstNanos;
    private int closeCode = 1005;
    private volatile int pings;

    // Escrita: qualquer thread, sempre com writeLock.
    private final Object writeLock = new Object();
    private byte[] wbuf = new byte[512];
    private byte[] tbuf = new byte[256];
    private boolean closeSent;
    private volatile long writingSince;  // System.nanoTime() do começo da escrita em andamento; 0 = parada

    /**
     * Conecta e faz o pedido de upgrade (Host, Cookie, Sec-WebSocket-Key, versão 13, sem Origin).
     * Exige 101 com o Sec-WebSocket-Accept certo; outro código vira HttpStatusException.
     */
    void connect(String host, int port, String path, String cookie, int connectTimeoutMs, int readTimeoutMs)
            throws IOException {
        if (aborted) throw new SocketException("cancelado");
        String bare = host.startsWith("[") && host.endsWith("]") ? host.substring(1, host.length() - 1) : host;
        try {
            socket.connect(new InetSocketAddress(bare, port), connectTimeoutMs);
            socket.setTcpNoDelay(true);
            socket.setSoTimeout(connectTimeoutMs);  // a resposta do upgrade também tem prazo curto
            in = socket.getInputStream();
            out = socket.getOutputStream();
            byte[] nonce = new byte[16];
            random.nextBytes(nonce);
            String key = Base64.getEncoder().encodeToString(nonce);
            StringBuilder req = new StringBuilder(320)
                    .append("GET ").append(path).append(" HTTP/1.1\r\n")
                    .append("Host: ").append(bare.indexOf(':') >= 0 ? "[" + bare + "]" : bare)
                    .append(':').append(port).append("\r\n")
                    .append("Upgrade: websocket\r\n")
                    .append("Connection: Upgrade\r\n")
                    .append("Sec-WebSocket-Key: ").append(key).append("\r\n")
                    .append("Sec-WebSocket-Version: 13\r\n");
            if (cookie != null && !cookie.trim().isEmpty()) {
                req.append("Cookie: ").append(cookie.replace('\r', ' ').replace('\n', ' ').trim()).append("\r\n");
            }
            req.append("\r\n");
            synchronized (writeLock) {
                out.write(req.toString().getBytes(StandardCharsets.UTF_8));
                out.flush();
            }
            readHandshake(key);
            socket.setSoTimeout(readTimeoutMs);
            open = true;
            if (aborted) throw new SocketException("cancelado");
        } catch (IOException | RuntimeException e) {
            abort();
            throw e;
        }
    }

    private void readHandshake(String key) throws IOException {
        StringBuilder head = new StringBuilder(256);
        while (true) {
            if (head.length() >= MAX_HEADERS) throw new IOException("resposta HTTP grande demais");
            head.append((char) readByte());
            int n = head.length();
            if (n >= 4 && head.charAt(n - 1) == '\n' && head.charAt(n - 2) == '\r'
                    && head.charAt(n - 3) == '\n' && head.charAt(n - 4) == '\r') {
                break;
            }
        }
        String[] lines = head.toString().split("\r\n");
        String statusLine = lines[0].trim();
        String[] parts = statusLine.split(" ");
        int status;
        try {
            if (parts.length < 2 || !parts[0].startsWith("HTTP/")) throw new NumberFormatException();
            status = Integer.parseInt(parts[1]);
        } catch (NumberFormatException e) {
            throw new IOException("resposta HTTP inválida: " + statusLine);
        }
        if (status != 101) throw new HttpStatusException(status, statusLine);
        String upgrade = null, connection = null, accept = null;
        for (int i = 1; i < lines.length; i++) {
            int colon = lines[i].indexOf(':');
            if (colon <= 0) continue;
            String name = lines[i].substring(0, colon).trim().toLowerCase(Locale.ROOT);
            String value = lines[i].substring(colon + 1).trim();
            switch (name) {
                case "upgrade": upgrade = value; break;
                case "connection": connection = value; break;
                case "sec-websocket-accept": accept = value; break;
                case "sec-websocket-extensions":
                case "sec-websocket-protocol":
                    // Não pedimos extensão nem subprotocolo: o servidor não pode impor.
                    if (!value.isEmpty()) throw new IOException("o PC exigiu " + name + ": " + value);
                    break;
                default:
                    break;
            }
        }
        if (upgrade == null || !upgrade.equalsIgnoreCase("websocket")) throw new IOException("faltou Upgrade: websocket");
        if (connection == null || !hasToken(connection, "upgrade")) throw new IOException("faltou Connection: Upgrade");
        if (!expectedAccept(key).equals(accept)) throw new IOException("Sec-WebSocket-Accept inválido");
    }

    private static boolean hasToken(String header, String token) {
        for (String t : header.split(",")) {
            if (t.trim().equalsIgnoreCase(token)) return true;
        }
        return false;
    }

    static String expectedAccept(String key) {
        try {
            MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
            byte[] digest = sha1.digest((key + MAGIC).getBytes(StandardCharsets.US_ASCII));
            return Base64.getEncoder().encodeToString(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    /**
     * Lê a próxima mensagem de texto, binária ou o fechamento. Responde PING sozinho e junta os
     * fragmentos. O conteúdo fica em data()/length() até a próxima chamada (buffer reaproveitado).
     */
    int readMessage() throws IOException {
        int type = 0;
        msgLen = 0;
        while (true) {
            int b0 = readByte();
            long headerNanos = System.nanoTime();  // primeiro byte deste quadro WebSocket
            int b1 = readByte();
            boolean fin = (b0 & 0x80) != 0;
            int op = b0 & 0x0F;
            if ((b0 & 0x70) != 0) throw new IOException("quadro WebSocket com bits reservados");
            boolean masked = (b1 & 0x80) != 0;
            long len = b1 & 0x7F;
            if (len == 126) {
                len = ((long) readByte() << 8) | readByte();
            } else if (len == 127) {
                len = 0;
                for (int i = 0; i < 8; i++) len = (len << 8) | readByte();
                if (len < 0) throw new IOException("tamanho de quadro inválido");
            }
            if (masked) readFully(mask, 0, 4);
            if (op >= 0x8) {
                if (!fin || len > 125) throw new IOException("quadro de controle inválido");
                int n = (int) len;
                readFully(ctl, 0, n);
                if (masked) unmask(ctl, 0, n);
                if (op == 0x9) {  // PING: responde PONG com o mesmo conteúdo
                    pings++;
                    synchronized (writeLock) {
                        if (!closeSent) writeFrame(0xA, ctl, n);
                    }
                    continue;
                }
                if (op == 0xA) continue;  // PONG
                if (op == 0x8) {
                    closeCode = n >= 2 ? ((ctl[0] & 0xFF) << 8) | (ctl[1] & 0xFF) : 1005;
                    synchronized (writeLock) {
                        if (!closeSent && !aborted) {
                            try {
                                writeFrame(0x8, ctl, n >= 2 ? 2 : 0);  // eco do código
                            } catch (IOException ignored) {
                                // o PC já pode ter fechado: tanto faz
                            }
                            closeSent = true;
                        }
                    }
                    abort();
                    return CLOSE;
                }
                throw new IOException("opcode de controle desconhecido: " + op);
            }
            if (op == 0x0) {
                if (type == 0) throw new IOException("continuação sem começo");
            } else if (op == 0x1 || op == 0x2) {
                if (type != 0) throw new IOException("mensagem nova no meio de outra");
                type = op;
                firstNanos = headerNanos;
            } else {
                throw new IOException("opcode desconhecido: " + op);
            }
            if (len > MAX_MESSAGE - msgLen) throw new IOException("mensagem grande demais: " + len);
            int n = (int) len;
            ensure(msgLen + n);
            readFully(msg, msgLen, n);
            if (masked) unmask(msg, msgLen, n);
            msgLen += n;
            if (fin) {
                receivedNanos = System.nanoTime();
                return type == 0x1 ? TEXT : BINARY;
            }
        }
    }

    /** Buffer da última mensagem (válido até a próxima leitura). */
    byte[] data() {
        return msg;
    }

    int length() {
        return msgLen;
    }

    String text() {
        return new String(msg, 0, msgLen, StandardCharsets.UTF_8);
    }

    /**
     * System.nanoTime() de quando o cabeçalho da última mensagem foi lido (o primeiro byte dela).
     * Com a rx esperando na leitura, é a chegada; se ela estava ocupada, é quando ela pôde ler.
     */
    long firstByteNanos() {
        return firstNanos;
    }

    /** System.nanoTime() de quando chegou o último byte da última mensagem. */
    long receivedNanos() {
        return receivedNanos;
    }

    int closeCode() {
        return closeCode;
    }

    int pings() {
        return pings;
    }

    boolean isOpen() {
        return open && !aborted;
    }

    void setReadTimeout(int ms) throws SocketException {
        socket.setSoTimeout(ms);
    }

    /** Manda uma mensagem de texto mascarada. Pode ser chamado de qualquer thread. */
    void sendText(String text) throws IOException {
        synchronized (writeLock) {
            if (!open) throw new IOException("conexão fechada");
            int n = encodeUtf8(text);  // antes: pode trocar o tbuf por um maior
            writeFrame(0x1, tbuf, n);
        }
    }

    /** Começa o fechamento educado (uma vez só); quem lê recebe o eco do PC como CLOSE. */
    void sendClose(int code) throws IOException {
        synchronized (writeLock) {
            if (closeSent || !open) return;
            byte[] c = {(byte) (code >> 8), (byte) code};
            writeFrame(0x8, c, 2);
            closeSent = true;
        }
    }

    /** Derruba a conexão na hora (qualquer thread; pode repetir). Destrava leitura e connect. */
    void abort() {
        aborted = true;
        open = false;
        try {
            socket.close();
        } catch (IOException ignored) {
            // nada a fazer
        }
    }

    // --- detalhes ----------------------------------------------------------------

    private int encodeUtf8(String s) {
        int max = s.length() * 3;
        if (tbuf.length < max) tbuf = new byte[Math.max(max, tbuf.length * 2)];
        int n = 0;
        for (int i = 0; i < s.length(); i++) {
            int c = s.charAt(i);
            if (c < 0x80) {
                tbuf[n++] = (byte) c;
            } else if (c < 0x800) {
                tbuf[n++] = (byte) (0xC0 | (c >> 6));
                tbuf[n++] = (byte) (0x80 | (c & 0x3F));
            } else if (Character.isHighSurrogate((char) c) && i + 1 < s.length()
                    && Character.isLowSurrogate(s.charAt(i + 1))) {
                int cp = Character.toCodePoint((char) c, s.charAt(++i));
                tbuf[n++] = (byte) (0xF0 | (cp >> 18));
                tbuf[n++] = (byte) (0x80 | ((cp >> 12) & 0x3F));
                tbuf[n++] = (byte) (0x80 | ((cp >> 6) & 0x3F));
                tbuf[n++] = (byte) (0x80 | (cp & 0x3F));
            } else {
                if (Character.isSurrogate((char) c)) c = 0xFFFD;  // metade de par: troca por "?"
                tbuf[n++] = (byte) (0xE0 | (c >> 12));
                tbuf[n++] = (byte) (0x80 | ((c >> 6) & 0x3F));
                tbuf[n++] = (byte) (0x80 | (c & 0x3F));
            }
        }
        return n;
    }

    /** Escreve um quadro inteiro (FIN) mascarado. Chamar só com writeLock. */
    private void writeFrame(int opcode, byte[] payload, int n) throws IOException {
        if (out == null || aborted) throw new IOException("conexão fechada");
        if (closeSent) throw new IOException("conexão fechando");
        int head = n < 126 ? 2 : n < 65536 ? 4 : 10;
        int total = head + 4 + n;
        if (wbuf.length < total) wbuf = new byte[Math.max(total, wbuf.length * 2)];
        wbuf[0] = (byte) (0x80 | opcode);
        if (n < 126) {
            wbuf[1] = (byte) (0x80 | n);
        } else if (n < 65536) {
            wbuf[1] = (byte) (0x80 | 126);
            wbuf[2] = (byte) (n >> 8);
            wbuf[3] = (byte) n;
        } else {
            wbuf[1] = (byte) (0x80 | 127);
            for (int i = 0; i < 8; i++) wbuf[2 + i] = (byte) ((long) n >> (56 - 8 * i));
        }
        int key = random.nextInt();
        wbuf[head] = (byte) (key >> 24);
        wbuf[head + 1] = (byte) (key >> 16);
        wbuf[head + 2] = (byte) (key >> 8);
        wbuf[head + 3] = (byte) key;
        for (int i = 0; i < n; i++) wbuf[head + 4 + i] = (byte) (payload[i] ^ wbuf[head + (i & 3)]);
        // Se o PC parar de ler, a escrita trava com o buffer cheio: writeStalledNanos() deixa outra
        // thread perceber e chamar abort(), que destrava a escrita com IOException.
        writingSince = System.nanoTime() | 1;
        try {
            out.write(wbuf, 0, total);
            out.flush();
        } finally {
            writingSince = 0;
        }
    }

    /** Há quanto tempo a escrita atual está parada (0 se não há escrita). Qualquer thread. */
    long writeStalledNanos() {
        long since = writingSince;
        return since == 0 ? 0 : System.nanoTime() - since;
    }

    private void unmask(byte[] b, int off, int n) {
        for (int i = 0; i < n; i++) b[off + i] ^= mask[i & 3];
    }

    private void ensure(int size) {
        if (size <= msg.length) return;
        int grown = (int) Math.min(MAX_MESSAGE, Math.max((long) size, msg.length * 2L));
        byte[] bigger = new byte[grown];
        System.arraycopy(msg, 0, bigger, 0, msgLen);
        msg = bigger;
    }

    private int readByte() throws IOException {
        if (rpos == rend) fill();
        return rbuf[rpos++] & 0xFF;
    }

    private void fill() throws IOException {
        if (in == null) throw new SocketException("não conectado");
        int n = in.read(rbuf, 0, rbuf.length);
        if (n < 0) throw new EOFException("o PC fechou a conexão");
        rpos = 0;
        rend = n;
    }

    private void readFully(byte[] dst, int off, int len) throws IOException {
        int have = rend - rpos;
        if (have > 0) {
            int k = Math.min(have, len);
            System.arraycopy(rbuf, rpos, dst, off, k);
            rpos += k;
            off += k;
            len -= k;
        }
        while (len > 0) {
            if (len < 4096) {
                // Pedaço pequeno: passa pelo buffer (aproveita o que já veio do próximo quadro).
                fill();
                int k = Math.min(rend - rpos, len);
                System.arraycopy(rbuf, rpos, dst, off, k);
                rpos += k;
                off += k;
                len -= k;
            } else {
                // Pedaço grande (o corpo do quadro): direto no destino, sem cópia extra.
                int n = in.read(dst, off, len);
                if (n < 0) throw new EOFException("o PC fechou a conexão");
                off += n;
                len -= n;
            }
        }
    }
}
