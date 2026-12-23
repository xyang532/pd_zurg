package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const own = "lax4-4.download.real-debrid.com"

// fakeRD 冒充 Real-Debrid 的接口和下载服务器;各项故障可随时开关。
type fakeRD struct {
	mu     sync.Mutex
	data   []byte
	api    func() (int, string)                  // 换链接;nil = 正常
	host   func(host string, n int) (int, error) // 下载服务器应答;nil = 206
	body   func(host string, n int, r io.Reader) io.Reader
	n      map[string]int
	unres  atomic.Int64
	valid  string // 当前有效的下载码;旧码回 404
	served atomic.Int64
	list   string
}

type ctxBody struct {
	r   io.Reader
	ctx context.Context
}

func (b *ctxBody) Read(p []byte) (int, error) {
	type res struct {
		n int
		e error
	}
	ch := make(chan res, 1)
	q := make([]byte, len(p))
	go func() { n, e := b.r.Read(q); ch <- res{n, e} }()
	select {
	case <-b.ctx.Done():
		return 0, b.ctx.Err()
	case x := <-ch:
		copy(p, q[:x.n])
		return x.n, x.e
	}
}
func (b *ctxBody) Close() error { return nil }

func (f *fakeRD) RoundTrip(r *http.Request) (*http.Response, error) {
	mk := func(code int, h http.Header, b io.Reader) *http.Response {
		if h == nil {
			h = http.Header{}
		}
		return &http.Response{StatusCode: code, Header: h, Body: &ctxBody{b, r.Context()}, Request: r}
	}
	f.mu.Lock()
	f.n[r.URL.Host]++
	n, api, host, body, valid := f.n[r.URL.Host], f.api, f.host, f.body, f.valid
	f.mu.Unlock()
	if r.URL.Host == "list.example" {
		if f.list == "" {
			return nil, errors.New("名单网站连不上")
		}
		return mk(200, nil, strings.NewReader(f.list)), nil
	}
	if r.URL.Host == "api.real-debrid.com" {
		f.unres.Add(1)
		if api != nil {
			if c, b := api(); c != 200 {
				return mk(c, nil, strings.NewReader(b)), nil
			}
		}
		return mk(200, nil, strings.NewReader(fmt.Sprintf(`{"download":"https://%s/d/%s/f.mkv"}`, own, valid))), nil
	}
	if host != nil {
		c, err := host(r.URL.Host, n)
		if err != nil {
			return nil, err
		}
		if c < 0 { // 一直不回响应头
			<-r.Context().Done()
			return nil, r.Context().Err()
		}
		if c != 206 {
			return mk(c, nil, strings.NewReader("")), nil
		}
	}
	if !strings.Contains(r.URL.Path, valid) {
		return mk(404, nil, strings.NewReader("")), nil
	}
	var a, b int64
	fmt.Sscanf(r.Header.Get("Range"), "bytes=%d-%d", &a, &b)
	f.served.Add(1)
	var rd io.Reader = bytes.NewReader(f.data[a : b+1])
	if body != nil {
		rd = body(r.URL.Host, n, rd)
	}
	return mk(206, http.Header{"Content-Range": {fmt.Sprintf("bytes %d-%d/%d", a, b, len(f.data))}}, rd), nil
}

func (f *fakeRD) set(fn func()) { f.mu.Lock(); fn(); f.mu.Unlock() }

