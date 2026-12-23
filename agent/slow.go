package main

// Источники отчета, которые могут встать: демон молчит, systemd не отвечает, процесс не отдает свою
// память. Весь отчет обязан уложиться в maxCycle, поэтому у сбора один общий срок (collectBudget),
// а источник, который к нему не успел, уходит как "не узнали", а не как пустой.

import (
	"errors"
	"os"
	"os/exec"
	"sync"
	"time"
)

// childLongDelay - запас для списков в сотни КБ (rpm, apt), их собирают в фоне: срок WaitDelay идет и
// тогда, когда команда уже вышла, а последний кусок вывода мы на загруженной ноде еще не дочитали.
// Обрезанный список хуже ожидания.
const childLongDelay = 10 * time.Second

// childOut - вывод команды. Убитая по таймауту команда могла оставить внука, который держит наш
// stdout: без WaitDelay мы ждали бы его, а не команду. Внук бывает и у команды, которая закончила
// успешно: тогда Output отдает ErrWaitDelay вместе с выводом, и это не сбой.
func childOut(cmd *exec.Cmd) ([]byte, error) {
	if cmd.WaitDelay == 0 {
		cmd.WaitDelay = time.Second
	}
	out, err := cmd.Output()
	if errors.Is(err, exec.ErrWaitDelay) {
		err = nil
	}
	return out, err
}

// readCmdline - /proc/<pid>/cmdline со сроком. Ядро берет mmap_lock процесса, и если его держит запись
// в отображенный файл на замороженной или зависшей ФС, чтение не вернется, а с ним и весь отчет. Из
// файлов /proc/<pid>, которые берут mmap_lock (cmdline, environ, maps, smaps, smaps_rollup), агент
// читает только этот: stat, status, comm, cgroup и wchan обходятся без него.
//
// Прерваться чтение не может и держит поток ОС, поэтому: одно на процесс (оба, кто спросил, ждут его
// же), висящее второй раз не ждем, а всех вместе не больше cmdlineMax. Дальше - отказ без чтения.
var cmdlineReads = struct {
	sync.Mutex
	m map[string]*cmdlineRead
}{m: map[string]*cmdlineRead{}}

type cmdlineRead struct {
	done chan struct{}
	b    []byte
	err  error
	hung bool // кто-то уже не дождался
}

const (
	cmdlineMax  = 32
	cmdlineWait = 300 * time.Millisecond
)

var readCmdlineFile = os.ReadFile // подменяется в тестах

func readCmdline(path string) ([]byte, error) {
	cmdlineReads.Lock()
	r := cmdlineReads.m[path]
	if r == nil {
		if len(cmdlineReads.m) >= cmdlineMax {
			cmdlineReads.Unlock()
			return nil, os.ErrDeadlineExceeded
		}
		r = &cmdlineRead{done: make(chan struct{})}
		cmdlineReads.m[path] = r
		go func() {
			r.b, r.err = readCmdlineFile(path)
			cmdlineReads.Lock()
			delete(cmdlineReads.m, path)
			cmdlineReads.Unlock()
			close(r.done)
		}()
	} else if r.hung {
		cmdlineReads.Unlock()
		return nil, os.ErrDeadlineExceeded
	}
	cmdlineReads.Unlock()
	t := time.NewTimer(cmdlineWait)
	defer t.Stop()
	select {
	case <-r.done:
		return r.b, r.err
	case <-t.C:
		cmdlineReads.Lock()
		r.hung = true
		cmdlineReads.Unlock()
		return nil, os.ErrDeadlineExceeded
	}
}
