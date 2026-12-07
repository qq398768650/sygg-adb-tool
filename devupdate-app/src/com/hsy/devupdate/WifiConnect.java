package com.hsy.devupdate;

import android.content.Context;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.net.wifi.WifiNetworkSuggestion;
import android.os.Handler;
import android.os.Looper;

import java.util.Collections;

/**
 * 提交 WiFi 账号并轮询是否连上。
 *
 * 走 WifiNetworkSuggestion（Android 10+，普通 App 就能用，不需要 Device Owner）：
 * 提交后系统可能弹一次「是否允许连接到建议的网络」，按确认即可。
 */
public class WifiConnect {

    public interface Callback {
        /** 结束时回调一次；ok=false 时 msg 是给人看的中文原因。 */
        void onResult(boolean ok, String msg);
    }

    private final Context ctx;
    private final Handler ui = new Handler(Looper.getMainLooper());

    private WifiNetworkSuggestion submitted;
    private boolean running;
    private int tries;
    private String ssid;
    private String pwd;
    private boolean open;
    private Callback cb;

    public WifiConnect(Context ctx) {
        this.ctx = ctx.getApplicationContext();
    }

    public boolean isRunning() {
        return running;
    }

    /** 当前已连的 WiFi 名称，读不到返回空串。 */
    @SuppressWarnings("deprecation")
    public static String currentSsid(Context ctx) {
        try {
            WifiManager wifi = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            if (wifi == null) return "";
            WifiInfo info = wifi.getConnectionInfo();
            if (info == null || info.getSSID() == null) return "";
            String s = info.getSSID();
            if (s.startsWith("\"") && s.endsWith("\"") && s.length() > 1) {
                s = s.substring(1, s.length() - 1);
            }
            if ("<unknown ssid>".equals(s) || "0x".equals(s)) return "";
            return s;
        } catch (Exception e) {
            return "";
        }
    }

    /** 当前是不是**真正**连在这个 SSID 上：SSID 匹配且 supplicant 已完成。
     *  只看 SSID 会把「连接中 / 密码错但还挂着旧网络」当成连上。 */
    @SuppressWarnings("deprecation")
    public static boolean isConnectedTo(Context ctx, String target) {
        if (target == null || target.isEmpty()) return false;
        try {
            WifiManager wifi = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            if (wifi == null) return false;
            WifiInfo info = wifi.getConnectionInfo();
            if (info == null || info.getSSID() == null) return false;
            String s = info.getSSID();
            if (s.startsWith("\"") && s.endsWith("\"") && s.length() > 1) {
                s = s.substring(1, s.length() - 1);
            }
            if (!target.equals(s)) return false;
            return info.getSupplicantState() == android.net.wifi.SupplicantState.COMPLETED;
        } catch (Exception e) {
            return false;
        }
    }

    /** 删掉该 SSID 已保存的旧配置，确保这次输入的密码被真正验证（有 adbd 才行）。 */
    private static void forgetSaved(String target) {
        if (target == null || target.isEmpty()) return;
        try {
            String out = AdbLocal.shell("cmd wifi list-networks", 6000);
            if (out == null) return;
            String want = target.trim();
            for (String line : out.split("\n")) {
                String t = line.trim();
                if (t.isEmpty() || t.startsWith("Network Id")) continue;
                String[] parts = t.split("\\s+");
                String name = parts.length >= 2 ? parts[1] : "";
                // SSID 含空格时 split 会切错，退回固定列宽（第 13~42 列是 SSID）
                if (!want.equals(name) && line.length() > 42) {
                    name = line.substring(13, 42).trim();
                }
                if (want.equals(name) && parts.length >= 1) {
                    AdbLocal.shell("cmd wifi forget-network " + parts[0], 5000);
                    android.util.Log.i("WifiConnect", "forget " + parts[0] + " (" + want + ")");
                    return;
                }
            }
        } catch (Exception ignored) { }
    }

