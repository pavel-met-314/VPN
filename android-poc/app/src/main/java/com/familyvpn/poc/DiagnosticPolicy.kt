package com.familyvpn.poc

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

internal object DiagnosticTime {
    fun format(milliseconds: Long, pattern: String = "yyyy-MM-dd HH:mm:ss 'GMT+03:00'"): String =
        SimpleDateFormat(pattern, Locale.US).apply { timeZone = TimeZone.getTimeZone("GMT+03:00") }.format(Date(milliseconds))
}

internal class IncidentTracker(active: Boolean = false) {
    enum class Transition { NONE, CREATED, RECOVERED }
    var active = active
        private set
    var interrupted = active
        private set
    var startedWall = 0L
        private set
    private var startedElapsed = 0L
    private var firstFailureWall = 0L
    private var firstFailureElapsed = 0L
    private var firstSuccessElapsed = 0L
    private var failures = 0
    private var successes = 0
    private var previous = 0L
    private var stableAfter = 0L
    var duration: Long? = null
        private set

    fun reset(now: Long, grace: Boolean = true) {
        failures = 0; successes = 0; previous = 0
        stableAfter = now + if (grace) 15_000 else 0
        if (active) interrupted = true
    }

    fun round(success: Boolean, elapsed: Long, wall: Long): Transition {
        if (elapsed < stableAfter) return Transition.NONE
        if (previous != 0L && elapsed - previous > 90_000) reset(elapsed, false)
        previous = elapsed
        if (success) {
            failures = 0
            if (!active) return Transition.NONE
            if (successes == 0) firstSuccessElapsed = elapsed
            if (++successes < 2) return Transition.NONE
            duration = if (interrupted) null else (firstSuccessElapsed - startedElapsed).coerceAtLeast(0)
            active = false; successes = 0
            return Transition.RECOVERED
        }
        successes = 0
        if (active) return Transition.NONE
        if (failures == 0) { firstFailureWall = wall; firstFailureElapsed = elapsed }
        if (++failures < 3) return Transition.NONE
        active = true; interrupted = false
        startedWall = firstFailureWall; startedElapsed = firstFailureElapsed
        return Transition.CREATED
    }
}
