// streamgw 坐在 rclone 和 zurg 之间:目录请求原样转给 zurg,文件内容自己从 Real-Debrid 取。
//
// zurg 取流失败一次就把文件记成坏的,此后不再问云端。这里不保存任何"坏"状态:
// 失败只会重试、换服务器、换链接;传到一半断了就从断点续取,客户端无感。
package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

var (
	errBlocked = errors.New("版权封禁(451)") // 唯一不值得重试的情况;同样不保存,下次请求会重新问
	errStalled = errors.New("服务器停滞")
	errSlow    = errors.New("服务器过慢")
)

type Gateway struct {
	zurg     *httputil.ReverseProxy
	client   *http.Client
	api      string
	token    string
	dataDir  string
	hostList string // 服务器名单的网址;见 refreshHosts

	budget   time.Duration // 一次请求连续失败多久才放弃;每次成功取到数据后重新计
	headerTO time.Duration // 多久没有响应头就换服务器
	stallTO  time.Duration // 多久没有新数据就换服务器
	badFor   time.Duration // 出问题的服务器避开多久
	tiredFor time.Duration
	minRate  float64 // 字节/秒;只计等上游的时间,低于它算过慢(1080p 原盘约需 4.4 MB/s)
	rateWin  time.Duration

	mu       sync.Mutex
	urls     map[string]string    // RD 链接 → 当前下载地址
	bad      map[string]time.Time // 服务器 → 避开到何时
	tired    map[string]time.Time // 链接 → 刚用完 budget 仍失败,此前只试一遍不久等(仍然每次都问云端)
	locks    map[string]*sync.Mutex
	altHosts []string        // RD 分配的服务器不行时的备选,快的在前;同一下载地址在各台通用
	seen     map[string]bool // RD 分配过的服务器
	nextScan time.Time

	idxMu   sync.RWMutex
	idx     map[string][]entry
	idxTime time.Time
	loading atomic.Bool

	retries, resumes, giveups atomic.Int64
}

type entry struct {
	size  int64
	link  string
	mtime time.Time
}

func (g *Gateway) loadIndex() error {
	files, err := filepath.Glob(filepath.Join(g.dataDir, "*.json"))
	if err != nil {
		return err
	}
	idx := map[string][]entry{}
	for _, f := range files {
		b, err := os.ReadFile(f)
		if err != nil {
			continue // zurg 正在改名替换,下一轮会读到
		}
		var t struct {
			SelectedFiles map[string]*struct {
				Path  string `json:"path"`
				Bytes int64  `json:"bytes"`
				Link  string `json:"Link"`
			}
		}
		if json.Unmarshal(b, &t) != nil {
			continue
		}
		var mt time.Time
		if st, err := os.Stat(f); err == nil {
			mt = st.ModTime()
		}
		for k, v := range t.SelectedFiles {
			if v == nil || !strings.HasPrefix(v.Link, "http") {
				continue
			}
			p := v.Path
			if p == "" {
				p = k
			}
			name := p[strings.LastIndex(p, "/")+1:]
			idx[name] = append(idx[name], entry{v.Bytes, v.Link, mt})
		}
	}
	for _, es := range idx {
		sort.Slice(es, func(i, j int) bool { return es[i].mtime.After(es[j].mtime) })
	}
	if len(idx) == 0 {
		return fmt.Errorf("%s 里没有可用的种子记录", g.dataDir)
	}
	g.idxMu.Lock()
	g.idx, g.idxTime = idx, time.Now()
	g.idxMu.Unlock()
	return nil
}

