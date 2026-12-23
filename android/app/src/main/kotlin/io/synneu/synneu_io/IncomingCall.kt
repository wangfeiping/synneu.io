package io.synneu.synneu_io

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.RingtoneManager
import android.os.Build
import android.os.VibrationEffect
import android.os.Vibrator
import android.util.Log
import android.view.WindowManager
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * 真人来电的响铃、通知和锁屏显示。Dart 侧见 person_call_service.dart。
 *
 * - ring：循环播放系统来电铃声并振动（跟随静音 / 振动模式），弹出带“接听 / 拒接”的通知；锁屏时直接亮屏显示来电页面
 * - stopRing：停止响铃、去掉通知
 * - releaseScreen：不再显示在锁屏之上（拒接、未接，或接听并且录音服务已经启动之后）
 *
 * “接听”必须打开界面：Android 只允许应用可见时启动录音类前台服务。
 */
class IncomingCall(private val activity: Activity, messenger: BinaryMessenger) : MethodChannel.MethodCallHandler {
    companion object {
        private const val CHANNEL_ID = "synneu_incoming_call"
        private const val NOTIFICATION_ID = 4713
        private const val ACTION_REJECT = "io.synneu.call.REJECT"
        const val ACTION_ACCEPT = "io.synneu.call.ACCEPT"
    }

    private val channel = MethodChannel(messenger, "io.synneu/incoming_call")
    private val nm = activity.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    private var player: MediaPlayer? = null
    private var vibrator: Vibrator? = null
    private var ringing = false

    private val rejectReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            channel.invokeMethod("reject", null)
        }
    }

    init {
        channel.setMethodCallHandler(this)
        val filter = IntentFilter(ACTION_REJECT)
        if (Build.VERSION.SDK_INT >= 33) {
            activity.registerReceiver(rejectReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag") activity.registerReceiver(rejectReceiver, filter)
        }
    }

    fun dispose() {
        stopRing()
        channel.setMethodCallHandler(null)
        activity.unregisterReceiver(rejectReceiver)
    }

    /** 通知上点了“接听”（MainActivity 收到 ACTION_ACCEPT）；已经不响铃的旧通知不处理 */
    fun accept() {
        if (ringing) channel.invokeMethod("accept", null)
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "ring" -> ring(call.argument<String>("name") ?: "")
            "stopRing" -> stopRing()
            "releaseScreen" -> showOverLock(false)
            else -> return result.notImplemented()
        }
        result.success(null)
    }

    private fun ring(name: String) {
        stopRing()
        ringing = true
        showOverLock(true) // 要在全屏通知打开界面之前设置
        nm.notify(NOTIFICATION_ID, buildNotification(name))
        val mode = (activity.getSystemService(Context.AUDIO_SERVICE) as AudioManager).ringerMode
        if (mode == AudioManager.RINGER_MODE_NORMAL) playRingtone()
        if (mode != AudioManager.RINGER_MODE_SILENT) vibrate()
    }

    private fun stopRing() {
        ringing = false
        nm.cancel(NOTIFICATION_ID)
        player?.release()
        player = null
        vibrator?.cancel()
        vibrator = null
    }

    private fun playRingtone() {
        val uri = RingtoneManager.getActualDefaultRingtoneUri(activity, RingtoneManager.TYPE_RINGTONE)
            ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE) ?: return
        val p = MediaPlayer()
        try {
            p.setAudioAttributes(ringAttributes())
            p.setDataSource(activity, uri)
            p.isLooping = true
            p.prepare()
            p.start()
            player = p
        } catch (e: Exception) { // 铃声文件读不到：仍有通知和振动
            Log.w("IncomingCall", "ringtone", e)
            p.release()
        }
    }

    private fun vibrate() {
        @Suppress("DEPRECATION")
        val v = activity.getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
        val pattern = longArrayOf(0, 1000, 1000)
        @Suppress("DEPRECATION")
        if (Build.VERSION.SDK_INT >= 26) v.vibrate(VibrationEffect.createWaveform(pattern, 0), ringAttributes())
        else v.vibrate(pattern, 0, ringAttributes())
        vibrator = v
    }

    private fun ringAttributes() = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE)
        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
        .build()

    private fun showOverLock(on: Boolean) {
        if (Build.VERSION.SDK_INT >= 27) {
            activity.setShowWhenLocked(on)
            activity.setTurnScreenOn(on)
        } else {
            @Suppress("DEPRECATION")
            val flags = WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
            if (on) activity.window.addFlags(flags) else activity.window.clearFlags(flags)
        }
    }

    private fun buildNotification(name: String): Notification {
        if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "来电", NotificationManager.IMPORTANCE_HIGH).apply {
                    description = "有人打来语音通话时提醒"
                    setSound(null, null) // 铃声和振动自己循环播放
                    enableVibration(false)
                    lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                }
            )
        }
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        fun open(code: Int, action: String?) = PendingIntent.getActivity(
            activity, code,
            Intent(activity, MainActivity::class.java).setAction(action)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK),
            flags,
        )
        val show = open(10, null)
        val accept = open(11, ACTION_ACCEPT)
        val reject = PendingIntent.getBroadcast(
            activity, 12, Intent(ACTION_REJECT).setPackage(activity.packageName), flags,
        )
        val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(activity, CHANNEL_ID) else
            @Suppress("DEPRECATION") Notification.Builder(activity).setPriority(Notification.PRIORITY_MAX)
        return b.setContentTitle(name)
            .setContentText("邀请你语音通话")
            .setSmallIcon(android.R.drawable.stat_sys_phone_call)
            .setContentIntent(show)
            .setFullScreenIntent(show, true)
            .setOngoing(true)
            .setCategory(Notification.CATEGORY_CALL)
            .setVisibility(Notification.VISIBILITY_PUBLIC)
            .addAction(Notification.Action.Builder(null, "拒接", reject).build())
            .addAction(Notification.Action.Builder(null, "接听", accept).build())
            .build()
    }
}
