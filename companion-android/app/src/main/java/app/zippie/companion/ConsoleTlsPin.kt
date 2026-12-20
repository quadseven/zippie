package app.zippie.companion

import java.io.IOException
import java.net.HttpURLConnection
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.Base64
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.X509TrustManager

/** TLS trust for the one private console connection selected by managed config. */
internal object ConsoleTlsPin {
    private const val SHA256_BYTES = 32
    private const val SERVER_AUTH_OID = "1.3.6.1.5.5.7.3.1"

    /** Keep diagnostics and remote requests on the system trust store. */
    fun route(wifi: WifiRoute, pin: () -> String?): WifiRoute = WifiRoute { url ->
        val value = pin()?.trim().orEmpty()
        val connection = wifi.open(url) ?: return@WifiRoute null
        if (value.isNotEmpty()) configure(connection, value)
        connection
    }

    fun isValid(pin: String): Boolean {
        val normalized = pin.trim()
        val decoded = try {
            Base64.getDecoder().decode(normalized)
        } catch (_: IllegalArgumentException) {
            return false
        }
        return decoded.size == SHA256_BYTES && Base64.getEncoder().encodeToString(decoded) == normalized
    }

    fun matchesSpki(spki: ByteArray, pin: String): Boolean {
        if (!isValid(pin)) return false
        val expected = Base64.getDecoder().decode(pin.trim())
        val actual = MessageDigest.getInstance("SHA-256").digest(spki)
        return MessageDigest.isEqual(expected, actual)
    }

    fun configure(connection: HttpURLConnection, pin: String) {
        if (!isValid(pin)) throw IOException("console TLS pin is missing or malformed")
        val https = connection as? HttpsURLConnection
            ?: throw IOException("a pinned console connection must use HTTPS")
        https.sslSocketFactory = socketFactory(pin.trim())
        https.instanceFollowRedirects = false
    }

    private fun socketFactory(pin: String): SSLSocketFactory {
        val manager = PinningTrustManager(pin)
        return SSLContext.getInstance("TLS").apply {
            init(null, arrayOf(manager), SecureRandom())
        }.socketFactory
    }

    private class PinningTrustManager(private val pin: String) : X509TrustManager {
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) {
            throw CertificateException("client certificates are not accepted")
        }

        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
            val leaf = chain.firstOrNull() ?: throw CertificateException("empty server certificate chain")
            leaf.checkValidity()
            val eku = leaf.extendedKeyUsage
            if (eku != null && SERVER_AUTH_OID !in eku) {
                throw CertificateException("console certificate is not valid for server authentication")
            }
            if (!ConsoleTlsPin.matchesSpki(leaf.publicKey.encoded, pin)) {
                throw CertificateException("console certificate does not match the configured SPKI pin")
            }
        }

        override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
    }
}
