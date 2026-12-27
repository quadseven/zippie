//go:build !linux

package zippie

import "os/exec"

// EndWhenParentDies is a no-op off Linux. The router runs Linux, which is
// where the parent-death signal exists.
func EndWhenParentDies(cmd *exec.Cmd) {}