    /** 开始连接；已经有连接在进行时直接返回 false。 */
    public boolean connect(String ssid, String pass, boolean open, Callback cb) {
        if (running) return false;
        // 当前就连在这个网络上：直接算成功，别再 forget/重连（会白白断开一次）
        if (isConnectedTo(ctx, ssid)) {
            cb.onResult(true, "当前已经连在 " + ssid);
            return true;
        }
        final WifiManager wifi = (WifiManager) ctx.getSystemService(Context.WIFI_SERVICE);
        if (wifi == null) {
            cb.onResult(false, "WiFi 服务不可用");
            return false;
        }
        this.ssid = ssid;
        this.pwd = pass == null ? "" : pass;
        this.open = open;
        this.cb = cb;
        this.tries = 0;
        this.running = true;

        if (!wifi.isWifiEnabled()) {
            try { wifi.setWifiEnabled(true); } catch (Exception ignored) {}
        }

        // 有本地 adbd 时直接用 shell 命令真正切网（快、不弹系统框）。
        // 没 adbd 才退回 WifiNetworkSuggestion —— 普通 App 的 wifi.disconnect() 在 Android 10+
        // 不生效，已经连着别的网络时建议网络不会被系统选中（「一直连不上」的老根因）。
        new Thread(new Runnable() {
            @Override public void run() {
                boolean viaAdb = false;
                try {
                    String q = quote(WifiConnect.this.ssid);
                    // 有旧配置就先删，否则系统拿旧密码连上会被误判成「这次密码正确」
                    forgetSaved(WifiConnect.this.ssid);
                    String cmd = open
                            ? "cmd wifi connect-network " + q + " open"
                            : "cmd wifi connect-network " + q + " wpa2 " + quote(WifiConnect.this.pwd);
                    String out = AdbLocal.shell(cmd, 8000);
                    viaAdb = out != null;       // null = 本机没有 adbd / 需要认证
                    android.util.Log.i("WifiConnect", "adb " + cmd + " -> " + out);
                } catch (Exception e) {
                    android.util.Log.w("WifiConnect", "adb connect-network 失败: " + e);
                }
                if (!viaAdb) submitSuggestion(wifi);
                ui.postDelayed(pollTask, 800);
            }
        }, "wifi-connect").start();
        return true;
    }

    /** 提交系统建议（没开 adb 端口时的兜底路径）。 */
    private void submitSuggestion(WifiManager wifi) {
        try {
            WifiNetworkSuggestion.Builder builder = new WifiNetworkSuggestion.Builder().setSsid(ssid);
            if (!open) builder.setWpa2Passphrase(pwd);
            WifiNetworkSuggestion s = builder.build();
            int status = wifi.addNetworkSuggestions(Collections.singletonList(s));
            if (status == WifiManager.STATUS_NETWORK_SUGGESTIONS_SUCCESS
                    || status == WifiManager.STATUS_NETWORK_SUGGESTIONS_ERROR_ADD_DUPLICATE) {
                submitted = s;
            }
            // 断开当前网络，逼系统按新的建议重选（多数机型不生效，只当尽力而为）
            try { wifi.disconnect(); } catch (Exception ignored) {}
        } catch (Exception e) {
            android.util.Log.w("WifiConnect", "提交建议失败: " + e);
        }
    }

    /** shell 单引号转义，SSID/密码里带空格或特殊字符也不会拆错。 */
    private static String quote(String s) {
        if (s == null) s = "";
        return "'" + s.replace("'", "'\\''") + "'";
    }

    /** 停止轮询并撤回建议，系统就不会一直拿错密码重试。 */
    public void cancel() {
        if (!running) return;
        ui.removeCallbacks(pollTask);
        removeSuggestion();
        running = false;
        if (cb != null) cb.onResult(false, "已取消");
        cb = null;
    }

    /** 正在连的 SSID（界面显示进度用）。 */
    public String target() {
        return ssid;
    }

    public int elapsedSeconds() {
        return Math.round(tries * 0.8f);
    }

    /** 连接成功后记住密码（下次扫码/重连同一 WiFi 时可以预填）。 */
    private void savePwd() {
        try {
            ctx.getSharedPreferences("wifi_pwd", Context.MODE_PRIVATE).edit()
                    .putString("pwd_" + ssid, pwd).apply();
        } catch (Exception ignored) { }
    }

    private final Runnable pollTask = new Runnable() {
        @Override
        public void run() {
            if (!running) return;
            tries++;
            if (isConnectedTo(ctx, ssid)) {
                savePwd();
                finish(true, "已连接 " + ssid);
                return;
            }
            if (tries > 38) {     // 800ms × 38 ≈ 30 秒
                finish(false, "30 秒内没连上。可能密码不对、不在范围内，或热点有客户端隔离。");
                return;
            }
            ui.postDelayed(this, 800);
        }
    };

    private void removeSuggestion() {
        if (submitted == null) return;
        try {
            WifiManager wifi = (WifiManager) ctx.getSystemService(Context.WIFI_SERVICE);
            if (wifi != null) wifi.removeNetworkSuggestions(Collections.singletonList(submitted));
        } catch (Exception ignored) {}
        submitted = null;
    }

    private void finish(boolean ok, String msg) {
        ui.removeCallbacks(pollTask);
        if (!ok) removeSuggestion();
        running = false;
        Callback c = cb;
        cb = null;
        if (c != null) c.onResult(ok, msg);
    }
}
