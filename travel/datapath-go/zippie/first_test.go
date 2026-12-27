package zippie

import (
	"slices"
	"strings"
	"testing"
	"time"
)

// 800 kbit/s is 100 kB a second, and half a second of it may come at once.
func TestTooMuchClosesTheLaneUntilTheDeviceIsClearlyUnderTheRate(t *testing.T) {
	t.Parallel()
	now := time.Unix(0, 0)
	lane := newFirstLane(800, func() time.Time { return now })
	count := func(packets int, every time.Duration) (admitted int) {
		for range make([]struct{}, packets) {
			now = now.Add(every)
			if lane.admit(1000) {
				admitted++
			}
		}
		return admitted
	}
	if got := count(200, 20*time.Millisecond); got != 200 {
		t.Fatalf("half the rate: %d of 200 went first", got)
	}
	// Twice the rate: 1000 bytes in, 500 back each time, so 50 kB last 100 packets.
	if got := count(1000, 5*time.Millisecond); got < 98 || got > 101 {
		t.Fatalf("twice the rate: %d of 1000 went first, want the first 100 alone", got)
	}
	// From -50 kB to 25 kB at 50 kB a second: a second and a half, 75 packets.
	if got := count(200, 20*time.Millisecond); got < 120 || got > 127 {
		t.Fatalf("back at half the rate: %d of 200 went first, want the last 125", got)
	}
}

func TestAMarkedLargePacketDoesNotWaitForAMissingOne(t *testing.T) {
	t.Parallel()
	r, _ := overtaking(250)
	push(r, 0, "first")
	large := strings.Repeat("x", 1200)
	if got := push(r, 2, large); len(got) != 0 {
		t.Fatal("an ordinary large packet overtook")
	}
	got := texts(r.Push(Frame{Seq: 3, Flags: FlagFirst, Payload: []byte(large + "y")}, nil))
	if !slices.Equal(got, []string{large + "y"}) {
		t.Fatalf("handed up %d packets, want the marked one", len(got))
	}
	if got := texts(push(r, 1, "missing")); !slices.Equal(got, []string{"missing", large}) {
		t.Fatalf("handed up %d packets after the gap closed, want 2", len(got))
	}
}

func TestOnlyADataFrameGoesFirst(t *testing.T) {
	t.Parallel()
	for flags, want := range map[uint8]bool{
		FlagFirst: true, FlagFirst | FlagDuplicate: true, FlagFirst | FlagRetransmit: true,
		0: false, FlagKeepalive | FlagKeepaliveReply: false,
	} {
		if got := goesFirst(Frame{Flags: flags}.Pack()); got != want {
			t.Errorf("flags %#x: %v, want %v", flags, got, want)
		}
	}
}
