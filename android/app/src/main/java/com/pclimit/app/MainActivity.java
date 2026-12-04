package com.pclimit.app;

import android.app.Activity;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.os.Bundle;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.HashSet;
import java.util.Set;

/**
 * PCLimit phone app. Shows a setup screen to find/pair with the PC, then
 * displays the PCLimit control panel served by the PC.
 */
public class MainActivity extends Activity {

    private static final String SETUP = "file:///android_asset/setup.html";
    private static final int DISCOVERY_PORT = 8766;
    private static final byte[] MAGIC = "PCLIMIT_DISCOVER".getBytes(StandardCharsets.US_ASCII);

    private WebView web;
    private SharedPreferences prefs;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences("pclimit", MODE_PRIVATE);

        web = new WebView(this);
        web.setBackgroundColor(Color.BLACK);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);

        web.addJavascriptInterface(new Bridge(), "PCLimitApp");
        web.setAlpha(0f);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                view.animate().alpha(1f).setDuration(260).start();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame() && !req.getUrl().toString().startsWith("file:")) {
                    go(SETUP + "#offline");
                }
            }
        });

        String saved = prefs.getString("url", null);
        web.loadUrl(saved == null ? SETUP : saved);
    }

    @Override
    public void onBackPressed() {
        moveTaskToBack(true);
    }

    /** Fades the current page out, then loads the next one (it fades in when ready). */
    private void go(String url) {
        runOnUiThread(() -> web.animate().alpha(0f).setDuration(160)
                .withEndAction(() -> web.loadUrl(url)).start());
    }

    private void js(String code) {
        runOnUiThread(() -> web.evaluateJavascript(code, null));
    }

    private class Bridge {

        @JavascriptInterface
        public void connect(String url) {
            prefs.edit().putString("url", url).apply();
            go(url);
        }

        @JavascriptInterface
        public String savedUrl() {
            return prefs.getString("url", "");
        }

        @JavascriptInterface
        public void changePc() {
            go(SETUP);
        }

        @JavascriptInterface
        public void discover() {
            new Thread(() -> {
                JSONArray found = new JSONArray();
                Set<String> seen = new HashSet<>();
                try (DatagramSocket sock = new DatagramSocket()) {
                    sock.setBroadcast(true);
                    sock.setSoTimeout(1800);
                    DatagramPacket out = new DatagramPacket(MAGIC, MAGIC.length,
                            InetAddress.getByName("255.255.255.255"), DISCOVERY_PORT);
                    sock.send(out);
                    sock.send(out);
                    byte[] buf = new byte[512];
                    while (true) {
                        DatagramPacket in = new DatagramPacket(buf, buf.length);
                        try {
                            sock.receive(in);
                        } catch (SocketTimeoutException e) {
                            break;
                        }
                        String host = in.getAddress().getHostAddress();
                        if (!seen.add(host)) continue;
                        try {
                            JSONObject r = new JSONObject(new String(in.getData(), 0, in.getLength(),
                                    StandardCharsets.UTF_8));
                            if (!"pclimit".equals(r.optString("app"))) continue;
                            JSONObject pc = new JSONObject();
                            pc.put("host", host);
                            pc.put("port", r.optInt("port", 8765));
                            pc.put("name", r.optString("name", host));
                            found.put(pc);
                        } catch (Exception ignored) {
                        }
                    }
                } catch (Exception e) {
                    js("onDiscovered([], " + JSONObject.quote(String.valueOf(e.getMessage())) + ")");
                    return;
                }
                js("onDiscovered(" + found + ", null)");
            }).start();
        }
    }
}
