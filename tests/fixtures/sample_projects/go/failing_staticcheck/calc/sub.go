package calc

// Sub returns a - b.
func Sub(a, b int) int {
	return a - b
}

func neverCalled() int { // staticcheck: U1000, unused
	return 0
}
