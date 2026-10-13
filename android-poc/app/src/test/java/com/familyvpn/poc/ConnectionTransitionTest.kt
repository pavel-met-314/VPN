package com.familyvpn.poc

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class ConnectionTransitionTest {
    @Test fun validationFailurePreservesRunningConnection() {
        var active = "primary"
        val outcome = runCatching { ConnectionTransition.apply("reserve",
            validate = { error("invalid candidate") }, stop = { active = "stopped" }, start = { active = it }) }
        assertTrue(outcome.isFailure)
        assertEquals("primary", active)
    }
    @Test fun failedStartDoesNotSelectFallback() {
        var active = "primary"
        val steps = mutableListOf<String>()
        val outcome = runCatching { ConnectionTransition.apply("reserve",
            validate = { steps += "validated" }, stop = { active = "stopped"; steps += "stopped" },
            start = { steps += it; error("core failed") }) }
        assertTrue(outcome.isFailure)
        assertEquals("stopped", active)
        assertEquals(listOf("validated", "stopped", "reserve"), steps)
    }
    @Test fun serializedCommandsFinishInOrder() {
        val executor = Executors.newSingleThreadExecutor()
        val steps = mutableListOf<String>()
        try {
            for (role in listOf("reserve", "primary")) executor.submit {
                ConnectionTransition.apply(role, { steps += "check:$it" }, { steps += "stop" }, { steps += "start:$it" })
            }
            executor.shutdown()
            assertTrue(executor.awaitTermination(5, TimeUnit.SECONDS))
            assertEquals(listOf("check:reserve", "stop", "start:reserve", "check:primary", "stop", "start:primary"), steps)
        } finally { executor.shutdownNow() }
    }
}
