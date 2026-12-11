package fixture

import "testing"

func TestParse(t *testing.T) {
	const value = "00000000-0000-0000-0000-00000000002a"
	got, err := parse(value)
	if err != nil || got.String() != value {
		t.Fatalf("parse(%q) = %s, %v", value, got, err)
	}
}
