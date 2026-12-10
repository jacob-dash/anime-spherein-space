package space.spherein.anime.tv;

import android.app.Activity;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

/**
 * AnimeViewer for Fire TV / Android TV: the site in a full-screen WebView.
 *
 * The site's own tv.js does the work (focus ring, D-pad navigation, TV layout); this wrapper only
 *  - gives it the whole screen, with no browser bars or pointer,
 *  - marks the browser as a TV ("SphereTV" in the user agent) and lets the page choose its width,
 *  - passes the remote's Back, Menu and media buttons to the page.
 */
public class MainActivity extends Activity {
    private static final String HOME = "https://anime.spherein.space/";

    WebView web;
    FrameLayout root;
    View fullscreenView;
    WebChromeClient.CustomViewCallback fullscreenCallback;
    private WebChromeClient chrome;

    /** Play/pause, seek: straight to the video, wherever the focus is. */
    private static final String VIDEO =
        "(function(act){function find(d){var v=d.querySelectorAll('video');for(var i=0;i<v.length;i++){"
        + "var r=v[i].getBoundingClientRect();if(r.width>0&&r.height>0)return v[i];}"
        + "var f=d.querySelectorAll('iframe');for(var j=0;j<f.length;j++){try{var x=f[j].contentDocument&&find(f[j].contentDocument);"
        + "if(x)return x;}catch(e){}}return null;}"
        + "var v=find(document);if(!v)return;"
        + "if(act==='toggle'){v.paused?v.play():v.pause();}else if(act==='play'){v.play();}else if(act==='pause'){v.pause();}"
        + "else if(act==='ff'){v.currentTime+=10;}else if(act==='rw'){v.currentTime=Math.max(0,v.currentTime-10);}"
        + "})";

    /** Back: the page's own handling (close the player or a menu, go back a page); "exit" on the home page. */
    private static final String BACK =
        "(function(){try{if(window.TV&&TV.on&&TV.back){"
        + "var a=document.activeElement,typing=a&&/^(INPUT|TEXTAREA)$/.test(a.tagName);"
        + "var busy=document.body.classList.contains('playing')||document.querySelector('dialog[open],[aria-modal=\"true\"]');"
        + "if(location.hostname==='anime.spherein.space'&&location.pathname==='/'&&!busy&&!typing)return 'exit';"
        + "if(typing){a.blur();TV.focusFirst();return 'ok';}"
        + "TV.back();return 'ok';}}catch(e){}return 'none';})()";

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(27, 26, 24));
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        immersive();

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setUseWideViewPort(true);          // the page's viewport tag decides the width (tv.js asks for 1920)
        s.setLoadWithOverviewMode(true);
        s.setSupportZoom(false);
        s.setTextZoom(100);
        s.setUserAgentString(s.getUserAgentString() + " SphereTV/1.0");
        // https only, no local files: the app shows the site and its sign-in, nothing else.
        if (Build.VERSION.SDK_INT >= 21) s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);

        CookieManager cookies = CookieManager.getInstance();
        cookies.setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= 21) cookies.setAcceptThirdPartyCookies(web, false);


        web.setWebViewClient(new Client(this));
        chrome = new Chrome(this);
        web.setWebChromeClient(chrome);

        web.setFocusable(true);
        web.setFocusableInTouchMode(true);
        web.requestFocus();
        if (saved == null || web.restoreState(saved) == null) web.loadUrl(HOME);
    }

    void offline(String why) {
        String page = "<html><body style='margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;"
            + "background:#1b1a18;color:#eee;font:28px sans-serif;text-align:center'>"
            + "<div style='font-size:40px;font-weight:bold'>Can't reach Anime</div>"
            + "<div style='margin-top:16px;color:#aaa'>" + why.replace("<", "&lt;") + "</div>"
            + "<div style='margin-top:36px;color:#aaa'>Press OK or Menu to try again.</div></body></html>";
        web.loadDataWithBaseURL("about:offline", page, "text/html", "utf-8", null);
    }

    private boolean isOffline() {
        String url = web.getUrl();
        return url == null || url.startsWith("about:");
    }

    void immersive() {
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    private void video(String act) {
        web.evaluateJavascript(VIDEO + "('" + act + "')", null);
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        int code = event.getKeyCode();
        boolean down = event.getAction() == KeyEvent.ACTION_DOWN;
        boolean first = down && event.getRepeatCount() == 0;
        switch (code) {
            case KeyEvent.KEYCODE_BACK:
                if (first) back();
                return true;
            case KeyEvent.KEYCODE_MENU:          // Menu: load the page again
                if (first) { if (isOffline()) web.loadUrl(HOME); else web.reload(); }
                return true;
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE: if (first) video("toggle"); return true;
            case KeyEvent.KEYCODE_MEDIA_PLAY:       if (first) video("play"); return true;
            case KeyEvent.KEYCODE_MEDIA_PAUSE:
            case KeyEvent.KEYCODE_MEDIA_STOP:       if (first) video("pause"); return true;
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD: if (down) video("ff"); return true;   // held: keeps seeking
            case KeyEvent.KEYCODE_MEDIA_REWIND:       if (down) video("rw"); return true;
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
                if (isOffline()) { if (first) web.loadUrl(HOME); return true; }
                break;
            default:
                break;
        }
        return super.dispatchKeyEvent(event);
    }

    private void back() {
        if (fullscreenView != null) { chrome.onHideCustomView(); return; }
        if (isOffline()) { finish(); return; }
        web.evaluateJavascript(BACK, new BackResult(this));
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) immersive();
    }

    @Override
    protected void onPause() {
        video("pause");
        CookieManager.getInstance().flush();
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        web.requestFocus();
        immersive();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onDestroy() {
        root.removeView(web);
        web.destroy();
        super.onDestroy();
    }
}

