//go:build !linux

package zippie

import "os/exec"

// EndWhenParentDies is a no-op off Linux. The router runs Linux, which is
// where the parent-death signal exists.
func EndWhenParentDies(cmd *exec.Cmd) {}

// OutliveParent has nothing to take back off Linux.
func OutliveParent() error { return nil }

// OwnSession is a no-op off Linux, where no judge runs.
func OwnSession(cmd *exec.Cmd) {}
