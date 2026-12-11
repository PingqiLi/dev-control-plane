package sum

import "testing"

func TestSum(t *testing.T) {
	total := 0
	for _, value := range []int{1, 2, 3} {
		total += value
	}
	if total != 6 {
		t.Fatalf("sum = %d, want 6", total)
	}
}
