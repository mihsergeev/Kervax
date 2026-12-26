package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// Внук держит наш stdout: таймаут команды остается таймаутом, а вывод команды, которая закончила
// успешно, не теряется вместе с ErrWaitDelay
func TestChildWithGrandchild(t *testing.T) {
	st := time.Now()
	if out, hung := cmdRun(time.Second, "sh", "-c", "echo начал; sleep 20 & sleep 20"); !hung || out != "начал" {
		t.Errorf("убитая по таймауту: %q %v", out, hung)
	}
	if d := time.Since(st); d > 5*time.Second {
		t.Errorf("таймаут 1 с, вернулась через %s", d)
	}
	st = time.Now()
	if out, hung := cmdRun(10*time.Second, "sh", "-c", "sleep 20 & echo active"); hung || out != "active" {
		t.Errorf("закончила успешно: %q %v", out, hung)
	}
	if d := time.Since(st); d > 5*time.Second {
		t.Errorf("команда закончила сразу, вернулась через %s", d)
	}
	// те, кто смотрит на ошибку (docker, apt, rpm): вывод есть, ошибки нет
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if out, err := childOut(exec.CommandContext(ctx, "sh", "-c", "sleep 20 & echo 27.5.1")); err != nil || strings.TrimSpace(string(out)) != "27.5.1" {
		t.Errorf("childOut: %q %v", out, err)
	}
	if out, err := childOut(exec.CommandContext(ctx, "sh", "-c", "echo x; exit 3")); err == nil {
		t.Errorf("ненулевой код - ошибка: %q", out)
	}
	if out := dockerExec("/bin/sh", "-c", "sleep 20 & echo 27.5.1"); out != "27.5.1" {
		t.Errorf("dockerExec: %q", out)
	}
}