// lookup 返回文件大小和候选链接(新的在前)。同名但大小不同时返回 ambiguous,由调用方按 zurg 报的大小挑。
func (g *Gateway) lookup(name string) []entry {
	g.idxMu.RLock()
	es, age := g.idx[name], time.Since(g.idxTime)
	g.idxMu.RUnlock()
	if len(es) == 0 && age > 2*time.Second {
		if err := g.loadIndex(); err != nil {
			log.Printf("重读种子记录失败: %v", err)
		}
		g.idxMu.RLock()
		es = g.idx[name]
		g.idxMu.RUnlock()
	} else if age > time.Minute && g.loading.CompareAndSwap(false, true) {
		go func() {
			defer g.loading.Store(false)
			if err := g.loadIndex(); err != nil {
				log.Printf("重读种子记录失败: %v", err)
			}
		}()
	}
	return es
}

func (g *Gateway) downloadURL(ctx context.Context, link string) (string, bool, error) {
	g.mu.Lock()
	l := g.locks[link]
	if l == nil {
		l = &sync.Mutex{}
		g.locks[link] = l
	}
	g.mu.Unlock()
	l.Lock() // 同一文件的并发请求只换一次链接
	defer l.Unlock()
	g.mu.Lock()
	u := g.urls[link]
	g.mu.Unlock()
	if u != "" {
		return u, false, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "POST", g.api+"/unrestrict/link", strings.NewReader(url.Values{"link": {link}}.Encode()))
	if err != nil {
		return "", false, err
	}
	req.Header.Set("Authorization", "Bearer "+g.token)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := g.client.Do(req)
	if err != nil {
		return "", false, errors.New("换链接连不上")
	}
	defer resp.Body.Close()
	var r struct {
		Download string `json:"download"`
		Error    string `json:"error"`
	}
	json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&r)
	switch {
	case resp.StatusCode == 200 && r.Download != "":
		g.mu.Lock()
		g.urls[link] = r.Download
		scan := false
		if u, err := url.Parse(r.Download); err == nil && hostRe.MatchString(u.Host) {
			g.seen[u.Host] = true
			if scan = g.hostList != "" && time.Now().After(g.nextScan); scan {
				g.nextScan = time.Now().Add(24 * time.Hour)
			}
		}
		g.mu.Unlock()
		if scan {
			go g.refreshHosts(r.Download)
		}
		return r.Download, true, nil
	case resp.StatusCode == 451:
		return "", false, errBlocked
	}
	return "", false, fmt.Errorf("换链接 HTTP %d %s", resp.StatusCode, r.Error)
}

func (g *Gateway) dropURL(link, u string) {
	g.mu.Lock()
	if g.urls[link] == u {
		delete(g.urls, link)
	}
	g.mu.Unlock()
}

func (g *Gateway) markBad(host string, why error) {
	g.mu.Lock()
	already := g.bad[host].After(time.Now())
	g.bad[host] = time.Now().Add(g.badFor)
	g.mu.Unlock()
	if already {
		return
	}
	log.Printf("避开服务器 %s %v: %v", short(host), g.badFor, why)
}

// hosts 先给分配的那台,再给备选,每轮最多 4 台(免得全断时一轮就耗掉几十秒)。
// 避开期内的不排进来;一台可用的都没有时才回头试它们。
func (g *Gateway) hosts(own string) []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := time.Now()
	var ok, avoid []string
	for i, h := range append([]string{own}, g.altHosts...) {
		if i > 0 && h == own {
			continue
		}
		if g.bad[h].After(now) {
			avoid = append(avoid, h)
		} else {
			ok = append(ok, h)
		}
	}
	if len(ok) == 0 {
		ok = avoid
	}
	return ok[:min(len(ok), 4)]
}

var hostRe = regexp.MustCompile(`^[a-z0-9-]+\.download\.real-debrid\.com$`)