/* Top-level classes, not inner or anonymous ones: this SDK's d8 fails on nested classes compiled by a recent JDK. */
class Client extends WebViewClient {
    private final MainActivity app;
    Client(MainActivity app) { this.app = app; }

    /** GitHub's sign-in pages (password, two-factor, security key, device approval), not the rest of github.com. */
    private static final String[] GITHUB_SIGN_IN = {"/login", "/session", "/sessions", "/u2f", "/webauthn", "/password_reset"};

    /** Pages the app may show: the site, the spherein.space sign-in, and GitHub's sign-in. Anything else is ignored. */
    static boolean allowed(String url) {
        if (url == null) return false;
        android.net.Uri u = android.net.Uri.parse(url);
        String host = u.getHost() == null ? "" : u.getHost().toLowerCase(java.util.Locale.ROOT);
        if (!"https".equals(u.getScheme())) return false;
        if (host.equals("anime.spherein.space") || host.equals("auth.spherein.space")) return true;
        if (!host.equals("github.com")) return false;
        String path = u.getPath() == null ? "" : u.getPath();
        for (String p : GITHUB_SIGN_IN) if (path.equals(p) || path.startsWith(p + "/")) return true;
        return false;
    }

    @Override
    public boolean shouldOverrideUrlLoading(WebView view, String url) {   // Android before 7
        return !allowed(url);
    }

    @Override
    public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
        if (!request.isForMainFrame()) return false;   // the player frame is the site's own page
        return !allowed(request.getUrl().toString());
    }

    @Override
    public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
        if (Build.VERSION.SDK_INT >= 23 && request.isForMainFrame()) app.offline(String.valueOf(error.getDescription()));
    }

    @Override
    public void onPageFinished(WebView view, String url) {
        CookieManager.getInstance().flush();
    }
}

class Chrome extends WebChromeClient {
    private final MainActivity app;
    Chrome(MainActivity app) { this.app = app; }

    @Override
    public void onShowCustomView(View view, CustomViewCallback callback) {   // the player's fullscreen button
        if (app.fullscreenView != null) { callback.onCustomViewHidden(); return; }
        app.fullscreenView = view;
        app.fullscreenCallback = callback;
        app.root.addView(view, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        app.web.setVisibility(View.GONE);
        app.immersive();
    }

    @Override
    public void onHideCustomView() {
        if (app.fullscreenView == null) return;
        app.root.removeView(app.fullscreenView);
        app.fullscreenView = null;
        app.web.setVisibility(View.VISIBLE);
        if (app.fullscreenCallback != null) app.fullscreenCallback.onCustomViewHidden();
        app.fullscreenCallback = null;
        app.web.requestFocus();
    }
}

/* Raw ValueCallback on purpose: d8 also fails on this class when it carries a generic signature. */
@SuppressWarnings({"rawtypes", "unchecked"})
class BackResult implements ValueCallback {
    private final MainActivity app;
    BackResult(MainActivity app) { this.app = app; }

    @Override
    public void onReceiveValue(Object result) {
        String value = result == null ? "" : result.toString();
        if (value.contains("exit")) app.finish();
        else if (value.contains("ok")) return;
        else if (app.web.canGoBack()) app.web.goBack();
        else app.finish();
    }
}
