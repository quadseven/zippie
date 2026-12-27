package zippie

import (
	"net"
	"testing"
	"time"
)

// Start and Close at the same moment ended the program: Start added the
// takeover watcher to the group after Close had begun waiting for it, and a
// group that is added to while a Wait has not returned panics.
//
// The window is narrow - Start has to be held between its two launches while
// Close closes the sockets and the readers leave the group - so this starts
// and closes at once many times rather than once.
func TestStartAndCloseAtOnce(t *testing.T) {
	t.Parallel()
	for i := 0; i < 2000; i++ {
		tr, err := New(Config{
			LocalBind:     &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
			TakeoverAfter: 500 * time.Millisecond,
		})
		if err != nil {
			t.Fatalf("transport: %v", err)
		}
		go tr.Start()
		tr.Close()
	}
}
