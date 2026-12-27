//go:build !linux

package zippie

import "net"

// SizeSocketBuffers leaves the sockets alone outside Linux. The travel router
// and the home end are Linux, and an iPhone's tunnel has a memory limit of its
// own that these sizes were not chosen for.
func SizeSocketBuffers(*net.UDPConn, string) {}
