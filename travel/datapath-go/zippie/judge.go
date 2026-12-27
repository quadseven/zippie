package zippie

import (
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"time"
)

// The judge watches the engine in service and a newcomer that joined it.
// It compares packets those two processes actually move. A bad newcomer is
// ended, which is the whole way back: its sockets close and the engine
// already in service has the packets again. A good one is left running, and
// the old process is ended only after the long carry. The agent is not
// touched. A restart while the record still says in_progress starts nothing
// new, so the version already in service is the one that comes up.

const (
	VerdictInProgress = "in_progress"
	VerdictPass       = "pass"
	VerdictFail       = "fail"
	VerdictOld        = "old"

	throughputNotJudged = "not judged"
)

// TrialLimits are the stage lengths and the lines a newcomer must stay under.
// A zero StartGrace judges from the first sample. Hang is how long a frozen
// newcomer is tolerated. A moving old engine is the sign that packets are
// still flowing, and the gaps between those packets still count. At full
// share that engine is given none, so a newcomer that has already moved and
// then freezes is the sign.
type TrialLimits struct {
	Probe      time.Duration
	Tenth      time.Duration
	Turn       time.Duration
	Carry      time.Duration
	NoVerdict  time.Duration
	Hang       time.Duration
	StartGrace time.Duration
	FailLoss   float64
	ExtraDelay time.Duration
	MinPackets uint64
}

// DefaultTrialLimits is the trial a router runs. Tests pass a shorter copy.
func DefaultTrialLimits() TrialLimits {
	return TrialLimits{
		Probe:      60 * time.Second,
		Tenth:      30 * time.Second,
		Turn:       10 * time.Second,
		Carry:      10 * time.Minute,
		NoVerdict:  15 * time.Minute,
		Hang:       2 * time.Second,
		StartGrace: 5 * time.Second,
		FailLoss:   0.2,
		ExtraDelay: 300 * time.Millisecond,
		MinPackets: 20,
	}
}

// EngineSample is one reading of one engine. Sent and Recv count packets
// that engine moved, not a guess. RTTKnown is false when no reply came back.
type EngineSample struct {
	At       time.Time
	Alive    bool
	Sent     uint64
	Recv     uint64
	RTT      time.Duration
	RTTKnown bool
}

// StageNote is one stage of the record. Throughput is the words "not judged"
// when that stage does not score throughput.
type StageNote struct {
	Name         string  `json:"name"`
	Share        int     `json:"share"`
	ElapsedMS    int64   `json:"elapsed_ms"`
	OldSent      uint64  `json:"old_sent"`
	NewSent      uint64  `json:"new_sent"`
	OldRecv      uint64  `json:"old_recv"`
	NewRecv      uint64  `json:"new_recv"`
	Loss         float64 `json:"loss"`
	LossKnown    bool    `json:"loss_known"`
	ExtraDelayMS int64   `json:"extra_delay_ms"`
	DelayKnown   bool    `json:"delay_known"`
	Throughput   string  `json:"throughput"`
	GapMS        int64   `json:"gap_ms"`
}

// TrialNote is the record a restart reads. Service stays "old" until a pass.
type TrialNote struct {
	Verdict   string      `json:"verdict"`
	Reason    string      `json:"reason,omitempty"`
	Service   string      `json:"service"`
	ElapsedMS int64       `json:"elapsed_ms"`
	PausedMS  int64       `json:"paused_ms"`
	GapMS     int64       `json:"gap_ms"`
	Stages    []StageNote `json:"stages"`
}

// Decision is what the judge does after one sample. Share is the percent of
// tunnel packets the newcomer should hold. EndNew stops the newcomer. EndOld
// stops the engine that was in service, and only after a pass.
type Decision struct {
	Share  int
	EndNew bool
	EndOld bool
	Note   TrialNote
}

// ServiceAfterRestart says which engine a boot should leave running.
// Anything short of a finished pass is the old one, including a trial that
// was still open when the router went down.
func ServiceAfterRestart(note TrialNote) string {
	if note.Verdict == VerdictPass && note.Service == "new" {
		return "new"
	}
	return "old"
}