// Чтение /proc/<pid>/cmdline, которое не возвращается (mmap_lock процесса занят): ждем один раз, рядом
// второго не запускаем, а сотни таких процессов не превращаются в сотни зависших потоков
func TestReadCmdlineHung(t *testing.T) {
	hold, started := make(chan struct{}), atomic.Int32{}
	old := readCmdlineFile
	readCmdlineFile = func(p string) ([]byte, error) {
		if strings.HasPrefix(p, "/hung/") {
			started.Add(1)
			<-hold
			return []byte("ожил"), nil
		}
		return old(p)
	}
	t.Cleanup(func() { readCmdlineFile = old })
	live := filepath.Join(t.TempDir(), "cmdline")
	if err := os.WriteFile(live, []byte("java\x00-jar"), 0o644); err != nil {
		t.Fatal(err)
	}

	// отчет и повторная проверка читают один процесс сразу: чтение одно, ответ у обоих
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if b, err := readCmdline(live); err != nil || string(b) != "java\x00-jar" {
				t.Errorf("живой: %q %v", b, err)
			}
		}()
	}
	wg.Wait()

	for i := 0; i < cmdlineMax+200; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			if _, err := readCmdline(fmt.Sprint("/hung/", i)); !errors.Is(err, os.ErrDeadlineExceeded) {
				t.Errorf("зависшее чтение %d: %v", i, err)
			}
		}(i)
	}
	wg.Wait()
	if n := started.Load(); n != cmdlineMax {
		t.Errorf("зависших чтений %d, предел %d", n, cmdlineMax)
	}
	st := time.Now()
	for i := 0; i < cmdlineMax+200; i++ {
		readCmdline(fmt.Sprint("/hung/", i))
	}
	if d := time.Since(st); d > cmdlineWait || started.Load() != cmdlineMax {
		t.Errorf("повторно ждали зависших: %s, чтений %d", d, started.Load())
	}
	close(hold)
	for i := 0; i < 100; i++ {
		if b, err := readCmdline("/hung/0"); err == nil && string(b) == "ожил" {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Error("процесс ожил, а чтение все еще отказывает")
}

func TestLLMScanHungCmdline(t *testing.T) {
	proc := t.TempDir()
	if err := os.MkdirAll(filepath.Join(proc, "77"), 0o755); err != nil {
		t.Fatal(err)
	}
	args := strings.Join([]string{"python3", "-m", "vllm.entrypoints.openai.api_server", "--port", "8000"}, "\x00")
	var hung atomic.Bool
	old := readCmdlineFile
	readCmdlineFile = func(string) ([]byte, error) {
		if hung.Load() {
			return nil, os.ErrDeadlineExceeded
		}
		return []byte(args), nil
	}
	t.Cleanup(func() { readCmdlineFile = old })
	for _, h := range []bool{false, true, true} {
		hung.Store(h)
		if ps := llmScan(proc); len(ps) != 1 || ps[0].port != 8000 || ps[0].pid != 77 {
			t.Errorf("зависло %v: %+v", h, ps)
		}
	}
	os.RemoveAll(filepath.Join(proc, "77"))
	if ps := llmScan(proc); len(ps) != 0 {
		t.Errorf("процесса нет: %+v", ps)
	}
}

func TestPartDeadline(t *testing.T) {
	var p part[string]
	var runs atomic.Int32
	hold := make(chan struct{})
	soon := func() time.Time { return time.Now().Add(50 * time.Millisecond) }
	if v, st := p.start(func() string { return "первый" })(time.Now().Add(5 * time.Second)); st != partFresh || v != "первый" {
		t.Fatalf("%q %v", v, st)
	}
	hung := func() string { runs.Add(1); <-hold; return "второй" }
	for i := 0; i < 5; i++ { // завис: прежний ответ, и новых горутин не копим
		if v, st := p.start(hung)(soon()); st != partKept || v != "первый" {
			t.Errorf("завис: %q %v", v, st)
		}
	}
	if n := runs.Load(); n != 1 {
		t.Errorf("запущено %d сборов вместо одного", n)
	}
	wait := p.start(hung)
	close(hold)
	if v, st := wait(time.Now().Add(5 * time.Second)); st != partFresh || v != "второй" {
		t.Errorf("дождались: %q %v", v, st)
	}
	// срок вышел, пока ждали другой источник, а этот уже готов
	wait = p.start(func() string { return "третий" })
	time.Sleep(100 * time.Millisecond)
	if v, st := wait(time.Now().Add(-time.Second)); st != partFresh || v != "третий" {
		t.Errorf("готов к вышедшему сроку: %q %v", v, st)
	}
}

func TestKeptExpires(t *testing.T) {
	var k kept[int]
	now := time.Now()
	for i, c := range []struct {
		v     int
		whole bool
		at    time.Duration
		want  int
		stale bool
	}{
		{0, false, 0, 0, false}, // помнить нечего
		{7, true, 0, 7, false},
		{0, false, staleKeep - time.Second, 7, true},
		{0, false, staleKeep + time.Second, 0, false}, // не вечно
		{3, true, staleKeep, 3, false},
	} {
		if v, stale := k.pick(c.v, c.whole, now.Add(c.at)); v != c.want || stale != c.stale {
			t.Errorf("шаг %d: %d %v", i, v, stale)
		}
	}
	got := keepServices([]serviceInfo{{Kind: "rabbitmq", Source: "под a/b", Total: 5}},
		[]serviceInfo{{Kind: "rabbitmq", Source: "под a/b", Total: 1}, {Kind: "rabbitmq", Source: "контейнер mq", Total: 9}})
	if len(got) != 2 || got[0].Total != 5 || got[1].Total != 9 {
		t.Errorf("%+v", got)
	}
}

// Срок обрывает и начатый запрос, и чтение тела, а не только не дает начать следующий
func TestUntilTransport(t *testing.T) {
	hold := make(chan struct{})
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/ok":
			w.Write([]byte("{}"))
			return
		case "/body":
			w.Write([]byte(`{"a":`))
			w.(http.Flusher).Flush()
		}
		<-hold
	}))
	defer s.Close()
	defer close(hold)
	for _, path := range []string{"/hang", "/body"} {
		cl := &http.Client{Timeout: 30 * time.Second}
		cl.Transport = untilTransport{http.DefaultTransport, time.Now().Add(300 * time.Millisecond)}
		kc := &kubeConf{Server: s.URL, Token: "t"}
		var out map[string]any
		if err := kubeGet(cl, kc, "/ok", &out); err != nil {
			t.Fatal(err)
		}
		st := time.Now()
		for i := 0; i < 3; i++ {
			if err := kubeGet(cl, kc, path, &out); !errors.Is(err, context.DeadlineExceeded) {
				t.Errorf("%s: %v", path, err)
			}
		}
		if d := time.Since(st); d > 3*time.Second {
			t.Errorf("%s: ждали %s при сроке 0.3 с", path, d)
		}
	}
}

