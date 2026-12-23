package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestProbeKillOf(t *testing.T) {
	fin := time.Date(2026, 10, 20, 12, 45, 11, 0, time.UTC)
	ev := []kubeEvent{
		{Reason: "Unhealthy", Message: "Liveness probe failed: Get \"https://10.0.0.1:9141/livez\": context deadline exceeded", LastTimestamp: "2026-10-20T12:44:30Z"},
		{Reason: "Unhealthy", Message: "Liveness probe failed: Get \"https://10.0.0.1:9141/livez\": net/http: request canceled", LastTimestamp: "2026-10-20T12:44:50Z"},
		{Reason: "Unhealthy", Message: "Readiness probe failed: Get \"http://127.0.0.1:7572/readyz\": timeout", LastTimestamp: "2026-10-20T12:44:55Z"},
		{Reason: "Killing", Message: "Container app failed liveness probe, will be restarted", LastTimestamp: "2026-10-20T12:44:51Z"},
	}
	p, m := probeKillOf(ev, "app", fin)
	if p != "liveness" || m != "Get \"https://10.0.0.1:9141/livez\": net/http: request canceled" {
		t.Fatalf("got %q %q", p, m)
	}
	// убит другой контейнер пода - не наш случай
	if p, _ := probeKillOf(ev, "sidecar", fin); p != "" {
		t.Fatalf("other container: %q", p)
	}
	// приказ был задолго до этого завершения - это прошлый раз
	if p, _ := probeKillOf(ev, "app", fin.Add(time.Hour)); p != "" {
		t.Fatalf("old kill: %q", p)
	}
	// время только в eventTime (новые события)
	ev2 := []kubeEvent{{Reason: "Killing", Message: "Container app failed startup probe, will be restarted", EventTime: "2026-10-20T12:45:00.123456Z"}}
	if p, m := probeKillOf(ev2, "app", fin); p != "startup" || m != "" {
		t.Fatalf("startup: %q %q", p, m)
	}
}

func TestPrevLogLine(t *testing.T) {
	logs := "2026-10-20T12:44:10Z\tINFO\tsynced 35 secrets\n" +
		"I1020 12:44:53.307528 1 leaderelection.go:297] failed to renew lease default/app-lock: context deadline exceeded\n" +
		"2026-10-20T12:44:54Z\tERROR\tsetup\tproblem running manager\t{\"error\": \"leader election lost\"}\n" +
		"main.main\n" +
		"\t/workspace/cmd/main.go:376\n" +
		"runtime.main\n" +
		"\t/usr/local/go/src/runtime/proc.go:285\n"
	if got := prevLogLine(logs); got != "2026-10-20T12:44:54Z ERROR setup problem running manager {\"error\": \"leader election lost\"}" {
		t.Fatalf("got %q", got)
	}
	// ничего похожего на ошибку - последняя строка
	if got := prevLogLine("starting\nlistening on :8080\n\n"); got != "listening on :8080" {
		t.Fatalf("got %q", got)
	}
	// стек Go после panic: путь к panic.go - не причина
	panicLog := "panic: runtime error: invalid memory address\n\ngoroutine 1 [running]:\nmain.run()\n\t/src/runtime/panic.go:12 +0x1d\n"
	if got := prevLogLine(panicLog); got != "panic: runtime error: invalid memory address" {
		t.Fatalf("got %q", got)
	}
	if prevLogLine("") != "" {
		t.Fatal("empty")
	}
}

// Сообщение завершения, строка лога и ответ пробы идут в отчет и в алерт: без паролей
func TestPodLastSecrets(t *testing.T) {
	const pw = "S3cretPassw0rd"
	fin := time.Now().Add(-time.Minute).UTC().Format(time.RFC3339)
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/api/v1/pods":
			fmt.Fprintf(w, `{"items":[{"metadata":{"name":"app","namespace":"demo","uid":"sec-1"},"spec":{"containers":[{"name":"app","image":"x"}]},"status":{"phase":"Running","containerStatuses":[{"name":"app","ready":false,"restartCount":3,"state":{"waiting":{"reason":"CrashLoopBackOff"}},"lastState":{"terminated":{"reason":"Error","exitCode":1,"finishedAt":%q,"message":"cannot connect to postgres://app:%s@db/app"}}}]}}]}`, fin, pw)
		case strings.HasSuffix(r.URL.Path, "/log"):
			// пароль попадает на границу обрезки: без маски до нее его начало ушло бы в отчет
			fmt.Fprintf(w, "start\nFATAL error: %s postgres://app:%s%s@db/app\n", strings.Repeat("x ", 80), pw, strings.Repeat("z", 60))
		default:
			fmt.Fprintf(w, `{"items":[{"reason":"Killing","message":"Container app failed liveness probe, will be restarted","lastTimestamp":%q},{"reason":"Unhealthy","message":"Liveness probe failed: Get http://u:%s@192.0.2.1/","lastTimestamp":%q}]}`, fin, pw, fin)
		}
	}))
	defer api.Close()
	kc := &kubeConf{Server: api.URL, Token: "t"}
	pods, _ := kubePods(kubeClient(kc), kc)
	if len(pods) != 1 || pods[0].Last == nil {
		t.Fatalf("%+v", pods)
	}
	l := pods[0].Last
	for n, v := range map[string]string{"log": l.Log, "msg": l.Msg, "pmsg": l.PMsg} {
		if !strings.Contains(v, "***") && n != "log" || v == "" || strings.Contains(v, pw[:4]) {
			t.Errorf("%s: %q", n, v)
		}
	}
}

// kube-api не ответил на события или лог: пустое не запоминается, причина приходит в следующем отчете.
// 404 (прошлого запуска нет) - ответ, второй раз не спрашиваем.
func TestPodLastRetriesAfterAPIError(t *testing.T) {
	fin := time.Now().Add(-time.Minute).UTC().Format(time.RFC3339)
	var code, asked atomic.Int32
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/api/v1/pods":
			fmt.Fprintf(w, `{"items":[{"metadata":{"name":"app","namespace":"demo","uid":"retry-1"},"spec":{"containers":[{"name":"app","image":"x"}]},"status":{"phase":"Running","containerStatuses":[{"name":"app","restartCount":3,"lastState":{"terminated":{"reason":"Error","exitCode":1,"finishedAt":%q}}}]}}]}`, fin)
		case strings.HasSuffix(r.URL.Path, "/log"):
			asked.Add(1)
			if c := code.Load(); c != 200 {
				w.WriteHeader(int(c))
				return
			}
			fmt.Fprintln(w, "FATAL no space left on device")
		default:
			fmt.Fprint(w, `{"items":[]}`)
		}
	}))
	defer api.Close()
	kc := &kubeConf{Server: api.URL, Token: "t"}
	last := func() string {
		pods, _ := kubePods(kubeClient(kc), kc)
		return pods[0].Last.Log
	}
	for i, c := range []struct {
		code  int32
		want  string
		asked int32
	}{{503, "", 1}, {429, "", 2}, {200, "FATAL no space left on device", 3}, {503, "FATAL no space left on device", 3}} {
		code.Store(c.code)
		if got := last(); got != c.want || asked.Load() != c.asked {
			t.Errorf("отчет %d (%d): %q, запросов %d", i, c.code, got, asked.Load())
		}
	}
	kubeLastMu.Lock()
	kubeLastSeen = map[string]kubeLast{}
	kubeLastMu.Unlock()
	code.Store(404)
	last()
	last()
	if n := asked.Load(); n != 4 {
		t.Errorf("404 - ответ, а спросили %d раз", n-3)
	}
}
