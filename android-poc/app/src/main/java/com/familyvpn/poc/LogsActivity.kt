package com.familyvpn.poc

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.util.concurrent.Executors

class LogsActivity : Activity() {
    private lateinit var ui: UiKit
    private lateinit var incidents: LinearLayout
    private lateinit var journal: TextView
    private lateinit var diagnosticButton: android.widget.Button
    private val worker = Executors.newSingleThreadExecutor()
    private val handler = Handler(Looper.getMainLooper())
    private var exporting: String? = null
    private var resumed = false
    private var loading = false
    private var fingerprint = ""
    private val refresh = object : Runnable {
        override fun run() { if (resumed) { diagnosticButton.isEnabled = !ConnectionDiagnostics.running
                diagnosticButton.text = ui.s(if (ConnectionDiagnostics.running) R.string.diagnostic_running else R.string.diagnostic_run)
                load(); handler.postDelayed(this, 2_000) } }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        exporting = savedInstanceState?.getString("exporting")
        ui = UiKit(this)
        val header = ui.line()
        header.addView(ui.iconButton(R.drawable.ic_back, ui.s(R.string.back)) { finish() })
        header.addView(ui.text(ui.s(R.string.logs), 28f, true))
        val root = ui.root(header).first
        root.addView(ui.text(ui.s(R.string.logs_help), 14f).apply { setTextColor(ui.secondary) }, ui.params())
        diagnosticButton = ui.button(ui.s(R.string.diagnostic_run)) { ConnectionDiagnostics.launch(applicationContext) }
        root.addView(diagnosticButton, ui.params())
        incidents = ui.card(root)
        val events = ui.card(root)
        events.addView(ui.text(ui.s(R.string.logs_events), 22f, true), ui.params())
        journal = ui.text("", 12f).apply { setTextIsSelectable(true); typeface = android.graphics.Typeface.MONOSPACE }
        events.addView(journal, ui.params())
    }

    override fun onResume() { super.onResume(); resumed = true; handler.post(refresh) }
    override fun onPause() { resumed = false; handler.removeCallbacks(refresh); super.onPause() }
    override fun onDestroy() { worker.shutdown(); super.onDestroy() }
    override fun onSaveInstanceState(outState: Bundle) { outState.putString("exporting", exporting); super.onSaveInstanceState(outState) }

    private fun load() {
        if (loading) return
        loading = true
        worker.execute {
            val result = runCatching {
                DiagnosticRepository.prune(applicationContext)
                DiagnosticRepository.all(applicationContext) to PocDiagnostics.entries(applicationContext).joinToString("\n") {
                    "${DiagnosticTime.format(it.getLong("time_ms"))} ${it.getString("stage")} ${it.getString("code")}" +
                        if (it.has("duration_ms")) " ${it.getLong("duration_ms")} ms" else ""
                }
            }
            runOnUiThread {
                loading = false
                if (isDestroyed) return@runOnUiThread
                result.onSuccess { (reports, text) ->
                    val key = reports.toString() + text
                    if (key != fingerprint) {
                        fingerprint = key
                        journal.text = text.ifEmpty { ui.s(R.string.logs_empty) }
                        incidents.removeAllViews()
                        incidents.addView(ui.text(ui.s(R.string.logs_incidents), 22f, true), ui.params())
                        if (reports.isEmpty()) incidents.addView(ui.text(ui.s(R.string.logs_empty)), ui.params())
                        val owner = DiagnosticRepository.owner(SecureClientStore.load(this))
                        reports.forEach { item ->
                            val data = item.getJSONObject("report")
                            val status = when {
                                data.optString("diagnostic_state") == "RUNNING" -> R.string.diagnostic_running
                                item.optBoolean("accepted") -> R.string.logs_accepted
                                item.optString("owner").isEmpty() || item.optString("owner") != owner || !DiagnosticRepository.autoSend(this) -> R.string.logs_local
                                item.optBoolean("auth_required") || ClientSessionCoordinator.requiresLogin(this) -> R.string.logs_login
                                else -> R.string.logs_queued
                            }
                            incidents.addView(ui.button("${DiagnosticTime.format(data.getLong("created_at_ms"))}\n${data.getString("reason")} · ${ui.s(status)}") { show(item) }, ui.params())
                        }
                    }
                }.onFailure { journal.text = ui.s(R.string.logs_failed) }
            }
        }
    }

    private fun show(item: JSONObject) {
        val content = ui.text(DiagnosticRepository.render(item), 12f).apply {
            setTextIsSelectable(true); typeface = android.graphics.Typeface.MONOSPACE
            setPadding(ui.dp(16), ui.dp(12), ui.dp(16), ui.dp(12))
        }
        val dialogContext = android.view.ContextThemeWrapper(this,
            if (ui.dark) android.R.style.Theme_Material_NoActionBar else android.R.style.Theme_Material_Light_NoActionBar)
        dialogContext.applyOverrideConfiguration(ui.context.resources.configuration)
        AlertDialog.Builder(dialogContext).setTitle(ui.s(R.string.logs_report))
            .setView(ScrollView(ui.context).apply { addView(content) })
            .setNegativeButton(ui.s(R.string.cancel), null)
            .setPositiveButton(ui.s(R.string.logs_export)) { _, _ ->
                exporting = item.getJSONObject("report").getString("incident_id")
                @Suppress("DEPRECATION")
                startActivityForResult(Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType("text/plain").putExtra(Intent.EXTRA_TITLE, DiagnosticRepository.filename(item)), 80)
            }.show()
    }

    @Deprecated("Platform activity result")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != 80 || resultCode != RESULT_OK) return
        val uri = data?.data ?: return
        val id = exporting ?: return
        worker.execute {
            val result = runCatching {
                val item = DiagnosticRepository.all(applicationContext).first { it.getJSONObject("report").getString("incident_id") == id }
                checkNotNull(contentResolver.openOutputStream(uri, "wt")).use { it.write(DiagnosticRepository.render(item).toByteArray(Charsets.UTF_8)) }
            }
            runOnUiThread { if (!isDestroyed) Toast.makeText(this, ui.s(if (result.isSuccess) R.string.logs_exported else R.string.logs_failed), Toast.LENGTH_SHORT).show() }
        }
    }
}
