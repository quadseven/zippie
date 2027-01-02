package zippie

import (
	"errors"
	"fmt"
)

// Two versions of an engine run beside each other on the same UDP ports (#801).
//
// Every version has a colour, the lowest bit of its epoch, which every frame carries
// already. An end answers with its own epoch and follows one far end, so a pair of one
// colour talks to itself: a filter in the kernel hands each frame to the engine of its
// sender's colour. Phones and carriers see one router with one port.
//
// On the side that faces WireGuard there is nothing to read a colour from. There a
// filter gives the joiner a share of the packets, from none to all. WireGuard at the
// far end answers whoever delivered last, so the downstream follows by itself.
//
// GOING BACK IS THE END OF THE JOINER. Its sockets close, the filters then name a
// process that is not there, and the kernel gives everything to the one that is left.
// It takes no decision and no message, so it also works when the joiner crashes.
type Colour uint8

const (
	// Alone is an engine that shares with nobody until somebody joins it.
	Alone Colour = iota
	JoinEven
	JoinOdd
)

func ParseColour(s string) (Colour, error) {
	switch s {
	case "":
		return Alone, nil
	case "even":
		return JoinEven, nil
	case "odd":
		return JoinOdd, nil
	}
	return Alone, fmt.Errorf("join %q: want even or odd", s)
}

// bit is the lowest bit of this colour's epochs.
func (c Colour) bit() uint32 {
	if c == JoinOdd {
		return 1
	}
	return 0
}

// epoch gives a drawn epoch this colour. An engine that is alone keeps its own.
func (c Colour) epoch(drawn uint32) uint32 {
	if c == Alone {
		return drawn
	}
	return drawn&^1 | c.bit()
}

// foreign says whether a frame belongs to the other version. A joiner can be handed one
// between its bind and its filter, and an end believes the first epoch it hears: it would
// follow the wrong far end and refuse every frame of its own.
func (c Colour) foreign(epoch uint32) bool { return c != Alone && epoch&1 != c.bit() }

// StandAlone is for a joiner that stays when the engine it joined ends. It keeps its legs
// and its epoch, and opens every later leg by itself: nobody is left to name a port. It
// also follows a home end of either colour from now on, because an ordinary one is even.
func (t *Transport) StandAlone() { t.alone.Store(true) }

func (t *Transport) opensItsOwn() bool { return t.cfg.Join == Alone || t.alone.Load() }

// ErrNotJoined is returned for a share asked of an engine that joined nobody.
var ErrNotJoined = errors.New("this engine joined no other one on WireGuard's side, so it has no share")

// SetShare gives this engine that many percent of WireGuard's packets, and the engine
// it joined the rest.
func (t *Transport) SetShare(percent int) error {
	if !t.cfg.sharesTunnelSide() {
		return ErrNotJoined
	}
	if percent < 0 || percent > 100 {
		return fmt.Errorf("a share of %d percent", percent)
	}
	return attachFilterFn(t.local, shareFilter(percent))
}

// A joiner is the second socket of its group, number 1, and the one it joined is
// number 0. When only one is left, both numbers lead to it.
const (
	joinedSocket = 0
	joinerSocket = 1
)

// filterOp is one instruction of a classic packet filter.
type filterOp struct {
	code   uint16
	jt, jf uint8
	k      uint32
}

const (
	opLoadByte    = 0x30 // A = packet[k]
	opLoadWord    = 0x20 // A = the word at k, or one of the kernel's own values
	opAnd         = 0x54 // A &= k
	opModulo      = 0x94 // A %= k
	opJumpEqual   = 0x15 // skip jt if A == k, else jf
	opJumpAtLeast = 0x35 // skip jt if A >= k, else jf
	opAnswer      = 0x06 // the answer is k

	kernelRandom = 0xfffff000 + 56 // SKF_AD_OFF + SKF_AD_RANDOM, linux/filter.h
	// epochLowByte is where the last byte of the epoch lies, in v2 and in v3.
	epochLowByte = HeaderLen - 1
)

// colourFilter sends the frames of the joiner's colour to it. Anything too short to
// hold an epoch goes to the engine that was there first: a load past the end answers 0.
func colourFilter(c Colour) []filterOp {
	return []filterOp{
		{opLoadByte, 0, 0, epochLowByte},
		{opAnd, 0, 0, 1},
		{opJumpEqual, 0, 1, c.bit()},
		{opAnswer, 0, 0, joinerSocket},
		{opAnswer, 0, 0, joinedSocket},
	}
}

func shareFilter(percent int) []filterOp {
	return []filterOp{
		{opLoadWord, 0, 0, kernelRandom},
		{opModulo, 0, 0, 100},
		{opJumpAtLeast, 1, 0, uint32(percent)},
		{opAnswer, 0, 0, joinerSocket},
		{opAnswer, 0, 0, joinedSocket},
	}
}
