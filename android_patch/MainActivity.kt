package com.nico.igserve

import android.content.Intent
import android.os.Bundle
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

// Receives "Share > IGSERVE" text (an Instagram link) and hands it to Dart.
class MainActivity : FlutterActivity() {
    private var channel: MethodChannel? = null
    private var initial: String? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        initial = textFrom(intent)
        super.onCreate(savedInstanceState)
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        val ch = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "igserve/share")
        ch.setMethodCallHandler { call, result ->
            if (call.method == "initial") {
                result.success(initial)
                initial = null
            } else {
                result.notImplemented()
            }
        }
        channel = ch
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        textFrom(intent)?.let { channel?.invokeMethod("share", it) }
    }

    private fun textFrom(i: Intent?): String? {
        if (i == null || i.action != Intent.ACTION_SEND) return null
        if (i.type?.startsWith("text/") != true) return null
        return i.getStringExtra(Intent.EXTRA_TEXT)
    }
}
