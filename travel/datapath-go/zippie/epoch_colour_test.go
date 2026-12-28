package zippie

import "testing"

// Even is the version in service, odd its successor (#801). Zero means "not chosen".
func TestAChosenEpochIsEvenAndNeverZero(t *testing.T) {
	for i := 0; i < 200; i++ {
		e, err := orNewEpoch(0)
		if err != nil {
			t.Fatal(err)
		}
		if e == 0 || e%2 != 0 {
			t.Fatalf("epoch %d", e)
		}
	}
	if e, err := orNewEpoch(7); err != nil || e != 7 {
		t.Fatalf("a pinned epoch must stay as given, got %d, %v", e, err)
	}
}
