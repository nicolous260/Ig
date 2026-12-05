package com.nico.igserve

import android.content.ContentValues
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

// Receives "Share > IGSERVE" links and saves media straight into the phone gallery.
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
            when (call.method) {
                "initial" -> {
                    result.success(initial)
                    initial = null
                }
                "download" -> {
                    val url = call.argument<String>("url")
                    val name = call.argument<String>("name") ?: "igserve_media"
                    val auth = call.argument<String>("auth")
                    if (url == null) {
                        result.success(false)
                    } else {
                        Thread {
                            val ok = try {
                                saveToGallery(url, name, auth)
                            } catch (e: Exception) {
                                false
                            }
                            runOnUiThread { result.success(ok) }
                        }.start()
                    }
                }
                else -> result.notImplemented()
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

    private fun mimeFor(name: String): String {
        val n = name.lowercase()
        return when {
            n.endsWith(".mp4") -> "video/mp4"
            n.endsWith(".mov") -> "video/quicktime"
            n.endsWith(".webm") -> "video/webm"
            n.endsWith(".mkv") -> "video/x-matroska"
            n.endsWith(".mp3") -> "audio/mpeg"
            n.endsWith(".m4a") -> "audio/mp4"
            n.endsWith(".aac") -> "audio/aac"
            n.endsWith(".ogg") || n.endsWith(".opus") -> "audio/ogg"
            n.endsWith(".png") -> "image/png"
            n.endsWith(".webp") -> "image/webp"
            else -> "image/jpeg"
        }
    }

    // Streams the file from the server into Movies/, Music/ or Pictures/ under "IGSERVE",
    // so it shows up in the Gallery / music apps.
    private fun saveToGallery(url: String, name: String, auth: String?): Boolean {
        val conn = URL(url).openConnection() as HttpURLConnection
        conn.connectTimeout = 15000
        conn.readTimeout = 60000
        if (auth != null) conn.setRequestProperty("Authorization", auth)
        try {
            conn.connect()
            if (conn.responseCode !in 200..299) return false
            val mime = mimeFor(name)
            val dir = when {
                mime.startsWith("video") -> Environment.DIRECTORY_MOVIES
                mime.startsWith("audio") -> Environment.DIRECTORY_MUSIC
                else -> Environment.DIRECTORY_PICTURES
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val collection = when {
                    mime.startsWith("video") -> MediaStore.Video.Media.EXTERNAL_CONTENT_URI
                    mime.startsWith("audio") -> MediaStore.Audio.Media.EXTERNAL_CONTENT_URI
                    else -> MediaStore.Images.Media.EXTERNAL_CONTENT_URI
                }
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, "$dir/IGSERVE")
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                val resolver = applicationContext.contentResolver
                val uri = resolver.insert(collection, values) ?: return false
                resolver.openOutputStream(uri)?.use { out ->
                    conn.inputStream.use { it.copyTo(out) }
                } ?: return false
                values.clear()
                values.put(MediaStore.MediaColumns.IS_PENDING, 0)
                resolver.update(uri, values, null, null)
            } else {
                // Android 9 and older: app-specific folder (no storage permission needed).
                val folder = File(getExternalFilesDir(dir), "IGSERVE")
                folder.mkdirs()
                File(folder, name).outputStream().use { out ->
                    conn.inputStream.use { it.copyTo(out) }
                }
            }
            return true
        } finally {
            conn.disconnect()
        }
    }
}
