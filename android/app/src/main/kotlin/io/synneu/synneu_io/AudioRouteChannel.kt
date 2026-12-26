package io.synneu.synneu_io

import android.content.Context
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * 通话音频输出切换（外放 / 听筒 / 有线耳机 / 蓝牙耳机）。
 *
 * flutter_webrtc 自带的 AudioSwitch（旧版实现）只通过 HEADSET_PLUG 广播识别有线耳机、
 * 通过蓝牙 HFP profile 识别蓝牙耳机，USB-C 耳机、LE Audio 耳机常常识别不到，
 * 而且蓝牙权限在它初始化之后才授予时永远看不到蓝牙耳机。这里直接问系统：
 *   - Android 12+：getAvailableCommunicationDevices / setCommunicationDevice（输入输出一起切）
 *   - 更早的版本：getDevices + 外放开关 / 蓝牙 SCO
 *
 * Dart 侧：invokeMethod("outputs") → [{kind, name}]；invokeMethod("select", kind)；
 * 设备变化时原生侧回调 "changed"。kind 取值 bluetooth / bluetooth-a2dp / wired-headset / speaker / earpiece。
 *
 * bluetooth-a2dp：蓝牙耳机只连上了媒体通道（A2DP），通话通道（HFP）没连上——这时系统不把它当通话设备，
 * 但音乐类应用照常能用。选它时把音频模式切回 MODE_NORMAL：Android 在非通话模式下会把语音流送到 A2DP，
 * 麦克风用手机自带的（硬件回声消除关闭，戴耳机时没有回声问题；WebRTC 的软件回声消除仍然开着）。
 */
