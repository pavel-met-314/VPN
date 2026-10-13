package com.familyvpn.poc

import io.nekohasekai.libbox.*
import org.json.JSONObject

/** Raw native messages never enter persistent storage or reports. */
internal object CoreDiagnosticLogs : CommandClientHandler {
    private var client: CommandClient? = null
    private val entries = ArrayDeque<JSONObject>()
    @Synchronized fun snapshot(): List<JSONObject> = entries.toList()
    fun start() {
        stop()
        synchronized(this) { entries.clear() }
        runCatching {
            client = CommandClient(this, CommandClientOptions().apply { addCommand(Libbox.CommandLog) })
            client!!.connect()
        }
    }
    fun stop() { runCatching { client?.disconnect() }; client = null }
    override fun writeLogs(logs: LogIterator?) {
        if (logs == null) return
        while (logs.hasNext()) {
            val log = logs.next()
            if (log.level < 3) continue
            val event = JSONObject().put("time_ms", System.currentTimeMillis())
                .put("category", DiagnosticAssessment.coreCategory(log.message.orEmpty()))
            synchronized(this) { if (entries.size >= 80) entries.removeFirst(); entries.addLast(event) }
        }
    }
    override fun clearLogs() = Unit
    override fun connected() = Unit
    override fun disconnected(message: String?) = Unit
    override fun initializeClashMode(modes: StringIterator?, mode: String?) = Unit
    override fun setDefaultLogLevel(level: Int) = Unit
    override fun updateClashMode(mode: String?) = Unit
    override fun writeConnectionEvents(events: ConnectionEvents?) = Unit
    override fun writeGroups(groups: OutboundGroupIterator?) = Unit
    override fun writeOutbounds(outbounds: OutboundGroupItemIterator?) = Unit
    override fun writeStatus(status: StatusMessage?) = Unit
}
