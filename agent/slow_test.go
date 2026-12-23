package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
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
