package com.familyvpn.poc

import org.junit.Assert.assertEquals
import org.junit.Test

class DiagnosticAssessmentTest {
    @Test fun evidenceDoesNotClaimUnderlyingCause() {
        assertEquals("PROFILE_DNS_PATH", DiagnosticAssessment.classify(true, false, true, true))
        assertEquals("PROFILE_PATH", DiagnosticAssessment.classify(true, false, false, false))
        assertEquals("UNDETERMINED", DiagnosticAssessment.classify(false, false, true, false))
        // Success through profile may be direct because of a bypass rule.
        assertEquals("CONTROL_REACHABLE_DURING_TEST", DiagnosticAssessment.classify(true, true, false, true))
    }
    @Test fun coreMessagesAreConvertedToCategoriesOnly() {
        assertEquals("DNS_UPSTREAM_ERROR", DiagnosticAssessment.coreCategory("dns exchange failed: private.example token=SECRET"))
        assertEquals("TLS_ERROR", DiagnosticAssessment.coreCategory("tls handshake error user=SECRET"))
        assertEquals("UNCLASSIFIED", DiagnosticAssessment.coreCategory("SECRET unknown message"))
    }
}
