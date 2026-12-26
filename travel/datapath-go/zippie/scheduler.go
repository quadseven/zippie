package zippie

// SendMode mirrors datapath.py's SendMode. Mode is chosen per PACKET, not per
// tunnel, so a duplicated voice stream and a sprayed bulk download share one
// bond without either knowing about the other.
type SendMode int

const (
	// ModeSingle sends one copy on the quickest carrying path, or the heaviest
	// while no round trip is known.
	ModeSingle SendMode = iota
	// ModeDuplicate sends a copy on the quickest carrying path and, by default,
	// one on the heaviest of the rest.
	// It buys immunity to loss on either one, which is what keeps a call up
	// through a 3-second obstruction.
	ModeDuplicate
	// ModeSpray sends one copy, path chosen by weighted round-robin. Aggregate
	// bandwidth, at the cost of occasional reordering.
	ModeSpray
)

// minDuplicateFanout is how many paths a duplicated packet goes on, however many
// are up (DECISIONS.md D4). It is the default and the floor. Two covers one path dying or dropping the packet; a
// copy on every path made each added leg raise the price of every duplicate.
const minDuplicateFanout = 2

// duplicateLossSamples is how many samples in a row widen or narrow the fan-out.
const duplicateLossSamples = 3

// PathState is what the scheduler needs to know about one path. Deliberately
// not the agent's full path type, so this package stays free of config and
// can be tested without building an agent.
type PathState struct {
	PathID  uint8
	Name    string
	Weight  int
	Healthy bool
}

// Scheduler chooses which path(s) each packet goes on.
//
// Paths can be added and removed at ANY time - that is the "add a hotspot
// mid-drive" requirement. Sequence numbers are global rather than per-path, so
// membership changes never disturb the receiver's ordering; it cannot even
// tell the set changed.
type Scheduler struct {
	paths []PathState // slice, not map: ordered iteration and no per-packet hashing
	seq   uint64
	// Fractional credit per path for weighted round-robin. Integer "send every
	// Nth" clumps badly at uneven weights (169 vs 70 measured live) and
	// clumping shows up as jitter; accumulating credit spreads them smoothly.
	credit []float64
	// Scratch reused across calls so steady-state selection and framing allocate nothing.
	scratch      []uint8
	frameScratch [][]byte

	// fanout bounds a duplicate; wide lifts the bound while every carrying path
	// is losing (UpdateDuplicateLoss).
	fanout     int
	wide       bool
	lossStreak int

	// The path small packets go on (chooseQuickest).
	quickest    uint8
	hasQuickest bool
}

func NewScheduler() *Scheduler { return &Scheduler{fanout: minDuplicateFanout} }

// SetDuplicateFanout sets the bound. One copy is not a duplicate, so anything
// below two is two.
func (s *Scheduler) SetDuplicateFanout(n int) { s.fanout = max(minDuplicateFanout, n) }

// UpdateDuplicateLoss takes one sample of the loss on each carrying path, as a
// percentage, or false where it is not known.
//
// Widening answers loss that hits every path at once, so it takes EVERY path
// over the threshold, and ANY path under half of it ends the episode. One bad
// path must never widen: the weights already steer around it. A path that is
// added, removed, held or revived starts the evidence again.
func (s *Scheduler) UpdateDuplicateLoss(threshold float64, loss func(uint8) (float64, bool)) {
	carrying := s.carryingPaths(nil)
	every, any := true, false
	for _, id := range carrying {
		pct, known := loss(id)
		if !known {
			s.resetDuplicateLoss()
			return
		}
		every = every && pct > threshold
		any = any || pct < threshold/2
	}
	if threshold <= 0 || len(carrying) <= s.fanout {
		s.resetDuplicateLoss()
		return
	}
	if (s.wide && !any) || (!s.wide && !every) {
		s.lossStreak = 0
		return
	}
	s.lossStreak++
	if s.lossStreak == duplicateLossSamples {
		s.wide, s.lossStreak = !s.wide, 0
	}
}

// SetQuickest names the path small packets go on. It counts only while that path
// carries.
func (s *Scheduler) SetQuickest(id uint8, ok bool) { s.quickest, s.hasQuickest = id, ok }

func (s *Scheduler) resetDuplicateLoss() { s.wide, s.lossStreak = false, 0 }

func (s *Scheduler) AddPath(p PathState) {
	p.Weight = max(0, p.Weight)
	s.resetDuplicateLoss()
	for i := range s.paths {
		if s.paths[i].PathID == p.PathID {
			s.paths[i] = p
			return
		}
	}
	s.paths = append(s.paths, p)
	s.credit = append(s.credit, 0)
}

