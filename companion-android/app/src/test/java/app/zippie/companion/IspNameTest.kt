package app.zippie.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The DNS parsing half of the ISP name, against synthetic packets.
 *
 * Mirrors the router side cases (`travel/bond-agent/tests/test_isp_name.py`):
 * the two implementations read the same records, so they are proven against
 * the same shapes. No socket and no device is involved.
 */
class IspNameTest {

    private fun short(value: Int): ByteArray =
        byteArrayOf((value shr 8).toByte(), value.toByte())

    private fun int(value: Int): ByteArray =
        short(value shr 16) + short(value and 0xFFFF)

    /** One reply with a single answer, the question echoed and a pointer owner. */
    private fun answerPacket(
        qname: String,
        qtype: Int,
        rdata: ByteArray,
        answerName: String? = null,
    ): Pair<Int, ByteArray> {
        val id = 0x1234
        val question = IspDns.encodeName(qname) + short(qtype) + short(1)
        val owner = if (answerName != null) {
            IspDns.encodeName(answerName)
        } else {
            byteArrayOf(0xC0.toByte(), 0x0C.toByte())
        }
        val answer = owner + short(qtype) + short(1) + int(60) + short(rdata.size) + rdata
        val header = short(id) + short(0x8180) + short(1) + short(1) + short(0) + short(0)
        return id to (header + question + answer)
    }

    @Test
    fun `compressed ptr and txt answers are decoded`() {
        val ptrName = "customer.provider.test"
        val (ptrId, ptrPacket) =
            answerPacket("17.100.51.198.in-addr.arpa", IspDns.TYPE_PTR, IspDns.encodeName(ptrName))
        assertEquals(
            listOf(ptrName),
            IspDns.answers(ptrPacket, ptrId, "17.100.51.198.in-addr.arpa", IspDns.TYPE_PTR),
        )

        val record = "64500 | 198.51.100.0/24 | ZZ | test | 2020-01-01 | Example Broadband"
        val txtData = byteArrayOf(record.length.toByte()) + record.toByteArray(Charsets.US_ASCII)
        val (txtId, txtPacket) =
            answerPacket("17.100.51.198.origin.asn.cymru.com", IspDns.TYPE_TXT, txtData)
        assertEquals(
            listOf(record),
            IspDns.answers(txtPacket, txtId, "17.100.51.198.origin.asn.cymru.com", IspDns.TYPE_TXT),
        )
    }

    @Test
    fun `a mismatched question or answer owner is rejected`() {
        val data = byteArrayOf(198.toByte(), 51.toByte(), 100.toByte(), 17.toByte())
        val (wrongQuestionId, wrongQuestion) = answerPacket("other.test", IspDns.TYPE_A, data)
        assertTrue(
            IspDns.answers(wrongQuestion, wrongQuestionId, "myip.opendns.com", IspDns.TYPE_A).isEmpty(),
        )

        val (wrongOwnerId, wrongOwner) =
            answerPacket("myip.opendns.com", IspDns.TYPE_A, data, answerName = "other.test")
        assertTrue(
            IspDns.answers(wrongOwner, wrongOwnerId, "myip.opendns.com", IspDns.TYPE_A).isEmpty(),
        )
    }

    @Test
    fun `a question for another record type is rejected`() {
        val (id, packet) =
            answerPacket(
                "myip.opendns.com",
                IspDns.TYPE_A,
                byteArrayOf(198.toByte(), 51.toByte(), 100.toByte(), 17.toByte()),
            )
        assertTrue(IspDns.answers(packet, id, "myip.opendns.com", IspDns.TYPE_PTR).isEmpty())
    }

    @Test
    fun `cymru origin and asn records are validated`() {
        assertEquals(
            "64500",
            IspDns.originAsn("64500 | 198.51.100.0/24 | ZZ | test | 2020-01-01", "198.51.100.17"),
        )
        assertEquals(
            "Example Broadband",
            IspDns.providerFromCymru("64500 | ZZ | test | 2020-01-04 | Example Broadband", "64500"),
        )
    }

    @Test
    fun `malformed or unrelated cymru records are rejected`() {
        assertNull(IspDns.originAsn("unrelated | text", "198.51.100.17"))
        assertNull(IspDns.originAsn("64500 | not-a-prefix | ZZ | test | 2020-01-01", "198.51.100.17"))
        assertNull(IspDns.originAsn("64500 | 198.51.100.0/24 | ZZ | test | not-a-date", "198.51.100.17"))
        // The prefix does not contain the address that was asked about.
        assertNull(IspDns.originAsn("64500 | 198.51.100.0/24 | ZZ | test | 2020-01-01", "203.0.113.8"))
        assertNull(IspDns.providerFromCymru("64501 | ZZ | test | 2020-01-04 | Wrong ASN", "64500"))
        assertNull(IspDns.providerFromCymru("64500 | ZZ | test | not-a-date | Bad Date", "64500"))
    }

    @Test
    fun `truncated txt data is refused`() {
        val (id, packet) =
            answerPacket("example.test", IspDns.TYPE_TXT, byteArrayOf(6.toByte()) + "short".toByteArray())
        assertThrows(IllegalArgumentException::class.java) {
            IspDns.answers(packet, id, "example.test", IspDns.TYPE_TXT)
        }
    }

    @Test
    fun `a ptr hostname yields the provider label`() {
        assertEquals("Provider", IspDns.providerFromPtr("customer.provider.test"))
        assertEquals("Example-Broadband", IspDns.providerFromPtr("x.example-broadband.co.uk"))
        assertNull(IspDns.providerFromPtr("17.100.51.198.in-addr.arpa"))
        assertNull(IspDns.providerFromPtr("com.test"))
        assertNull(IspDns.providerFromPtr("local"))
    }

    @Test
    fun `the first ipv4 answer wins`() {
        assertEquals(
            "198.51.100.17",
            IspDns.firstIpv4(listOf("not-an-ip", "198.51.100.17", "203.0.113.8")),
        )
        // Leading zeros are not an address.
        assertNull(IspDns.firstIpv4(listOf("198.51.100.017")))
        assertNull(IspDns.firstIpv4(emptyList()))
    }

    @Test
    fun `a name round trips through the wire form`() {
        val name = "17.100.51.198.origin.asn.cymru.com"
        val wire = IspDns.encodeName(name)
        val (back, consumed) = IspDns.readName(wire, 0)
        assertEquals(name, back)
        assertEquals(wire.size, consumed)
    }

    @Test
    fun `a compression pointer loop is refused`() {
        val packet = byteArrayOf(0xC0.toByte(), 0.toByte())
        assertThrows(IllegalArgumentException::class.java) { IspDns.readName(packet, 0) }
    }
}