class AudioRouteChannel(
    private val context: Context,
    messenger: BinaryMessenger,
    private val keepScreenOn: (Boolean) -> Unit,
) : MethodChannel.MethodCallHandler {
    private val am = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val channel = MethodChannel(messenger, "io.synneu/audio_route")
    private val main = Handler(Looper.getMainLooper())
    private var wanted: String? = null // 用户/应用选定的输出，系统或 AudioSwitch 改掉后再改回来

    private var mediaMode = false // 允许录屏录到通话声音：按媒体播放，不进入通话模式，输出由系统决定

    private val deviceCallback = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>) = notifyChanged()
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) = notifyChanged()
    }

    init {
        channel.setMethodCallHandler(this)
        am.registerAudioDeviceCallback(deviceCallback, main)
        CallService.onHangup = { main.post { channel.invokeMethod("hangup", null) } }
    }

    fun dispose() {
        CallService.onHangup = null
        am.unregisterAudioDeviceCallback(deviceCallback)
        channel.setMethodCallHandler(null)
    }

    private fun notifyChanged() {
        main.removeCallbacksAndMessages(null)
        // 稍等一下，让系统（以及 AudioSwitch）先处理完设备变化
        main.postDelayed({ channel.invokeMethod("changed", null) }, 400)
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        try {
            when (call.method) {
                "outputs" -> result.success(outputs())
                "select" -> result.success(select(call.arguments as String))
                "mediaMode" -> {
                    mediaMode = call.arguments == true
                    result.success(null)
                }
                "current" -> result.success(current())
                // 通话前台服务（锁屏保活），见 CallService
                "startCallService" -> {
                    CallService.start(context, call.argument<String>("title") ?: "语音通话中",
                        call.argument<String>("text") ?: "点按返回通话")
                    result.success(null)
                }
                // 后台运行（省电策略），见 BackgroundPolicy
                "backgroundStatus" -> result.success(mapOf(
                    "ignoringBatteryOptimizations" to BackgroundPolicy.isIgnoringBatteryOptimizations(context),
                    "hasVendorAutoStart" to BackgroundPolicy.hasVendorAutoStart(),
                    "vendor" to BackgroundPolicy.vendor,
                ))
                "requestIgnoreBatteryOptimizations" -> result.success(BackgroundPolicy.requestIgnoreBatteryOptimizations(context))
                "openAutoStartSettings" -> result.success(BackgroundPolicy.openAutoStartSettings(context))
                "openAppDetails" -> result.success(BackgroundPolicy.openAppDetails(context))
                "stopCallService" -> {
                    CallService.stop(context)
                    result.success(null)
                }
                // 看电脑画面时不自动熄屏
                "keepScreenOn" -> {
                    keepScreenOn(call.arguments == true)
                    result.success(null)
                }
                "reset" -> {
                    wanted = null
                    if (Build.VERSION.SDK_INT >= 31) am.clearCommunicationDevice()
                    else stopSco()
                    result.success(null)
                }
                else -> result.notImplemented()
            }
        } catch (e: Exception) {
            result.error("audio_route", e.toString(), null)
        }
    }

    private fun kindOf(type: Int): String? = when (type) {
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        26 /* TYPE_BLE_HEADSET */, 27 /* TYPE_BLE_SPEAKER */, 30 /* TYPE_BLE_BROADCAST */,
        23 /* TYPE_HEARING_AID */ -> "bluetooth"
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "bluetooth-a2dp"
        AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
        22 /* TYPE_USB_HEADSET */ -> "wired-headset"
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "speaker"
        AudioDeviceInfo.TYPE_BUILTIN_EARPIECE -> "earpiece"
        else -> null
    }

    private fun devices(): List<AudioDeviceInfo> =
        if (Build.VERSION.SDK_INT >= 31) am.availableCommunicationDevices
        else am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).toList()

    private fun outputs(): List<Map<String, String>> {
        val out = LinkedHashMap<String, String>()
        for (d in devices()) {
            val k = kindOf(d.type) ?: continue
            if (!out.containsKey(k)) out[k] = d.productName?.toString() ?: ""
        }
        // 只有媒体通道的蓝牙耳机（通话设备列表里没有它）
        if (!out.containsKey("bluetooth")) {
            am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
                .firstOrNull { it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP }
                ?.let { out["bluetooth-a2dp"] = it.productName?.toString() ?: "" }
        } else {
            out.remove("bluetooth-a2dp")
        }
        // 没有听筒的设备（平板）不列听筒；手机一定有外放
        if (!out.containsKey("speaker")) out["speaker"] = ""
        return out.map { (k, n) -> mapOf("kind" to k, "name" to n) }
    }

    private fun current(): String? {
        if (mediaMode) return wanted
        if (wanted == "bluetooth-a2dp") return if (am.mode == AudioManager.MODE_NORMAL) wanted else null
        if (Build.VERSION.SDK_INT >= 31) return am.communicationDevice?.let { kindOf(it.type) }
        @Suppress("DEPRECATION")
        return when {
            am.isBluetoothScoOn -> "bluetooth"
            am.isSpeakerphoneOn -> "speaker"
            else -> wanted
        }
    }

    private fun select(kind: String): Boolean {
        wanted = kind
        if (kind == "bluetooth-a2dp" || mediaMode) {
            if (Build.VERSION.SDK_INT >= 31) am.clearCommunicationDevice()
            @Suppress("DEPRECATION")
            run { stopSco(); am.isSpeakerphoneOn = false }
            am.mode = AudioManager.MODE_NORMAL
            return true
        }
        if (am.mode != AudioManager.MODE_IN_COMMUNICATION) am.mode = AudioManager.MODE_IN_COMMUNICATION
        if (Build.VERSION.SDK_INT >= 31) {
            val dev = am.availableCommunicationDevices.firstOrNull { kindOf(it.type) == kind } ?: return false
            return am.setCommunicationDevice(dev)
        }
        @Suppress("DEPRECATION")
        when (kind) {
            "speaker" -> { stopSco(); am.isSpeakerphoneOn = true }
            "bluetooth" -> { am.isSpeakerphoneOn = false; am.startBluetoothSco(); am.isBluetoothScoOn = true }
            else -> { stopSco(); am.isSpeakerphoneOn = false } // 有线耳机插着时系统自动走耳机，否则走听筒
        }
        return true
    }

    @Suppress("DEPRECATION")
    private fun stopSco() {
        if (am.isBluetoothScoOn) {
            am.isBluetoothScoOn = false
            am.stopBluetoothSco()
        }
    }
}
