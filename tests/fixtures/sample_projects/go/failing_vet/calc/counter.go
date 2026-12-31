package calc

import "sync"

// Counter counts under a lock.
type Counter struct {
	mu sync.Mutex
	n  int
}

// Inc adds one.
func (c *Counter) Inc() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.n++
}

// Snapshot copies the counter, lock included (go vet: copylocks).
func Snapshot(c Counter) int {
	return c.n
}
