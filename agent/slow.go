package main

// Источники отчета, которые могут встать: демон молчит, systemd не отвечает, процесс не отдает свою
// память. Весь отчет обязан уложиться в maxCycle, поэтому у сбора один общий срок (collectBudget),
// а источник, который к нему не успел, уходит как "не узнали", а не как пустой.

import (
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Худший отчет: сбор до collectBudget (в нем же ожидание повторной проверки, reportCollectionMu) и
// отправка - две попытки по 15 с (reportClient). Вместе 75 с при maxCycle 90, а с паузой между
// отчетами - 90 с при пороге "не на связи" 120.
const (
	collectBudget = 45 * time.Second
	kubeBudget    = 35 * time.Second // запросы к kube-api: что успели, уходит, остальное - "не прочитано"
	dockerBudget  = 30 * time.Second
	// данные, которые источник отдал раньше: столько живут, пока он не отвечает
	staleKeep = 15 * time.Minute
)

// part - источник отчета в своей горутине. Не успел к сроку - отчет уходит без него, а сбор идет
// дальше, и второй рядом не запускается: следующий отчет дождется того же. Поэтому зависший источник
// держит одну горутину, сколько бы ни прошло отчетов.
type part[T any] struct {
	mu   sync.Mutex
	run  *partRun[T]
	last T // последний готовый результат
	at   time.Time
}

// partState - что отдал источник: свежее, прежнее (не старше staleKeep) или неизвестно - прежнего нет
// или оно устарело. Устаревшее отдается тоже, но свежим его считать нельзя (report.Uncollected).
type partState int

const (
	partFresh partState = iota
	partKept
	partGone
)

type partRun[T any] struct {
	done  chan struct{}
	val   T
	since time.Time // начало сбора: данные не новее его
}

// start запускает сбор (или присоединяется к незаконченному) и возвращает ожидание: результат, а
// к сроку не готов - последний готовый и насколько ему можно верить
func (p *part[T]) start(f func() T) func(until time.Time) (T, partState) {
	p.mu.Lock()
	r := p.run
	if r == nil {
		r = &partRun[T]{done: make(chan struct{}), since: time.Now()}
		p.run = r
		go func() {
			v := f()
			p.mu.Lock()
			r.val, p.last, p.at, p.run = v, v, r.since, nil
			p.mu.Unlock()
			close(r.done)
		}()
	}
	p.mu.Unlock()
	ready := func() (T, partState) {
		if time.Since(r.since) >= staleKeep {
			return r.val, partGone // висел и ожил: начало данных давнее, свежее соберет следующий отчет
		}
		return r.val, partFresh
	}
	return func(until time.Time) (T, partState) {
		t := time.NewTimer(time.Until(until))
		defer t.Stop()
		select {
		case <-r.done:
			return ready()
		case <-t.C:
		}
		select { // срок вышел, пока ждали другой источник, а этот давно готов
		case <-r.done:
			return ready()
		default:
		}
		p.mu.Lock()
		defer p.mu.Unlock()
		if p.at.IsZero() || time.Since(p.at) >= staleKeep {
			return p.last, partGone
		}
		return p.last, partKept
	}
}

// untilTransport - запросы к одному источнику вместе не дольше срока: и начатый запрос, и чтение тела
// обрываются в нем, а следующие отказывают сразу. Таймаут клиента считает каждый запрос отдельно, и
// источник, который отвечает на первый и молчит на остальные, съел бы их сумму.
type untilTransport struct {
	http.RoundTripper
	until time.Time
}

func (t untilTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	ctx, cancel := context.WithDeadline(r.Context(), t.until)
	resp, err := t.RoundTripper.RoundTrip(r.WithContext(ctx))
	if err != nil {
		cancel()
		return nil, err
	}
	resp.Body = &cancelBody{resp.Body, cancel}
	return resp, nil
}

type cancelBody struct {
	io.ReadCloser
	cancel context.CancelFunc
}

func (b *cancelBody) Close() error {
	defer b.cancel()
	return b.ReadCloser.Close()
}

// kept - последнее значение, собранное целиком. Источник прочитан не весь - отдаем его, но не дольше
// staleKeep: дальше честнее показать, что данных нет.
type kept[T any] struct {
	v  T
	at time.Time
}

func (k *kept[T]) pick(v T, whole bool, now time.Time) (T, bool) {
	if whole {
		k.v, k.at = v, now
		return v, false
	}
	if !k.at.IsZero() && now.Sub(k.at) < staleKeep {
		return k.v, true
	}
	return v, false
}

// dockerWhole и kubeWhole - список контейнеров (подов) прочитан целиком или его правда нет
func dockerWhole(dk *dockerInfo) bool { return dk == nil || dk.ContainersComplete }
func kubeWhole(ki *kubeInfo) bool     { return ki == nil || ki.PodsComplete }

// keepServices - очереди и базы, до которых не дошли, потому что список контейнеров или подов не
// прочитан: без них панель сочла бы очередь удаленной и забыла ее алерт
func keepServices(now, old []serviceInfo) []serviceInfo {
	seen := map[string]bool{}
	for _, s := range now {
		seen[s.Kind+"|"+s.Source] = true
	}
	for _, s := range old {
		if !seen[s.Kind+"|"+s.Source] {
			now = append(now, s)
		}
	}
	return now
}

// Источники отчета и то, что от них помним. Трогает их только collect, а он под reportCollectionMu.
var (
	dockerPart   part[*dockerInfo]
	kubePart     part[*kubeInfo]
	backupPart   part[backupFound]
	unitsPart    part[backupUnits]
	clockPart    part[clockSeen]
	disksPart    part[[]disk]
	servicesPart part[[]serviceInfo]
	llmPart      part[[]llmInfo]
	peersPart    part[tcpPeers]

	keptBackupServer  kept[*backupServerInfo]
	keptServices      kept[[]serviceInfo]
	keptCts, keptPods kept[map[string]string]
	keptPorts         kept[[]kubeNodePort]
	keptVolumes       kept[[]kubeVolume]
	keptRoutes        kept[kubeRouteSeen]
)

// kubeRouteSeen - домены маршрутов кластера: для web_services и по сервисам
type kubeRouteSeen struct {
	hosts []string
	by    map[string]kubeRouteHosts
}

// keepKubeSections - NodePort, тома и маршруты, до которых медленный кластер не дошел: прежние, не
// дольше staleKeep. Без них панель забыла бы, чей порт открыт и какая нода держит сайт. Признаки
// *_complete остаются false, так что панель видит, что раздел не сегодняшний.
func keepKubeSections(ki *kubeInfo, now time.Time) {
	if ki == nil {
		keptPorts, keptVolumes, keptRoutes = kept[[]kubeNodePort]{}, kept[[]kubeVolume]{}, kept[kubeRouteSeen]{}
		return
	}
	ki.NodePorts, _ = keptPorts.pick(ki.NodePorts, ki.NodePortsComplete, now)
	ki.Volumes, _ = keptVolumes.pick(ki.Volumes, ki.VolumesComplete, now)
	rt, _ := keptRoutes.pick(kubeRouteSeen{ki.ingressHosts, ki.RouteHosts}, ki.routesRead, now)
	ki.ingressHosts, ki.RouteHosts = rt.hosts, rt.by
}

// Температура дисков. drivetemp и nvme за каждым чтением идут к самому диску: пока тот завис или ядро его
// сбрасывает, чтение не возвращается минутами, и сервер выглядел бы пропавшим как раз тогда, когда у него
// умирает диск. Поэтому каждый диск спрашиваем в своей горутине, вместе не дольше diskTempWait.
const diskTempWait = 2 * time.Second

var (
	diskTempParts = map[string]*part[*float64]{} // как и остальные: трогает только collect
	diskTempRead  = readDiskTemp                 // подменяется в тестах
)

func diskTemps(devs []devRate, until time.Time) {
	wait := make([]func(time.Time) (*float64, partState), len(devs))
	for i, d := range devs {
		p, dev := diskTempParts[d.Dev], d.Dev
		if p == nil {
			p = &part[*float64]{}
			diskTempParts[dev] = p
		}
		wait[i] = p.start(func() *float64 { return diskTempRead(dev) })
	}
	for i := range devs {
		t, st := wait[i](until)
		if devs[i].TempLate = st == partGone; !devs[i].TempLate {
			devs[i].Temp = t
		}
	}
}

type tcpPeers struct {
	top   []tcpPeer
	total uint64
}

// childLongDelay - запас для списков в сотни КБ (rpm, apt), их собирают в фоне: срок WaitDelay идет и
// тогда, когда команда уже вышла, а последний кусок вывода мы на загруженной ноде еще не дочитали.
// Обрезанный список хуже ожидания.
const childLongDelay = 10 * time.Second

// childOut - вывод команды. Команда идет своей группой процессов, и по таймауту убивается вся группа:
// иначе ее потомки (systemctl за паролем или пейджером, docker со своими плагинами) оставались бы
// висеть после каждого отчета. Группу бьем только по таймауту: у команды, которая вышла сама, то, что
// она законно оставила в фоне, живет дальше. Убитая по таймауту команда могла оставить внука, который держит наш
// stdout: без WaitDelay мы ждали бы его, а не команду. Внук бывает и у команды, которая закончила
// успешно: тогда Output отдает ErrWaitDelay вместе с выводом, и это не сбой.
func childOut(cmd *exec.Cmd) ([]byte, error) {
	if cmd.WaitDelay == 0 {
		cmd.WaitDelay = time.Second
	}
	if cmd.Cancel != nil && cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		cmd.Cancel = func() error {
			if err := syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL); err != nil {
				return cmd.Process.Kill()
			}
			return nil
		}
	}
	out, err := cmd.Output()
	if errors.Is(err, exec.ErrWaitDelay) {
		err = nil
	}
	return out, err
}

