package io.synneu.synneu_io

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.os.Build
import android.os.Handler
import android.os.Looper
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * 保活服务的开关，以及网络变化通知（切换 Wi-Fi / 流量、获得或失去 IPv6）。
 * Dart 侧见 connection_keeper.dart；网络变化时回调 "networkChanged"。
 */
class ConnectionChannel(private val context: Context, messenger: BinaryMessenger) : MethodChannel.MethodCallHandler {
    private val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
    private val channel = MethodChannel(messenger, "io.synneu/connection")
    private val main = Handler(Looper.getMainLooper())
    private var last: String? = null

    private val callback = object : ConnectivityManager.NetworkCallback() {
        override fun onLinkPropertiesChanged(network: Network, lp: LinkProperties) {
            val routes = lp.routes.filter { it.isDefaultRoute }.map { it.toString() }.sorted()
            val addresses = lp.linkAddresses.map { it.address.hostAddress }.sortedBy { it }
            changed("$network $addresses $routes")
        }

        override fun onLost(network: Network) = changed("lost")
    }

    init {
        channel.setMethodCallHandler(this)
        if (Build.VERSION.SDK_INT >= 24) cm.registerDefaultNetworkCallback(callback)
    }

    fun dispose() {
        try {
            cm.unregisterNetworkCallback(callback)
        } catch (_: IllegalArgumentException) {
        }
        main.removeCallbacksAndMessages(null)
        channel.setMethodCallHandler(null)
        ConnectionService.stop(context) // 同步跟着 Flutter 引擎一起结束，不留空转的服务
    }

    private fun changed(key: String) = main.post {
        val first = last == null // 注册后立即回调一次当前网络，不算变化
        if (key != last) {
            last = key
            if (!first) channel.invokeMethod("networkChanged", null)
        }
    }.let { }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        try {
            when (call.method) {
                "start" -> ConnectionService.start(context)
                "stop" -> ConnectionService.stop(context)
                else -> return result.notImplemented()
            }
            result.success(null)
        } catch (e: Exception) { // 例如 Android 12+ 不允许从后台启动前台服务
            result.error("connection", e.toString(), null)
        }
    }
}
