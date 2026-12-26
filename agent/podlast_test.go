package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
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

// podsWithCauses - поды и разбор их падений, как в отчете
func podsWithCauses(kc *kubeConf) []kubePod {
	var later kubeLater
	pods, _ := kubePods(kubeClient(kc), kc, &later)
	later.run(kc, time.Now().Add(kubeBudget))
	return pods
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
	pods := podsWithCauses(kc)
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
		return podsWithCauses(kc)[0].Last.Log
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
	kubeLastSeen = map[string]kubeLastMem{}
	kubeLastMu.Unlock()
	code.Store(404)
	last()
	last()
	if n := asked.Load(); n != 4 {
		t.Errorf("404 - ответ, а спросили %d раз", n-3)
	}
}

// kubeStand - кластер из заготовленных ответов; collectKube читает его kube.json. Путь без ответа - пустой
// список, hang - запрос висит, пока не оборвут
func kubeStand(t *testing.T, answer func(r *http.Request) (body string, code int, hang bool)) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, code, hang := answer(r)
		if hang {
			<-r.Context().Done()
			return
		}
		if body == "" {
			body = `{"items":[]}`
			if r.URL.Path == "/version" {
				body = `{"gitVersion":"v1.35.0"}`
			}
		}
		if code != 0 {
			w.WriteHeader(code)
		}
		fmt.Fprint(w, body)
	}))
	t.Cleanup(srv.Close)
	d := t.TempDir()
	proc := filepath.Join(d, "proc", "9")
	os.MkdirAll(proc, 0o755)
	os.WriteFile(filepath.Join(proc, "comm"), []byte("k3s\n"), 0o644)
	os.WriteFile(filepath.Join(d, "kube.json"), []byte(`{"server":"`+srv.URL+`","token":"t"}`), 0o600)
	oldConf, oldProc := kubeConfigPath, procRoot
	kubeConfigPath, procRoot = filepath.Join(d, "kube.json"), filepath.Join(d, "proc")
	t.Cleanup(func() { kubeConfigPath, procRoot = oldConf, oldProc })
	// память процесса о прошлых ответах кластера: тест не зависит от прежних (и от -count)
	kubeLastSeen = map[string]kubeLastMem{}
	kubeNodeMute.Lock()
	kubeNodeMute.until = map[string]time.Time{}
	kubeNodeMute.Unlock()
}