func setup(t *testing.T) (*fakeRD, *Gateway, *httptest.Server) {
	t.Helper()
	f := &fakeRD{data: make([]byte, 6<<20), n: map[string]int{}, valid: "CODE1"}
	rand.New(rand.NewSource(1)).Read(f.data)
	dir := t.TempDir()
	write := func(id string, files map[string]any, age time.Duration) {
		b, _ := json.Marshal(map[string]any{"SelectedFiles": files})
		p := filepath.Join(dir, id+".json")
		os.WriteFile(p, b, 0o600)
		mt := time.Now().Add(-age)
		os.Chtimes(p, mt, mt)
	}
	fl := func(p string, n int, l string) map[string]any {
		return map[string]any{"path": p, "bytes": n, "Link": "https://real-debrid.com/d/" + l}
	}
	write("NEW", map[string]any{"1": fl("/片 名.mkv", len(f.data), "NEW")}, 0)
	write("OLD", map[string]any{"1": fl("/片 名.mkv", len(f.data), "OLD"), "2": fl("/sample.mkv", 10, "S1")}, time.Hour)
	write("DUP", map[string]any{"1": fl("/sample.mkv", len(f.data), "S2")}, 0)
	zurg := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "HEAD" {
			w.Header().Set("Content-Length", fmt.Sprint(len(f.data)))
			return
		}
		w.Header().Set("X-From", "zurg")
		fmt.Fprintf(w, "%s %s", r.Method, r.URL.Path)
	}))
	t.Cleanup(zurg.Close)
	u, _ := url.Parse(zurg.URL)
	g := newGateway(u, dir, "T", f)
	g.hedge, g.headerTO = 80*time.Millisecond, 700*time.Millisecond
	g.budget, g.stallTO, g.rateWin = 1500*time.Millisecond, 80*time.Millisecond, 150*time.Millisecond
	g.apiGap, g.apiWait = 50*time.Millisecond, 600*time.Millisecond
	if err := g.loadIndex(); err != nil {
		t.Fatal(err)
	}
	s := httptest.NewServer(g)
	t.Cleanup(s.Close)
	return f, g, s
}

const film = "/dav/movies/x/%E7%89%87%20%E5%90%8D.mkv"

func get(t *testing.T, base, path, rng string) (int, []byte, http.Header, error) {
	t.Helper()
	q, _ := http.NewRequest("GET", base+path, nil)
	if rng != "" {
		q.Header.Set("Range", rng)
	}
	r, err := http.DefaultClient.Do(q)
	if err != nil {
		return 0, nil, nil, err
	}
	defer r.Body.Close()
	b, err := io.ReadAll(r.Body)
	return r.StatusCode, b, r.Header, err
}

func mustRead(t *testing.T, f *fakeRD, s *httptest.Server, a, b int) {
	t.Helper()
	c, got, _, err := get(t, s.URL, film, fmt.Sprintf("bytes=%d-%d", a, b))
	if err != nil || c != 206 || !bytes.Equal(got, f.data[a:b+1]) {
		t.Fatalf("读 %d-%d: HTTP %d, %d 字节, err=%v", a, b, c, len(got), err)
	}
}

func TestRanges(t *testing.T) {
	f, _, s := setup(t)
	n := len(f.data)
	for _, c := range []struct {
		rng  string
		code int
		want []byte
		cr   string
	}{
		{"", 200, f.data, ""},
		{"bytes=0-99", 206, f.data[:100], fmt.Sprintf("bytes 0-99/%d", n)},
		{"bytes=5000000-", 206, f.data[5000000:], fmt.Sprintf("bytes 5000000-%d/%d", n-1, n)},
		{"bytes=-100", 206, f.data[n-100:], fmt.Sprintf("bytes %d-%d/%d", n-100, n-1, n)},
		{fmt.Sprintf("bytes=%d-%d", n-5, n+500), 206, f.data[n-5:], fmt.Sprintf("bytes %d-%d/%d", n-5, n-1, n)},
		{fmt.Sprintf("bytes=%d-", n), 416, nil, fmt.Sprintf("bytes */%d", n)},
	} {
		code, b, h, err := get(t, s.URL, film, c.rng)
		if err != nil || code != c.code || h.Get("Content-Range") != c.cr || (c.want != nil && !bytes.Equal(b, c.want)) {
			t.Errorf("%q: HTTP %d, %d 字节, Content-Range=%q, err=%v", c.rng, code, len(b), h.Get("Content-Range"), err)
		}
	}
}

func TestOneBadHostIsInvisible(t *testing.T) {
	for name, h := range map[string]func(string, int) (int, error){
		"连不上": func(h string, _ int) (int, error) {
			if h == own {
				return 0, errors.New("refused")
			}
			return 206, nil
		},
		"不回应": func(h string, _ int) (int, error) {
			if h == own {
				return -1, nil
			}
			return 206, nil
		},
		"503": func(h string, _ int) (int, error) {
			if h == own {
				return 503, nil
			}
			return 206, nil
		},
		"404": func(h string, _ int) (int, error) {
			if h == own {
				return 404, nil
			}
			return 206, nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			f, _, s := setup(t)
			f.set(func() { f.host = h })
			mustRead(t, f, s, 1000, 200000)
		})
	}
}

