-keep class com.aiagent.spaces.RustBridge {
    native <methods>;
}
-keepclassmembers class com.aiagent.spaces.MainActivity$WebAppBridge {
    @android.webkit.JavascriptInterface <methods>;
}