// systemd или dbus висит: ждем один таймаут, а не по одному на вопрос, и отдаем прежние ответы
func TestBusHung(t *testing.T) {
	dir := t.TempDir()
	flag := filepath.Join(dir, "hung")
	if err := os.WriteFile(filepath.Join(dir, "systemctl"), []byte("#!/bin/sh\n[ -e "+flag+" ] && exec sleep 30\necho enabled\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	reset := func() {
		busAsk.Lock()
		busAsk.until, busAsk.last = time.Time{}, map[string]busSaid{}
		busAsk.Unlock()
	}
	reset()
	t.Cleanup(reset)
	ask := func(u string) string { return busOut(time.Second, "systemctl", "is-enabled", u) }
	if got := ask("a.timer"); got != "enabled" {
		t.Fatalf("%q", got)
	}
	if err := os.WriteFile(flag, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	st := time.Now()
	for i := 0; i < 20; i++ {
		if got := ask("a.timer"); got != "enabled" {
			t.Errorf("прежний ответ потерян: %q", got)
		}
	}
	if got := ask("новый.timer"); got != "" {
		t.Errorf("не спрашивали, а ответ есть: %q", got)
	}
	if d := time.Since(st); d > 4*time.Second {
		t.Errorf("20 вопросов к зависшему systemd заняли %s", d)
	}
}

// Отчет целиком: docker и kube отвечают на первый запрос и замолкают. Уходит к сроку, docker и kube
// в нем - "не узнали", а бэкап-сервер не пропадает.
func TestCollectHungSources(t *testing.T) {
	d := t.TempDir()
	ln, err := net.Listen("unix", filepath.Join(d, "s"))
	if err != nil {
		t.Fatal(err)
	}
	var hung atomic.Bool
	hold := make(chan struct{})
	id := strings.Repeat("ab", 32)
	h := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/version" && hung.Load() {
			<-hold
		}
		switch {
		case r.URL.Path == "/version":
			w.Write([]byte(`{"Version":"29.0.0","ApiVersion":"1.50","gitVersion":"v1.35.0"}`))
		case r.URL.Path == "/containers/json":
			w.Write([]byte(`[{"Id":"` + id + `","Names":["/rest"],"Image":"restic/rest-server:0.14","State":"running","Status":"Up"}]`))
		case strings.HasPrefix(r.URL.Path, "/containers/"):
			w.Write([]byte(`{"RestartCount":2,"HostConfig":{"RestartPolicy":{"Name":"always"}}}`))
		default:
			w.Write([]byte(`{"items":[]}`))
		}
	})
	srv := &http.Server{Handler: h}
	go srv.Serve(ln)
	defer srv.Close()
	kube := httptest.NewServer(h)
	defer kube.Close()
	conf := filepath.Join(d, "kube.json")
	os.WriteFile(conf, []byte(`{"server":"`+kube.URL+`","token":"t"}`), 0o600)
	proc := filepath.Join(d, "proc", "9")
	os.MkdirAll(proc, 0o755)
	os.WriteFile(filepath.Join(proc, "comm"), []byte("k3s\n"), 0o644)
	useDocker(t, filepath.Join(d, "s"))
	oldConf, oldProc := kubeConfigPath, procRoot
	kubeConfigPath, procRoot = conf, filepath.Join(d, "proc")
	defer func() { kubeConfigPath, procRoot = oldConf, oldProc }()

	r, cur := collect(snap(), time.Now().Add(collectBudget))
	if !dockerWhole(r.Docker) || r.Docker == nil || !kubeWhole(r.Kube) || r.Kube == nil || r.BackupServer == nil {
		t.Fatalf("живые: docker %+v kube %+v bsrv %+v", r.Docker, r.Kube, r.BackupServer)
	}
	hung.Store(true)
	st := time.Now()
	r, _ = collect(cur, time.Now().Add(1500*time.Millisecond))
	if took := time.Since(st); took > 6*time.Second {
		t.Errorf("срок 1.5 с, отчет занял %s", took)
	}
	if dk := r.Docker; dk == nil || !dk.Present || dk.Access || dk.ContainersComplete {
		t.Errorf("docker: %+v", dk)
	}
	if ki := r.Kube; ki == nil || !ki.Present || ki.Access || ki.PodsComplete || ki.Flavor != "k3s" {
		t.Errorf("kube: %+v", ki)
	}
	if r.BackupServer == nil || !r.BackupServer.Present {
		t.Error("бэкап-сервер пропал вместе с ответом докера")
	}
	hung.Store(false)
	close(hold)
	for i := 0; i < 5; i++ {
		if r, _ = collect(cur, time.Now().Add(collectBudget)); dockerWhole(r.Docker) && kubeWhole(r.Kube) {
			return
		}
	}
	t.Errorf("источники ожили, а отчет нет: %+v %+v", r.Docker, r.Kube)
}

