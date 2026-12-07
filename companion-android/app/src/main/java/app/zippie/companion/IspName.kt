package app.zippie.companion

/**
 * The DNS half of naming the provider behind this phone's cellular uplink.
 *
 * WHY THE PHONE RESOLVES THIS AT ALL. The router can see the address a leg
 * arrives from, but for a phone behind carrier NAT that address is the carrier
 * edge, and only the phone knows which network it is actually on. The router
 * side already resolves and displays `isp_name` for legs that report it
 * (zippie#172); this is the reporting half.
 *
 * A PORT OF THE ROUTER'S RESOLVER, deliberately. `travel/bond-agent/zippie/isp.py`
 * makes exactly these queries and validates exactly these records, and two
 * implementations that disagree about what a Team Cymru record means would show
 * two different names for one uplink. Keeping the parsing identical, down to the
 * field-count checks, is what keeps them agreeing.
 *
 * PURE, AND THAT IS THE POINT. No socket, no Android, no clock: just bytes in
 * and names out, so every branch below is provable in a plain JUnit test with a
 * synthetic packet. The part that touches the radio is [CellularDnsRoute].
 *
 * NO NEW DEPENDENCY. A full DNS library for four query types would be a larger
 * surface than the twenty lines of wire format actually used, and the app
 * already hand-rolls its one console HTTP call for the same reason.
 */
object IspDns {
    const val TYPE_A = 1
    const val TYPE_PTR = 12
    const val TYPE_TXT = 16
    const val CLASS_IN = 1

    /**
     * Suffixes where the registrable domain is three labels, so the provider is
     * the label before `co.uk` rather than `co`. The same list as the router's.
     */
    private val MULTI_LABEL_SUFFIXES = setOf(
        "co.uk", "com.au", "co.jp", "co.nz", "co.za", "com.br", "com.mx", "com.sg", "com.tr",
    )

    private val GENERIC_LABELS = setOf("co", "com", "edu", "gov", "net", "org")

    /** A query packet for [name], with [id] so a reply can be matched to it. */
    fun query(id: Int, name: String, qtype: Int): ByteArray =
        short(id) + short(0x0100) + short(1) + short(0) + short(0) + short(0) +
            encodeName(name) + short(qtype) + short(CLASS_IN)

    /** The wire form of a dotted name: length-prefixed labels and a root byte. */
    fun encodeName(name: String): ByteArray {
        val labels = name.trimEnd('.').split('.')
        require(labels.isNotEmpty() && labels.none { it.isEmpty() || it.length > 63 }) {
            "invalid DNS name"
        }
        val out = java.io.ByteArrayOutputStream()
        for (label in labels) {
            val bytes = label.toByteArray(Charsets.US_ASCII)
            out.write(bytes.size)
            out.write(bytes)
        }
        out.write(0)
        require(out.size() <= 255) { "DNS name is too long" }
        return out.toByteArray()
    }

    /**
     * The name at [offset] and how many bytes its labels took in the packet.
     *
     * Compression pointers are followed, and a pointer costs two bytes no
     * matter how deep the chain goes, which is what the answer parser needs to
     * keep its offsets right. A pointer that loops is refused rather than
     * followed forever: a hostile packet must not be able to hang the phone.
     */
    fun readName(packet: ByteArray, offset: Int): Pair<String, Int> {
        val labels = mutableListOf<String>()
        var cursor = offset
        var consumed = 0
        var jumped = false
        val seen = mutableSetOf<Int>()
        repeat(128) {
            require(cursor < packet.size) { "truncated DNS name" }
            val size = packet[cursor].toInt() and 0xFF
            when {
                size == 0 -> {
                    if (!jumped) consumed += 1
                    return labels.joinToString(".") to consumed
                }
                (size and 0xC0) == 0xC0 -> {
                    require(cursor + 1 < packet.size) { "truncated DNS pointer" }
                    val pointer = ((size and 0x3F) shl 8) or (packet[cursor + 1].toInt() and 0xFF)
                    require(pointer < packet.size && seen.add(pointer)) { "invalid DNS pointer" }
                    if (!jumped) consumed += 2
                    cursor = pointer
                    jumped = true
                }
                (size and 0xC0) != 0 -> throw IllegalArgumentException("invalid DNS label")
                else -> {
                    cursor += 1
                    require(cursor + size <= packet.size) { "truncated DNS label" }
                    labels += String(packet, cursor, size, Charsets.US_ASCII)
                    cursor += size
                    if (!jumped) consumed += size + 1
                }
            }
        }
        throw IllegalArgumentException("DNS name has too many labels")
    }