// Нода кластера умерла: логи ее подов висят. Спрашиваем ее один раз, разделы отчета от этого не
// страдают, логи живых нод приходят, а в следующем отчете к мертвой не ходим.
func TestKubeDeadNode(t *testing.T) {
	fin := time.Now().Add(-time.Minute).UTC().Format(time.RFC3339)
	pod := func(name, node string) string {
		return fmt.Sprintf(`{"metadata":{"name":%q,"namespace":"demo","uid":"dead-%s"},"spec":{"nodeName":%q,"containers":[{"name":"app","image":"x"}]},"status":{"phase":"Running","containerStatuses":[{"name":"app","restartCount":3,"lastState":{"terminated":{"reason":"Error","exitCode":1,"finishedAt":%q}}}]}}`, name, name, node, fin)
	}
	var dead atomic.Int32
	kubeStand(t, func(r *http.Request) (string, int, bool) {
		switch p := r.URL.Path; {
		case p == "/api/v1/pods":
			return `{"items":[` + strings.Join([]string{pod("a", "n1"), pod("b", "n1"), pod("c", "n1"), pod("d", "n1"), pod("e", "n2")}, ",") + `]}`, 0, false
		case strings.HasSuffix(p, "/pods/e/log"):
			return "FATAL disk is full\n", 0, false
		case strings.HasSuffix(p, "/log"):
			dead.Add(1)
			return "", 0, true
		case p == "/apis/batch/v1/cronjobs":
			return fmt.Sprintf(`{"items":[{"metadata":{"name":"dump","namespace":"demo"},"spec":{"schedule":"0 1 * * *"},"status":{"lastScheduleTime":%q}}]}`, fin), 0, false
		case p == "/apis/batch/v1/jobs":
			return `{"items":[{"metadata":{"name":"dump-m","namespace":"demo","creationTimestamp":"2099-01-01T00:00:00Z","ownerReferences":[{"kind":"CronJob","name":"dump"}]},"status":{"conditions":[{"type":"Failed","status":"True","reason":"BackoffLimitExceeded"}]}}]}`, 0, false
		case p == "/api/v1/namespaces/demo/pods":
			return `{"items":[{"metadata":{"name":"dump-m-x"},"spec":{"nodeName":"n1"},"status":{"containerStatuses":[{"name":"c","state":{"terminated":{"exitCode":3,"reason":"Error"}}}]}}]}`, 0, false
		case p == "/api/v1/services":
			return `{"items":[{"metadata":{"name":"web","namespace":"demo"},"spec":{"type":"NodePort","ports":[{"port":80,"nodePort":30080}]}}]}`, 0, false
		case p == "/api/v1/persistentvolumes":
			return `{"items":[{"metadata":{"name":"pv1"},"spec":{"hostPath":{"path":"/srv/pv1"}}}]}`, 0, false
		}
		return "", 0, false
	})
	for i, limit := range []time.Duration{12 * time.Second, 2 * time.Second} {
		st := time.Now()
		ki := collectKube()
		if took := time.Since(st); took > limit {
			t.Errorf("отчет %d: %s при мертвой ноде", i, took)
		}
		if !ki.PodsComplete || !ki.JobsComplete || !ki.CronJobsComplete || len(ki.NodePorts) != 1 || len(ki.Volumes) != 1 {
			t.Fatalf("отчет %d: разделы потеряны: %+v", i, ki)
		}
		if l := ki.Pods[4].Last; l == nil || l.Log != "FATAL disk is full" {
			t.Errorf("отчет %d: лог живой ноды: %+v", i, l)
		}
		// под и код выхода задания не зависят от лога
		if l := ki.CronJobs[0].Last; l == nil || l.Pod != "dump-m-x" || l.X == nil || *l.X != 3 || l.Log != "" {
			t.Errorf("отчет %d: прогон задания: %+v", i, l)
		}
		if n := dead.Load(); n != 1 {
			t.Errorf("отчет %d: к мертвой ноде обратились %d раз", i, n)
		}
	}
}

// Разбор падений не растягивает сбор: у него свой срок, а не разобранное остается следующему отчету
func TestKubeLaterBudget(t *testing.T) {
	var l kubeLater
	ran := 0
	for i := 0; i < 3; i++ {
		l.jobs = append(l.jobs, func(cl *http.Client) { ran++; time.Sleep(30 * time.Millisecond) })
	}
	l.run(&kubeConf{}, time.Now().Add(-time.Second))
	if ran != 0 {
		t.Errorf("срок сбора вышел, а разобрано %d", ran)
	}
	l.run(&kubeConf{}, time.Now().Add(20*time.Millisecond))
	if ran != 1 {
		t.Errorf("разобрано %d", ran)
	}
	if collectBudget < kubeBudget || kubeBudget < kubeLogBudget || kubeLogBudget < 2*kubeLogWait {
		t.Error("сроки не вложены друг в друга")
	}
}