// Источник молчит дольше staleKeep: его прежние данные - не свежие, и отчет это говорит
func TestCollectUncollected(t *testing.T) {
	old := time.Now().Add(-staleKeep - time.Minute)
	hold := make(chan struct{})
	hangPart(t, &disksPart, []disk{{Mount: "/srv", Total: 100, Used: 97}}, old, hold)
	hangPart(t, &clockPart, clockSeen{&clockInfo{Synced: true}, true}, old, hold)
	hangPart(t, &llmPart, []llmInfo{{Engine: "vllm"}}, old, hold)
	hangPart(t, &servicesPart, []serviceInfo{{Kind: "rabbitmq"}}, old, hold)
	hangPart(t, &backupPart, backupFound{restic: "/x/restic", timer: "restic.timer"}, old, hold)
	r, cur := collect(snap(), time.Now().Add(500*time.Millisecond))
	want := []string{"backup", "clock", "disks", "llm", "services"}
	if !slices.Equal(r.Uncollected, want) {
		t.Errorf("не собрано %v, нужно %v", r.Uncollected, want)
	}
	if r.Clock != nil || r.LLM != nil {
		t.Errorf("устаревшее ушло как свежее: %+v %+v", r.Clock, r.LLM)
	}
	// пустые диски, бэкап и очереди старая панель поняла бы как "их больше нет": прежнее, но с пометкой
	if len(r.Disks) != 1 || r.Backup == nil || !r.Backup.Configured || len(r.Services) != 1 {
		t.Errorf("диски %+v, бэкап %+v, очереди %+v", r.Disks, r.Backup, r.Services)
	}
	// моложе staleKeep - прежние ответы без пометки
	for _, at := range []*time.Time{&disksPart.at, &clockPart.at, &llmPart.at, &servicesPart.at, &backupPart.at} {
		*at = time.Now()
	}
	r, _ = collect(cur, time.Now().Add(500*time.Millisecond))
	if len(r.Uncollected) != 0 || r.Clock == nil || len(r.LLM) != 1 || len(r.Disks) != 1 {
		t.Errorf("%v %+v %+v %+v", r.Uncollected, r.Clock, r.LLM, r.Disks)
	}
	b, _ := json.Marshal(report{})
	if strings.Contains(string(b), "uncollected") {
		t.Error("все собрано, а поле есть")
	}
}

// hangPart - источник, который отдал last в at и с тех пор висит
func hangPart[T any](t *testing.T, p *part[T], last T, at time.Time, hold chan struct{}) {
	p.mu.Lock()
	p.run, p.last, p.at = &partRun[T]{done: hold, since: time.Now()}, last, at
	p.mu.Unlock()
	t.Cleanup(func() {
		var zero T
		p.mu.Lock()
		p.run, p.last, p.at = nil, zero, time.Time{}
		p.mu.Unlock()
	})
}

