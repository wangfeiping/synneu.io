package io.synneu.synneu_io

import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine

class MainActivity : FlutterActivity() {
    private var audioRoute: AudioRouteChannel? = null
    private var connection: ConnectionChannel? = null

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        audioRoute = AudioRouteChannel(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        connection = ConnectionChannel(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
    }

    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        audioRoute?.dispose()
        audioRoute = null
        connection?.dispose()
        connection = null
        super.cleanUpFlutterEngine(flutterEngine)
    }
}
