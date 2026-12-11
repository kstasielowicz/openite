package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/openite/openite/catalog"
)

// Known vulnerabilities (CVE) for installed app versions, from NIST's National Vulnerability Database.
//
// All CVEs of a product are fetched at once and kept for a day, then matched locally against each installed version:
// NVD's own version filter misses entries, and one download then serves every version on every device. Only the product
// name (e.g. "mozilla:firefox") leaves the machine. OPENITE_NO_CVE=1 turns this off; OPENITE_NVD_API_KEY raises NVD's
// rate limit (requests are otherwise spaced 6.5 s apart, as NVD asks of key-less clients).

type cveMatch struct {
	V  string `json:"v"`            // exact version, or "*" with a range below
	S  string `json:"s,omitempty"`  // from this version on (inclusive)
	SI string `json:"si,omitempty"` // after this version (exclusive)
	E  string `json:"e,omitempty"`  // up to and including this version
	EI string `json:"ei,omitempty"` // up to but not including this version (the fixed release)
}

type cveEntry struct {
	ID    string     `json:"id"`
	Score float64    `json:"score"`
	Sev   string     `json:"sev"`
	KEV   bool       `json:"kev,omitempty"` // on CISA's Known Exploited Vulnerabilities list
	Pub   string     `json:"pub"`
	Sum   string     `json:"sum"`
	M     []cveMatch `json:"m"`
}

type cveProduct struct {
	Fetched int64      `json:"fetched"`
	CVEs    []cveEntry `json:"cves"`
}

// VulnSummary is what the UI shows for one installed app.
type VulnSummary struct {
	Count   int        `json:"count"`
	Max     float64    `json:"max"`
	Sev     string     `json:"sev"`
	KEV     int        `json:"kev"`
	Version string     `json:"version"`
	Top     []cveEntry `json:"top"`
}

var (
	cveMu      sync.Mutex
	cveCache   = map[string]*cveProduct{}
	cveNetMu   sync.Mutex // one NVD request at a time, spaced out
	cveLastReq time.Time
	cveErr     string
)

func cveEnabled() bool { return os.Getenv("OPENITE_NO_CVE") == "" }

func cveDir() string {
	d, err := os.UserCacheDir()
	if err != nil {
		d = os.TempDir()
	}
	return filepath.Join(d, "openite", "cve")
}

var unsafeFile = regexp.MustCompile(`[^a-z0-9._-]+`)

func cveFile(vp string) string {
	return filepath.Join(cveDir(), unsafeFile.ReplaceAllString(strings.ToLower(vp), "_")+".json")
}

// cveProductData returns the cached CVE list for vendor:product, downloading it when missing or older than a day.
// fresh=false returns whatever is cached without touching the network.
func cveProductData(vp string, fresh bool) (*cveProduct, error) {
	cveMu.Lock()
	p := cveCache[vp]
	cveMu.Unlock()
	if p == nil {
		if b, err := os.ReadFile(cveFile(vp)); err == nil {
			var q cveProduct
			if json.Unmarshal(b, &q) == nil {
				p = &q
				cveMu.Lock()
				cveCache[vp] = p
				cveMu.Unlock()
			}
		}
	}
	if p != nil && (!fresh || time.Since(time.Unix(p.Fetched, 0)) < 24*time.Hour) {
		return p, nil
	}
	if !fresh {
		return nil, nil
	}
	q, err := nvdFetch(vp)
	if err != nil {
		return p, err
	}
	cveMu.Lock()
	cveCache[vp] = q
	cveMu.Unlock()
	if b, err := json.Marshal(q); err == nil {
		os.MkdirAll(cveDir(), 0o755)
		os.WriteFile(cveFile(vp), b, 0o644)
	}
	return q, nil
}

var nvdBase = "https://services.nvd.nist.gov/rest/json/cves/2.0"

