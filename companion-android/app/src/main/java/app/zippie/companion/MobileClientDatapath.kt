package app.zippie.companion

/** The real Go client, from app/libs/zippie.aar. */
class MobileClientDatapath(configJson: String) : ClientDatapath {
    private val client: mobile.Client = mobile.Mobile.newClient(configJson)

    override fun start() = client.start()

    /** The core refuses this for a client without a key. */
    override fun attachTunnel(fd: Int) = client.attachTunnel(fd.toLong())

    override fun addLeg(leg: ClientLeg, remote: String, pin: (Int) -> Unit) =
        client.addPinnedLink(
            leg.pathId.toLong(), leg.label, remote, 1L,
            mobile.SocketPin { _, socket -> pin(socket.toInt()) },
        )

    override fun removeLeg(leg: ClientLeg) = client.removeLink(leg.pathId.toLong())

    override fun probe() = client.sendKeepalives()

    override fun stop() = client.stop()
}
