package zippie

// How much each of the bond's sockets may hold (#750). The kernel's own
// default, 212992 bytes, is about 90 full frames, which a satellite link fills
// in 20 ms. DECISIONS.md D41 says how these were chosen. The Python engine has
// the same two numbers in travel/bond-agent/zippie/transport.py.
const (
	ReceiveBufferBytes = 2 << 20
	SendBufferBytes    = 512 << 10
)
