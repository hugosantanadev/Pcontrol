package com.pcontrol.app;

import android.app.Activity;
import android.app.DownloadManager;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Insets;
import android.hardware.display.DisplayManager;
import android.hardware.input.InputManager;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.Uri;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.util.Log;
import android.view.Display;
import android.view.Gravity;
import android.view.InputDevice;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.view.WindowInsetsController;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;
import android.window.OnBackInvokedDispatcher;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Casca do PControl: acha o PC (Wi-Fi de casa ou Tailscale) e abre a interface dele em tela cheia.
 */
public class MainActivity extends Activity {

    private static final String SETUP_URL = "file:///android_asset/setup.html";
    private static final int DEFAULT_PORT = 8765;
    private static final int DISCOVERY_PORT = 8766;
    private static final int FILE_CHOOSER = 1;
    private static final int BG = 0xFF0D0F13;

    private final ExecutorService io = Executors.newCachedThreadPool();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AtomicBoolean connecting = new AtomicBoolean(false);

    private FrameLayout root;
    private WebView web;
    private SharedPreferences prefs;
    private String baseUrl;
    private String pendingShare;
    private ValueCallback<Uri[]> fileCallback;
    private boolean immersive;
    private WifiManager.WifiLock wifiLock;
    private boolean wantLowLatency;
    private boolean resumed;
    private ConnectivityManager.NetworkCallback networkCallback;
    private Network currentNetwork;
    private boolean networkKnown;

