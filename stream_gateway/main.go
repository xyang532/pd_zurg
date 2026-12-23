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
	hedge    time.Duration // 多久没有响应就同时再问一台(前一台不掐,谁先给用谁的)
	headerTO time.Duration // 单台最多等多久
	stallTO  time.Duration // 多久没有新数据就换服务器
	badFor   time.Duration // 出问题的服务器避开多久
	tiredFor time.Duration
	apiWait  time.Duration // RD 接口一直拒绝给下载地址时最多等多久(多半是真没了,不等满 budget)
	apiGap   time.Duration // 同一链接被拒后多久内不重复问;rclone 对读不出的文件会连着重试几十次
	minRate  float64       // 字节/秒;只计等上游的时间,低于它算过慢(1080p 原盘约需 4.4 MB/s)
	rateWin  time.Duration

	mu       sync.Mutex
	urls     map[string]string    // RD 链接 → 当前下载地址
	bad      map[string]time.Time // 服务器 → 避开到何时
	tired    map[string]time.Time // 链接 → 刚用完 budget 仍失败,此前只试一遍不久等(仍然每次都问云端)
	refused  map[string]refusal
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

type refusal struct {
	err error
	at  time.Time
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
	u, ref := g.urls[link], g.refused[link]
	g.mu.Unlock()
	if u != "" {
		return u, false, nil
	}
	if ref.err != nil && time.Since(ref.at) < g.apiGap {
		return "", false, ref.err
	}
	u, err := g.unrestrict(ctx, link)
	g.mu.Lock()
	if err == nil {
		delete(g.refused, link)
	} else if ctx.Err() == nil {
		g.refused[link] = refusal{err, time.Now()}
	}
	g.mu.Unlock()
	return u, err == nil, err
}

func (g *Gateway) unrestrict(ctx context.Context, link string) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "POST", g.api+"/unrestrict/link", strings.NewReader(url.Values{"link": {link}}.Encode()))
	if err != nil {
		return "", err
	}
	req.Header.Set("Authorization", "Bearer "+g.token)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := g.client.Do(req)
	if err != nil {
		return "", errors.New("换链接连不上")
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
		return r.Download, nil
	case resp.StatusCode == 451:
		return "", errBlocked
	}
	return "", fmt.Errorf("换链接 HTTP %d %s", resp.StatusCode, r.Error)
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

// hosts 挑这一轮要问的服务器,最多 4 台:本次请求里还没失败过的优先(所以每轮会换一批),
// 其次是没在避开期的,再其次先分配的那台、后备选(快的在前)。
func (g *Gateway) hosts(own string, failed map[string]int) []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := time.Now()
	all := []string{own}
	for _, h := range g.altHosts {
		if h != own {
			all = append(all, h)
		}
	}
	rank := func(h string) int {
		n := failed[h] * 2
		if g.bad[h].After(now) {
			n++
		}
		return n
	}
	sort.SliceStable(all, func(i, j int) bool { return rank(all[i]) < rank(all[j]) })
	return all[:min(len(all), 4)]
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
				c, cancel := context.WithTimeout(ctx, g.hedge)
				s, _, err := g.try(c, u, h, i<<20, i<<20+65535)
				if err != nil {
					cancel()
					return
				}
				n, _ := io.CopyN(io.Discard, s.body, 65536)
				s.Close()
				cancel()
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
		log.Printf("测了 %d 台服务器只有 %d 台能用,沿用原来的备选,10 分钟后再测", len(names), len(good))
		g.mu.Lock()
		g.nextScan = time.Now().Add(10 * time.Minute)
		g.mu.Unlock()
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

func gone(code int) bool { return code == 401 || code == 403 || code == 404 || code == 410 }