// Агент перезапустили, а dbus висит: бэкап виден по файлам, про таймер - "не знаем", а не "выключен"
func TestBackupBusHung(t *testing.T) {
	d := t.TempDir()
	bin, units, prom := filepath.Join(d, "bin"), filepath.Join(d, "units"), filepath.Join(d, "prom")
	for _, p := range []string{bin, filepath.Join(units, "timers.target.wants"), prom} {
		if err := os.MkdirAll(p, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\nexec sleep 30\n"), 0o755)
	os.WriteFile(filepath.Join(bin, "timedatectl"), []byte("#!/bin/sh\nexec sleep 30\n"), 0o755)
	os.WriteFile(filepath.Join(bin, "restic"), []byte("#!/bin/sh\necho restic 0.18.0\n"), 0o755)
	os.WriteFile(filepath.Join(prom, "b.prom"), []byte("restic_last_backup_timestamp 1700000000\nrestic_last_backup_success 0\n"), 0o644)
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
	oB, oD, oDs, oP, oR := resticBins, backupUnitDir, backupUnitDirs, resticPromDirs, systemdRunDir
	systemdRunDir = d
	resticBins, backupUnitDir, backupUnitDirs, resticPromDirs = []string{filepath.Join(bin, "restic")}, units, []string{units}, []string{prom}
	reset := func() {
		busAsk.Lock()
		busAsk.until, busAsk.last = time.Time{}, map[string]busSaid{}
		busAsk.Unlock()
	}
	reset()
	t.Cleanup(func() {
		resticBins, backupUnitDir, backupUnitDirs, resticPromDirs, systemdRunDir = oB, oD, oDs, oP, oR
		reset()
	})

	// юнита в файлах нет, но restic с метрикой - уже бэкап: последний прогон упал
	bi, known := collectBackup()
	if !known || bi == nil || !bi.Present || !bi.MetricPresent || bi.Success == nil || *bi.Success != 0 {
		t.Fatalf("%v %+v", known, bi)
	}
	os.WriteFile(filepath.Join(units, "restic.timer"), nil, 0o644)
	os.WriteFile(filepath.Join(units, "restic.service"), nil, 0o644)
	bi, _ = collectBackup()
	b, _ := json.Marshal(bi)
	if !bi.Configured || !strings.Contains(string(b), `"timer_enabled":null,"timer_active":null`) || bi.TsSource != "" {
		t.Errorf("%s", b)
	}
	os.WriteFile(filepath.Join(units, "timers.target.wants", "restic.timer"), nil, 0o644)
	if bi, _ = collectBackup(); bi.TimerEnabled == nil || !*bi.TimerEnabled || bi.TimerActive != nil {
		t.Errorf("ссылка таймера: %+v", bi)
	}
	// юнит есть, метрики нет: чем кончился прогон, знает только systemd
	os.Remove(filepath.Join(prom, "b.prom"))
	backupRun.service = ""
	if bi, known = collectBackup(); known || bi == nil || !bi.Configured || bi.TsSource != "" {
		t.Errorf("итог неизвестен, а пометки нет: %v %+v", known, bi)
	}
	// раньше он отвечал: прежний итог с пометкой, а не пустой ("не упал")
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\ncase \"$*\" in *-p\\ Result) echo Result=exit-code;; *-p*) echo \"$4=1000000\";; *) echo active;; esac\n"), 0o755)
	reset()
	if bi, known = collectBackup(); !known || bi.ServiceResult != "exit-code" || bi.TsSource != "systemd" || bi.LastBackupTs == 0 {
		t.Errorf("ответ systemd: %v %+v", known, bi)
	}
	ts := bi.LastBackupTs
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\nexec sleep 30\n"), 0o755)
	reset()
	if bi, known = collectBackup(); known || bi.ServiceResult != "exit-code" || bi.TsSource != "systemd" || bi.LastBackupTs != ts {
		t.Errorf("прежний итог потерян: %v %+v", known, bi)
	}
	// systemctl есть, а systemd не запущен (контейнер): отвечает сразу ошибкой, это не молчание
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\necho 'System has not been booted with systemd' >&2\nexit 1\n"), 0o755)
	backupRun.service = ""
	reset()
	if _, known = collectBackup(); known {
		t.Error("systemd работает, но не ответил об итоге, а пометки нет")
	}
	systemdRunDir = filepath.Join(d, "no")
	if bi, known = collectBackup(); !known || bi == nil || !bi.Configured || bi.TsSource != "" {
		t.Errorf("systemd не запущен: %v %+v", known, bi)
	}
	systemdRunDir = d
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\nexec sleep 30\n"), 0o755)
	reset()
	// ни юнита, ни метрики: есть ли бэкап, без systemd не сказать
	os.RemoveAll(units)
	os.RemoveAll(prom)
	if _, known = collectBackup(); known {
		t.Error("systemd молчит, а бэкапа будто нет")
	}
	if c := collectClock(); c.known || c.ci != nil {
		t.Errorf("часы: %+v", c)
	}
	// systemd ожил: ответы, а потом - прежние, но не дольше staleKeep
	os.WriteFile(filepath.Join(bin, "systemctl"), []byte("#!/bin/sh\n[ \"$1\" = is-enabled ] && echo disabled && exit 1\necho inactive; exit 3\n"), 0o755)
	os.MkdirAll(units, 0o755)
	os.WriteFile(filepath.Join(units, "restic.timer"), nil, 0o644)
	reset()
	if bi, _ = collectBackup(); bi.TimerEnabled == nil || *bi.TimerEnabled || bi.TimerActive == nil || *bi.TimerActive {
		t.Errorf("таймер выключен: %+v", bi)
	}
	busAsk.Lock()
	busAsk.until = time.Now().Add(busPause)
	busAsk.Unlock()
	if bi, _ = collectBackup(); bi.TimerEnabled == nil {
		t.Error("прежний ответ потерян")
	}
	busAsk.Lock()
	for k, v := range busAsk.last {
		v.at = v.at.Add(-staleKeep)
		busAsk.last[k] = v
	}
	busAsk.Unlock()
	if bi, _ = collectBackup(); bi.TimerEnabled != nil || bi.TimerActive != nil {
		t.Errorf("ответ старше срока: %+v", bi)
	}
}

