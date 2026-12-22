package io.synneu.synneu_io

import android.annotation.SuppressLint
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings

/**
 * 后台运行（省电策略）相关：
 *  - 电池优化白名单：原生接口，弹系统对话框“允许始终在后台运行”，用户点一下即可
 *  - 厂商“自启动 / 后台管理”：没有公开接口，只能跳到各家的设置页，由用户手动打开
 */
object BackgroundPolicy {
    fun isIgnoringBatteryOptimizations(ctx: Context): Boolean {
        val pm = ctx.getSystemService(Context.POWER_SERVICE) as PowerManager
        return pm.isIgnoringBatteryOptimizations(ctx.packageName)
    }

    @SuppressLint("BatteryLife") // 侧载分发，不受 Google Play 对该权限的政策限制
    fun requestIgnoreBatteryOptimizations(ctx: Context): Boolean {
        if (isIgnoringBatteryOptimizations(ctx)) return true
        val i = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${ctx.packageName}"))
        return launch(ctx, i) || launch(ctx, Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
    }

    /** 厂商名（小写），用来判断是否需要额外设置自启动 */
    val vendor: String get() = Build.MANUFACTURER.lowercase()

    /** 有自启动 / 后台管理设置页的厂商 */
    fun hasVendorAutoStart(): Boolean =
        listOf("xiaomi", "redmi", "poco", "huawei", "honor", "oppo", "realme", "oneplus", "vivo", "iqoo", "meizu", "samsung")
            .any { vendor.contains(it) }

    /** 打开厂商的自启动设置页；找不到时打开本应用的系统详情页（里面通常有“耗电/省电策略”）。返回打开的是哪种 */
    fun openAutoStartSettings(ctx: Context): String {
        val candidates = listOf(
            // 小米 / 红米（MIUI、HyperOS）
            ComponentName("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"),
            // 华为 / 荣耀
            ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
            ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"),
            ComponentName("com.hihonor.systemmanager", "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
            // OPPO / realme / 一加（ColorOS）
            ComponentName("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"),
            ComponentName("com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"),
            ComponentName("com.oppo.safe", "com.oppo.safe.permission.startup.StartupAppListActivity"),
            // vivo / iQOO
            ComponentName("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity"),
            ComponentName("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.AddWhiteListActivity"),
            // 魅族
            ComponentName("com.meizu.safe", "com.meizu.safe.security.SHOW_APPSEC"),
            // 三星（电池 → 后台使用限制）
            ComponentName("com.samsung.android.lool", "com.samsung.android.sm.ui.battery.BatteryActivity"),
        )
        for (c in candidates) {
            val i = Intent().setComponent(c).putExtra("packageName", ctx.packageName)
            if (launch(ctx, i)) return "vendor"
        }
        launch(ctx, Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${ctx.packageName}")))
        return "app_details"
    }

    fun openAppDetails(ctx: Context): Boolean =
        launch(ctx, Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${ctx.packageName}")))

    private fun launch(ctx: Context, i: Intent): Boolean = try {
        i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        ctx.startActivity(i)
        true
    } catch (e: Exception) {
        false
    }
}
