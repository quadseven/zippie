//go:build !linux

package zippie

import "net"

// sharePort does nothing here: both ends of a rollout run Linux.
func sharePort(*net.UDPConn, string) {}
