package zippie

import (
	"os/exec"
	"syscall"
)

// EndWhenParentDies makes cmd exit when this process dies, including a kill
// that never runs a defer. The newcomer is that cmd. A dead judge must not
// leave it holding the bond.
func EndWhenParentDies(cmd *exec.Cmd) {
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.Pdeathsig = syscall.SIGKILL
}