func TestTotalOutageFailsThenRecoversAtOnce(t *testing.T) {
	all := func(code int, err error) func(string, int) (int, error) {
		return func(string, int) (int, error) { return code, err }
	}
	for name, set := range map[string]func(*fakeRD){
		"全断":     func(f *fakeRD) { f.host = all(0, errors.New("refused")) },
		"全503":   func(f *fakeRD) { f.host = all(503, nil) },
		"全404":   func(f *fakeRD) { f.host = all(404, nil) },
		"限流429":  func(f *fakeRD) { f.host = all(429, nil) },
		"换链接503": func(f *fakeRD) { f.api = func() (int, string) { return 503, `{"error":"hoster_unavailable"}` } },
		"封禁451":  func(f *fakeRD) { f.api = func() (int, string) { return 451, `{"error":"infringing_file"}` } },
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			f, _, s := setup(t)
			f.set(func() { set(f) })
			c, _, _, err := get(t, s.URL, film, "bytes=0-99")
			want := 503
			if name == "封禁451" {
				want = 451
			}
			if err != nil || c != want {
				t.Fatalf("故障中应回 %d,得到 %d err=%v", want, c, err)
			}
			f.set(func() { f.host, f.api = nil, nil })
			time.Sleep(60 * time.Millisecond) // apiGap
			mustRead(t, f, s, 0, 99)
		})
	}
}

func TestShortOutageIsWaitedOut(t *testing.T) {
	f, _, s := setup(t)
	f.set(func() { f.host = func(string, int) (int, error) { return 503, nil } })
	time.AfterFunc(400*time.Millisecond, func() { f.set(func() { f.host = nil }) })
	mustRead(t, f, s, 0, 99999)
}

type cutter struct {
	r    io.Reader
	left int
	then error // nil = 停滞不动
}

func (c *cutter) Read(p []byte) (int, error) {
	if c.left <= 0 {
		if c.then == nil {
			time.Sleep(time.Second)
		}
		return 0, c.then
	}
	n, err := c.r.Read(p[:min(len(p), c.left)])
	c.left -= n
	return n, err
}

type slow struct{ r io.Reader }

func (s slow) Read(p []byte) (int, error) {
	time.Sleep(20 * time.Millisecond)
	return s.r.Read(p[:min(len(p), 4096)])
}

func TestMidStreamFaultsResume(t *testing.T) {
	for name, mk := range map[string]func(io.Reader) io.Reader{
		"断线":     func(r io.Reader) io.Reader { return &cutter{r, 1 << 20, io.ErrUnexpectedEOF} },
		"提前正常结束": func(r io.Reader) io.Reader { return &cutter{r, 1 << 20, io.EOF} },
		"停滞":     func(r io.Reader) io.Reader { return &cutter{r, 1 << 20, nil} },
		"过慢":     func(r io.Reader) io.Reader { return slow{r} },
	} {
		t.Run(name, func(t *testing.T) {
			f, g, s := setup(t)
			f.set(func() {
				f.body = func(h string, _ int, r io.Reader) io.Reader {
					if h == own {
						return mk(r)
					}
					return r
				}
			})
			mustRead(t, f, s, 100, len(f.data)-1)
			if g.resumes.Load() == 0 {
				t.Fatal("没有走续取,这条测试没测到东西")
			}
		})
	}
}

func TestNeverSendsShortBodyAsComplete(t *testing.T) {
	f, _, s := setup(t)
	f.set(func() {
		f.body = func(_ string, n int, r io.Reader) io.Reader { return &cutter{r, 0, io.ErrUnexpectedEOF} }
	})
	if c, b, _, err := get(t, s.URL, film, "bytes=0-99999"); err == nil && c == 206 {
		t.Fatalf("一直没数据,却正常结束: %d 字节", len(b))
	}
}

func TestExpiredURLIsRefetched(t *testing.T) {
	f, _, s := setup(t)
	mustRead(t, f, s, 0, 99)
	f.set(func() { f.valid = "CODE2" })
	mustRead(t, f, s, 0, 99)
	if n := f.unres.Load(); n != 2 {
		t.Fatalf("应换 2 次链接,实际 %d", n)
	}
}