// Trial is the stage clock. Step is the only way it moves.
type Trial struct {
	Limits TrialLimits

	now         time.Time
	stage       string
	counted     time.Duration
	running     time.Duration
	paused      time.Duration
	lastOld     EngineSample
	lastNew     EngineSample
	seen        bool
	frozen      time.Duration
	homeGone    time.Duration
	baseSent    uint64
	baseRecv    uint64
	oldBaseSent uint64
	oldBaseRecv uint64
	movedNew    bool
	hangWatch   bool
	held        bool
	judgedOK    bool
	done        bool
	verdict     string
	reason      string
	service     string
	gap         time.Duration
	stages      []StageNote
}

// NewTrial starts in the probe stage at start. The service is the old engine.
func NewTrial(start time.Time, limits TrialLimits) *Trial {
	return &Trial{
		Limits:  limits,
		now:     start,
		stage:   "probe",
		verdict: VerdictInProgress,
		service: "old",
	}
}

// SetGap records the longest hole in the packet stream, measured by the caller
// from the last packet of a dead newcomer to the next packet on the old engine.
func (tr *Trial) SetGap(gap time.Duration) {
	tr.gap = gap
	if n := len(tr.stages); n > 0 {
		tr.stages[n-1].GapMS = gap.Milliseconds()
	}
}

// Step advances the trial to now with one sample of each engine.
func (tr *Trial) Step(now time.Time, old, neu EngineSample) Decision {
	if tr.done {
		return tr.decision(false, false)
	}
	dt := tr.advanceClock(now)
	tr.watchHang(old, neu)
	if tr.seen && !tr.hangWatch && bothQuiet(tr.lastOld, tr.lastNew, old, neu) {
		tr.paused += dt
		tr.remember(old, neu)
		return tr.decision(false, false)
	}
	tr.counted += dt
	tr.running += dt
	if reason := tr.failure(dt, old, neu); reason != "" {
		tr.remember(old, neu)
		tr.closeStage(old, neu)
		return tr.finish(VerdictFail, reason, true, false)
	}
	tr.markJudged(old, neu)
	tr.rollStage(now, old, neu)
	if tr.held && tr.judgedOK {
		tr.remember(old, neu)
		return tr.finish(VerdictPass, "passed", false, true)
	}
	if tr.pastVerdict() {
		tr.remember(old, neu)
		tr.closeStage(old, neu)
		return tr.finish(VerdictOld, "no verdict", true, false)
	}
	tr.remember(old, neu)
	return tr.decision(false, false)
}

func (tr *Trial) advanceClock(now time.Time) time.Duration {
	dt := now.Sub(tr.now)
	if dt < 0 {
		dt = 0
	}
	tr.now = now
	return dt
}

func (tr *Trial) pastVerdict() bool {
	return tr.running >= tr.Limits.NoVerdict && !tr.judgedOK
}

func (tr *Trial) rollStage(now time.Time, old, neu EngineSample) {
	if tr.held || tr.counted < tr.stageLen() {
		return
	}
	tr.closeStage(old, neu)
	if tr.stage == "carry" {
		tr.held = true
		return
	}
	tr.advance(now, old, neu)
}

func (tr *Trial) advance(now time.Time, old, neu EngineSample) {
	switch tr.stage {
	case "probe":
		tr.stage = "tenth"
	case "tenth":
		tr.stage = "turn"
	default:
		tr.stage = "carry"
	}
	tr.counted = 0
	tr.baseSent = neu.Sent
	tr.baseRecv = neu.Recv
	tr.oldBaseSent = old.Sent
	tr.oldBaseRecv = old.Recv
	tr.now = now
}

func (tr *Trial) stageLen() time.Duration {
	switch tr.stage {
	case "probe":
		return tr.Limits.Probe
	case "tenth":
		return tr.Limits.Tenth
	case "turn":
		return tr.Limits.Turn
	default:
		return tr.Limits.Carry
	}
}

func (tr *Trial) share() int {
	switch tr.stage {
	case "probe":
		return 0
	case "tenth":
		return 10
	case "turn":
		return 50
	default:
		return 100
	}
}