func nvdFetch(vp string) (*cveProduct, error) {
	out := &cveProduct{Fetched: time.Now().Unix()}
	key := os.Getenv("OPENITE_NVD_API_KEY")
	gap := 6500 * time.Millisecond
	if key != "" {
		gap = 700 * time.Millisecond
	}
	for start := 0; ; {
		cveNetMu.Lock()
		if w := gap - time.Since(cveLastReq); w > 0 {
			time.Sleep(w)
		}
		u := fmt.Sprintf("%s?virtualMatchString=%s&resultsPerPage=2000&startIndex=%d", nvdBase, url.QueryEscape("cpe:2.3:a:"+vp), start)
		req, _ := http.NewRequest("GET", u, nil)
		req.Header.Set("User-Agent", "openite/"+version)
		if key != "" {
			req.Header.Set("apiKey", key)
		}
		resp, err := (&http.Client{Timeout: 2 * time.Minute}).Do(req)
		cveLastReq = time.Now()
		cveNetMu.Unlock()
		if err != nil {
			return nil, err
		}
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 200<<20))
		resp.Body.Close()
		if resp.StatusCode != 200 {
			return nil, fmt.Errorf("NVD answered %s", resp.Status)
		}
		var page struct {
			Vulns []struct {
				CVE nvdCVE `json:"cve"`
			} `json:"vulnerabilities"`
		}
		var hdr struct {
			Total   int `json:"totalResults"`
			PerPage int `json:"resultsPerPage"`
		}
		if json.Unmarshal(body, &page) != nil || json.Unmarshal(body, &hdr) != nil {
			return nil, fmt.Errorf("NVD sent an unreadable answer")
		}
		for _, v := range page.Vulns {
			if e, ok := v.CVE.entry(vp); ok {
				out.CVEs = append(out.CVEs, e)
			}
		}
		start += hdr.PerPage
		if hdr.PerPage == 0 || start >= hdr.Total {
			break
		}
	}
	return out, nil
}

type nvdCVE struct {
	ID        string `json:"id"`
	Published string `json:"published"`
	KEVAdded  string `json:"cisaExploitAdd"`
	Desc      []struct {
		Lang, Value string
	} `json:"descriptions"`
	Metrics struct {
		V31 []nvdMetric `json:"cvssMetricV31"`
		V30 []nvdMetric `json:"cvssMetricV30"`
		V2  []struct {
			CVSS struct {
				Score float64 `json:"baseScore"`
			} `json:"cvssData"`
		} `json:"cvssMetricV2"`
	} `json:"metrics"`
	Configs []struct {
		Nodes []struct {
			Match []struct {
				Vulnerable bool   `json:"vulnerable"`
				Criteria   string `json:"criteria"`
				SI         string `json:"versionStartIncluding"`
				SE         string `json:"versionStartExcluding"`
				EI         string `json:"versionEndIncluding"`
				EE         string `json:"versionEndExcluding"`
			} `json:"cpeMatch"`
		} `json:"nodes"`
	} `json:"configurations"`
}

type nvdMetric struct {
	CVSS struct {
		Score float64 `json:"baseScore"`
		Sev   string  `json:"baseSeverity"`
	} `json:"cvssData"`
}

// entry keeps only what matters for vendor:product: its vulnerable version criteria, score and a short summary.
func (c nvdCVE) entry(vp string) (cveEntry, bool) {
	e := cveEntry{ID: c.ID, KEV: c.KEVAdded != "", Pub: strings.SplitN(c.Published, "T", 2)[0]}
	for _, n := range c.Configs {
		for _, nd := range n.Nodes {
			for _, m := range nd.Match {
				p := strings.Split(m.Criteria, ":")
				if !m.Vulnerable || len(p) < 6 || p[3]+":"+p[4] != vp {
					continue
				}
				e.M = append(e.M, cveMatch{V: p[5], S: m.SI, SI: m.SE, E: m.EI, EI: m.EE})
			}
		}
	}
	if len(e.M) == 0 {
		return e, false
	}
	switch {
	case len(c.Metrics.V31) > 0:
		e.Score, e.Sev = c.Metrics.V31[0].CVSS.Score, c.Metrics.V31[0].CVSS.Sev
	case len(c.Metrics.V30) > 0:
		e.Score, e.Sev = c.Metrics.V30[0].CVSS.Score, c.Metrics.V30[0].CVSS.Sev
	case len(c.Metrics.V2) > 0:
		e.Score = c.Metrics.V2[0].CVSS.Score
	}
	if e.Sev == "" {
		e.Sev = severity(e.Score)
	}
	for _, d := range c.Desc {
		if d.Lang == "en" {
			e.Sum = d.Value
			if len(e.Sum) > 300 {
				e.Sum = e.Sum[:297] + "..."
			}
			break
		}
	}
	return e, true
}

func severity(s float64) string {
	switch {
	case s >= 9:
		return "CRITICAL"
	case s >= 7:
		return "HIGH"
	case s >= 4:
		return "MEDIUM"
	case s > 0:
		return "LOW"
	}
	return "UNKNOWN"
}