func (s *Scheduler) RemovePath(id uint8) {
	for i := range s.paths {
		if s.paths[i].PathID == id {
			s.paths = append(s.paths[:i], s.paths[i+1:]...)
			s.credit = append(s.credit[:i], s.credit[i+1:]...)
			s.resetDuplicateLoss()
			return
		}
	}
}

func (s *Scheduler) SetHealthy(id uint8, healthy bool) {
	for i := range s.paths {
		if s.paths[i].PathID == id {
			if s.paths[i].Healthy != healthy {
				s.resetDuplicateLoss()
			}
			s.paths[i].Healthy = healthy
			return
		}
	}
}

// SetWeight installs a path's share. Zero means zero: the agent holds a path
// out of the bond that way, and raising it to 1 leaked about 1% of the traffic
// onto a path that may be dead (#92).
func (s *Scheduler) SetWeight(id uint8, w int) {
	w = max(0, w)
	for i := range s.paths {
		if s.paths[i].PathID == id {
			if (s.paths[i].Weight > 0) != (w > 0) {
				s.resetDuplicateLoss()
			}
			s.paths[i].Weight = w
			return
		}
	}
}

// Path returns the scheduler's view of one path. The scheduler, not the link
// map, is the authority on weight and health: those are what it actually
// selects on, so reporting anything else would let the agent read a number the
// datapath does not use.
func (s *Scheduler) Path(id uint8) (PathState, bool) {
	for i := range s.paths {
		if s.paths[i].PathID == id {
			return s.paths[i], true
		}
	}
	return PathState{}, false
}

func (s *Scheduler) HealthyCount() int {
	n := 0
	for i := range s.paths {
		if s.paths[i].Healthy {
			n++
		}
	}
	return n
}

// HealthyPaths appends the id of every healthy path to dst, in the order paths
// were added, and returns the result. Mirrors Python's
// `Scheduler.healthy_paths`, which the NACK paths on that side filter through.
//
// Ordered and deterministic on purpose: the Go NACK paths used to iterate the
// transport's link MAP, whose iteration order Go randomises, so which leg
// carried a retransmit varied run to run for no reason.
func (s *Scheduler) HealthyPaths(dst []uint8) []uint8 {
	for i := range s.paths {
		if s.paths[i].Healthy {
			dst = append(dst, s.paths[i].PathID)
		}
	}
	return dst
}

// carryingPaths appends the id of every healthy carrying path (weight > 0,
// falling back to all healthy paths when all weights are zero) to dst, in the
// order paths were added.
func (s *Scheduler) carryingPaths(dst []uint8) []uint8 {
	hasPositive := false
	for i := range s.paths {
		if s.paths[i].Healthy && s.paths[i].Weight > 0 {
			hasPositive = true
			break
		}
	}
	for i := range s.paths {
		if s.paths[i].Healthy && (!hasPositive || s.paths[i].Weight > 0) {
			dst = append(dst, s.paths[i].PathID)
		}
	}
	return dst
}

func (s *Scheduler) NextSeq() uint64 {
	seq := s.seq
	s.seq++
	return seq
}

// Select returns the path ids this packet should go on. The returned slice is
// scratch owned by the Scheduler and is valid only until the next call.
//
// An empty result is NOT an error the caller should raise on: during a total
// outage every packet returns empty, and that is precisely the moment the code
// must stay calm and keep trying.
//
// Every mode chooses among the CARRYING paths only, so a path held at weight 0
// takes no traffic. When every healthy path is at 0 they all count as carrying,
// so a bond where nothing has proven itself yet can still start.
func (s *Scheduler) Select(mode SendMode) []uint8 {
	carrying := s.carryingPaths(s.scratch[:0])
	s.scratch = carrying
	if len(carrying) == 0 {
		return carrying
	}
	switch mode {
	case ModeDuplicate:
		if s.wide {
			return carrying
		}
		return s.quickestFirst(carrying, s.fanout)
	case ModeSingle:
		return s.quickestFirst(carrying, 1)
	default: // ModeSpray
		return s.spray(carrying)
	}
}

// quickestFirst narrows ids to the quickest path and the heaviest of the rest, n
// in all, or to the n heaviest while no quickest path carries. In place, like
// heaviest.
func (s *Scheduler) quickestFirst(ids []uint8, n int) []uint8 {
	if s.hasQuickest && len(ids) > n {
		for i, id := range ids {
			if id == s.quickest {
				copy(ids[1:i+1], ids[:i])
				ids[0] = id
				s.heaviest(ids[1:], n-1)
				return ids[:n]
			}
		}
	}
	return s.heaviest(ids, n)
}