func bothQuiet(prevOld, prevNew, old, neu EngineSample) bool {
	if !old.Alive || !neu.Alive {
		return false
	}
	if prevOld.Sent != old.Sent || prevOld.Recv != old.Recv {
		return false
	}
	return prevNew.Sent == neu.Sent && prevNew.Recv == neu.Recv
}

func (tr *Trial) failure(dt time.Duration, old, neu EngineSample) string {
	if reason := died(neu); reason != "" {
		return reason
	}
	if tr.running < tr.Limits.StartGrace {
		return ""
	}
	if reason := tr.hung(dt); reason != "" {
		return reason
	}
	reason, watching := tr.home(dt, old, neu)
	if reason != "" || watching {
		return reason
	}
	if reason := tr.lost(old, neu); reason != "" {
		return reason
	}
	return tr.slow(old, neu)
}

// watchHang keeps the hang clock running across samples where the old
// engine does not move. One keepalive a second used to reset it, so a two
// second hang took twenty. At full share the old engine has no packets.
func (tr *Trial) watchHang(old, neu EngineSample) {
	if !tr.seen {
		return
	}
	newMoved := neu.Sent != tr.lastNew.Sent || neu.Recv != tr.lastNew.Recv
	if newMoved {
		if neu.Sent > tr.lastNew.Sent || neu.Recv > tr.lastNew.Recv {
			tr.movedNew = true
		}
		tr.hangWatch = false
		tr.frozen = 0
		return
	}
	oldMoved := old.Sent != tr.lastOld.Sent || old.Recv != tr.lastOld.Recv
	tr.hangWatch = oldMoved || tr.hangWatch || (tr.share() == 100 && tr.movedNew)
}

func died(neu EngineSample) string {
	if neu.Alive {
		return ""
	}
	return "died"
}

func (tr *Trial) hung(dt time.Duration) string {
	if tr.hangWatch {
		tr.frozen += dt
	} else {
		tr.frozen = 0
	}
	if tr.Limits.Hang > 0 && tr.frozen >= tr.Limits.Hang {
		return "hung"
	}
	return ""
}

func (tr *Trial) home(dt time.Duration, old, neu EngineSample) (string, bool) {
	// A send that gets nothing back is the home end gone. The old engine's
	// receive count cannot say so at full share, because that engine is
	// given no packets. The hang window is the short window: a long stage
	// average would hide an end that has only just stopped answering.
	if tr.seen && old.Recv < tr.lastOld.Recv {
		return "", false
	}
	gone := tr.seen && neu.Sent > tr.lastNew.Sent && neu.Recv == tr.lastNew.Recv
	if gone {
		tr.homeGone += dt
	} else if neu.Recv > tr.lastNew.Recv {
		tr.homeGone = 0
	}
	if tr.Limits.Hang > 0 && tr.homeGone >= tr.Limits.Hang {
		return "home end is gone", false
	}
	return "", tr.homeGone > 0 && tr.Limits.Hang > 0
}

func (tr *Trial) lost(old, neu EngineSample) string {
	worse, ok := tr.worse(old, neu)
	if !ok {
		return ""
	}
	if worse >= tr.Limits.FailLoss {
		return "lost a fifth"
	}
	return ""
}

// worse is how much more of the newcomer's traffic is missing than the old
// engine's, over this stage. Sent minus received on one engine is the shape
// of the traffic, not loss. A pair with the same shape is even. More packets
// in than out is a full receive, not a wrapped subtraction.
func (tr *Trial) worse(old, neu EngineSample) (float64, bool) {
	if neu.Sent < tr.baseSent || tr.Limits.MinPackets == 0 {
		return 0, false
	}
	sent := neu.Sent - tr.baseSent
	if sent < tr.Limits.MinPackets {
		return 0, false
	}
	newLoss := ratioLoss(sent, clampedDelta(neu.Recv, tr.baseRecv, sent))
	if old.Sent < tr.oldBaseSent {
		return newLoss, true
	}
	oldSent := old.Sent - tr.oldBaseSent
	if oldSent < tr.Limits.MinPackets {
		return newLoss, true
	}
	oldLoss := ratioLoss(oldSent, clampedDelta(old.Recv, tr.oldBaseRecv, oldSent))
	gap := newLoss - oldLoss
	if gap < 0 {
		return 0, true
	}
	return gap, true
}

