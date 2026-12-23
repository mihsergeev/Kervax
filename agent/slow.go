package main

// Источники отчета, которые могут встать: демон молчит, systemd не отвечает, процесс не отдает свою
// память. Весь отчет обязан уложиться в maxCycle, поэтому у сбора один общий срок (collectBudget),
// а источник, который к нему не успел, уходит как "не узнали", а не как пустой.

import (
	"errors"
	"os/exec"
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