func TestFallsBackToOlderLink(t *testing.T) {
	f, _, s := setup(t)
	first := true
	f.set(func() {
		f.api = func() (int, string) { // 新链接被封,旧的还能用
			f.mu.Lock()
			defer f.mu.Unlock()
			if first {
				first = false
				return 451, "{}"
			}
			return 200, ""
		}
	})
	mustRead(t, f, s, 0, 99)
}

func TestSameNameDifferentSize(t *testing.T) {
	f, _, s := setup(t)
	c, b, _, err := get(t, s.URL, "/dav/movies/x/sample.mkv", "bytes=0-99")
	if err != nil || c != 206 || !bytes.Equal(b, f.data[:100]) {
		t.Fatalf("HTTP %d err=%v", c, err)
	}
}

func TestNonFileRequestsGoToZurg(t *testing.T) {
	_, _, s := setup(t)
	for _, c := range [][2]string{{"PROPFIND", "/dav/movies/"}, {"GET", "/dav/movies/"}, {"GET", "/dav/movies/x/unknown.mkv"}, {"GET", "/http/"}} {
		q, _ := http.NewRequest(c[0], s.URL+c[1], nil)
		r, err := http.DefaultClient.Do(q)
		if err != nil || r.Header.Get("X-From") != "zurg" {
			t.Errorf("%v 没有转给 zurg: %v", c, err)
			continue
		}
		r.Body.Close()
	}
}

func TestSeekingAndConcurrentViewers(t *testing.T) {
	f, _, s := setup(t)
	var wg sync.WaitGroup
	for v := 0; v < 6; v++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rnd := rand.New(rand.NewSource(int64(v)))
			for i := 0; i < 25; i++ {
				a := rnd.Intn(len(f.data) - 70000)
				if i%3 == 0 { // 拖进度条:开着大请求中途走人
					ctx, cancel := context.WithCancel(context.Background())
					q, _ := http.NewRequestWithContext(ctx, "GET", s.URL+film, nil)
					q.Header.Set("Range", fmt.Sprintf("bytes=%d-", a))
					if r, err := http.DefaultClient.Do(q); err == nil {
						io.CopyN(io.Discard, r.Body, 5000)
						cancel()
						r.Body.Close()
					}
					cancel()
					continue
				}
				c, b, _, err := get(t, s.URL, film, fmt.Sprintf("bytes=%d-%d", a, a+65535))
				if err != nil || c != 206 || !bytes.Equal(b, f.data[a:a+65536]) {
					t.Errorf("观众 %d 第 %d 次: HTTP %d err=%v", v, i, c, err)
				}
			}
		}()
	}
	wg.Wait()
	if n := f.unres.Load(); n != 1 {
		t.Errorf("并发时应只换 1 次链接,实际 %d", n)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.n) != 2 {
		t.Errorf("客户端离开被误当成服务器故障,用到了 %v", f.n)
	}
}