// Кластер не ответил на сервисы, тома и маршруты: признаки говорят об этом, а в отчете прежнее
func TestKubeSectionsUnread(t *testing.T) {
	var code atomic.Int32
	kubeStand(t, func(r *http.Request) (string, int, bool) {
		c := int(code.Load())
		switch r.URL.Path {
		case "/api/v1/services":
			return `{"items":[{"metadata":{"name":"web","namespace":"demo"},"spec":{"type":"NodePort","ports":[{"port":80,"nodePort":30080}]}}]}`, c, false
		case "/api/v1/persistentvolumes":
			return `{"items":[{"metadata":{"name":"pv1"},"spec":{"hostPath":{"path":"/srv/pv1"}}}]}`, c, false
		case "/apis/networking.k8s.io/v1/ingresses":
			return `{"items":[{"metadata":{"namespace":"demo"},"spec":{"rules":[{"host":"shop.example.test","http":{"paths":[{"backend":{"service":{"name":"web"}}}]}}]}}]}`, c, false
		case "/apis/gateway.networking.k8s.io/v1/httproutes", "/apis/gateway.networking.k8s.io/v1beta1/httproutes":
			return "", 404, false
		}
		return "", 0, false
	})
	keepKubeSections(nil, time.Now())
	t.Cleanup(func() { keepKubeSections(nil, time.Now()) })
	now := time.Now()
	for i, c := range []struct {
		code     int32
		at       time.Duration
		complete bool
		n        int
	}{{0, 0, true, 1}, {503, time.Minute, false, 1}, {503, staleKeep + time.Minute, false, 0}, {0, staleKeep + 2*time.Minute, true, 1},
		{403, staleKeep + 3*time.Minute, false, -1}, {0, staleKeep + 4*time.Minute, true, 1}} {
		code.Store(c.code)
		ki := collectKube()
		keepKubeSections(ki, now.Add(c.at))
		if ki.NodePortsComplete != c.complete || ki.VolumesComplete != c.complete || ki.RoutesComplete != c.complete {
			t.Errorf("шаг %d: признаки %v %v %v", i, ki.NodePortsComplete, ki.VolumesComplete, ki.RoutesComplete)
		}
		if c.n >= 0 && (len(ki.NodePorts) != c.n || len(ki.Volumes) != c.n || len(ki.ingressHosts) != c.n || len(ki.RouteHosts) != c.n) {
			t.Errorf("шаг %d: порты %v тома %v домены %v %v", i, ki.NodePorts, ki.Volumes, ki.ingressHosts, ki.RouteHosts)
		}
	}
	b, _ := json.Marshal(&kubeInfo{})
	for _, k := range []string{"nodeports_complete", "volumes_complete", "routes_complete"} {
		if !strings.Contains(string(b), `"`+k+`":false`) {
			t.Errorf("%s не уходит: %s", k, b)
		}
	}
}

// Старые права kube-setup: на HTTPRoute 403. Это ответ, иначе удаленный сайт кластера панель держала бы сутки
func TestKubeRoutesForbidden(t *testing.T) {
	for _, c := range []struct {
		code int
		want bool
	}{{403, true}, {404, true}, {503, false}} {
		kubeStand(t, func(r *http.Request) (string, int, bool) {
			if strings.HasSuffix(r.URL.Path, "/httproutes") {
				return "", c.code, false
			}
			return "", 0, false
		})
		if ki := collectKube(); ki.RoutesComplete != c.want {
			t.Errorf("HTTPRoute %d: routes_complete %v", c.code, ki.RoutesComplete)
		}
	}
	keepKubeSections(nil, time.Now())
}