// refreshHosts 每天一次:拿名单,用一个真实下载地址逐台取数据,留下两次都成功的里最快的 8 台。
// 名单是第三方维护的,所以只认 RD 域名,且必须实际取到数据才采用;拿不到就用 RD 分配过的和现有的。
func (g *Gateway) refreshHosts(sample string) {
	u, err := url.Parse(sample)
	if err != nil {
		return
	}
	names := map[string]bool{u.Host: true}
	g.mu.Lock()
	for h := range g.seen {
		names[h] = true
	}
	for _, h := range g.altHosts {
		names[h] = true
	}
	g.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", g.hostList, nil)
	if err == nil {
		var resp *http.Response
		if resp, err = g.client.Do(req); err == nil {
			b, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
			resp.Body.Close()
			if resp.StatusCode != 200 {
				err = fmt.Errorf("HTTP %d", resp.StatusCode)
			} else {
				for _, line := range strings.Split(string(b), "\n") {
					if h, _, _ := strings.Cut(strings.TrimSpace(line), "|"); hostRe.MatchString(h) {
						names[h] = true
					}
				}
			}
		}
	}
	if err != nil {
		log.Printf("拿不到服务器名单(%v),只在已知的 %d 台里挑,1 小时后再试", err, len(names))
		g.mu.Lock()
		g.nextScan = time.Now().Add(time.Hour)
		g.mu.Unlock()
	}
	type result struct {
		host string
		cost time.Duration
	}
	var (
		wg   sync.WaitGroup
		mu   sync.Mutex
		good []result
		slot = make(chan struct{}, 8)
	)
	for h := range names {
		wg.Add(1)
		go func() {
			defer wg.Done()
			slot <- struct{}{}
			defer func() { <-slot }()
			t0 := time.Now()
			for i := int64(1); i <= 2; i++ {
				s, _, err := g.try(ctx, u, h, i<<20, i<<20+65535)
				if err != nil {
					return
				}
				t := time.AfterFunc(g.stallTO, s.cancel)
				n, _ := io.CopyN(io.Discard, s.body, 65536)
				t.Stop()
				s.Close()
				if n != 65536 {
					return
				}
			}
			mu.Lock()
			good = append(good, result{h, time.Since(t0) / 2})
			mu.Unlock()
		}()
	}
	wg.Wait()
	if len(good) < 2 {
		log.Printf("测了 %d 台服务器只有 %d 台能用,沿用原来的备选", len(names), len(good))
		return
	}
	sort.Slice(good, func(i, j int) bool { return good[i].cost < good[j].cost })
	var pick, show []string
	for _, r := range good[:min(len(good), 8)] {
		pick = append(pick, r.host)
		show = append(show, fmt.Sprintf("%s %.2fs", short(r.host), r.cost.Seconds()))
	}
	g.mu.Lock()
	g.altHosts = pick
	g.mu.Unlock()
	log.Printf("测了 %d 台服务器,%d 台能用;备选: %s", len(names), len(good), strings.Join(show, ", "))
}

type stream struct {
	body   io.ReadCloser
	host   string
	cancel context.CancelFunc
}

func (s *stream) Close() { s.cancel(); s.body.Close() }