func waitScan(t *testing.T, g *Gateway, want func([]string) bool) []string {
	t.Helper()
	var got []string
	for i := 0; i < 200; i++ {
		g.mu.Lock()
		got = append([]string(nil), g.altHosts...)
		g.mu.Unlock()
		if want(got) {
			return got
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("备选服务器没有更新,现在是 %v", got)
	return nil
}

func TestHostListIsProbedAndFiltered(t *testing.T) {
	f, g, s := setup(t)
	g.hostList = "https://list.example/x"
	f.set(func() {
		f.list = "generated|1\nfast1-4.download.real-debrid.com|1.1.1.1\nfast2-4.download.real-debrid.com|1.1.1.2\ndead1-4.download.real-debrid.com|1.1.1.3\nevil.example.com|6.6.6.6\nevil.example.com/x.download.real-debrid.com|6.6.6.6\n"
		f.host = func(h string, _ int) (int, error) {
			if strings.HasPrefix(h, "dead") || h == "den1-4.download.real-debrid.com" {
				return 0, errors.New("refused")
			}
			return 206, nil
		}
	})
	mustRead(t, f, s, 0, 99)
	got := waitScan(t, g, func(h []string) bool { return strings.Contains(strings.Join(h, " "), "fast1") })
	j := strings.Join(got, " ")
	if !strings.Contains(j, "fast2") || strings.Contains(j, "dead1") || strings.Contains(j, "den1") || strings.Contains(j, "evil") {
		t.Fatalf("备选不对: %v", got)
	}
	f.mu.Lock()
	for h := range f.n {
		if strings.Contains(h, "evil") {
			t.Errorf("连了名单里的外部域名 %s", h)
		}
	}
	f.host = func(h string, _ int) (int, error) { // 只剩名单里新学到的一台能用
		if h == "fast2-4.download.real-debrid.com" {
			return 206, nil
		}
		return 503, nil
	}
	f.mu.Unlock()
	mustRead(t, f, s, 0, 99)
}

func TestHostListUnavailableKeepsWorking(t *testing.T) {
	f, g, s := setup(t)
	g.hostList = "https://list.example/x"
	mustRead(t, f, s, 0, 99)
	waitScan(t, g, func(h []string) bool { return len(h) == 4 }) // 内置 3 台 + RD 分配的那台
	mustRead(t, f, s, 0, 99)
}

func TestDeadFileAnswersQuicklyWithoutFloodingAPI(t *testing.T) {
	f, g, s := setup(t)
	f.set(func() { f.api = func() (int, string) { return 503, `{"error":"hoster_unavailable"}` } })
	t0 := time.Now()
	get(t, s.URL, film, "bytes=0-99")
	if d := time.Since(t0); d > g.budget-300*time.Millisecond {
		t.Errorf("接口明说取不到,还等了 %v", d)
	}
	n, t0 := f.unres.Load(), time.Now()
	for i := 0; i < 60; i++ { // rclone 读不出时会这样连着重试
		if c, _, _, _ := get(t, s.URL, film, "bytes=0-99"); c != 503 {
			t.Fatalf("HTTP %d", c)
		}
	}
	d := time.Since(t0)
	if d > 500*time.Millisecond {
		t.Errorf("重复读死片还在久等: %v", d)
	}
	if k, most := f.unres.Load()-n, 2*(int64(d/g.apiGap)+2); k > most { // 2 个候选链接
		t.Errorf("60 次重试问了云端 %d 次,超过 %d", k, most)
	}
	time.Sleep(60 * time.Millisecond)
	n = f.unres.Load()
	get(t, s.URL, film, "bytes=0-99")
	if f.unres.Load() == n {
		t.Error("过了间隔还不问云端,等于记了坏标记")
	}
	f.set(func() { f.api = nil })
	time.Sleep(60 * time.Millisecond)
	mustRead(t, f, s, 0, 99)
}

// 云端某一段谁都慢:要等得到,而且不能把好服务器都记成有问题。
func TestSlowRegionBlamesNobody(t *testing.T) {
	f, g, s := setup(t)
	f.set(func() {
		f.host = func(string, int) (int, error) { time.Sleep(400 * time.Millisecond); return 206, nil }
	})
	mustRead(t, f, s, 0, 99999)
	g.mu.Lock()
	defer g.mu.Unlock()
	for h := range g.bad {
		if h != own { // 第一台比别人晚响应可以算它的
			t.Errorf("冤枉了 %s", h)
		}
	}
}

func TestHungRegionFailsInTimeAndBlamesNobody(t *testing.T) {
	f, g, s := setup(t)
	f.set(func() { f.host = func(string, int) (int, error) { return -1, nil } })
	t0 := time.Now()
	if c, _, _, err := get(t, s.URL, film, "bytes=0-99"); err != nil || c != 503 {
		t.Fatalf("HTTP %d err=%v", c, err)
	}
	if d := time.Since(t0); d > 4*time.Second {
		t.Errorf("等了 %v 才放弃", d)
	}
	g.mu.Lock()
	n := len(g.bad)
	g.mu.Unlock()
	if n != 0 {
		t.Errorf("谁都取不出来,却记了 %d 台服务器有问题", n)
	}
	f.set(func() { f.host = nil })
	mustRead(t, f, s, 0, 99)
}

func TestReachesGoodHostBeyondFirstFour(t *testing.T) {
	f, g, s := setup(t)
	g.altHosts = nil
	for i := 0; i < 8; i++ {
		g.altHosts = append(g.altHosts, fmt.Sprintf("h%d-4.download.real-debrid.com", i))
	}
	f.set(func() {
		f.host = func(h string, _ int) (int, error) {
			if strings.HasPrefix(h, "h7-") {
				return 206, nil
			}
			return 503, nil
		}
	})
	mustRead(t, f, s, 0, 99)
}