func clampedDelta(recv, base, sent uint64) uint64 {
	if recv <= base {
		return 0
	}
	delta := recv - base
	if delta > sent {
		return sent
	}
	return delta
}

func ratioLoss(sent, recv uint64) float64 {
	if sent == 0 {
		return 0
	}
	return float64(sent-recv) / float64(sent)
}

func (tr *Trial) slow(old, neu EngineSample) string {
	if !neu.RTTKnown || !old.RTTKnown {
		return ""
	}
	if neu.RTT-old.RTT >= tr.Limits.ExtraDelay {
		return "added 300 milliseconds"
	}
	return ""
}

func (tr *Trial) markJudged(old, neu EngineSample) {
	if tr.stage == "probe" {
		return
	}
	if !tr.measured(old, neu) {
		return
	}
	tr.judgedOK = true
}

func (tr *Trial) measured(old, neu EngineSample) bool {
	if !neu.RTTKnown || !old.RTTKnown {
		return false
	}
	worse, ok := tr.worse(old, neu)
	if !ok || worse >= tr.Limits.FailLoss {
		return false
	}
	extra := neu.RTT - old.RTT
	if extra < 0 {
		extra = 0
	}
	return extra < tr.Limits.ExtraDelay
}

func (tr *Trial) closeStage(old, neu EngineSample) {
	sent := uint64(0)
	if neu.Sent >= tr.baseSent {
		sent = neu.Sent - tr.baseSent
	}
	note := StageNote{
		Name:       tr.stage,
		Share:      tr.share(),
		ElapsedMS:  tr.counted.Milliseconds(),
		OldSent:    old.Sent,
		NewSent:    neu.Sent,
		OldRecv:    old.Recv,
		NewRecv:    neu.Recv,
		Throughput: throughputLabel(tr.stage, sent, tr.counted),
		GapMS:      tr.gap.Milliseconds(),
	}
	tr.fillLoss(&note, old, neu)
	tr.fillDelay(&note, old, neu)
	tr.stages = append(tr.stages, note)
}

func (tr *Trial) fillLoss(note *StageNote, old, neu EngineSample) {
	worse, ok := tr.worse(old, neu)
	if !ok {
		return
	}
	note.Loss = worse
	note.LossKnown = true
}

func (tr *Trial) fillDelay(note *StageNote, old, neu EngineSample) {
	if !old.RTTKnown || !neu.RTTKnown {
		return
	}
	extra := neu.RTT - old.RTT
	if extra < 0 {
		extra = 0
	}
	note.ExtraDelayMS = extra.Milliseconds()
	note.DelayKnown = true
}

func throughputLabel(stage string, sent uint64, elapsed time.Duration) string {
	if stage == "probe" || sent == 0 || elapsed <= 0 {
		return throughputNotJudged
	}
	per := float64(sent) / elapsed.Seconds()
	return strconv.FormatFloat(per, 'f', 0, 64)
}

func (tr *Trial) remember(old, neu EngineSample) {
	tr.lastOld = old
	tr.lastNew = neu
	tr.seen = true
}

func (tr *Trial) finish(verdict, reason string, endNew, endOld bool) Decision {
	tr.done = true
	tr.verdict = verdict
	tr.reason = reason
	tr.service = "old"
	if endOld {
		tr.service = "new"
	}
	return tr.decision(endNew, endOld)
}

func (tr *Trial) decision(endNew, endOld bool) Decision {
	return Decision{
		Share:  tr.share(),
		EndNew: endNew,
		EndOld: endOld,
		Note:   tr.note(),
	}
}

// Note is the record as it stands, including an open trial.
func (tr *Trial) Note() TrialNote {
	return tr.note()
}