// Пароль значением флага и адрес, обрезанный до "@": в причине падения их быть не должно
func TestCleanLogLineSecrets(t *testing.T) {
	for in, want := range map[string]string{
		"run: app --password s3cretpw --verbose":            "run: app --password *** --verbose",
		`exec: tool --db-password "s3cret pw" --port 5432`:  `exec: tool --db-password *** --port 5432`,
		"usage -password s3cretpw":                          "usage -password ***",
		"dial postgres://app:s3cr...":                       "dial postgres://app:***",
		"dial postgres://app:s3cr…":                         "dial postgres://app:***",
		"cannot connect to postgres://app:s3cretpw":         "cannot connect to postgres://app:***",
		"redis://:s3cretpw refused":                         "redis://:*** refused",
		"cut amqp://app:1234...":                            "cut amqp://app:***",
		"cut amqp://app:12345678":                           "cut amqp://app:***",
		"Get http://api.example.test:8080/healthz: refused": "Get http://api.example.test:8080/healthz: refused",
		"dial tcp://db:5432: refused":                       "dial tcp://db:5432: refused",
		"see http://[::1]:8080/x and http://h:80.":          "see http://[::1]:8080/x and http://h:80.",
		"listening on http://:8080":                         "listening on http://:8080",
		"curl http://$HOST:$PORT/x":                         "curl http://$HOST:$PORT/x",
		"unknown flag --password":                           "unknown flag --password",
		// список аргументов
		"exec [--password s3cretpw]":                   "exec [--password ***]",
		"exec (--token s3cretpw) failed":               "exec (--token ***) failed",
		`exec: "--password s3cretpw": not found`:       `exec: "--password ***": not found`,
		`args ['--password', 's3cret pw', '-v']`:       `args ['--password', '***', '-v']`,
		`args ["app","--db-password","s3cretpw","-v"]`: `args ["app","--db-password","***","-v"]`,
		`{"args":"[\"--password\", \"s3cretpw\"]"}`:    `{"args":"[\"--password\", \"***\"]"}`,
		`args ["--password","--verbose"]`:              `args ["--password","--verbose"]`,
		// слова ошибки, образы и порты - не пароль
		"pull docker://nginx:latest: not found":     "pull docker://nginx:latest: not found",
		"docker-pullable://nginx:1.27-alpine":       "docker-pullable://nginx:1.27-alpine",
		"oci://base:v2...":                          "oci://base:v2...",
		"flag --token is required":                  "flag --token is required",
		"--password or --password-file must be set": "--password or --password-file must be set",
		"ffmpeg --pass 1 done":                      "ffmpeg --pass 1 done",
		"run --password --verbose":                  "run --password --verbose",
		"mysql --no-password app":                   "mysql --no-password app",
		"dial http://x:8080...":                     "dial http://x:8080...",
		"dial https://x:8080…":                      "dial https://x:8080…",
		"dial postgres://app:port-7x9":              "dial postgres://app:***",
		"listen on http://host:port":                "listen on http://host:port",
		"see http://host:port/path":                 "see http://host:port/path",
		"dial http://app:s3cretpw...":               "dial http://app:***",
		"dial http://app:12345678":                  "dial http://app:***",
		// их не трогаем: у ssh -p порт, у docker --user номера
		"ssh -p 2222 host":                "ssh -p 2222 host",
		"docker run --user 1000:1000 app": "docker run --user 1000:1000 app",
	} {
		if got := cleanLogLine(in); got != want {
			t.Errorf("%q -> %q, нужно %q", in, got, want)
		}
		if got := cleanLogLine(cleanLogLine(in)); got != want {
			t.Errorf("повтор %q -> %q", in, got)
		}
	}
}

// Отчет и повторная проверка читают кластер одновременно: найденное по старым завершениям остается
func TestKubeLastTwoReaders(t *testing.T) {
	old := time.Now().Add(-2 * time.Hour).Unix()
	kubeLastSeen = map[string]kubeLastMem{}
	t.Cleanup(func() { kubeLastSeen = map[string]kubeLastMem{} })
	for i := 0; i < 10; i++ {
		kubeLastSeen[fmt.Sprintf("u%d/c/%d", i, old)] = kubeLastMem{kubeLast: kubeLast{Log: "строка"}}
	}
	n := 0
	one := func(l *kubeLater, i int) string {
		kp := kubePod{uid: fmt.Sprintf("u%d", i), Last: &kubeLast{C: "c", T: old}}
		kubeLastExtra(&kubeConf{}, &kp, time.Now(), &n, l)
		return kp.Last.Log
	}
	var a, b, c kubeLater
	for i := 0; i < 5; i++ {
		one(&a, i)
	}
	for i := 0; i < 10; i++ {
		one(&b, i)
	}
	kubeLastRotate(&b)
	for i := 5; i < 10; i++ {
		one(&a, i)
	}
	kubeLastRotate(&a)
	for i := 0; i < 10; i++ {
		if one(&c, i) == "" {
			t.Errorf("завершение %d забыто", i)
		}
	}
}
