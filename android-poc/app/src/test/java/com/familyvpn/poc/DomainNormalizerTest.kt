package com.familyvpn.poc

import org.junit.Assert.*
import org.junit.Test

class DomainNormalizerTest {
    @Test fun extractsAndNormalizesUrls() {
        assertEquals("example.com", DomainNormalizer.normalize(" HTTPS://EXAMPLE.COM.:8443/path?q=hello#top "))
        assertEquals("example.com", DomainNormalizer.normalize("Example.com/path"))
        assertEquals("xn--e1afmkfd.xn--p1ai", DomainNormalizer.normalize("https://пример.рф/путь"))
        assertEquals("xn--e1afmkfd.xn--p1ai", DomainNormalizer.normalize("xn--e1afmkfd.xn--p1ai"))
    }
    @Test fun rejectsAmbiguousOrInvalidAddresses() {
        for (input in listOf("", "127.0.0.1", "2130706433", "[::1]", "https://[::1]/", "localhost",
            "*.example.com", ".example.com", "example..com", "bad_example.com", "-a.example.com", "a-.example.com",
            "example.com:", "example.com:65536", "example.com:abc", "ftp://example.com", "https://user:pass@example.com",
            "example.com%2eevil.test", "bad domain.com", "xn--.com", "https:///example.com")) {
            val failure = runCatching { DomainNormalizer.normalize(input) }.exceptionOrNull()
            assertNotNull("Must reject: $input", failure)
        }
        assertTrue(runCatching { DomainNormalizer.normalize("a".repeat(64) + ".com") }.isFailure)
    }
    @Test fun subdomainsRespectLabelBoundaries() {
        assertTrue(DomainNormalizer.matches("EXAMPLE.COM.", "example.com", false))
        assertFalse(DomainNormalizer.matches("m.example.com", "example.com", false))
        assertTrue(DomainNormalizer.matches("m.example.com", "example.com", true))
        assertFalse(DomainNormalizer.matches("badexample.com", "example.com", true))
        assertFalse(DomainNormalizer.matches("example.com.evil.test", "example.com", true))
    }
    @Test fun normalizedDuplicatesHaveOneIdentity() {
        val domains = listOf("example.com", "EXAMPLE.COM.", "https://example.com/a").map(DomainNormalizer::normalize).toSet()
        assertEquals(setOf("example.com"), domains)
    }
}