// busAnswer - вопрос к systemd (systemctl, timedatectl). Когда висит он или dbus, каждый вызов ждет
// свой таймаут, а на отчет их больше десятка. Поэтому после первого таймаута минуту не спрашиваем и
// отдаем прежние ответы, не дольше staleKeep. Прежнего нет - false, "не знаем": "таймер выключен"
// вместо него читалось бы как выключенный бэкап.
var busAsk = struct {
	sync.Mutex
	until time.Time
	last  map[string]busSaid
}{last: map[string]busSaid{}}

type busSaid struct {
	out string
	at  time.Time
}

const busPause = time.Minute

func busAnswer(timeout time.Duration, name string, args ...string) (string, bool) {
	key := name + " " + strings.Join(args, " ")
	busAsk.Lock()
	old, wait := busAsk.last[key], time.Now().Before(busAsk.until)
	busAsk.Unlock()
	if !wait {
		out, hung := cmdRun(timeout, name, args...)
		busAsk.Lock()
		defer busAsk.Unlock()
		if !hung {
			busAsk.last[key] = busSaid{out, time.Now()}
			return out, true
		}
		busAsk.until = time.Now().Add(busPause)
	}
	if old.at.IsZero() || time.Since(old.at) >= staleKeep {
		return "", false
	}
	return old.out, true
}

func busOut(timeout time.Duration, name string, args ...string) string {
	out, _ := busAnswer(timeout, name, args...)
	return out
}

// busIs - ответ systemd равен want; nil - не знаем: он не ответил или ответил пустым
func busIs(want, name string, args ...string) *bool {
	out, _ := busAnswer(3*time.Second, name, args...)
	if out == "" {
		return nil
	}
	is := out == want
	return &is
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
