package io.synneu.synneu_io

import android.content.Intent
import android.view.WindowManager
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine

class MainActivity : FlutterActivity() {
    private var audioRoute: AudioRouteChannel? = null
    private var connection: ConnectionChannel? = null
    private var incomingCall: IncomingCall? = null

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        audioRoute = AudioRouteChannel(applicationContext, flutterEngine.dartExecutor.binaryMessenger) { on ->
            if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        connection = ConnectionChannel(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        incomingCall = IncomingCall(this, flutterEngine.dartExecutor.binaryMessenger)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.action == IncomingCall.ACTION_ACCEPT) incomingCall?.accept()
    }

    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        audioRoute?.dispose()
        audioRoute = null
        connection?.dispose()
        connection = null
        incomingCall?.dispose()
        incomingCall = null
        super.cleanUpFlutterEngine(flutterEngine)
    }
}
