package greet

import "testing"

func TestHello(t *testing.T) {
	if got := Hello("pi"); got != "hello, pi" {
		t.Fatalf("Hello(pi) = %q", got)
	}
}