func (g *Gateway) try(ctx context.Context, u *url.URL, host string, a, b int64) (*stream, int, error) {
	ctx, cancel := context.WithCancel(ctx)
	t := time.AfterFunc(g.headerTO, cancel)
	v := *u
	v.Host = host
	req, err := http.NewRequestWithContext(ctx, "GET", v.String(), nil)
	if err != nil {
		cancel()
		return nil, 0, err
	}
	req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", a, b))
	resp, err := g.client.Do(req)
	timedOut := !t.Stop()
	if err != nil {
		cancel()
		if timedOut {
			return nil, 0, fmt.Errorf("%v 内没有响应", g.headerTO)
		}
		return nil, 0, errors.New("连不上")
	}
	if resp.StatusCode != 206 || !strings.HasPrefix(resp.Header.Get("Content-Range"), fmt.Sprintf("bytes %d-", a)) {
		resp.Body.Close()
		cancel()
		return nil, resp.StatusCode, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return &stream{resp.Body, host, cancel}, 206, nil
}

// open 从 a 开始取流,直到成功、确认封禁、客户端离开或到 deadline。
func (g *Gateway) open(ctx context.Context, cands []entry, a, b int64, deadline time.Time) (*stream, error) {
	var last error
	for n := 0; ; n++ {
		blocked := 0
	cand:
		for _, c := range cands {
			raw, fresh, err := g.downloadURL(ctx, c.link)
			if err != nil {
				last = err
				if errors.Is(err, errBlocked) {
					blocked++
				}
				continue
			}
			u, err := url.Parse(raw)
			if err != nil {
				last = err
				continue
			}
			for _, h := range g.hosts(u.Host) {
				if ctx.Err() != nil {
					return nil, ctx.Err()
				}
				s, code, err := g.try(ctx, u, h, a, b)
				if err == nil {
					return s, nil
				}
				last = fmt.Errorf("%s: %w", short(h), err)
				switch code {
				case 401, 403, 404, 410:
					g.dropURL(c.link, raw)
					if !fresh {
						continue cand // 地址过期:下一轮换新地址再试
					}
				case 429:
					continue cand
				default:
					g.markBad(h, err)
				}
			}
		}
		if blocked == len(cands) {
			return nil, errBlocked
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		wait := min(300*time.Millisecond<<min(n, 4), 3*time.Second)
		if time.Now().Add(wait).After(deadline) {
			return nil, last
		}
		g.retries.Add(1)
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(wait):
		}
	}
}

var rangeRe = regexp.MustCompile(`^bytes=(\d*)-(\d*)$`)

// parseRange 返回闭区间;ok=false 表示区间越界(416)。没有或看不懂 Range 时给整个文件。
func parseRange(h string, size int64) (a, b int64, partial, ok bool) {
	m := rangeRe.FindStringSubmatch(h)
	if m == nil || (m[1] == "" && m[2] == "") {
		return 0, size - 1, false, true
	}
	if m[1] == "" {
		n, err := strconv.ParseInt(m[2], 10, 64)
		if err != nil || n == 0 {
			return 0, 0, true, false
		}
		return max(size-n, 0), size - 1, true, true
	}
	a, err := strconv.ParseInt(m[1], 10, 64)
	if err != nil || a >= size {
		return 0, 0, true, false
	}
	b = size - 1
	if m[2] != "" {
		if e, err := strconv.ParseInt(m[2], 10, 64); err == nil && e < b {
			b = e
		}
	}
	return a, b, true, b >= a
}

func (g *Gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/streamgw/health" {
		g.idxMu.RLock()
		n := len(g.idx)
		g.idxMu.RUnlock()
		g.mu.Lock()
		var alt []string
		for _, h := range g.altHosts {
			alt = append(alt, short(h))
		}
		g.mu.Unlock()
		json.NewEncoder(w).Encode(map[string]any{"files": n, "retries": g.retries.Load(), "resumes": g.resumes.Load(), "giveups": g.giveups.Load(), "hosts": alt})
		return
	}
	if r.Method != http.MethodGet || !strings.HasPrefix(r.URL.Path, "/dav/") || strings.HasSuffix(r.URL.Path, "/") {
		g.zurg.ServeHTTP(w, r)
		return
	}
	name := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
	cands := g.lookup(name)
	for _, c := range cands {
		if c.size != cands[0].size { // 同名不同大小:以 zurg 目录里报的大小为准
			cands = g.pickBySize(r, cands)
			break
		}
	}
	if len(cands) == 0 {
		g.zurg.ServeHTTP(w, r)
		return
	}
	g.serveFile(w, r, name, cands)
}

func (g *Gateway) pickBySize(r *http.Request, cands []entry) []entry {
	rec := &sizeProbe{h: http.Header{}}
	q := r.Clone(r.Context())
	q.Method = http.MethodHead
	q.Header.Del("Range")
	g.zurg.ServeHTTP(rec, q)
	n, _ := strconv.ParseInt(rec.h.Get("Content-Length"), 10, 64)
	var out []entry
	for _, c := range cands {
		if c.size == n {
			out = append(out, c)
		}
	}
	return out
}

