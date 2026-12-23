package main

import (
	"context"
	"os/exec"
	"strings"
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
