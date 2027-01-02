package zippie

import (
	"os/exec"
	"syscall"
)

// OwnSession keeps a signal to this process's group away from cmd.
func OwnSession(cmd *exec.Cmd) {
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.Setsid = true
}

// EndWhenParentDies makes cmd exit when this process dies, including a kill
// that never runs a defer. The newcomer is that cmd. A dead judge must not
// leave it holding the bond.
func EndWhenParentDies(cmd *exec.Cmd) {
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.Pdeathsig = syscall.SIGKILL
}

// OutliveParent takes EndWhenParentDies back, for the process that calls it. The kernel
// keeps that wish for the one thread that was there at the start, so call it from main,
// locked to its thread since init.
func OutliveParent() error {
	_, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_SET_PDEATHSIG, 0, 0)
	if errno != 0 {
		return errno
	}
	return nil
}
