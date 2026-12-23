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
 * 私有通信网络的保活前台服务：登录后运行，锁屏 / 切到后台时继续同步消息。
 *
 * - 类型 remoteMessaging（Android 14+）：没有 dataSync 每天 6 小时的上限
 * - PARTIAL_WAKE_LOCK：息屏后 CPU 不休眠，断线能马上重连
 * - MulticastLock：Wi-Fi 的 IPv6 靠路由器定期组播通告（RA）续期，息屏后系统默认过滤组播，
 *   漏收超过有效期就会丢失 IPv6（errno 101）。部分手机在驱动里过滤，这个锁不一定有效，
 *   所以 Dart 侧还有局域网备用地址（见 MatrixService）
 */
class ConnectionService : Service() {
    companion object {
        private const val CHANNEL_ID = "synneu_connection"
        private const val NOTIFICATION_ID = 4712

        fun start(ctx: Context) {
            val i = Intent(ctx, ConnectionService::class.java)
            if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i) else ctx.startService(i)
        }

        fun stop(ctx: Context) {
            ctx.stopService(Intent(ctx, ConnectionService::class.java))
        }
    }

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTIFICATION_ID, buildNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING)
        } else {
            startForeground(NOTIFICATION_ID, buildNotification())
        }
        acquireLocks()
        return START_NOT_STICKY // 同步在 Dart 里，进程没了单独重启服务没有意义
    }

    override fun onDestroy() {
        wakeLock?.takeIf { it.isHeld }?.release()
        wifiLock?.takeIf { it.isHeld }?.release()
        multicastLock?.takeIf { it.isHeld }?.release()
        super.onDestroy()
    }

    // 用户从最近任务里划掉 App：不再保活
    override fun onTaskRemoved(rootIntent: Intent?) = stopSelf()

    private fun buildNotification(): Notification {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "保持连接", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "登录私有通信网络后常驻，锁屏后不断线"
                    setShowBadge(false)
                }
            )
        }
        val open = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, CHANNEL_ID) else
            @Suppress("DEPRECATION") Notification.Builder(this)
        return b.setContentTitle("私有通信网络")
            .setContentText("正在保持连接")
            .setSmallIcon(android.R.drawable.stat_notify_sync_noanim)
            .setContentIntent(open)
            .setOngoing(true)
            .setCategory(Notification.CATEGORY_SERVICE)
            .build()
    }

    private fun acquireLocks() {
        if (wakeLock == null) {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "synneu:connection").apply {
                setReferenceCounted(false)
                acquire() // 随服务结束释放
            }
        }
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        if (wifiLock == null) {
            @Suppress("DEPRECATION")
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "synneu:connection").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
        if (multicastLock == null) {
            multicastLock = wm.createMulticastLock("synneu:connection").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
    }
}