// Причины сбоя дампа и пропавшие каталоги из конфига helper'а: незнакомое слово не теряется, длинное
// обрезается, секретов нет
func TestBackupConfigReasons(t *testing.T) {
	old := backupConfigFile
	backupConfigFile = filepath.Join(t.TempDir(), "backup-config.json")
	t.Cleanup(func() { backupConfigFile = old })
	long := strings.Repeat("долго ", 60)
	os.WriteFile(backupConfigFile, []byte(`{"manageable":true,"helper_version":61,"missing":["/srv/data","/mnt/x --password s3cretpw"],"dumps":[
{"engine":"pg","error_ts":5,"error_why":"memory","warn":"routines dbprops","legacy":"edited"},
{"engine":"mysql","error_why":"новое","warn":"`+long+`","legacy":"token=s3cretpw\u0007"},{"engine":"ch"}]}`), 0o644)
	bi := findBackup().bi
	b, _ := json.Marshal(bi)
	for _, w := range []string{`"error_why":"memory","warn":"routines dbprops","legacy":"edited"`, `"error_why":"новое"`,
		`"legacy":"token=***"`, `"missing":["/srv/data",`} {
		if !strings.Contains(string(b), w) {
			t.Errorf("нет %s: %s", w, b)
		}
	}
	if strings.Contains(string(b), "s3cretpw") || len([]rune(bi.Dumps[1].Warn)) > 70 {
		t.Errorf("%s", b)
	}
	if b, _ = json.Marshal(bi.Dumps[2]); strings.Contains(string(b), "error_why") || strings.Contains(string(b), "legacy") {
		t.Errorf("пустые поля уходят: %s", b)
	}
}

