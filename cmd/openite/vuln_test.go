package main

import "testing"

func TestVerCmp(t *testing.T) {
	for _, c := range []struct {
		a, b string
		want int
	}{{"1.10", "1.9", 1}, {"24.07", "24.09", -1}, {"129.0", "129.0", 0}, {"3.0.21", "3.0.20", 1}, {"2.50.1", "2.50", 1}, {"1.0-rc1", "1.0-rc2", -1}} {
		if got := verCmp(c.a, c.b); got != c.want {
			t.Errorf("verCmp(%s, %s) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
}

func TestCVEMatching(t *testing.T) {
	p := &cveProduct{CVEs: []cveEntry{
		{ID: "CVE-RANGE", Score: 7.8, M: []cveMatch{{V: "*", EI: "24.09"}}},                     // fixed in 24.09
		{ID: "CVE-KEV", Score: 7.0, KEV: true, M: []cveMatch{{V: "*", S: "24.00", E: "24.07"}}}, // 24.00..24.07 inclusive
		{ID: "CVE-EXACT", Score: 5.5, M: []cveMatch{{V: "22.01"}}},
		{ID: "CVE-ANY", Score: 9.8, M: []cveMatch{{V: "*"}}},                   // no range: too vague to count
		{ID: "CVE-DATE", Score: 8.0, M: []cveMatch{{V: "*", E: "2019-08-07"}}}, // a date, not a version: not comparable
	}}
	s := summarize(p, "24.07")
	if s.Count != 2 || s.KEV != 1 || s.Max != 7.8 || s.Top[0].ID != "CVE-KEV" {
		t.Fatalf("24.07: %+v", s)
	}
	if s := summarize(p, "24.09"); s.Count != 0 || s.Sev != "UNKNOWN" {
		t.Fatalf("24.09 should be clean: %+v", s)
	}
	if s := summarize(p, "22.01"); s.Count != 2 { // the exact match and the open range below 24.09
		t.Fatalf("22.01: %+v", s)
	}
	if summarize(p, "") != nil || summarize(nil, "1.0") != nil {
		t.Fatal("no version or no data must give no result")
	}
}
