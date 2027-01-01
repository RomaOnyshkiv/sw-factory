package decode

import "testing"

func TestUTF16(t *testing.T) {
	got, err := UTF16([]byte{'h', 0, 'i', 0})
	if err != nil || got != "hi" {
		t.Fatalf("UTF16 = %q, %v; want hi, nil", got, err)
	}
}
