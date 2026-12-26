package zippie

import "sync/atomic"

// DefaultDuplicateMaxBytes is the size split between "interactive, duplicate
// it" and "bulk, spray it".
//
// A WireGuard data packet adds 32 bytes of its own header to the inner packet.
// A bare TCP ACK is ~40 bytes inner, a G.711 voice frame ~200, a full-MTU data
// packet ~1420. 250 sits above the interactive cluster and well below bulk, so
// the split is not sensitive to the exact value.
const DefaultDuplicateMaxBytes = 250

// ClassifierConfig is how aggressively to trade bandwidth for reliability.
type ClassifierConfig struct {
	DuplicateMaxBytes int
	// DuplicateEnabled off disables duplication entirely without changing
	// anything else. The right setting when every path is metered and the data
	// budget matters more than the call - which is the case on a bond of two
	// capped cellular legs, where duplication was measured at 18% of packets.
	DuplicateEnabled bool
	// DuplicateAll duplicates regardless of size. For an unmetered pair where
	// reliability is the only goal.
	DuplicateAll bool
}

func DefaultClassifierConfig() ClassifierConfig {
	return ClassifierConfig{
		DuplicateMaxBytes: DefaultDuplicateMaxBytes,
		DuplicateEnabled:  true,
	}
}

// Classifier picks a SendMode per packet, from the only signal available
// without inspecting encrypted payload: size.
type Classifier struct {
	cfg ClassifierConfig

	Single     atomic.Uint64
	Sprayed    atomic.Uint64
	Duplicated atomic.Uint64
	Overhead   atomic.Uint64
}

func NewClassifier(cfg ClassifierConfig) *Classifier { return &Classifier{cfg: cfg} }

// Stats reports the counters under the names the DASHBOARDS read, which are the
// Python SendMode values - `spray` and `duplicate`, not the Go field spellings
// Sprayed and Duplicated. Renaming here rather than renaming the fields keeps
// the Go code idiomatic and the wire compatible.
func (c *Classifier) Stats() map[string]uint64 {
	single := c.Single.Load()
	sprayed := c.Sprayed.Load()
	duplicated := c.Duplicated.Load()
	total := single + sprayed + duplicated
	if total == 0 {
		total = 1 // Python's `or 1`: an idle classifier reports 0%, not a panic
	}
	return map[string]uint64{
		"single":    single,
		"spray":     sprayed,
		"duplicate": duplicated,
		// Round half UP. Python's round() is half-to-EVEN, so the two can differ
		// by one point on an exact .5 (1 of 40 = 2.5% -> Python 2, here 3).
		// Immaterial for a dashboard gauge, and not worth reimplementing
		// banker's rounding to hide; noted so nobody reads a 1-point gap as a
		// counting bug.
		"duplicate_pct": (duplicated*100 + total/2) / total,
		"overhead":      c.Overhead.Load(),
	}
}

// ModeFor chooses how to send a payload of this size given how many paths are
// currently usable. overhead marks the tunnel's own traffic, which is sent once.
// quickestKnown says whether the scheduler can name the quickest path.
func (c *Classifier) ModeFor(size, pathsAvailable int, overhead, quickestKnown bool) SendMode {
	if overhead {
		c.Overhead.Add(1)
		c.Single.Add(1)
		return ModeSingle
	}
	if pathsAvailable <= 1 {
		c.Single.Add(1)
		return ModeSingle
	}
	if c.cfg.DuplicateEnabled && (c.cfg.DuplicateAll || size <= c.cfg.DuplicateMaxBytes) {
		c.Duplicated.Add(1)
		return ModeDuplicate
	}
	if quickestKnown && size <= c.cfg.DuplicateMaxBytes {
		// Sent once, so it goes where it arrives first rather than in turn.
		c.Single.Add(1)
		return ModeSingle
	}
	c.Sprayed.Add(1)
	return ModeSpray
}
