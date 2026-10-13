package com.familyvpn.poc

import org.junit.Assert.*
import org.junit.Test
import java.util.TimeZone

class DiagnosticPolicyTest {
    @Test fun reportTimeAlwaysUsesGmt3() {
        val original = TimeZone.getDefault()
        try {
            TimeZone.setDefault(TimeZone.getTimeZone("America/Los_Angeles"))
            assertEquals("1970-01-01 03:00:00 GMT+03:00", DiagnosticTime.format(0))
            assertEquals("1970-01-01_03-00-00", DiagnosticTime.format(0, "yyyy-MM-dd_HH-mm-ss"))
        } finally { TimeZone.setDefault(original) }
    }
    @Test fun threeFailuresOneIncidentAndTwoSuccessesRecovery() {
        val tracker = IncidentTracker()
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 30_000, 100_000))
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 60_000, 130_000))
        assertEquals(IncidentTracker.Transition.CREATED, tracker.round(false, 90_000, 160_000))
        assertEquals(100_000, tracker.startedWall)
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 120_000, 190_000))
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(true, 150_000, 220_000))
        assertEquals(IncidentTracker.Transition.RECOVERED, tracker.round(true, 180_000, 250_000))
        assertEquals(120_000L, tracker.duration)
    }
    @Test fun successBreaksFailureSequence() {
        val tracker = IncidentTracker()
        tracker.round(false, 30_000, 30_000); tracker.round(false, 60_000, 60_000)
        tracker.round(true, 90_000, 90_000)
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 120_000, 120_000))
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 150_000, 150_000))
        assertEquals(IncidentTracker.Transition.CREATED, tracker.round(false, 180_000, 180_000))
    }
    @Test fun graceAndSchedulingGapDoNotInventFailures() {
        val tracker = IncidentTracker()
        tracker.reset(0)
        tracker.round(false, 1_000, 1_000)
        tracker.round(false, 30_000, 30_000); tracker.round(false, 60_000, 60_000)
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 200_000, 200_000))
        assertEquals(IncidentTracker.Transition.NONE, tracker.round(false, 230_000, 230_000))
        assertEquals(IncidentTracker.Transition.CREATED, tracker.round(false, 260_000, 260_000))
    }
    @Test fun interruptedObservationHasUnknownDuration() {
        val tracker = IncidentTracker(true)
        tracker.reset(0)
        tracker.round(true, 30_000, 30_000)
        assertEquals(IncidentTracker.Transition.RECOVERED, tracker.round(true, 60_000, 60_000))
        assertNull(tracker.duration)
        assertTrue(tracker.interrupted)
    }
    @Test fun wallClockChangeDoesNotChangeDuration() {
        val tracker = IncidentTracker()
        tracker.round(false, 30_000, 1_000_000); tracker.round(false, 60_000, 1_030_000)
        tracker.round(false, 90_000, 1_060_000)
        tracker.round(true, 120_000, 5_000_000); tracker.round(true, 150_000, 5_030_000)
        assertEquals(90_000L, tracker.duration)
    }
}