    /**
     * The reply's answer values for [expectedName] and [qtype], or none when the
     * packet is not a reply to that question.
     *
     * The id, the reply bit, the question name, type and class are all checked,
     * because anything on the path can answer a UDP query and a TXT record
     * about somebody else's domain must never be read as this phone's provider.
     */
    fun answers(packet: ByteArray, expectedId: Int, expectedName: String, qtype: Int): List<String> {
        if (packet.size < 12) return emptyList()
        val id = u16(packet, 0)
        val flags = u16(packet, 2)
        val questions = u16(packet, 4)
        val answerCount = u16(packet, 6)
        if (id != expectedId) return emptyList()
        if ((flags and 0x8000) == 0) return emptyList()
        if ((flags and 0x0200) != 0) return emptyList()
        if ((flags and 0x000F) != 0) return emptyList()
        if (questions != 1) return emptyList()
        var offset = 12
        val (questionName, size) = readName(packet, offset)
        offset += size
        require(offset + 4 <= packet.size) { "truncated DNS question" }
        val questionType = u16(packet, offset)
        val questionClass = u16(packet, offset + 2)
        offset += 4
        if (!sameDnsName(questionName, expectedName)) return emptyList()
        if (questionType != qtype || questionClass != CLASS_IN) return emptyList()
        return answerValues(packet, offset, answerCount, qtype, expectedName)
    }

    private fun answerValues(
        packet: ByteArray,
        start: Int,
        count: Int,
        qtype: Int,
        expectedName: String,
    ): List<String> {
        val values = mutableListOf<String>()
        var offset = start
        repeat(count) {
            val (owner, size) = readName(packet, offset)
            offset += size
            require(offset + 10 <= packet.size) { "truncated DNS answer" }
            val type = u16(packet, offset)
            val clazz = u16(packet, offset + 2)
            val dataSize = u16(packet, offset + 8)
            offset += 10
            require(offset + dataSize <= packet.size) { "truncated DNS answer data" }
            val dataOffset = offset
            val data = packet.copyOfRange(offset, offset + dataSize)
            offset += dataSize
            if (sameDnsName(owner, expectedName) && clazz == CLASS_IN && type == qtype) {
                answerValue(type, data, packet, dataOffset)?.let { values += it }
            }
        }
        return values
    }

    private fun answerValue(type: Int, data: ByteArray, packet: ByteArray, dataOffset: Int): String? =
        when (type) {
            TYPE_A -> if (data.size == 4) data.joinToString(".") { (it.toInt() and 0xFF).toString() } else null
            TYPE_PTR -> readName(packet, dataOffset).first.ifEmpty { null }
            TYPE_TXT -> txtValue(data).ifEmpty { null }
            else -> null
        }

    /** The bytes a TXT record's character-strings spell, concatenated. */
    fun txtValue(data: ByteArray): String {
        val out = StringBuilder()
        var offset = 0
        while (offset < data.size) {
            val size = data[offset].toInt() and 0xFF
            offset += 1
            require(offset + size <= data.size) { "truncated DNS TXT record" }
            out.append(String(data, offset, size, Charsets.UTF_8))
            offset += size
        }
        return out.toString()
    }

    /**
     * A display name for a reverse-DNS hostname, or null when it says nothing
     * about a provider.
     *
     * `customer.example-broadband.net` names Example-Broadband, the registrable
     * domain's label. `x.arpa` and `x.local` name no provider, and neither does
     * a bare gTLD. The result is a label, not the whole hostname, so it can go
     * on a screen and into an announce body of bounded size.
     */
    fun providerFromPtr(hostname: String): String? {
        val labels = hostname.trimEnd('.').lowercase().split('.')
        if (labels.size < 2 || labels.last() in setOf("arpa", "localhost", "local")) return null
        val suffix = labels.takeLast(2).joinToString(".")
        val provider =
            if (suffix in MULTI_LABEL_SUFFIXES && labels.size >= 3) labels[labels.size - 3]
            else labels[labels.size - 2]
        if (provider in GENERIC_LABELS) return null
        val label = provider.replace('_', '-').trim('-')
        if (label.isEmpty()) return null
        if (!label.all { it == '-' || (it.code < 128 && it.isLetterOrDigit()) }) return null
        return label.split('-').joinToString("-") { part ->
            part.replaceFirstChar { it.uppercaseChar() }
        }
    }