    // Vídeo rápido (criado só quando a página pede; sem uso, nada muda).
    private VideoDecoder videoDecoder;
    private VideoStream video;
    private SurfaceView videoView;
    private boolean videoActive;
    private int videoW, videoH;
    private int rectL, rectT, rectW, rectH;
    private int savedModeId = -1;  // -1 = não mexemos no modo da tela

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences("pcontrol", MODE_PRIVATE);

        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        web = new Web(this);
        // Transparente: onde a página for transparente aparece o vídeo (SurfaceView por baixo).
        // Sem vídeo, o fundo do root (a mesma cor) aparece igual a antes.
        web.setBackgroundColor(Color.TRANSPARENT);
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);
        setupEdgeToEdge(root);
        setupWebView();
        setupBack();
        watchNetwork();
        try {
            ((InputManager) getSystemService(INPUT_SERVICE)).registerInputDeviceListener(padDevices, main);
        } catch (RuntimeException e) {
            Log.w("PControl", "controle: sem aviso de desconexão: " + e);
        }

        handleShare(getIntent());
        web.loadUrl(SETUP_URL);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handleShare(intent);
        if (baseUrl != null && pendingShare != null) deliverShare();
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        updateWifiLock();
        if (video != null) video.resume();
    }

    @Override
    protected void onPause() {
        resumed = false;
        resetPad();  // fora da frente os eventos de soltar não chegam: nada fica apertado no PC
        if (video != null) video.pause();
        updateWifiLock();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (networkCallback != null) {
            try {
                ((ConnectivityManager) getSystemService(CONNECTIVITY_SERVICE)).unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {
            }
        }
        if (wifiLock != null && wifiLock.isHeld()) wifiLock.release();
        try {
            ((InputManager) getSystemService(INPUT_SERVICE)).unregisterInputDeviceListener(padDevices);
        } catch (RuntimeException ignored) {
        }
        stopRumble();
        watchDisplay(false);
        main.removeCallbacks(infoRefresh);
        if (video != null) video.shutdown();
        io.shutdownNow();
        web.destroy();
        super.onDestroy();
    }

    // --- Wi-Fi de baixa latência ---------------------------------------------

    /**
     * Com a economia de energia do Wi-Fi, o celular "cochila" entre pacotes e a tela do PC chega
     * com picos de 100 ms ou mais. Enquanto a tela do PC estiver aberta e o app na frente, pede ao
     * Android o modo de baixa latência (o mesmo que o Moonlight usa).
     */
    @SuppressWarnings("deprecation")
    private void updateWifiLock() {
        // Tela do celular acesa enquanto a tela do PC estiver aberta (o Parsec faz o mesmo).
        boolean want = wantLowLatency || videoActive;
        if (want && baseUrl != null) getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        else getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        boolean on = want && resumed && baseUrl != null;
        if (wifiLock == null) {
            if (!on) return;
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wm == null) return;
            int mode = Build.VERSION.SDK_INT >= 29
                    ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
            wifiLock = wm.createWifiLock(mode, "PControl:tela");
            wifiLock.setReferenceCounted(false);
        }
        try {
            if (on && !wifiLock.isHeld()) wifiLock.acquire();
            else if (!on && wifiLock.isHeld()) wifiLock.release();
        } catch (RuntimeException ignored) {
            // Alguns aparelhos recusam o modo: segue sem ele.
        }
    }

    // --- troca de rede -----------------------------------------------------------

    /** Avisa quando o celular troca de rede (saiu do Wi-Fi, voltou para casa) para reconectar na hora. */
    private void watchNetwork() {
        ConnectivityManager cm = (ConnectivityManager) getSystemService(CONNECTIVITY_SERVICE);
        if (cm == null) return;
        networkCallback = new ConnectivityManager.NetworkCallback() {
            @Override
            public void onAvailable(Network network) {
                main.post(() -> {
                    // A primeira chamada é só a rede atual, logo depois de registrar.
                    boolean changed = networkKnown && !network.equals(currentNetwork);
                    networkKnown = true;
                    currentNetwork = network;
                    if (changed) networkChanged();
                });
            }

            @Override
            public void onLost(Network network) {
                main.post(() -> {
                    if (network.equals(currentNetwork)) currentNetwork = null;
                    pageNetworkChanged();
                });
            }
        };
        try {
            cm.registerDefaultNetworkCallback(networkCallback);
        } catch (RuntimeException e) {
            networkCallback = null;
        }
    }

    private void pageNetworkChanged() {
        if (baseUrl != null) {
            web.evaluateJavascript("window.pcontrolNetworkChanged && window.pcontrolNetworkChanged()", null);
        }
    }

    /**
     * Rede nova: se o Wi-Fi de casa voltou, passa para ele; se o endereço atual ainda responde, só
     * refaz a conexão da página (a antiga morreu com a rede velha); senão tenta o outro caminho.
     */
    private void networkChanged() {
        if (baseUrl == null || !connecting.compareAndSet(false, true)) return;
        final String current = baseUrl;
        io.execute(() -> {
            try {
                String lan = prefs.getString("lan", null);
                String ts = prefs.getString("tailscale", null);
                if (lan != null && !lan.equals(current) && ping(lan, 1500)) {
                    main.post(() -> loadPc(lan));
                    return;
                }
                if (ping(current, isTailscale(current) ? 5000 : 1500)) {
                    main.post(this::pageNetworkChanged);
                    return;
                }
                if (ts != null && !ts.equals(current) && ping(ts, 5000)) {
                    main.post(() -> loadPc(ts));
                    return;
                }
                main.post(this::pageNetworkChanged);
            } finally {
                connecting.set(false);
            }
        });
    }

    // --- controle físico ----------------------------------------------------------

    /*
     * Controle Bluetooth/USB ligado no celular: enquanto a tela do PC estiver aberta, os botões e
     * analógicos viram o controle de Xbox virtual do PC (como o Parsec faz com InputDevice).
     */

    private final float[] padLast = {0, 0, 0, 0, 0, 0, 0, 0};  // lx ly rx ry lt rt hatX hatY

    private static boolean isPad(int source) {
        return (source & InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD
                || (source & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK;
    }

    private static String padButton(int keyCode) {
        switch (keyCode) {
            case KeyEvent.KEYCODE_BUTTON_A: return "a";
            case KeyEvent.KEYCODE_BUTTON_B: return "b";
            case KeyEvent.KEYCODE_BUTTON_X: return "x";
            case KeyEvent.KEYCODE_BUTTON_Y: return "y";
            case KeyEvent.KEYCODE_BUTTON_L1: return "lb";
            case KeyEvent.KEYCODE_BUTTON_R1: return "rb";
            case KeyEvent.KEYCODE_BUTTON_THUMBL: return "l3";
            case KeyEvent.KEYCODE_BUTTON_THUMBR: return "r3";
            case KeyEvent.KEYCODE_BUTTON_START: return "start";
            case KeyEvent.KEYCODE_BUTTON_SELECT: return "back";
            case KeyEvent.KEYCODE_BUTTON_MODE: return "guide";
            case KeyEvent.KEYCODE_DPAD_UP: return "up";
            case KeyEvent.KEYCODE_DPAD_DOWN: return "down";
            case KeyEvent.KEYCODE_DPAD_LEFT: return "left";
            case KeyEvent.KEYCODE_DPAD_RIGHT: return "right";
            default: return null;
        }
    }

    /*
     * Dois caminhos: com o vídeo rápido conectado, as entradas vão direto pelo /ws/video (thread
     * pad do VideoStream, sem passar pelo WebView); sem ele, pela página (window.pcontrolPad), como
     * antes. O Pad.Router troca de caminho sem deixar botão preso de nenhum lado.
     */
    private final Pad.Router padRouter = new Pad.Router(new Pad.Out() {
        @Override
        public void web(List<Pad.Entry> entries) {
            if (web != null && baseUrl != null) {
                web.evaluateJavascript("window.pcontrolPad && window.pcontrolPad(" + Pad.array(entries) + ")", null);
            }
        }

        @Override
        public void video(List<Pad.Entry> entries) {
            if (video != null) video.pad(entries);
        }

        @Override
        public void videoOff() {
            if (video != null) video.padOff();
        }

        @Override
        public void videoHeld(boolean held) {
            if (video != null) video.padHeld(held);
        }
    });
    private int padDevice = -1;  // o controle que mandou a última entrada (é ele que vibra)

    private int padEpoch() {
        return video == null ? 0 : video.padEpoch();
    }

    private void sendPad(List<Pad.Entry> entries, int deviceId) {
        if (entries.isEmpty()) return;
        if (deviceId != padDevice) {
            padDevice = deviceId;
            if (rumbleL > 0 || rumbleR > 0) applyRumble();  // a vibração passa para este controle
        }
        try {
            padRouter.input(entries, padEpoch());
        } catch (RuntimeException e) {
            Log.w("PControl", "controle: " + e);
        }
    }

    /** Solta tudo o que o controle físico segura no PC e para a vibração. */
    private void resetPad() {
        try {
            padRouter.reset();
        } catch (RuntimeException e) {
            Log.w("PControl", "controle: " + e);
        }
        stopRumble();
    }

    private final InputManager.InputDeviceListener padDevices = new InputManager.InputDeviceListener() {
        @Override
        public void onInputDeviceAdded(int deviceId) {
        }

        @Override
        public void onInputDeviceRemoved(int deviceId) {
            if (deviceId == padDevice) {
                resetPad();
                padDevice = -1;
            }
        }

        @Override
        public void onInputDeviceChanged(int deviceId) {
        }
    };

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if (wantLowLatency && baseUrl != null && isPad(e.getSource())) {
            int code = e.getKeyCode();
            boolean down = e.getAction() == KeyEvent.ACTION_DOWN;
            if (e.getAction() != KeyEvent.ACTION_DOWN && e.getAction() != KeyEvent.ACTION_UP) return true;
            if (code == KeyEvent.KEYCODE_BUTTON_L2 || code == KeyEvent.KEYCODE_BUTTON_R2) {
                // Controles sem gatilho analógico mandam L2/R2 como botão.
                if (e.getRepeatCount() == 0) {
                    sendPad(Collections.singletonList(Pad.Entry.trigger(
                            code == KeyEvent.KEYCODE_BUTTON_L2 ? "left" : "right", down ? 1 : 0)), e.getDeviceId());
                }
                return true;
            }
            String b = padButton(code);
            if (b != null) {
                if (e.getRepeatCount() == 0) {
                    sendPad(Collections.singletonList(Pad.Entry.button(b, down)), e.getDeviceId());
                }
                return true;
            }
        }
        return super.dispatchKeyEvent(e);
    }

    private static float axis(MotionEvent e, InputDevice dev, int axis) {
        InputDevice.MotionRange r = dev.getMotionRange(axis, e.getSource());
        if (r == null) return Float.NaN;
        float v = e.getAxisValue(axis);
        float flat = Math.max(r.getFlat(), 0.08f);  // zona morta: analógico parado não "anda" sozinho
        return Math.abs(v) <= flat ? 0f : v;
    }

    @Override
    public boolean dispatchGenericMotionEvent(MotionEvent e) {
        if (!(wantLowLatency && baseUrl != null && isPad(e.getSource())
                && e.getActionMasked() == MotionEvent.ACTION_MOVE)) {
            return super.dispatchGenericMotionEvent(e);
        }
        InputDevice dev = e.getDevice();
        if (dev == null) return super.dispatchGenericMotionEvent(e);
        float rx = axis(e, dev, MotionEvent.AXIS_Z), ry = axis(e, dev, MotionEvent.AXIS_RZ);
        if (Float.isNaN(rx) || Float.isNaN(ry)) {  // alguns controles usam RX/RY no analógico direito
            rx = axis(e, dev, MotionEvent.AXIS_RX);
            ry = axis(e, dev, MotionEvent.AXIS_RY);
        }
        // Gatilhos: uns controles usam LTRIGGER/RTRIGGER, outros BRAKE/GAS.
        float lt = Math.max(nz(axis(e, dev, MotionEvent.AXIS_LTRIGGER)), nz(axis(e, dev, MotionEvent.AXIS_BRAKE)));
        float rt = Math.max(nz(axis(e, dev, MotionEvent.AXIS_RTRIGGER)), nz(axis(e, dev, MotionEvent.AXIS_GAS)));
        float[] now = {
                nz(axis(e, dev, MotionEvent.AXIS_X)), nz(axis(e, dev, MotionEvent.AXIS_Y)),
                nz(rx), nz(ry), nz(lt), nz(rt),
                Math.round(nz(e.getAxisValue(MotionEvent.AXIS_HAT_X))),
                Math.round(nz(e.getAxisValue(MotionEvent.AXIS_HAT_Y))),
        };
        // Um evento = um lote (no /ws/video, um update() do controle virtual).
        List<Pad.Entry> msgs = new ArrayList<>(4);
        if (changed(now, 0) || changed(now, 1)) msgs.add(Pad.Entry.stick("left", now[0], now[1]));
        if (changed(now, 2) || changed(now, 3)) msgs.add(Pad.Entry.stick("right", now[2], now[3]));
        if (changed(now, 4)) msgs.add(Pad.Entry.trigger("left", now[4]));
        if (changed(now, 5)) msgs.add(Pad.Entry.trigger("right", now[5]));
        // Setas que chegam como "hat" (eixo) em vez de botão.
        if (now[6] != padLast[6]) {
            if (padLast[6] != 0) msgs.add(Pad.Entry.button(padLast[6] < 0 ? "left" : "right", false));
            if (now[6] != 0) msgs.add(Pad.Entry.button(now[6] < 0 ? "left" : "right", true));
        }
        if (now[7] != padLast[7]) {
            if (padLast[7] != 0) msgs.add(Pad.Entry.button(padLast[7] < 0 ? "up" : "down", false));
            if (now[7] != 0) msgs.add(Pad.Entry.button(now[7] < 0 ? "up" : "down", true));
        }
        System.arraycopy(now, 0, padLast, 0, now.length);
        sendPad(msgs, e.getDeviceId());
        return true;
    }

    private static float nz(float v) {
        return Float.isNaN(v) ? 0f : v;
    }

    private boolean changed(float[] now, int i) {
        // Mudanças menores que 1% não valem um pacote; voltar a zero sempre vale.
        return Math.abs(now[i] - padLast[i]) >= 0.01f || (now[i] == 0 && padLast[i] != 0);
    }

    // --- vibração do controle físico ------------------------------------------------

    /*
     * O PC manda {"t":"rumble","l":0..1,"r":0..1} só quando muda. Cada mudança vira uma vibração
     * longa (5 s), renovada a cada 4 s enquanto não for zero (até 20 s sem mudança, para nunca
     * ficar vibrando sozinho). API 31+: dois motores (esquerdo = grande, direito = pequeno) quando
     * o controle tiver; senão um só com o mais forte.
     */
    private static final long RUMBLE_MS = 5000, RUMBLE_RENEW_MS = 4000, RUMBLE_MAX_IDLE_MS = 20000;
    private double rumbleL, rumbleR;
    private long rumbleChangedAt;
    private int rumbleDevice = -1;  // controle que está vibrando agora (-1 = nenhum)
    private final Runnable rumbleRenew = new Runnable() {
        @Override
        public void run() {
            if ((rumbleL > 0 || rumbleR > 0) && System.currentTimeMillis() - rumbleChangedAt < RUMBLE_MAX_IDLE_MS) {
                applyRumble();
                main.postDelayed(this, RUMBLE_RENEW_MS);
            } else if (rumbleL > 0 || rumbleR > 0) {
                stopRumble();
            }
        }
    };

    private void rumble(double l, double r) {
        if (l == rumbleL && r == rumbleR) return;
        rumbleL = l;
        rumbleR = r;
        rumbleChangedAt = System.currentTimeMillis();
        main.removeCallbacks(rumbleRenew);
        applyRumble();
        if (l > 0 || r > 0) main.postDelayed(rumbleRenew, RUMBLE_RENEW_MS);
    }

    private void stopRumble() {
        main.removeCallbacks(rumbleRenew);
        boolean was = rumbleL > 0 || rumbleR > 0;
        rumbleL = rumbleR = 0;
        if (was) applyRumble();
    }

    private static int amplitude(double v) {
        if (!(v > 0)) return 0;
        return (int) Math.max(1, Math.min(255, Math.round(v * 255)));
    }

    private void applyRumble() {
        try {
            int id = rumbleL > 0 || rumbleR > 0 ? padDevice : rumbleDevice;
            if (rumbleDevice != -1 && rumbleDevice != id) vibrateDevice(rumbleDevice, 0, 0);  // outro controle: para
            if (id == -1) return;
            vibrateDevice(id, amplitude(rumbleL), amplitude(rumbleR));
            rumbleDevice = rumbleL > 0 || rumbleR > 0 ? id : -1;
        } catch (RuntimeException e) {
            Log.w("PControl", "controle: vibração falhou: " + e);  // controle sem motor ou desligado
            rumbleDevice = -1;
        }
    }

    private static void vibrateDevice(int deviceId, int left, int right) {
        InputDevice dev = InputDevice.getDevice(deviceId);
        if (dev == null) return;
        if (Build.VERSION.SDK_INT >= 31) {
            VibratorManager vm = dev.getVibratorManager();
            int[] ids = vm.getVibratorIds();
            if (ids.length >= 2) {
                vibrate(vm.getVibrator(ids[0]), left);
                vibrate(vm.getVibrator(ids[1]), right);
            } else if (ids.length == 1) {
                vibrate(vm.getVibrator(ids[0]), Math.max(left, right));
            }
            return;  // sem motor: nada
        }
        vibrateLegacy(dev, Math.max(left, right));
    }

    @SuppressWarnings("deprecation")
    private static void vibrateLegacy(InputDevice dev, int amplitude) {
        vibrate(dev.getVibrator(), amplitude);
    }

    private static void vibrate(Vibrator v, int amplitude) {
        if (v == null || !v.hasVibrator()) return;
        if (amplitude <= 0) {
            v.cancel();
            return;
        }
        int a = v.hasAmplitudeControl() ? amplitude : VibrationEffect.DEFAULT_AMPLITUDE;
        v.vibrate(VibrationEffect.createOneShot(RUMBLE_MS, a));
    }

    // --- janela -----------------------------------------------------------

    @SuppressWarnings("deprecation")
    private void setupEdgeToEdge(View root) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            getWindow().setDecorFitsSystemWindows(false);
        } else {
            root.setSystemUiVisibility(View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
        }
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(BG);
        // A página não enxerga as barras do sistema nem o teclado: o espaço é reservado aqui.
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            int left, top, right, bottom;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                Insets ime = insets.getInsets(WindowInsets.Type.ime());
                left = bars.left;
                top = bars.top;
                right = bars.right;
                bottom = Math.max(bars.bottom, ime.bottom);
            } else {
                left = insets.getSystemWindowInsetLeft();
                top = insets.getSystemWindowInsetTop();
                right = insets.getSystemWindowInsetRight();
                bottom = insets.getSystemWindowInsetBottom();
            }
            v.setPadding(left, top, right, bottom);
            return insets;
        });
    }

    @SuppressWarnings("deprecation")
    private void setFullscreen(boolean on) {
        immersive = on;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            WindowInsetsController c = getWindow().getInsetsController();
            if (c == null) return;
            if (on) {
                c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                c.hide(WindowInsets.Type.systemBars());
            } else {
                c.show(WindowInsets.Type.systemBars());
            }
        } else {
            int flags = View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION;
            if (on) {
                flags |= View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION;
            }
            getWindow().getDecorView().setSystemUiVisibility(flags);
        }
    }

    private void setupBack() {
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::handleBack);
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        handleBack();
    }

    /** Fecha o que estiver aberto na página (menus, tela cheia); se não tiver nada, vai pro fundo. */
    private void handleBack() {
        if (baseUrl == null) {
            moveTaskToBack(true);
            return;
        }
        web.evaluateJavascript("window.pcontrolBack ? window.pcontrolBack() : false", result -> {
            if (!"true".equals(result)) moveTaskToBack(true);
        });
    }

    // --- WebView ----------------------------------------------------------

    private void setupWebView() {
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setTextZoom(100);
        s.setUserAgentString(s.getUserAgentString() + " PControlApp/1.0");
        CookieManager.getInstance().setAcceptCookie(true);
        web.addJavascriptInterface(new Bridge(), "PControlApp");

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri url = request.getUrl();
                if ("file".equals(url.getScheme())) return false;
                if (baseUrl != null && sameOrigin(url, Uri.parse(baseUrl))) return false;
                // Links de fora abrem no navegador do celular.
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, url));
                } catch (ActivityNotFoundException ignored) {
                }
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (baseUrl != null && url.startsWith(baseUrl) && pendingShare != null) deliverShare();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame() && baseUrl != null) showSetup("lost");
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                // O Android matou o motor da página (falta de memória, travou): sem isto o app
                // inteiro fecha. Recria o WebView e volta para onde estava.
                if (view == web) main.post(MainActivity.this::recreateWebView);
                return true;
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                Intent intent = params.createIntent();
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                try {
                    startActivityForResult(intent, FILE_CHOOSER);
                } catch (ActivityNotFoundException e) {
                    fileCallback = null;
                    return false;
                }
                return true;
            }
        });
    }

    private void recreateWebView() {
        resetPad();  // antes de desmontar: o vídeo (se houver) ainda solta o controle
        stopVideo();  // a página nova pede o vídeo de novo se precisar
        WebView old = web;
        root.removeView(old);
        old.destroy();
        web = new Web(this);
        web.setBackgroundColor(Color.TRANSPARENT);
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setupWebView();
        if (baseUrl != null) loadPc(baseUrl);
        else web.loadUrl(SETUP_URL);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != FILE_CHOOSER || fileCallback == null) return;
        Uri[] result = null;
        if (resultCode == RESULT_OK && data != null) {
            ClipData clip = data.getClipData();
            if (clip != null) {
                result = new Uri[clip.getItemCount()];
                for (int i = 0; i < clip.getItemCount(); i++) result[i] = clip.getItemAt(i).getUri();
            } else if (data.getData() != null) {
                result = new Uri[]{data.getData()};
            }
        }
        fileCallback.onReceiveValue(result);
        fileCallback = null;
    }

    private static boolean sameOrigin(Uri a, Uri b) {
        return a.getHost() != null && a.getHost().equalsIgnoreCase(b.getHost()) && a.getPort() == b.getPort();
    }

    private void showSetup(String mode) {
        resetPad();  // antes de baseUrl/página mudarem
        stopVideo();
        baseUrl = null;
        updateWifiLock();
        if (immersive) setFullscreen(false);
        web.loadUrl(SETUP_URL + "#" + mode);
    }

    private void loadPc(String base) {
        resetPad();  // antes de a página recarregar
        stopVideo();  // a página recarrega (ou é outro PC): ela pede o vídeo de novo se quiser
        baseUrl = base;
        updateWifiLock();
        String token = prefs.getString("token", null);
        if (token != null) setSessionCookie(base, token);
        web.loadUrl(base + "/");
    }

    private void setSessionCookie(String base, String token) {
        CookieManager cm = CookieManager.getInstance();
        cm.setCookie(base, "pc_session=" + token + "; Path=/; Max-Age=7776000; SameSite=Lax");
        cm.flush();
    }

    private void callSetup(String js) {
        main.post(() -> {
            if (baseUrl == null) web.evaluateJavascript(js, null);
        });
    }

    // --- compartilhar ------------------------------------------------------

    private void handleShare(Intent intent) {
        if (intent != null && Intent.ACTION_SEND.equals(intent.getAction())) {
            String text = intent.getStringExtra(Intent.EXTRA_TEXT);
            if (text != null && !text.trim().isEmpty()) pendingShare = text;
            intent.setAction(Intent.ACTION_MAIN);
        }
    }

    private void deliverShare() {
        String text = pendingShare;
        pendingShare = null;
        web.evaluateJavascript("window.pcontrolShare && window.pcontrolShare(" + JSONObject.quote(text) + ")", null);
    }

    // --- achar o PC --------------------------------------------------------

    private static String normalizeAddress(String text) {
        String s = text.trim();
        if (s.isEmpty()) return null;
        if (!s.startsWith("http://") && !s.startsWith("https://")) s = "http://" + s;
        Uri u = Uri.parse(s);
        if (u.getHost() == null || u.getHost().isEmpty()) return null;
        int port = u.getPort() > 0 ? u.getPort() : DEFAULT_PORT;
        return u.getScheme() + "://" + u.getHost() + ":" + port;
    }

    private static boolean isTailscale(String base) {
        String host = Uri.parse(base).getHost();
        if (host == null) return false;
        if (host.endsWith(".ts.net")) return true;
        String[] p = host.split("\\.");
        if (p.length != 4) return false;
        try {
            int a = Integer.parseInt(p[0]), b = Integer.parseInt(p[1]);
            return a == 100 && b >= 64 && b <= 127;
        } catch (NumberFormatException e) {
            return false;
        }
    }

    private static boolean ping(String base, int timeoutMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(base + "/api/ping").openConnection();
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            if (c.getResponseCode() != 200) return false;
            try (InputStream in = c.getInputStream()) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buf = new byte[1024];
                int n;
                while ((n = in.read(buf)) > 0 && out.size() < 4096) out.write(buf, 0, n);
                return out.toString("UTF-8").contains("pcontrol");
            }
        } catch (IOException e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static List<InetAddress> broadcastTargets() {
        List<InetAddress> targets = new ArrayList<>();
        try {
            targets.add(InetAddress.getByName("255.255.255.255"));
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
                    if (ia.getBroadcast() != null && !targets.contains(ia.getBroadcast())) targets.add(ia.getBroadcast());
                }
            }
        } catch (IOException ignored) {
        }
        return targets;
    }

    /** Pergunta na rede "tem algum PControl aí?" e junta as respostas por 2 segundos. */
    private static JSONArray discover() {
        JSONArray found = new JSONArray();
        Set<String> seen = new HashSet<>();
        byte[] question = "PCONTROL_DISCOVER".getBytes(StandardCharsets.US_ASCII);
        try (DatagramSocket socket = new DatagramSocket()) {
            socket.setBroadcast(true);
            socket.setSoTimeout(350);
            List<InetAddress> targets = broadcastTargets();
            long end = System.currentTimeMillis() + 2200;
            int round = 0;
            while (System.currentTimeMillis() < end) {
                if (round++ % 2 == 0 && round < 6) {
                    for (InetAddress t : targets) {
                        try {
                            socket.send(new DatagramPacket(question, question.length, t, DISCOVERY_PORT));
                        } catch (IOException ignored) {
                        }
                    }
                }
                byte[] buf = new byte[1024];
                DatagramPacket packet = new DatagramPacket(buf, buf.length);
                try {
                    socket.receive(packet);
                } catch (SocketTimeoutException e) {
                    continue;
                }
                try {
                    JSONObject answer = new JSONObject(new String(packet.getData(), 0, packet.getLength(), StandardCharsets.UTF_8));
                    if (!"pcontrol".equals(answer.optString("app"))) continue;
                    String url = "http://" + packet.getAddress().getHostAddress() + ":" + answer.optInt("port", DEFAULT_PORT);
                    if (seen.add(url)) found.put(new JSONObject().put("name", answer.optString("name", "PC")).put("url", url));
                } catch (Exception ignored) {
                }
            }
        } catch (IOException ignored) {
        }
        return found;
    }

    /** Tenta o Wi-Fi primeiro, depois o Tailscale; se o IP de casa mudou, procura na rede. */
    private void autoConnect() {
        if (!connecting.compareAndSet(false, true)) return;
        io.execute(() -> {
            try {
                String lan = prefs.getString("lan", null);
                String ts = prefs.getString("tailscale", null);
                if (lan == null && ts == null) {
                    callSetup("onNeedSetup()");
                    return;
                }
                // Testa os dois caminhos ao mesmo tempo: o Wi-Fi tem preferência, mas se ele não
                // responder o Tailscale já está quase pronto (antes eram até 6,5 s em fila).
                callSetup("onStatus('Procurando o PC…')");
                Future<Boolean> lanOk = lan != null ? io.submit(() -> ping(lan, 1500)) : null;
                Future<Boolean> tsOk = ts != null ? io.submit(() -> ping(ts, 5000)) : null;
                if (lanOk != null && waitFor(lanOk, 2000)) {
                    if (tsOk != null) tsOk.cancel(true);
                    main.post(() -> loadPc(lan));
                    return;
                }
                if (tsOk != null) {
                    callSetup("onStatus('Conectando pelo Tailscale…')");
                    if (waitFor(tsOk, 6000)) {
                        main.post(() -> loadPc(ts));
                        return;
                    }
                }
                callSetup("onStatus('Procurando na rede…')");
                JSONArray found = discover();
                if (found.length() > 0) {
                    String host = prefs.getString("host", "");
                    JSONObject pick = found.getJSONObject(0);
                    for (int i = 0; i < found.length(); i++) {
                        if (found.getJSONObject(i).optString("name").equalsIgnoreCase(host)) pick = found.getJSONObject(i);
                    }
                    String url = pick.getString("url");
                    prefs.edit().putString("lan", url).apply();
                    main.post(() -> loadPc(url));
                    return;
                }
                callSetup("onConnectFailed()");
            } catch (Exception e) {
                callSetup("onConnectFailed()");
            } finally {
                connecting.set(false);
            }
        });
    }

    private static boolean waitFor(Future<Boolean> ping, long ms) {
        try {
            return Boolean.TRUE.equals(ping.get(ms, TimeUnit.MILLISECONDS));
        } catch (Exception e) {
            return false;
        }
    }

    /** A página perdeu a conexão: talvez o celular saiu do Wi-Fi. Tenta o outro caminho. */
    private void reconnect() {
        if (!connecting.compareAndSet(false, true)) return;
        io.execute(() -> {
            try {
                String current = baseUrl;
                String lan = prefs.getString("lan", null);
                String ts = prefs.getString("tailscale", null);
                for (String candidate : new String[]{lan, ts}) {
                    if (candidate == null || candidate.equals(current)) continue;
                    if (ping(candidate, candidate.equals(lan) ? 1500 : 5000)) {
                        main.post(() -> loadPc(candidate));
                        return;
                    }
                }
            } finally {
                connecting.set(false);
            }
        });
    }

    // --- Moonlight ------------------------------------------------------------

    private static final String MOONLIGHT = "com.limelight";

    private boolean hasMoonlight() {
        return getPackageManager().getLaunchIntentForPackage(MOONLIGHT) != null;
    }

    /** Abre este PC no Moonlight: a lista de jogos, ou direto a transmissão que já estiver rodando. */
    private void openMoonlight(String uuid, String name) {
        if (!hasMoonlight()) {
            Toast.makeText(this, "Instale o Moonlight para jogar com pouco atraso.", Toast.LENGTH_LONG).show();
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=" + MOONLIGHT)));
            } catch (ActivityNotFoundException e) {
                startActivity(new Intent(Intent.ACTION_VIEW,
                        Uri.parse("https://play.google.com/store/apps/details?id=" + MOONLIGHT)));
            }
            return;
        }
        // O mesmo atalho que o Moonlight cria na tela inicial ("UUID" e "Name" vêm do ShortcutTrampoline dele).
        Intent shortcut = new Intent().setClassName(MOONLIGHT, MOONLIGHT + ".ShortcutTrampoline");
        if (uuid != null && !uuid.isEmpty()) shortcut.putExtra("UUID", uuid);
        if (name != null && !name.isEmpty()) shortcut.putExtra("Name", name);
        if (shortcut.hasExtra("UUID") || shortcut.hasExtra("Name")) {
            try {
                startActivity(shortcut);
                return;
            } catch (ActivityNotFoundException | SecurityException ignored) {
                // Versão do Moonlight sem o atalho: abre normal.
            }
        }
        startActivity(getPackageManager().getLaunchIntentForPackage(MOONLIGHT));
    }

    // --- vídeo rápido -----------------------------------------------------------

    /*
     * O PC manda H.264 pelo /ws/video; o VideoStream recebe, o VideoDecoder (MediaCodec) desenha
     * numa SurfaceView que fica ATRÁS do WebView (índice 0 no root). A página continua com toda a
     * interface, o toque e o cursor; ela só deixa transparente o pedaço onde o vídeo aparece e
     * informa onde ele fica (videoRect). Tudo aqui roda na thread principal.
     */

    private VideoStream video() {
        if (video == null) {
            videoDecoder = new VideoDecoder();
            video = new VideoStream(videoDecoder, new VideoStream.Platform() {
                @Override
                public void post(Runnable task) {
                    main.post(task);
                }

                @Override
                public void boostThread() {
                    VideoDecoder.boost();
                }

                @Override
                public void log(String msg) {
                    Log.i("PControl", msg);
                }

                @Override
                public String cookie(String url) {
                    return CookieManager.getInstance().getCookie(url);
                }

                @Override
                public double refreshRate() {
                    Display d = display();
                    return d != null ? d.getRefreshRate() : 60;
                }

                @Override
                public String model() {
                    return Build.MANUFACTURER + " " + Build.MODEL;
                }

                @Override
                public int sdk() {
                    return Build.VERSION.SDK_INT;
                }

                @Override
                public void extraInfo(Map<String, Object> info) {
                    Map<String, Object> w = wifiInfo();
                    if (w != null) info.put("wifi", w);
                }
            }, new VideoStream.Listener() {
                @Override
                public void onActive(boolean active) {
                    if (!active) {
                        stopRumble();
                        padRouter.sync(0);  // sem vídeo: o controle volta pela página
                        applyFrameRate(false);  // antes de a superfície sumir
                    }
                    videoActive = active;
                    updateVideoView();
                    setVideoDisplayMode(active);
                    watchDisplay(active);
                    if (active) {
                        applyFrameRate(true);
                        refreshInfoSoon();
                    }
                    updateWifiLock();
                }

                @Override
                public void onState(String state) {
                    pageVideo("{\"t\":\"state\",\"state\":" + JSONObject.quote(state) + "}");
                }

                @Override
                public void onSize(int width, int height) {
                    videoW = width;
                    videoH = height;
                    // Tamanho novo (o PC trocou de faixa): o retângulo da página não muda, o compositor escala.
                    if (videoView != null) videoView.getHolder().setFixedSize(width, height);
                    refreshInfoSoon();
                    pageVideo("{\"t\":\"size\",\"w\":" + width + ",\"h\":" + height + "}");
                }

                @Override
                public void onStats(String json) {
                    pageVideo(mergeAudio(json));
                }

                @Override
                public void onFallback(String msg) {
                    pageVideo("{\"t\":\"fallback\",\"msg\":" + JSONObject.quote(msg) + "}");
                }

                @Override
                public void onRumble(double left, double right) {
                    rumble(left, right);
                    pageVideo("{\"t\":\"rumble\",\"l\":" + left + ",\"r\":" + right + "}");
                }

                @Override
                public void onPad(String json) {
                    pageVideo(json);
                }

                @Override
                public void onPadPath() {
                    try {
                        padRouter.sync(padEpoch());
                    } catch (RuntimeException e) {
                        Log.w("PControl", "controle: " + e);
                    }
                }
            });
        }
        if (audioPlayer == null) {
            // Som do PC pelo mesmo socket do vídeo; as medidas vão junto das estatísticas do PC (aud).
            audioPlayer = new AudioPlayer(this, main, (lat, buf, target, under) -> {
                audMs = lat;
                audBuf = buf;
                audTarget = target;
                audUnder = under;
                audAt = System.nanoTime();
            });
            video.setAudio(audioPlayer);
        }
        return video;
    }

    private AudioPlayer audioPlayer;
    // Últimas medidas do som (principal), somadas ao "aud" das estatísticas do PC.
    private double audMs;
    private int audBuf, audTarget;
    private long audUnder, audAt;

    /**
     * WebView que não deixa o teclado do celular ocupar a tela toda na horizontal (o "modo
     * extraído" do Gboard tapa o vídeo e o painel de teclas): o teclado fica só embaixo.
     */
    static final class Web extends WebView {
        Web(android.content.Context c) {
            super(c);
        }

        @Override
        public InputConnection onCreateInputConnection(EditorInfo out) {
            InputConnection ic = super.onCreateInputConnection(out);
            out.imeOptions |= EditorInfo.IME_FLAG_NO_EXTRACT_UI | EditorInfo.IME_FLAG_NO_FULLSCREEN;
            return ic;
        }
    }

    /** Estatísticas do PC + o som medido aqui: aud.ms (chegada -> alto-falante) e aud.buf (fila), em ms. */
    private String mergeAudio(String json) {
        if (audAt == 0 || System.nanoTime() - audAt > 3_000_000_000L) return json;  // sem som agora
        try {
            JSONObject o = new JSONObject(json);
            JSONObject aud = o.optJSONObject("aud");
            if (aud == null) {
                aud = new JSONObject();
                o.put("aud", aud);
            }
            aud.put("ms", Math.round(audMs * 10) / 10.0);
            aud.put("buf", audBuf);
            aud.put("target", audTarget);
            aud.put("under", audUnder);
            return o.toString();
        } catch (Exception e) {
            return json;
        }
    }

    private void pageVideo(String json) {
        if (web != null && baseUrl != null) {
            web.evaluateJavascript("window.pcontrolVideo && window.pcontrolVideo(" + json + ")", null);
        }
    }

    private void startVideo(String json) {
        if (baseUrl == null) return;
        int monitor, fps, bitrate;
        boolean audio;
        String net;
        try {
            JSONObject o = new JSONObject(json);
            monitor = o.optInt("monitor", 0);
            fps = o.optInt("fps", 60);
            bitrate = (int) Math.min(Integer.MAX_VALUE, Math.max(0, o.optLong("bitrate", 20_000_000)));
            audio = o.optBoolean("audio", true);
            net = o.optString("net", "good");
        } catch (Exception e) {
            Log.w("PControl", "vídeo: videoStart inválido: " + json);
            return;
        }
        Uri u = Uri.parse(baseUrl);
        String host = u.getHost();
        if (host == null) return;
        if (!"http".equalsIgnoreCase(u.getScheme())) {
            pageVideo("{\"t\":\"fallback\",\"msg\":" + JSONObject.quote("O vídeo rápido só funciona com http.") + "}");
            return;
        }
        int port = u.getPort() > 0 ? u.getPort() : 80;
        setVideoFps(fps);
        video().start(host, port, baseUrl, monitor, fps, bitrate, audio, net);
    }

    private void configVideo(String json) {
        if (video == null) return;
        try {
            // Campo ausente = mantém o atual (a página pode mandar só "net" ou só "audio").
            JSONObject o = new JSONObject(json);
            VideoStream.Params cur = video.currentParams();
            int fps = o.optInt("fps", cur.fps);
            int bitrate = (int) Math.min(Integer.MAX_VALUE, Math.max(0, o.optLong("bitrate", cur.bitrate)));
            setVideoFps(fps);
            video.config(fps, bitrate, o.optBoolean("audio", cur.audio), o.optString("net", cur.net));
        } catch (Exception e) {
            Log.w("PControl", "vídeo: videoConfig inválido: " + json);
        }
    }

    private void stopVideo() {
        if (video != null) video.stop();
    }

    /** Posição do vídeo em px CSS relativos ao WebView; w <= 0 esconde. Aceita margem negativa (zoom). */
    private void placeVideo(double x, double y, double w, double h, double dpr) {
        // Qualquer retângulo da página vale: "Ajustar" (com barras), "Preencher" (maior que a área,
        // com bordas negativas; o que sobra é recortado pela janela) e "Esticar" (outra proporção).
        int[] px = VideoStream.pixelRect(x, y, w, h, dpr);
        int l = px[0], t = px[1], vw = px[2], vh = px[3];
        if (l == rectL && t == rectT && vw == rectW && vh == rectH) return;
        rectL = l;
        rectT = t;
        rectW = vw;
        rectH = vh;
        updateVideoView();
    }

    /** Mostra a SurfaceView só com vídeo ligado e um lugar válido; GONE destrói a superfície. */
    private void updateVideoView() {
        boolean show = videoActive && rectW > 0 && rectH > 0;
        if (videoView == null) {
            if (!show) return;
            createVideoView();
        }
        if (show) {
            FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) videoView.getLayoutParams();
            if (lp.width != rectW || lp.height != rectH || lp.leftMargin != rectL || lp.topMargin != rectT) {
                lp.width = rectW;
                lp.height = rectH;
                lp.leftMargin = rectL;
                lp.topMargin = rectT;
                lp.gravity = Gravity.TOP | Gravity.LEFT;
                videoView.setLayoutParams(lp);
            }
        }
        int vis = show ? View.VISIBLE : View.GONE;
        if (videoView.getVisibility() != vis) videoView.setVisibility(vis);
    }

    private void createVideoView() {
        videoView = new SurfaceView(this);
        videoView.setVisibility(View.GONE);
        SurfaceHolder holder = videoView.getHolder();
        if (videoW > 0) holder.setFixedSize(videoW, videoH);
        holder.addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder h) {
                videoDecoder.setSurface(h.getSurface());
                applyFrameRate(videoActive);
                if (video != null) video.surfaceReady();
            }

            @Override
            public void surfaceChanged(SurfaceHolder h, int format, int width, int height) {
                // A mesma superfície continua valendo; o compositor ajusta a escala.
            }

            @Override
            public void surfaceDestroyed(SurfaceHolder h) {
                videoDecoder.setSurface(null);  // síncrono: o codec solta a superfície antes de voltar
            }
        });
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(Math.max(rectW, 1), Math.max(rectH, 1),
                Gravity.TOP | Gravity.LEFT);
        lp.leftMargin = rectL;
        lp.topMargin = rectT;
        root.addView(videoView, 0, lp);  // atrás do WebView
    }

    @SuppressWarnings("deprecation")
    // --- taxa da tela e diagnóstico do Wi-Fi ---------------------------------------------

    /*
     * Xiaomi/HyperOS e outros deixam o app em 60 Hz mesmo com preferredDisplayModeId. Com o
     * setFrameRate (API 30+) a superfície do vídeo diz ao sistema que o conteúdo tem fps fixo, e
     * ele sobe a tela para 90/120 Hz. O info leva a taxa REAL (o PC limita o fps a ela) e é
     * mandado de novo quando a tela muda.
     */
    private int videoFps = 60;

    private void setVideoFps(int fps) {
        int f = Math.max(10, Math.min(240, fps));
        if (f == videoFps) return;
        videoFps = f;
        if (videoActive) applyFrameRate(true);
    }

    /** Pede (ou desfaz, com false) a taxa do vídeo na superfície. Nunca lança. */
    private void applyFrameRate(boolean on) {
        if (Build.VERSION.SDK_INT < 30 || videoView == null) return;
        try {
            Surface s = videoView.getHolder().getSurface();
            if (s == null || !s.isValid()) return;
            float rate = on ? videoFps : 0f;
            if (Build.VERSION.SDK_INT >= 31) {
                s.setFrameRate(rate, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE, Surface.CHANGE_FRAME_RATE_ALWAYS);
            } else {
                s.setFrameRate(rate, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE);
            }
            if (on) Log.i("PControl", "vídeo: superfície pede " + videoFps + " Hz");
        } catch (RuntimeException e) {
            Log.w("PControl", "vídeo: setFrameRate falhou: " + e);
        }
    }

    private final Runnable infoRefresh = () -> {
        if (videoActive && video != null) video.infoChanged();
    };

    /** O modo da tela leva um tempo para trocar: confere a taxa real em 0,5 s e 1,5 s. */
    private void refreshInfoSoon() {
        main.removeCallbacks(infoRefresh);
        main.postDelayed(infoRefresh, 500);
        main.postDelayed(infoRefresh, 1500);
    }

    private boolean watchingDisplay;
    private final DisplayManager.DisplayListener displayListener = new DisplayManager.DisplayListener() {
        @Override
        public void onDisplayAdded(int displayId) {
        }

        @Override
        public void onDisplayRemoved(int displayId) {
        }

        @Override
        public void onDisplayChanged(int displayId) {
            if (videoActive && video != null) video.infoChanged();  // só manda se a taxa mudou de fato
        }
    };

    private void watchDisplay(boolean on) {
        if (on == watchingDisplay) return;
        try {
            DisplayManager dm = (DisplayManager) getSystemService(DISPLAY_SERVICE);
            if (on) dm.registerDisplayListener(displayListener, main);
            else dm.unregisterDisplayListener(displayListener);
            watchingDisplay = on;
        } catch (RuntimeException e) {
            Log.w("PControl", "vídeo: sem aviso de mudança da tela: " + e);
        }
    }

    /**
     * Frequência, velocidade do enlace e sinal do Wi-Fi (para o PC entender a rede). Não pede
     * permissão de localização: sem ela o Android esconde só o nome da rede, não estes números.
     * null fora do Wi-Fi (dados móveis/Tailscale) ou se o Android não informar. Qualquer thread.
     */
    @SuppressWarnings("deprecation")
    private Map<String, Object> wifiInfo() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wm == null) return null;
            WifiInfo w = wm.getConnectionInfo();
            if (w == null) return null;
            int mhz = w.getFrequency(), mbps = w.getLinkSpeed(), rssi = w.getRssi();
            if (mhz <= 0 || rssi <= -127 || rssi >= 0) return null;
            Map<String, Object> m = new java.util.LinkedHashMap<>();
            m.put("mhz", mhz);
            if (mbps > 0) m.put("mbps", mbps);
            m.put("rssi", rssi);
            if (Build.VERSION.SDK_INT >= 29) {
                int rx = w.getRxLinkSpeedMbps();  // do roteador para o celular: o sentido do vídeo
                if (rx > 0) m.put("rxmbps", rx);
            }
            return m;
        } catch (RuntimeException e) {
            return null;
        }
    }

    private Display display() {
        try {
            return Build.VERSION.SDK_INT >= Build.VERSION_CODES.R ? getDisplay() : getWindowManager().getDefaultDisplay();
        } catch (RuntimeException e) {
            return null;
        }
    }

    /** O modo de tela com a maior taxa de atualização na resolução atual (null se não der). */
    private Display.Mode bestMode(Display d) {
        Display.Mode cur = d.getMode();
        Display.Mode best = cur;
        for (Display.Mode m : d.getSupportedModes()) {
            if (m.getPhysicalWidth() == cur.getPhysicalWidth() && m.getPhysicalHeight() == cur.getPhysicalHeight()
                    && m.getRefreshRate() > best.getRefreshRate() + 0.5f) {
                best = m;
            }
        }
        return best;
    }

    /** Durante o vídeo, pede a maior taxa de atualização da tela (menos atraso); depois devolve. */
    private void setVideoDisplayMode(boolean on) {
        try {
            WindowManager.LayoutParams lp = getWindow().getAttributes();
            if (on) {
                Display d = display();
                if (d == null) return;
                Display.Mode best = bestMode(d);
                if (savedModeId < 0) savedModeId = lp.preferredDisplayModeId;
                if (lp.preferredDisplayModeId != best.getModeId()) {
                    lp.preferredDisplayModeId = best.getModeId();
                    getWindow().setAttributes(lp);
                    Log.i("PControl", "vídeo: tela em " + best.getRefreshRate() + " Hz");
                }
            } else if (savedModeId >= 0) {
                if (lp.preferredDisplayModeId != savedModeId) {
                    lp.preferredDisplayModeId = savedModeId;
                    getWindow().setAttributes(lp);
                }
                savedModeId = -1;
            }
        } catch (RuntimeException e) {
            Log.w("PControl", "vídeo: não consegui mudar o modo da tela", e);
        }
    }

    /** {"decoder","lowLatency","hz","maxFps"}: o que este celular consegue mostrar. */
    private String videoInfo() {
        String decoder = null;
        boolean lowLatency = false;
        double hz = 60;
        int maxFps = 60;
        try {
            List<String> names = VideoDecoder.candidates(1920, 1080);
            if (!names.isEmpty()) decoder = names.get(0);
            Display d = display();
            float best = 60;
            if (d != null) {
                hz = d.getRefreshRate();
                best = bestMode(d).getRefreshRate();
            }
            if (decoder != null) {
                lowLatency = VideoDecoder.supportsLowLatency(decoder) || decoder.endsWith(".low_latency");
                for (int fps : new int[]{120, 90, 60}) {
                    if (fps <= best + 1 && VideoDecoder.rateOk(decoder, 1920, 1080, fps)) {
                        maxFps = fps;
                        break;
                    }
                }
            }
        } catch (RuntimeException e) {
            Log.w("PControl", "vídeo: videoInfo falhou", e);
        }
        try {
            return new JSONObject()
                    .put("decoder", decoder == null ? JSONObject.NULL : decoder)
                    .put("lowLatency", lowLatency)
                    .put("hz", Math.round(hz * 100) / 100.0)
                    .put("maxFps", maxFps)
                    .toString();
        } catch (Exception e) {
            return "{\"decoder\":null,\"lowLatency\":false,\"hz\":60.0,\"maxFps\":60}";
        }
    }

    /** Roda na principal sem nunca derrubar o app por causa do vídeo. */
    private void onMain(Runnable task) {
        main.post(() -> {
            try {
                task.run();
            } catch (RuntimeException e) {
                Log.w("PControl", "vídeo: erro", e);
            }
        });
    }

    // --- ponte com a página ------------------------------------------------

    private class Bridge {
        // --- vídeo rápido (veja a seção "vídeo rápido") ---

        /** Existe decodificador H.264? Rápido: a lista é lida uma vez só. */
        @JavascriptInterface
        public boolean videoSupported() {
            try {
                return VideoDecoder.supported();
            } catch (RuntimeException e) {
                return false;
            }
        }

        @JavascriptInterface
        public String videoInfo() {
            return MainActivity.this.videoInfo();
        }

        @JavascriptInterface
        public void videoStart(String json) {
            onMain(() -> startVideo(json));
        }

        @JavascriptInterface
        public void videoConfig(String json) {
            onMain(() -> configVideo(json));
        }

        @JavascriptInterface
        public void videoStop() {
            onMain(MainActivity.this::stopVideo);
        }

        @JavascriptInterface
        public void videoRect(double x, double y, double w, double h, double dpr) {
            onMain(() -> placeVideo(x, y, w, h, dpr));
        }

        @JavascriptInterface
        public String getState() {
            try {
                return new JSONObject()
                        .put("lan", prefs.getString("lan", null))
                        .put("tailscale", prefs.getString("tailscale", null))
                        .put("host", prefs.getString("host", null))
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        @JavascriptInterface
        public void autoConnect() {
            MainActivity.this.autoConnect();
        }

        @JavascriptInterface
        public void discover() {
            io.execute(() -> {
                JSONArray found = MainActivity.discover();
                callSetup("onDiscovered(" + found + ")");
            });
        }

        @JavascriptInterface
        public void useAddress(String address) {
            String base = normalizeAddress(address);
            if (base == null) {
                callSetup("onConnectFailed('Endereço inválido.')");
                return;
            }
            io.execute(() -> {
                callSetup("onStatus('Testando " + base + "…')");
                if (!ping(base, isTailscale(base) ? 6000 : 3000)) {
                    callSetup("onConnectFailed('O PC não respondeu nesse endereço.')");
                    return;
                }
                prefs.edit().putString(isTailscale(base) ? "tailscale" : "lan", base).apply();
                main.post(() -> loadPc(base));
            });
        }

        @JavascriptInterface
        public void forget() {
            prefs.edit().clear().apply();
            CookieManager.getInstance().removeAllCookies(null);
        }

        @JavascriptInterface
        public void back() {
            main.post(() -> {
                if (baseUrl == null) autoConnect();
            });
        }

        @JavascriptInterface
        public void connected(String json) {
            try {
                JSONObject o = new JSONObject(json);
                SharedPreferences.Editor e = prefs.edit();
                if (!o.isNull("lan")) e.putString("lan", o.getString("lan"));
                if (!o.isNull("tailscale")) e.putString("tailscale", o.getString("tailscale"));
                if (!o.isNull("host")) e.putString("host", o.getString("host"));
                e.apply();
            } catch (Exception ignored) {
            }
        }

        @JavascriptInterface
        public void saveToken(String token) {
            prefs.edit().putString("token", token).apply();
            // O mesmo login vale para o endereço do Wi-Fi e o do Tailscale.
            main.post(() -> {
                for (String key : new String[]{"lan", "tailscale"}) {
                    String base = prefs.getString(key, null);
                    if (base != null) setSessionCookie(base, token);
                }
            });
        }

        @JavascriptInterface
        public void clearToken() {
            prefs.edit().remove("token").apply();
            CookieManager.getInstance().removeAllCookies(null);
        }

        @JavascriptInterface
        public void openSettings() {
            main.post(() -> showSetup("settings"));
        }

        @JavascriptInterface
        public void reconnect() {
            MainActivity.this.reconnect();
        }

        @JavascriptInterface
        public void setImmersive(boolean on) {
            main.post(() -> setFullscreen(on));
        }

        /** A página avisa quando a tela do PC está aberta (aí vale o Wi-Fi de baixa latência). */
        @JavascriptInterface
        public void setLowLatency(boolean on) {
            main.post(() -> {
                // Tela do PC fechada: solta o controle ANTES de wantLowLatency mudar (pela página e,
                // com o vídeo ligado, pelo vídeo; o stop do vídeo ainda manda pad-off antes do close).
                if (!on && wantLowLatency) resetPad();
                wantLowLatency = on;
                updateWifiLock();
            });
        }

        @JavascriptInterface
        public boolean hasMoonlight() {
            return MainActivity.this.hasMoonlight();
        }

        @JavascriptInterface
        public void openMoonlight(String uuid, String name) {
            main.post(() -> MainActivity.this.openMoonlight(uuid, name));
        }

        @JavascriptInterface
        public void download(String url, String name) {
            main.post(() -> {
                try {
                    String safe = name.replaceAll("[\\\\/:*?\"<>|]", "_");
                    DownloadManager.Request r = new DownloadManager.Request(Uri.parse(url));
                    String cookie = CookieManager.getInstance().getCookie(url);
                    if (cookie != null) r.addRequestHeader("Cookie", cookie);
                    r.setTitle(safe);
                    r.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    r.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, safe);
                    ((DownloadManager) getSystemService(DOWNLOAD_SERVICE)).enqueue(r);
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Não deu para baixar: " + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            });
        }
    }
}