type sizeProbe struct{ h http.Header }

func (s *sizeProbe) Header() http.Header         { return s.h }
func (s *sizeProbe) Write(b []byte) (int, error) { return len(b), nil }
func (s *sizeProbe) WriteHeader(int)             {}

// 一次请求最多因为慢换几次服务器;换了还慢多半是家里的网慢,再换只会添乱。
const maxSlowSwaps = 2

func (g *Gateway) serveFile(w http.ResponseWriter, r *http.Request, name string, cands []entry) {
	size := cands[0].size
	a, b, partial, ok := parseRange(r.Header.Get("Range"), size)
	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", size))
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return
	}
	ctx, pos, sent, slow := r.Context(), a, false, 0
	buf := make([]byte, 256<<10)
	deadline := time.Now().Add(g.budget)
	g.mu.Lock()
	if g.tired[cands[0].link].After(time.Now()) {
		deadline = time.Now()
	}
	g.mu.Unlock()
	for pos <= b {
		s, err := g.open(ctx, cands, pos, b, deadline)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			g.giveups.Add(1)
			g.mu.Lock()
			first := !g.tired[cands[0].link].After(time.Now())
			if first {
				g.tired[cands[0].link] = time.Now().Add(g.tiredFor)
			}
			g.mu.Unlock()
			if first {
				log.Printf("放弃 %s @%d: %v", name, pos, err)
			}
			if sent {
				panic(http.ErrAbortHandler) // 已经发了一半:断开连接,让 rclone 知道没读完
			}
			code := http.StatusServiceUnavailable
			if errors.Is(err, errBlocked) {
				code = http.StatusUnavailableForLegalReasons
			}
			http.Error(w, err.Error(), code)
			return
		}
		if !sent {
			h := w.Header()
			h.Set("Content-Type", "application/octet-stream")
			h.Set("Accept-Ranges", "bytes")
			h.Set("Content-Length", strconv.FormatInt(b-a+1, 10))
			if partial {
				h.Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", a, b, size))
				w.WriteHeader(http.StatusPartialContent)
			}
			sent = true
		}
		n, upErr, downErr := g.pump(w, s, buf, b-pos+1, slow < maxSlowSwaps)
		s.Close()
		pos += n
		if downErr != nil || ctx.Err() != nil {
			return // 客户端走了(拖进度条、停止播放)
		}
		if pos <= b {
			if n > 0 {
				deadline = time.Now().Add(g.budget)
			}
			g.resumes.Add(1)
			if errors.Is(upErr, errSlow) {
				slow++
			}
			g.markBad(s.host, upErr)
			if time.Now().After(deadline) { // 连得上却一直不给数据
				g.giveups.Add(1)
				log.Printf("放弃 %s @%d: %v", name, pos, upErr)
				panic(http.ErrAbortHandler)
			}
			log.Printf("续取 %s @%d(%s: %v)", name, pos, short(s.host), upErr)
		}
	}
}

// pump 搬数据;区分"上游断了"和"客户端走了"。只有等上游的时间计入停滞和测速。
func (g *Gateway) pump(w io.Writer, s *stream, buf []byte, want int64, checkRate bool) (n int64, upErr, downErr error) {
	var waited time.Duration
	var winBytes int64
	for n < want {
		t := time.AfterFunc(g.stallTO, s.cancel)
		t0 := time.Now()
		k, err := s.body.Read(buf[:min(int64(len(buf)), want-n)])
		waited += time.Since(t0)
		stalled := !t.Stop()
		if k > 0 {
			if _, werr := w.Write(buf[:k]); werr != nil {
				return n, nil, werr
			}
			n += int64(k)
			winBytes += int64(k)
		}
		if n >= want {
			return n, nil, nil
		}
		if stalled {
			return n, errStalled, nil
		}
		if err != nil {
			return n, fmt.Errorf("传输中断: %w", err), nil
		}
		if waited >= g.rateWin {
			if checkRate && float64(winBytes)/waited.Seconds() < g.minRate {
				return n, errSlow, nil
			}
			waited, winBytes = 0, 0
		}
	}
	return n, nil, nil
}