    /**
     * The ASN in a Team Cymru origin record, or null unless the record is well
     * formed AND its prefix contains [expectedIp].
     *
     * The containment check is the difference between a name for this caller's
     * address and a name for whatever the resolver felt like answering with.
     */
    fun originAsn(record: String, expectedIp: String): String? {
        val fields = cymruFields(record, 5) ?: return null
        val asn = fields[0]
        val network = fields[1]
        if (asn.isEmpty() || !asn.all { it in '0'..'9' }) return null
        if (!validCymruMetadata(fields[2], fields[3], fields[4])) return null
        val address = ipv4(expectedIp) ?: return null
        val (base, mask) = prefix(network) ?: return null
        return if ((address and mask) == base) asn else null
    }

    /**
     * The provider in a Team Cymru ASN record, or null unless the record is well
     * formed, names [expectedAsn], and carries a printable name of bounded size.
     *
     * The router's own field validation (two-letter country, non-empty registry,
     * an ISO allocation date) is repeated here so a resolver that answers with
     * junk produces no name rather than a plausible-looking one.
     */
    fun providerFromCymru(record: String, expectedAsn: String): String? {
        val fields = cymruFields(record, 5) ?: return null
        val asn = fields[0]
        if (asn != expectedAsn) return null
        if (asn.isEmpty() || !asn.all { it in '0'..'9' }) return null
        if (!validCymruMetadata(fields[1], fields[2], fields[3])) return null
        val provider = fields[4]
        if (provider.isEmpty()) return null
        if (provider.lowercase() in setOf("unknown", "n/a", "none")) return null
        if (provider.length > 64) return null
        if (!provider.all { it.code in 32..126 }) return null
        return provider
    }

    /** The first value that is a dotted-quad IPv4 address, or null. */
    fun firstIpv4(values: List<String>): String? = values.firstOrNull { ipv4(it) != null }

    /** A dotted quad as one 32-bit number, or null when [text] is not one. */
    fun ipv4(text: String): Long? {
        val parts = text.split('.')
        if (parts.size != 4) return null
        var value = 0L
        for (part in parts) {
            val octet = part.toIntOrNull() ?: return null
            if (octet !in 0..255) return null
            // Leading zeros are not an address: "010" is octal somewhere else.
            if (part != octet.toString()) return null
            value = (value shl 8) or octet.toLong()
        }
        return value
    }

    private fun prefix(network: String): Pair<Long, Long>? {
        val slash = network.indexOf('/')
        if (slash <= 0) return null
        val address = ipv4(network.substring(0, slash)) ?: return null
        val bits = network.substring(slash + 1).toIntOrNull() ?: return null
        if (bits !in 0..32) return null
        val mask = if (bits == 0) 0L else (0xFFFFFFFFL shl (32 - bits)) and 0xFFFFFFFFL
        return (address and mask) to mask
    }

    private fun cymruFields(record: String, expectedCount: Int): List<String>? {
        val fields = record.split("|").map { it.trim().trim('"').trim() }
        return if (fields.size == expectedCount) fields else null
    }

    private fun validCymruMetadata(country: String, registry: String, allocationDate: String): Boolean {
        if (country.length != 2) return false
        if (!country.all { it in 'a'..'z' || it in 'A'..'Z' }) return false
        if (registry.isEmpty()) return false
        return try {
            java.time.LocalDate.parse(allocationDate)
            true
        } catch (e: java.time.format.DateTimeParseException) {
            false
        }
    }

    private fun sameDnsName(name: String, expected: String): Boolean =
        name.trimEnd('.').equals(expected.trimEnd('.'), ignoreCase = true)

    private fun u16(bytes: ByteArray, offset: Int): Int =
        ((bytes[offset].toInt() and 0xFF) shl 8) or (bytes[offset + 1].toInt() and 0xFF)

    private fun short(value: Int): ByteArray =
        byteArrayOf((value shr 8).toByte(), value.toByte())
}
