package zippie

import (
	"slices"
	"strings"
	"testing"
	"time"
)

func overtaking(limit int) (*Reassembler, *time.Time) {
	now := time.Unix(1000, 0)
	r := NewReassembler(250 * time.Millisecond)
	r.overtakeMaxBytes = limit
	r.now = func() time.Time { return now }
	return r, &now
}

func texts(out [][]byte) []string {
	var got []string
	for _, p := range out {
		got = append(got, string(p))
	}
	return got
}

func TestASmallPacketDoesNotWaitForASlowerLeg(t *testing.T) {
	t.Parallel()
	bulk := strings.Repeat("b", 251) // one byte over the limit
	r, _ := overtaking(250)
	push(r, 0, "first")

	if got := texts(push(r, 2, strings.Repeat("s", 250))); len(got) != 1 {
		t.Fatalf("a packet of exactly the limit gave %q, want it at once", got)
	}
	if got := push(r, 3, bulk); len(got) != 0 {
		t.Fatalf("a bulk packet came out ahead of the gap: %q", got)
	}
	// The gap closes: the bulk packets come out in order, the small one not again.
	if got := texts(push(r, 1, "gap")); !slices.Equal(got, []string{"gap", bulk}) {
		t.Fatalf("closing the gap gave %d packets, want the gap and the bulk one", len(got))
	}
	if got := push(r, 2, "again"); len(got) != 0 {
		t.Fatalf("a second copy was handed up: %q", got)
	}
	if r.Stats.Delivered != 4 || r.Stats.Overtaken != 1 {
		t.Fatalf("delivered %d and overtaken %d, want 4 and 1", r.Stats.Delivered, r.Stats.Overtaken)
	}
}

func TestAGapBehindASmallPacketIsStillAskedForAndGivenUp(t *testing.T) {
	t.Parallel()
	r, now := overtaking(250)
	push(r, 0, "first")
	push(r, 2, "small")
	if got := r.MissingSince(nil); !slices.Equal(got, []uint64{1}) {
		t.Fatalf("missing %v, want the packet in front of the small one", got)
	}
	*now = now.Add(250 * time.Millisecond)
	if got := r.Tick(nil); len(got) != 0 {
		t.Fatalf("the deadline handed up %q again", got)
	}
	if r.Stats.LostEstimate != 1 || r.Buffered() != 0 {
		t.Fatalf("lost %d with %d held, want 1 and 0", r.Stats.LostEstimate, r.Buffered())
	}
	if got := texts(push(r, 3, "next")); !slices.Equal(got, []string{"next"}) {
		t.Fatalf("the stream did not go on: %q", got)
	}
}

func TestWithoutALimitEveryPacketWaits(t *testing.T) {
	t.Parallel()
	r, _ := overtaking(0)
	push(r, 0, "first")
	if got := push(r, 2, "small"); len(got) != 0 {
		t.Fatalf("handed up early with the setting off: %q", got)
	}
}

func TestBothEndsHandTheLimitToTheReassembler(t *testing.T) {
	t.Parallel()
	travel, err := NewTravel(TravelConfig{Local: freeUDPAddr(t), ReorderDeadline: time.Second, OvertakeMaxBytes: 99})
	if err != nil {
		t.Fatal(err)
	}
	defer travel.Close()
	home := DefaultHomeConfig()
	home.Listen, home.Local, home.OvertakeMaxBytes = freeUDPAddr(t), freeUDPAddr(t), 98
	h, err := NewHome(home)
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	if a, b := travel.reassembler.overtakeMaxBytes, h.reassembler.overtakeMaxBytes; a != 99 || b != 98 {
		t.Fatalf("travel got %d and home %d, want 99 and 98", a, b)
	}
}
