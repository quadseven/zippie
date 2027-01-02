package zippie

import (
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

// The judge watches the engine in service and a newcomer that joined it.
// It judges the loss gap on the same path and the delay of that path. A
// weak leg both engines have is an ordinary day. Where the old engine does
// not know the path, the newcomer's own loss decides. A leg counts only
// when it is still linked and its loss is known to five percent or better.
// Sent and received are the shape of the traffic, not loss. A bad newcomer is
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
// newcomer is tolerated while the engine in service still moves. FailLoss is
// a fraction of the gap on one path, newcomer minus old, so 0.2 is twenty
// points worse. Where the old engine does not know the path, it is the
// newcomer's own loss. ExtraDelay is how much slower the same path may be.
// MinPackets is not how loss is judged.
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
// Loss is a fraction from 0 to 1. LossKnown is false when that figure was
// absent, which is not zero. Legs are one reading per path id. Loss and
// delay are compared on a path both engines know. A leg counts when it is
// linked and loss_resolution_pct is 5 or less. An empty Legs list means the
// single loss and the single RTT are that path.
type EngineSample struct {
	At        time.Time
	Alive     bool
	Sent      uint64
	Recv      uint64
	RTT       time.Duration
	RTTKnown  bool
	Loss      float64
	LossKnown bool
	Legs      []LegSample
}

// LegSample is one path from the engine's legs object. Loss is a fraction.
// LossKnown is false when loss_pct was nil. Resolution is loss_resolution_pct
// as the engine sends it, so 5 is one lost packet in twenty. Linked is false
// when the leg was taken off. A taken-off leg keeps its last loss and does
// not count.
type LegSample struct {
	Path            string
	RTT             time.Duration
	RTTKnown        bool
	Loss            float64
	LossKnown       bool
	Linked          bool
	Resolution      float64
	ResolutionKnown bool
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

	now       time.Time
	stage     string
	counted   time.Duration
	running   time.Duration
	paused    time.Duration
	lastOld   EngineSample
	lastNew   EngineSample
	seen      bool
	frozen    time.Duration
	homeGone  time.Duration
	baseSent  uint64
	hangWatch bool
	held      bool
	judgedOK  bool
	done      bool
	verdict   string
	reason    string
	service   string
	gap       time.Duration
	stages    []StageNote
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
		// Probe loss does not need the household to move. A bad reading must
		// not sit out the pause.
		if tr.running >= tr.Limits.StartGrace || tr.running+dt >= tr.Limits.StartGrace {
			if reason := tr.lost(old, neu); reason != "" {
				tr.counted += dt
				tr.running += dt
				tr.remember(old, neu)
				tr.closeStage(old, neu)
				return tr.finish(VerdictFail, reason, true, false)
			}
		}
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

func (tr *Trial) advance(now time.Time, _, neu EngineSample) {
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

// watchHang keeps the hang clock running while the newcomer is still and the
// engine in service still moves. A silent household pauses the clock. That
// pause is safe only because each engine's own probes keep a live newcomer
// moving, and a counted loss says when those probes go unanswered. Do not
// turn the probes down. Full share is not a hang by itself: the engine in service is
// given no household packets then, so its counters stay still on purpose.
func (tr *Trial) watchHang(old, neu EngineSample) {
	if !tr.seen {
		return
	}
	newMoved := neu.Sent != tr.lastNew.Sent || neu.Recv != tr.lastNew.Recv
	if newMoved {
		tr.hangWatch = false
		tr.frozen = 0
		return
	}
	oldMoved := old.Sent != tr.lastOld.Sent || old.Recv != tr.lastOld.Recv
	tr.hangWatch = oldMoved || tr.hangWatch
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
	loss, ok := lossGap(old, neu)
	if !ok {
		return ""
	}
	if loss >= tr.Limits.FailLoss {
		return "lost a fifth"
	}
	return ""
}

// lossGap is the newcomer minus the old engine on one path. A weak leg both
// engines have is an ordinary day, so only the gap counts. Where the old
// engine does not know the path, the newcomer's own figure decides. A leg
// counts only when it is linked and loss_resolution_pct is 5 or less, which
// is twenty probes. A leg that was taken off keeps its last loss and does
// not count. With no legs, the single loss figure is that path. A negative
// gap is zero. Several counted paths use the worst gap.
func lossGap(old, neu EngineSample) (float64, bool) {
	if len(old.Legs) > 0 || len(neu.Legs) > 0 {
		return sharedPathLoss(old.Legs, neu.Legs)
	}
	if !neu.LossKnown {
		return 0, false
	}
	gap := neu.Loss
	if old.LossKnown {
		gap = neu.Loss - old.Loss
		if gap < 0 {
			gap = 0
		}
	}
	return gap, true
}

func sharedPathLoss(old, neu []LegSample) (float64, bool) {
	base := make(map[string]float64, len(old))
	for _, leg := range old {
		if legCounts(leg) {
			base[leg.Path] = leg.Loss
		}
	}
	worst := 0.0
	found := false
	for _, leg := range neu {
		if !legCounts(leg) {
			continue
		}
		gap := leg.Loss
		if was, ok := base[leg.Path]; ok {
			gap = leg.Loss - was
			if gap < 0 {
				gap = 0
			}
		}
		if !found || gap > worst {
			worst = gap
			found = true
		}
	}
	return worst, found
}

// legCounts is a loss reading the judge may use. A coarse window, a missing
// resolution, or a leg that is no longer linked is not a reading.
func legCounts(leg LegSample) bool {
	return leg.Linked && leg.LossKnown && leg.ResolutionKnown && leg.Resolution <= 5
}

func (tr *Trial) slow(old, neu EngineSample) string {
	extra, ok := extraDelay(old, neu)
	if ok && extra >= tr.Limits.ExtraDelay {
		return "added 300 milliseconds"
	}
	return ""
}

// extraDelay is how much slower the newcomer is on a path both engines have.
// A path the other engine does not have is not compared: Wi-Fi against
// cellular can be 300 ms and still be a different path. A leg that is not
// linked is not a path. With no legs, the single RTT is that one path.
func extraDelay(old, neu EngineSample) (time.Duration, bool) {
	if len(old.Legs) > 0 || len(neu.Legs) > 0 {
		return sharedPathExtra(old.Legs, neu.Legs)
	}
	if !old.RTTKnown || !neu.RTTKnown {
		return 0, false
	}
	extra := neu.RTT - old.RTT
	if extra < 0 {
		extra = 0
	}
	return extra, true
}

func sharedPathExtra(old, neu []LegSample) (time.Duration, bool) {
	base := make(map[string]time.Duration, len(old))
	for _, leg := range old {
		if leg.Linked && leg.RTTKnown {
			base[leg.Path] = leg.RTT
		}
	}
	var worst time.Duration
	found := false
	for _, leg := range neu {
		if !leg.Linked || !leg.RTTKnown {
			continue
		}
		was, ok := base[leg.Path]
		if !ok {
			continue
		}
		extra := leg.RTT - was
		if extra < 0 {
			extra = 0
		}
		if !found || extra > worst {
			worst = extra
			found = true
		}
	}
	return worst, found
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
	extra, ok := extraDelay(old, neu)
	if !ok || extra >= tr.Limits.ExtraDelay {
		return false
	}
	loss, known := lossGap(old, neu)
	if !known || loss >= tr.Limits.FailLoss {
		return false
	}
	return true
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
	loss, ok := lossGap(old, neu)
	if !ok {
		return
	}
	note.Loss = loss
	note.LossKnown = true
}

func (tr *Trial) fillDelay(note *StageNote, old, neu EngineSample) {
	extra, ok := extraDelay(old, neu)
	if !ok {
		return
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

// notInherited are the flags of the engine in service that a successor does not take
// over, and whether each has a value. They say where it listens and that it ends with the
// process that started it.
var notInherited = map[string]bool{
	"control-socket": true, "join": true, "exit-on-stdin-close": false,
}

// EngineArgs is how the engine with this pid was started, without its program. It
// holds the path of the key file and never the key.
func EngineArgs(pid int) ([]string, error) {
	raw, err := os.ReadFile(fmt.Sprintf("/proc/%d/cmdline", pid))
	if err != nil {
		return nil, err
	}
	words := strings.Split(strings.TrimSuffix(string(raw), "\x00"), "\x00")
	if len(words) < 2 {
		return nil, fmt.Errorf("process %d shows no settings", pid)
	}
	return words[1:], nil
}

// NewcomerArgs starts a successor with the settings of the engine in service: another
// key, auth rung or local port and its home end or the tunnel would not hear it.
// -join and -exit-on-stdin-close are how it shares the ports and dies when this
// judge's stdin pipe closes.
func NewcomerArgs(inService []string, socket, join string) []string {
	var args []string
	for i := 0; i < len(inService); i++ {
		name, _, hasValue := strings.Cut(strings.TrimLeft(inService[i], "-"), "=")
		takesValue, drop := notInherited[name]
		if !drop {
			args = append(args, inService[i])
		} else if takesValue && !hasValue {
			i++
		}
	}
	return append(args, "-join="+join, "-control-socket="+socket, "-exit-on-stdin-close")
}

// NextColour is the colour a newcomer joins as: the one the engine in service has not.
// An engine that joined nobody is even, and one that passed a trial keeps its colour.
func NextColour(inService []string) string {
	for i, word := range inService {
		name, value, hasValue := strings.Cut(strings.TrimLeft(word, "-"), "=")
		if name == "join" && !hasValue && i+1 < len(inService) {
			value = inService[i+1]
		}
		if name == "join" && value == "odd" {
			return "even"
		}
	}
	return "odd"
}

// MirrorLinks gives the newcomer the links of the engine in service and lets it probe
// them, and names the links it could not open. The agent talks only to the engine in
// service, so without this a newcomer has no link at all, and would miss each change
// the agent makes during the trial.
func MirrorLinks(oldSocket, newSocket string) (missing []string, err error) {
	old, err := ask(oldSocket, judgeRequest{Cmd: "links"})
	if err != nil {
		return nil, err
	}
	synced, err := ask(newSocket, judgeRequest{Cmd: "sync_links", Links: old.Links})
	if err != nil {
		return nil, err
	}
	_, err = ask(newSocket, judgeRequest{Cmd: "keepalives"})
	return synced.Failed, err
}

func ask(socket string, req judgeRequest) (controlReply, error) {
	var reply controlReply
	if err := callControl(socket, req, &reply); err != nil {
		return reply, fmt.Errorf("%s: %w", req.Cmd, err)
	}
	if !reply.OK {
		return reply, fmt.Errorf("%s: %s", req.Cmd, reply.Error)
	}
	return reply, nil
}

type judgeRequest struct {
	Cmd     string     `json:"cmd"`
	Percent *int       `json:"percent,omitempty"`
	Links   []LinkSpec `json:"links,omitempty"`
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
	Legs   map[string]controlLeg `json:"legs"`
	Links  []LinkSpec            `json:"links"`
	Failed []string              `json:"failed"`
}

type controlLeg struct {
	RTTMS             *float64 `json:"rtt_ms"`
	LossPct           *float64 `json:"loss_pct"`
	LossResolutionPct *float64 `json:"loss_resolution_pct"`
	Linked            bool     `json:"linked"`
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
	sample.Legs = legsFrom(reply.Legs)
	if loss, ok := countedLoss(sample.Legs); ok {
		sample.Loss = loss
		sample.LossKnown = true
	}
	return sample, nil
}

// countedLoss is this engine's own worst counted leg. It is not a gap.
// Legs that do not count leave the figure unknown, so a coarse window or a
// taken-off leg is not stored as zero.
func countedLoss(legs []LegSample) (float64, bool) {
	worst := 0.0
	found := false
	for _, leg := range legs {
		if !legCounts(leg) {
			continue
		}
		found = true
		if leg.Loss > worst {
			worst = leg.Loss
		}
	}
	return worst, found
}

func legsFrom(raw map[string]controlLeg) []LegSample {
	if len(raw) == 0 {
		return nil
	}
	out := make([]LegSample, 0, len(raw))
	for path, leg := range raw {
		one := LegSample{Path: path, Linked: leg.Linked}
		if leg.RTTMS != nil {
			one.RTT = time.Duration(*leg.RTTMS * float64(time.Millisecond))
			one.RTTKnown = true
		}
		if leg.LossPct != nil {
			one.Loss = *leg.LossPct / 100
			one.LossKnown = true
		}
		if leg.LossResolutionPct != nil {
			one.Resolution = *leg.LossResolutionPct
			one.ResolutionKnown = true
		}
		out = append(out, one)
	}
	return out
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
