package app.openmuse.harness;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

/**
 * The phone app is a window onto the harness running on your PC. It opens the harness over Tailscale
 * (http://100.x.y.z:8501) with the access key from Settings → Phone app; the agent, its browser, OpenClaw and
 * your data all stay on the PC.
 */
public class MainActivity extends Activity {
    private static final String PREFS = "harness";
    private static final int PICK_FILE = 1;
    private static final int ASK_MIC = 2;

    private static final int NYX = Color.parseColor("#16130F");
    private static final int CARD = Color.parseColor("#201A14");
    private static final int PAPYRUS = Color.parseColor("#F2E8D5");
    private static final int MUTED = Color.parseColor("#B3A68C");
    private static final int GOLD = Color.parseColor("#D4A84B");
    private static final int TERRA = Color.parseColor("#B4502A");

    private WebView web;
    private ValueCallback<Uri[]> fileCallback;
    private PermissionRequest pendingMic;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        if (!saveFromLink(getIntent() != null ? getIntent().getData() : null) && baseUrl().isEmpty()) {
            showSetup(null);
        } else {
            showHarness();
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (saveFromLink(intent.getData())) {
            showHarness();  // scanned a new QR code while the app was open
        }
    }

    // ------------------------------------------------------------------ connection settings
    private SharedPreferences prefs() {
        return getSharedPreferences(PREFS, MODE_PRIVATE);
    }

    private String baseUrl() {
        return prefs().getString("url", "");
    }

    private String key() {
        return prefs().getString("key", "");
    }

    /** Accepts novaharness://connect?url=…&key=… or http://100.x.y.z:8501/?key=… . True if it saved one. */
    private boolean saveFromLink(Uri uri) {
        if (uri == null) return false;
        String url, key;
        if ("novaharness".equals(uri.getScheme())) {
            url = uri.getQueryParameter("url");
            key = uri.getQueryParameter("key");
        } else if ("http".equals(uri.getScheme()) || "https".equals(uri.getScheme())) {
            key = uri.getQueryParameter("key");
            url = uri.getScheme() + "://" + uri.getAuthority() + "/";
        } else {
            return false;
        }
        if (url == null || url.isEmpty() || key == null || key.isEmpty()) return false;
        if (!url.endsWith("/")) url += "/";
        prefs().edit().putString("url", url).putString("key", key).apply();
        return true;
    }

    private String startUrl() {
        return baseUrl() + "?key=" + Uri.encode(key());
    }