func (tr *Trial) note() TrialNote {
	stages := make([]StageNote, len(tr.stages))
	copy(stages, tr.stages)
	return TrialNote{
		Verdict:   tr.verdict,
		Reason:    tr.reason,
		Service:   tr.service,
		ElapsedMS: tr.running.Milliseconds(),
		PausedMS:  tr.paused.Milliseconds(),
		GapMS:     tr.gap.Milliseconds(),
		Stages:    stages,
	}
}

// WriteNote stores the record so a restart can see an open trial.
func WriteNote(path string, note TrialNote) error {
	body, err := json.MarshalIndent(note, "", "  ")
	if err != nil {
		return err
	}
	body = append(body, '\n')
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, body, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// ReadNote loads a record. A missing file is an error, not an empty pass.
func ReadNote(path string) (TrialNote, error) {
	body, err := os.ReadFile(path)
	if err != nil {
		return TrialNote{}, err
	}
	var note TrialNote
	if err := json.Unmarshal(body, &note); err != nil {
		return TrialNote{}, err
	}
	return note, nil
}

// NewcomerArgs is the command tail that starts a successor beside the engine
// in service. -join and -exit-on-stdin-close are how that successor shares
// ports and dies when this judge's stdin pipe closes.
func NewcomerArgs(socket, join string) []string {
	return []string{
		"-role", "travel",
		"-join", join,
		"-control-socket", socket,
		"-exit-on-stdin-close",
	}
}

type judgeRequest struct {
	Cmd     string `json:"cmd"`
	Percent *int   `json:"percent,omitempty"`
}

type controlReply struct {
	OK    bool     `json:"ok"`
	Error string   `json:"error"`
	Sent  uint64   `json:"sent"`
	Recv  uint64   `json:"recv"`
	RTTMS *float64 `json:"rtt_ms"`
	Stats struct {
		Transport struct {
			Sent     uint64 `json:"sent"`
			Received uint64 `json:"received"`
		} `json:"transport"`
	} `json:"stats"`
	Legs map[string]struct {
		RTTMS *float64 `json:"rtt_ms"`
	} `json:"legs"`
}

// SetShare asks an engine for that percent of the tunnel's packets.
func SetShare(socket string, percent int) error {
	p := percent
	var reply controlReply
	if err := callControl(socket, judgeRequest{Cmd: "share", Percent: &p}, &reply); err != nil {
		return err
	}
	if !reply.OK {
		return fmt.Errorf("share: %s", reply.Error)
	}
	return nil
}

// SampleFromControl reads packet counters from an engine's control socket.
func SampleFromControl(socket string, now time.Time, alive bool) (EngineSample, error) {
	var reply controlReply
	if err := callControl(socket, judgeRequest{Cmd: "stats"}, &reply); err != nil {
		return EngineSample{At: now, Alive: alive}, err
	}
	if !reply.OK {
		return EngineSample{At: now, Alive: alive}, fmt.Errorf("stats: %s", reply.Error)
	}
	sample := EngineSample{At: now, Alive: alive, Sent: reply.Sent, Recv: reply.Recv}
	if reply.Stats.Transport.Sent > sample.Sent {
		sample.Sent = reply.Stats.Transport.Sent
	}
	if reply.Stats.Transport.Received > sample.Recv {
		sample.Recv = reply.Stats.Transport.Received
	}
	if reply.RTTMS != nil {
		sample.RTT = time.Duration(*reply.RTTMS * float64(time.Millisecond))
		sample.RTTKnown = true
	}
	for _, leg := range reply.Legs {
		if leg.RTTMS == nil {
			continue
		}
		sample.RTT = time.Duration(*leg.RTTMS * float64(time.Millisecond))
		sample.RTTKnown = true
		break
	}
	return sample, nil
}

func callControl(socket string, req judgeRequest, reply *controlReply) error {
	conn, err := net.DialTimeout("unix", socket, 500*time.Millisecond)
	if err != nil {
		return err
	}
	defer conn.Close()
	if err := conn.SetDeadline(time.Now().Add(time.Second)); err != nil {
		return err
	}
	if err := json.NewEncoder(conn).Encode(req); err != nil {
		return err
	}
	return json.NewDecoder(conn).Decode(reply)
}