// heaviest narrows ids to its n heaviest paths, heaviest first and ties in the
// order the paths were added. A set that already fits keeps its order, as
// Python's does. It works in place, so it allocates nothing.
func (s *Scheduler) heaviest(ids []uint8, n int) []uint8 {
	if len(ids) <= n {
		return ids
	}
	for i := 0; i < n; i++ {
		best := i
		for j := i + 1; j < len(ids); j++ {
			if s.weightOf(ids[j]) > s.weightOf(ids[best]) {
				best = j
			}
		}
		// Shift rather than swap: a swap would reorder the ties behind i.
		id := ids[best]
		copy(ids[i+1:best+1], ids[i:best])
		ids[i] = id
	}
	return ids[:n]
}

func (s *Scheduler) weightOf(id uint8) int {
	p, _ := s.Path(id)
	return p.Weight
}

// spray picks one path by weighted round-robin and returns it as ids[:1].
func (s *Scheduler) spray(ids []uint8) []uint8 {
	total := 0
	for _, id := range ids {
		total += s.weightOf(id)
	}
	chosen, next := -1, 0
	for i := range s.paths {
		// ids is an ordered subset of s.paths, so one cursor walks both.
		if next == len(ids) || s.paths[i].PathID != ids[next] {
			continue
		}
		next++
		if total > 0 {
			s.credit[i] += float64(s.paths[i].Weight) / float64(total)
		} else {
			s.credit[i] += 1.0 / float64(len(ids))
		}
		if chosen < 0 || s.credit[i] > s.credit[chosen] {
			chosen = i
		}
	}
	s.credit[chosen] -= 1.0
	ids[0] = s.paths[chosen].PathID
	return ids[:1]
}

// Plan selects the target path IDs for mode, copies them into dst, and
// allocates one sequence number if at least one path is available.
//
// Separating selection from framing lets callers release the scheduler lock
// before running MAC/AEAD crypto, while copying into dst avoids aliasing
// Scheduler.scratch across calls.
func (s *Scheduler) Plan(mode SendMode, dst []uint8) (ids []uint8, seq uint64, flags uint8) {
	targets := s.Select(mode)
	if len(targets) == 0 {
		return dst[:0], 0, 0
	}
	ids = append(dst[:0], targets...)
	seq = s.NextSeq()
	if len(ids) > 1 {
		flags = FlagDuplicate
	}
	return ids, seq, flags
}

// Build frames one payload for every selected path, sharing ONE sequence
// number. Duplicates share a seq deliberately: that is how the receiver knows
// they are the same packet and can drop whichever copy loses the race.
//
// dst is reused across calls by the caller; each returned frame's bytes are
// appended to it in order, and offsets are returned so the caller can send
// each without re-slicing by hand.
// Build frames the payload for every selected path.
//
// A nil identity produces v2 frames, which is what the router speaking to the
// PYTHON home must keep doing. A non-nil one produces v3 - authenticated, and
// encrypted too when the identity seals (client mode). Passed in per call
// rather than held on the scheduler so one scheduler can serve either role.
func (s *Scheduler) Build(payload []byte, mode SendMode, epoch uint32, dst []byte) (
	ids []uint8, frames [][]byte, out []byte,
) {
	return s.BuildAs(payload, mode, epoch, nil, dst)
}

func frameWireLen(payloadLen int, ident *Identity) int {
	if ident == nil {
		return HeaderLen + payloadLen
	}
	n := HeaderLenV3 + payloadLen
	if ident.Seals() {
		n += SealOverhead
	}
	return n
}

func (s *Scheduler) BuildAs(payload []byte, mode SendMode, epoch uint32, ident *Identity, dst []byte) (
	ids []uint8, frames [][]byte, out []byte,
) {
	targets := s.Select(mode)
	if len(targets) == 0 {
		return nil, nil, dst
	}
	seq := s.NextSeq()
	var flags uint8
	if len(targets) > 1 {
		flags = FlagDuplicate
	}
	totalNeed := len(targets) * frameWireLen(len(payload), ident)
	if cap(dst)-len(dst) < totalNeed {
		grown := make([]byte, len(dst), len(dst)+totalNeed)
		copy(grown, dst)
		dst = grown
	}
	s.frameScratch = s.frameScratch[:0]
	for _, pathID := range targets {
		start := len(dst)
		dst = Frame{Seq: seq, PathID: pathID, Payload: payload, Flags: flags, Epoch: epoch}.
			AppendAs(dst, ident)
		s.frameScratch = append(s.frameScratch, dst[start:])
	}
	return targets, s.frameScratch, dst
}