// affects says whether a CVE criterion covers version v. A bare "any version" with no range is ignored: old NVD entries
// use it loosely, and counting them would flag every version ever released.
func (m cveMatch) affects(v string) bool {
	if m.V != "*" && m.V != "-" {
		return verCmp(m.V, v) == 0
	}
	if m.E == "" && m.EI == "" {
		return false
	}
	for _, b := range []string{m.S, m.SI, m.E, m.EI} {
		if b != "" && !comparable(b, v) {
			return false // e.g. a date ("2019-08-07") or build stamp against "2.10.91": not the same numbering
		}
	}
	if m.S != "" && verCmp(v, m.S) < 0 || m.SI != "" && verCmp(v, m.SI) <= 0 {
		return false
	}
	if m.E != "" && verCmp(v, m.E) > 0 || m.EI != "" && verCmp(v, m.EI) >= 0 {
		return false
	}
	return true
}

var verSplit = regexp.MustCompile(`[.\-_+]`)

// comparable says whether two versions use the same numbering: a range written as a date or a build number
// (2019-08-07, 1528829181) says nothing about a release called 2.10.
func comparable(a, b string) bool {
	x, ex := strconv.Atoi(verSplit.Split(a, 2)[0])
	y, ey := strconv.Atoi(verSplit.Split(b, 2)[0])
	if ex != nil || ey != nil {
		return true
	}
	return (x >= 1000) == (y >= 1000)
}

// verCmp compares dotted versions part by part, numbers as numbers ("1.10" > "1.9").
func verCmp(a, b string) int {
	pa, pb := verSplit.Split(strings.ToLower(a), -1), verSplit.Split(strings.ToLower(b), -1)
	for i := 0; i < len(pa) && i < len(pb); i++ {
		x, ex := strconv.Atoi(pa[i])
		y, ey := strconv.Atoi(pb[i])
		switch {
		case ex == nil && ey == nil:
			if x != y {
				if x < y {
					return -1
				}
				return 1
			}
		case pa[i] != pb[i]:
			if pa[i] < pb[i] {
				return -1
			}
			return 1
		}
	}
	switch {
	case len(pa) < len(pb):
		return -1
	case len(pa) > len(pb):
		return 1
	}
	return 0
}

// cleanVersion strips what package managers add around a version ("1.2.3-1ubuntu1" stays "1.2.3", "> 2.0" -> "2.0").
func cleanVersion(v string) string {
	v = strings.TrimSpace(strings.TrimLeft(strings.TrimSpace(v), "<>= "))
	if i := strings.IndexAny(v, " ~"); i > 0 {
		v = v[:i]
	}
	return v
}

func summarize(p *cveProduct, ver string) *VulnSummary {
	ver = cleanVersion(ver)
	if p == nil || ver == "" || ver == "Unknown" {
		return nil
	}
	s := &VulnSummary{Version: ver, Top: []cveEntry{}}
	var hits []cveEntry
	for _, e := range p.CVEs {
		for _, m := range e.M {
			if m.affects(ver) {
				hits = append(hits, e)
				break
			}
		}
	}
	sort.Slice(hits, func(i, j int) bool {
		if hits[i].KEV != hits[j].KEV {
			return hits[i].KEV
		}
		return hits[i].Score > hits[j].Score
	})
	for _, e := range hits {
		s.Count++
		if e.KEV {
			s.KEV++
		}
		if e.Score > s.Max {
			s.Max = e.Score
		}
		if len(s.Top) < 15 {
			e.M = nil
			s.Top = append(s.Top, e)
		}
	}
	s.Sev = severity(s.Max)
	return s
}

// vulnsFor checks every installed catalog app that has a CVE mapping. With fresh=false it only uses cached data.
func vulnsFor(manager string, inv catalog.Inventory, fresh bool) map[string]*VulnSummary {
	out := map[string]*VulnSummary{}
	if !cveEnabled() {
		return out
	}
	if fresh {
		cveMu.Lock()
		cveErr = ""
		cveMu.Unlock()
	}
	for _, a := range catalog.Apps() {
		if a.CPE == "" {
			continue
		}
		st := a.Status(manager, inv)
		if !st.Installed || st.Version == "" {
			continue
		}
		p, err := cveProductData(a.CPE, fresh)
		if err != nil {
			cveMu.Lock()
			cveErr = "Could not reach the vulnerability database (NVD): " + err.Error()
			cveMu.Unlock()
		}
		if s := summarize(p, st.Version); s != nil {
			out[a.Key] = s
		}
	}
	return out
}

func cveError() string {
	cveMu.Lock()
	defer cveMu.Unlock()
	return cveErr
}