// По таймауту гибнет вся группа команды, а то, что вышедшая сама команда оставила в фоне, живет
func TestChildGroup(t *testing.T) {
	alive := func(pid string) bool {
		b, err := os.ReadFile("/proc/" + pid + "/stat")
		if err != nil {
			return false
		}
		_, rest, _ := strings.Cut(string(b), ") ")
		return !strings.HasPrefix(rest, "Z")
	}
	pid, hung := cmdRun(time.Second, "sh", "-c", "sh -c 'sleep 60' >/dev/null 2>&1 & echo $!; wait")
	if !hung || pid == "" {
		t.Fatalf("%q %v", pid, hung)
	}
	for i := 0; alive(pid); i++ {
		if i == 50 {
			t.Fatal("потомок команды пережил ее таймаут")
		}
		time.Sleep(20 * time.Millisecond)
	}
	pid, hung = cmdRun(5*time.Second, "sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!")
	if hung || !alive(pid) {
		t.Errorf("фон вышедшей команды: %q, таймаут %v", pid, hung)
	}
	if n, err := strconv.Atoi(pid); err == nil {
		syscall.Kill(n, syscall.SIGKILL)
	}
}

// Диск завис вместе со своим датчиком: отчет не ждет его дольше diskTempWait, остальные диски с температурой,
// и второй раз к зависшему не ходим
func TestDiskTempHung(t *testing.T) {
	hold := make(chan struct{})
	asked := make(chan string, 16)
	old := diskTempRead
	t.Cleanup(func() { close(hold); diskTempRead, diskTempParts = old, map[string]*part[*float64]{} })
	diskTempParts = map[string]*part[*float64]{}
	diskTempRead = func(dev string) *float64 {
		asked <- dev
		if dev == "sda" {
			<-hold
		}
		return fptr(41)
	}
	for i := 0; i < 3; i++ {
		devs := []devRate{{Dev: "sda"}, {Dev: "sdb"}}
		st := time.Now()
		diskTemps(devs, st.Add(100*time.Millisecond))
		if time.Since(st) > time.Second || devs[0].Temp != nil || devs[1].Temp == nil || *devs[1].Temp != 41 {
			t.Fatalf("отчет %d: %s %+v", i, time.Since(st), devs)
		}
	}
	if devs := []devRate{{Dev: "sda"}, {Dev: "sdb"}}; true {
		diskTemps(devs, time.Now().Add(100*time.Millisecond))
		if js, _ := json.Marshal(devs); !strings.Contains(string(js), `"temp":null,"temp_late":true}`) || strings.Count(string(js), "temp_late") != 1 {
			t.Errorf("молчащий датчик не помечен: %s", js)
		}
	}
	n := 0
	for len(asked) > 0 {
		if <-asked == "sda" {
			n++
		}
	}
	if n != 1 {
		t.Errorf("зависший диск спросили %d раз", n)
	}
}

// Источник висел дольше staleKeep и ответил: начало его данных давнее, свежими их отдавать нельзя
func TestPartOldRun(t *testing.T) {
	var p part[int]
	hold := make(chan struct{})
	w := p.start(func() int { <-hold; return 1 })
	if _, st := w(time.Now()); st != partGone {
		t.Fatal(st)
	}
	p.run.since = time.Now().Add(-3 * time.Hour)
	close(hold)
	if v, st := w(time.Now().Add(5 * time.Second)); v != 1 || st != partGone {
		t.Error("данные трехчасовой давности:", v, st)
	}
	if v, st := p.start(func() int { return 2 })(time.Now().Add(5 * time.Second)); v != 2 || st != partFresh {
		t.Error("следующий отчет:", v, st)
	}
}

// Возраст данных считается с начала сбора: сбор шел 14 минут, еще через две его данные устарели
func TestPartAge(t *testing.T) {
	var p part[int]
	hold := make(chan struct{})
	w := p.start(func() int { <-hold; return 1 })
	p.mu.Lock()
	p.run.since = time.Now().Add(-staleKeep + time.Minute)
	p.mu.Unlock()
	close(hold)
	if v, st := w(time.Now().Add(5 * time.Second)); v != 1 || st != partFresh {
		t.Fatal(v, st)
	}
	if age := time.Since(p.at); age < staleKeep-2*time.Minute {
		t.Errorf("возраст данных %s, а собирать начали %s назад", age, staleKeep-time.Minute)
	}
	p.at = p.at.Add(-2 * time.Minute)
	never := make(chan struct{})
	defer close(never)
	if _, st := p.start(func() int { <-never; return 2 })(time.Now()); st != partGone {
		t.Error("устаревшее отдано как прежнее:", st)
	}
}