// race 依次向 hosts 要同一段数据:前一台失败就马上问下一台,迟迟没响应就同时再问一台。
// 云端偶尔有某一段谁都取不出来,所以只有别的服务器取到了,才认定先前那几台有问题。
func (g *Gateway) race(ctx context.Context, u *url.URL, hosts []string, a, b int64, fresh bool, failed map[string]int) (*stream, int, error) {
	type result struct {
		i    int
		s    *stream
		code int
		err  error
	}
	var (
		ch      = make(chan result, len(hosts))
		cancels []context.CancelFunc
		since   []time.Time
		errs    = make([]error, len(hosts))
		running int
		last    result
	)
	launch := func() {
		i := len(cancels)
		if i == len(hosts) {
			return
		}
		actx, cancel := context.WithCancel(ctx)
		cancels, since = append(cancels, cancel), append(since, time.Now())
		running++
		go func() {
			s, code, err := g.try(actx, u, hosts[i], a, b)
			ch <- result{i, s, code, err}
		}()
	}
	stop := func(keep int) {
		for i, c := range cancels {
			if i != keep {
				c()
			}
		}
		go func(n int) { // 收掉慢一步才成功的
			for ; n > 0; n-- {
				if r := <-ch; r.s != nil {
					r.s.Close()
				}
			}
		}(running)
	}
	launch()
	tick := time.NewTicker(g.hedge)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			stop(-1)
			return nil, 0, ctx.Err()
		case <-tick.C:
			launch()
		case r := <-ch:
			running--
			if r.err == nil {
				took := time.Since(since[r.i])
				for i := range cancels {
					if i != r.i && errs[i] != nil {
						g.markBad(hosts[i], errs[i])
					} else if w := time.Since(since[i]); i != r.i && w > g.hedge && w > 2*took { // 大家都慢就不怪它
						g.markBad(hosts[i], fmt.Errorf("%v 内没有响应,别的服务器有", g.hedge))
					}
				}
				stop(r.i)
				inner, outer := r.s.cancel, cancels[r.i]
				r.s.cancel = func() { inner(); outer() }
				return r.s, 206, nil
			}
			cancels[r.i]()
			errs[r.i] = r.err
			failed[hosts[r.i]]++
			last = r
			last.err = fmt.Errorf("%s: %w", short(hosts[r.i]), r.err)
			if r.code == 429 || (gone(r.code) && !fresh) {
				stop(-1)
				return nil, r.code, last.err
			}
			if len(cancels) < len(hosts) {
				launch()
				tick.Reset(g.hedge)
			} else if running == 0 {
				return nil, last.code, last.err
			}
		}
	}
}

// open 从 a 开始取流,直到成功、确认封禁、客户端离开或到 deadline。avoid 是刚刚传到一半停掉的服务器,排到最后。
func (g *Gateway) open(ctx context.Context, cands []entry, a, b int64, deadline time.Time, avoid string) (*stream, error) {
	var last error
	began, failed := time.Now(), map[string]int{}
	if avoid != "" {
		failed[avoid] = 1
	}
	for n := 0; ; n++ {
		blocked, refused := 0, 0
		for _, c := range cands {
			raw, fresh, err := g.downloadURL(ctx, c.link)
			if err != nil {
				last = err
				refused++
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
			s, code, err := g.race(ctx, u, g.hosts(u.Host, failed), a, b, fresh, failed)
			if err == nil {
				if avoid != "" && s.host != avoid {
					g.markBad(avoid, errStalled)
				}
				return s, nil
			}
			last = err
			if gone(code) {
				g.dropURL(c.link, raw) // 地址过期:下一轮换新地址再试
			}
		}
		if blocked == len(cands) {
			return nil, errBlocked
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		wait := min(300*time.Millisecond<<min(n, 4), 3*time.Second)
		if time.Now().Add(wait).After(deadline) || (refused == len(cands) && time.Since(began)+wait > g.apiWait) {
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
	ctx, pos, sent, slow, stalled := r.Context(), a, false, 0, ""
	buf := make([]byte, 256<<10)
	deadline := time.Now().Add(g.budget)
	g.mu.Lock()
	if g.tired[cands[0].link].After(time.Now()) {
		deadline = time.Now()
	}
	g.mu.Unlock()
	for pos <= b {
		s, err := g.open(ctx, cands, pos, b, deadline, stalled)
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
			stalled = s.host                // 下一台取得到同一段,才算它有问题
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
		budget:   25 * time.Second, hedge: 4 * time.Second, headerTO: 20 * time.Second, stallTO: 6 * time.Second, badFor: 10 * time.Minute, tiredFor: time.Minute, apiWait: 8 * time.Second, apiGap: 2 * time.Second,
		minRate: 5e6, rateWin: 8 * time.Second,
		urls: map[string]string{}, bad: map[string]time.Time{}, locks: map[string]*sync.Mutex{},
		tired: map[string]time.Time{}, refused: map[string]refusal{}, seen: map[string]bool{},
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