func short(h string) string { s, _, _ := strings.Cut(h, "."); return s }

func newGateway(zurg *url.URL, dataDir, token string, tr http.RoundTripper) *Gateway {
	return &Gateway{
		zurg: httputil.NewSingleHostReverseProxy(zurg), client: &http.Client{Transport: tr},
		api: "https://api.real-debrid.com/rest/1.0", token: token, dataDir: dataDir,
		altHosts: []string{"lax5-4.download.real-debrid.com", "sea1-4.download.real-debrid.com", "den1-4.download.real-debrid.com"},
		budget:   25 * time.Second, headerTO: 4 * time.Second, stallTO: 6 * time.Second, badFor: 10 * time.Minute, tiredFor: time.Minute,
		minRate: 5e6, rateWin: 8 * time.Second,
		urls: map[string]string{}, bad: map[string]time.Time{}, locks: map[string]*sync.Mutex{},
		tired: map[string]time.Time{}, seen: map[string]bool{},
	}
}

var tokenRe = regexp.MustCompile(`(?m)^token:\s*["']?([A-Za-z0-9]+)`)

func main() {
	log.SetFlags(0) // 时间由 pd_zurg 的日志器加
	env := func(k, d string) string {
		if v := os.Getenv(k); v != "" {
			return v
		}
		return d
	}
	dir := env("STREAMGW_ZURG_DIR", "/zurg/RD")
	cfg, err := os.ReadFile(filepath.Join(dir, "config.yml"))
	if err != nil {
		log.Fatalf("读不到 zurg 配置: %v", err)
	}
	m := tokenRe.FindSubmatch(cfg)
	if m == nil {
		log.Fatalf("%s/config.yml 里没有 token", dir)
	}
	zurg, err := url.Parse(env("STREAMGW_ZURG", "http://127.0.0.1:8800"))
	if err != nil {
		log.Fatalf("STREAMGW_ZURG 不对: %v", err)
	}
	tr := &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 4 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		TLSHandshakeTimeout: 4 * time.Second, IdleConnTimeout: 60 * time.Second, MaxIdleConnsPerHost: 4,
		TLSNextProto: map[string]func(string, *tls.Conn) http.RoundTripper{}, // 大文件单流走 HTTP/1.1
	}
	if p := os.Getenv("STREAMGW_PROXY"); p != "" { // 只给故障注入测试用
		pu, err := url.Parse(p)
		if err != nil {
			log.Fatalf("STREAMGW_PROXY 不对: %v", err)
		}
		tr.Proxy = http.ProxyURL(pu)
	}
	g := newGateway(zurg, filepath.Join(dir, "data"), string(m[1]), tr)
	g.hostList = env("STREAMGW_HOST_LIST", "https://nzimhzbfnannoxumremm.supabase.co/storage/v1/object/public/public-files/servers.txt")
	if d, err := time.ParseDuration(os.Getenv("STREAMGW_BUDGET")); err == nil {
		g.budget = d
	}
	if err := g.loadIndex(); err != nil {
		log.Printf("先起来再说,稍后重读: %v", err)
	}
	addr := env("STREAMGW_LISTEN", "127.0.0.1:8801")
	log.Printf("streamgw 监听 %s,目录来自 %s,文件 %d 个", addr, zurg.Host, len(g.idx))
	log.Fatal((&http.Server{Addr: addr, Handler: g, ReadHeaderTimeout: 10 * time.Second}).ListenAndServe())
}
