package io.synneu.synneu_io

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager

/**
 * 语音通话前台服务：锁屏 / 切到后台时保持通话。
 *
 * - 类型 microphone|mediaPlayback：Android 11+ 应用进入后台后，只有带 microphone 类型前台服务的应用才能继续录音；
 *   Android 14+ 必须在清单里声明类型并在前台时启动（用户点通话时启动，满足条件）
 * - PARTIAL_WAKE_LOCK：息屏后 CPU 不休眠
 * - Wi-Fi 低延迟锁只在亮屏时有效，所以另加一把高性能锁，不让 Wi-Fi 在息屏后进省电模式导致丢包断线
 * - MulticastLock：息屏后仍能收到路由器通告，尽量不丢 IPv6（同 ConnectionService，用户可能关掉了那个服务）
 * - 通知栏常驻“通话中”，点按回到 App，带“挂断”按钮
 *
 * 和 TTS 用的 flutter_foreground_task（dataSync 类型）分开，两者可以同时运行。
 */
class CallService : Service() {
    companion object {
        private const val CHANNEL_ID = "synneu_call"
        private const val NOTIFICATION_ID = 4711
        const val ACTION_HANGUP = "io.synneu.call.HANGUP"

        /** 通知栏点了“挂断”：由 AudioRouteChannel 转给 Dart */
        var onHangup: (() -> Unit)? = null

        fun start(ctx: Context, title: String, text: String) {
            val i = Intent(ctx, CallService::class.java).putExtra("title", title).putExtra("text", text)
            if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i) else ctx.startService(i)
        }

        fun stop(ctx: Context) {
            ctx.stopService(Intent(ctx, CallService::class.java))
        }
    }

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var wifiPerfLock: WifiManager.WifiLock? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_HANGUP) {
            onHangup?.invoke()
            return START_NOT_STICKY
        }
        val title = intent?.getStringExtra("title") ?: "语音通话中"
        val text = intent?.getStringExtra("text") ?: "点按返回通话"
        val notification = buildNotification(title, text)
        if (Build.VERSION.SDK_INT >= 30) {
            startForeground(
                NOTIFICATION_ID, notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        acquireLocks()
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        releaseLocks()
        super.onDestroy()
    }

    // 用户从最近任务里划掉 App：结束通话服务
    override fun onTaskRemoved(rootIntent: Intent?) {
        onHangup?.invoke()
        stopSelf()
    }

    private fun buildNotification(title: String, text: String): Notification {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "语音通话", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "通话进行中时常驻，保证锁屏后通话不中断"
                    setShowBadge(false)
                }
            )
        }
        val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        val open = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK),
            piFlags,
        )
        val hangup = PendingIntent.getService(
            this, 1, Intent(this, CallService::class.java).setAction(ACTION_HANGUP), piFlags,
        )
        val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, CHANNEL_ID) else
            @Suppress("DEPRECATION") Notification.Builder(this)
        b.setContentTitle(title)
            .setContentText(text)
            .setSmallIcon(android.R.drawable.stat_sys_phone_call)
            .setContentIntent(open)
            .setOngoing(true)
            .setCategory(Notification.CATEGORY_CALL)
            .setVisibility(Notification.VISIBILITY_PUBLIC) // 锁屏上接听后要能在锁屏上挂断
            .addAction(Notification.Action.Builder(null, "挂断", hangup).build())
        if (Build.VERSION.SDK_INT >= 31) b.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        return b.build()
    }

    private fun acquireLocks() {
        if (wakeLock == null) {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "synneu:call").apply {
                setReferenceCounted(false)
                acquire(6 * 60 * 60 * 1000L) // 最长 6 小时，和通话令牌有效期一致
            }
        }
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        if (wifiLock == null) {
            val mode = if (Build.VERSION.SDK_INT >= 29) WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            else @Suppress("DEPRECATION") WifiManager.WIFI_MODE_FULL_HIGH_PERF
            wifiLock = wm.createWifiLock(mode, "synneu:call").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
        if (wifiPerfLock == null) {
            @Suppress("DEPRECATION")
            wifiPerfLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "synneu:call-perf").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
        if (multicastLock == null) {
            multicastLock = wm.createMulticastLock("synneu:call").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
    }

    private fun releaseLocks() {
        wakeLock?.takeIf { it.isHeld }?.release()
        wakeLock = null
        wifiLock?.takeIf { it.isHeld }?.release()
        wifiLock = null
        wifiPerfLock?.takeIf { it.isHeld }?.release()
        wifiPerfLock = null
        multicastLock?.takeIf { it.isHeld }?.release()
        multicastLock = null
    }
}
