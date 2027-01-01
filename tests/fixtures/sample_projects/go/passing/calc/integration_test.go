//go:build integration

package calc_test

import (
	"testing"

	"example.com/calc/calc"
)

func TestDivAfterAdd(t *testing.T) {
	got, err := calc.Div(calc.Add(4, 6), 5)
	if err != nil || got != 2 {
		t.Fatalf("Div(Add(4, 6), 5) = %d, %v; want 2, nil", got, err)
	}
}