    // ------------------------------------------------------------------ setup screen
    private void showSetup(String problem) {
        web = null;
        LinearLayout box = column();
        box.addView(text("🏛  Harness", 30, PAPYRUS, true));
        box.addView(text("Your agent runs on your PC. Connect this app to it over Tailscale.", 16, MUTED, false));
        box.addView(space(18));
        if (problem != null) {
            box.addView(text(problem, 15, TERRA, false));
            box.addView(space(12));
        }
        box.addView(text("1. Install Tailscale on this phone and on the PC, and sign in to the same account.", 15, PAPYRUS, false));
        box.addView(text("2. On the PC open Settings → Phone app and turn on “Allow the phone app to connect”.", 15, PAPYRUS, false));
        box.addView(text("3. Scan the QR code there with your camera — or paste the link here:", 15, PAPYRUS, false));
        box.addView(space(10));

        EditText link = new EditText(this);
        link.setHint("http://100.x.y.z:8501/?key=…");
        link.setHintTextColor(MUTED);
        link.setTextColor(PAPYRUS);
        link.setBackgroundColor(CARD);
        link.setPadding(dp(14), dp(12), dp(14), dp(12));
        link.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        link.setSingleLine(true);
        box.addView(link, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        box.addView(space(12));

        Button connect = button("Connect", true);
        connect.setOnClickListener(v -> {
            if (saveFromLink(Uri.parse(link.getText().toString().trim()))) {
                showHarness();
            } else {
                showSetup("That link needs the address and the key, like http://100.x.y.z:8501/?key=…");
            }
        });
        box.addView(connect);
        box.addView(space(8));
        Button tailscale = button("Get Tailscale", false);
        tailscale.setOnClickListener(v -> open(Uri.parse("market://details?id=com.tailscale.ipn"),
                Uri.parse("https://play.google.com/store/apps/details?id=com.tailscale.ipn")));
        box.addView(tailscale);
        if (!baseUrl().isEmpty()) {
            box.addView(space(8));
            Button retry = button("Try again", false);
            retry.setOnClickListener(v -> showHarness());
            box.addView(retry);
        }
        setContentView(scroll(box));
    }

    // ------------------------------------------------------------------ the harness
    private void showHarness() {
        web = new WebView(this);
        web.setBackgroundColor(NYX);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);            // Streamlit is a JavaScript app
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(true);
        s.setSupportZoom(false);

        final String host = Uri.parse(baseUrl()).getAuthority();
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                if (host != null && host.equals(u.getAuthority())) return false;  // the harness itself
                open(u, null);  // job postings, "Open page" links… go to the phone's browser
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) {
                    showSetup("Can't reach your PC (" + err.getDescription() + "). Check that the PC is on, the "
                            + "harness is running, and Tailscale is connected on both devices.");
                }
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*");
                pick.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                try {
                    startActivityForResult(Intent.createChooser(pick, "Attach a file"), PICK_FILE);
                } catch (ActivityNotFoundException e) {
                    fileCallback = null;
                    return false;
                }
                return true;
            }

            @Override
            public void onPermissionRequest(PermissionRequest req) {  // the microphone button
                runOnUiThread(() -> {
                    if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                        req.grant(req.getResources());
                    } else {
                        pendingMic = req;
                        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, ASK_MIC);
                    }
                });
            }
        });
        web.setDownloadListener((url, ua, disposition, mime, length) -> open(Uri.parse(url), null));

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(NYX);
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        web.loadUrl(startUrl());
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != PICK_FILE || fileCallback == null) return;
        Uri[] picked = null;
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                picked = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < picked.length; i++) picked[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) {
                picked = new Uri[]{data.getData()};
            }
        }
        fileCallback.onReceiveValue(picked);
        fileCallback = null;
    }

    @Override
    public void onRequestPermissionsResult(int request, String[] perms, int[] results) {
        if (request == ASK_MIC && pendingMic != null) {
            if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
                pendingMic.grant(pendingMic.getResources());
            } else {
                pendingMic.deny();
            }
            pendingMic = null;
        }
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    // ------------------------------------------------------------------ small helpers
    private void open(Uri uri, Uri fallback) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (ActivityNotFoundException e) {
            if (fallback != null) open(fallback, null);
        }
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private LinearLayout column() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.VERTICAL);
        l.setPadding(dp(24), dp(48), dp(24), dp(24));
        l.setBackgroundColor(NYX);
        return l;
    }

    private ScrollView scroll(View child) {
        ScrollView s = new ScrollView(this);
        s.setBackgroundColor(NYX);
        s.setFillViewport(true);
        s.addView(child);
        return s;
    }

    private TextView text(String s, int sp, int color, boolean heading) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(sp);
        t.setTextColor(color);
        t.setTypeface(Typeface.SERIF, heading ? Typeface.BOLD : Typeface.NORMAL);
        t.setLineSpacing(0, 1.2f);
        t.setPadding(0, dp(4), 0, dp(4));
        return t;
    }

    private Button button(String label, boolean primary) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextSize(16);
        b.setTextColor(primary ? NYX : GOLD);
        b.setBackgroundColor(primary ? GOLD : CARD);
        b.setGravity(Gravity.CENTER);
        return b;
    }

    private View space(int heightDp) {
        View v = new View(this);
        v.setLayoutParams(new LinearLayout.LayoutParams(1, dp(heightDp)));
        return v;
    }
}
