package main

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Раздел только для чтения (2.82): ядро закрывает запись само, когда ФС или диск под ней ломаются
// (ext4 errors=remount-ro, btrfs, аварийная остановка XFS). Сервер отвечает, а базы и сервисы встают.
//
// Намеренное ro от аварийного отличают два флага mountinfo: у точки монтирования (поле 6) и у
// суперблока (последнее поле). mount -o ro и remount,ro ставят оба, а ядро при сбое - только флаг
// суперблока: точка остается rw. Прошлое состояние поэтому помнить не нужно, перезапуск агента
// ничего не теряет. Флаг точки берем только из /proc/1/mountinfo: в пространстве самого агента
// ProtectSystem=strict делает ro все точки, а без strict (старый systemd) до копии точки не доходит
// remount,ro, сделанный руками. Одному суперблоку ro ставит и mount из util-linux 2.41, если само
// устройство только для чтения (снимок LVM, вторичный DRBD, образ): devRO. Две ФС о сбое в mountinfo
// молчат: XFS (xfsDead) и ext4 на части ядер (ext4Shut).
//
// Ложная авария хуже пропуска: сомнение - это roUnknown, не err и не "пишется".
const (
	roNone    = ""     // пишется
	roError   = "err"  // запись закрыло ядро
	roBoot    = "boot" // корень ro, хотя в /etc/fstab он не ro
	roAsked   = "set"  // смонтирован только для чтения
	roUnknown = "unk"  // не узнать
	fstabMax  = 1 << 20
)

// ФС, которые при сбое закрывает само ядро. У zfs readonly=on меняет один суперблок, старый драйвер
// ntfs всегда ro: у них пара "точка rw, суперблок ro" ничего не значит.
var roByKernelFS = map[string]bool{
	"ext2": true, "ext3": true, "ext4": true, "xfs": true, "btrfs": true,
	"f2fs": true, "jfs": true, "reiserfs": true,
}

type mountEnt struct {
	id, parent          string
	dev, mount, fs, src string // dev - "8:1"
	whole               bool   // смонтирован корень ФС или подтома, а не bind каталога внутри
	ro                  bool   // флаг точки монтирования
	super               map[string]bool
	devRO               bool // устройство само только для чтения
}

// parseMounts - строки mountinfo. Необязательных полей перед " - " бывает сколько угодно.
func parseMounts(r io.Reader) []mountEnt {
	b, err := io.ReadAll(r)
	if err != nil {
		return nil
	}
	var out []mountEnt
	for _, ln := range strings.Split(string(b), "\n") {
		head, tail, ok := strings.Cut(ln, " - ")
		h, t := strings.Fields(head), strings.Fields(tail)
		if !ok || len(h) < 6 || len(t) < 3 {
			continue
		}
		opts := t[len(t)-1]
		e := mountEnt{id: h[0], parent: h[1], dev: h[2], mount: unescapeMount(h[4]), fs: t[0], src: unescapeMount(t[1]), super: optSet(opts)}
		e.ro = optSet(h[5])["ro"]
		_, subvol, _ := strings.Cut(opts, ",subvol=") // btrfs: последняя опция, в пути бывает запятая
		e.whole = h[3] == "/" || h[3] == subvol
		out = append(out, e)
	}
	return out
}

func optSet(s string) map[string]bool {
	out := map[string]bool{}
	for _, o := range strings.Split(s, ",") {
		out[o] = true
	}
	return out
}

// unescapeMount - пробел, таб, перевод строки, обратная косая и # ядро пишет как \040 и т.п.
func unescapeMount(s string) string {
	if !strings.Contains(s, `\`) {
		return s
	}
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' && i+3 < len(s) {
			if n, err := strconv.ParseUint(s[i+1:i+4], 8, 8); err == nil {
				b.WriteByte(byte(n))
				i += 3
				continue
			}
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

func readMounts(path string) []mountEnt {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	return parseMounts(f)
}

// fstabRootRW - в /etc/fstab есть корень, и он не ro.
func fstabRootRW(fstab string) bool {
	rw := false
	for _, ln := range strings.Split(fstab, "\n") {
		f := strings.Fields(ln)
		if len(f) >= 4 && !strings.HasPrefix(f[0], "#") && f[1] == "/" {
			rw = !optSet(f[3])["ro"]
		}
	}
	return rw
}

// diskMounts - по одной точке на ФС: верхняя из стоящих друг на друге (иначе состояние было бы от одной
// ФС, а размер от другой) и, если есть выбор, корень ФС, а не bind каталога внутри. "/" остается собой
// всегда: у ostree он сам bind, а корень его ФС стоит в /sysroot. stat - номер
// устройства по пути; dead - вторым списком, какие ФС остановлены (xfsDead).
func diskMounts(all []mountEnt, stat func(string) (uint64, error)) (out []mountEnt, dead []bool) {
	covered, listed := map[[2]string]bool{}, map[uint64]bool{}
	for _, e := range all {
		covered[[2]string{e.parent, e.mount}] = true
		listed[devNum(e.dev)] = true
	}
	// дедуп по УСТРОЙСТВУ ФС, а не по пути: bind-mount (напр. systemd ReadWritePaths
	// /opt/kervax/bin) - та же ФС, что и /, и не должен показываться отдельным диском.
	at := map[uint64]int{}
	for _, e := range all {
		if !realFS[e.fs] || covered[[2]string{e.id, e.mount}] {
			continue
		}
		own := devNum(e.dev)
		dev, err := stat(e.mount)
		stopped := xfsDead(e.fs, err)
		if stopped {
			dev = own
		} else if err != nil {
			continue
		}
		// по пути видна другая ФС: точку закрыли монтированием выше по дереву. У подтома btrfs номер
		// всегда свой, не из mountinfo
		if dev != own && (e.fs != "btrfs" || listed[dev]) {
			continue
		}
		i, seen := at[dev]
		switch {
		case !seen:
			at[dev] = len(out)
			out, dead = append(out, e), append(dead, stopped)
		case e.mount == "/", e.whole && !out[i].whole && out[i].mount != "/":
			out[i], dead[i] = e, stopped
		}
	}
	return out, dead
}

// roState - что с записью на раздел. host - точки монтирования процесса 1, dead - ФС остановлена, хотя
// в mountinfo этого нет.
func roState(e mountEnt, host []mountEnt, dead bool, fstab string) string {
	// ext4 с ядра 6.15 флаг суперблока при ошибке не ставит, а пишет в опции emergency_ro
	shut := e.super["emergency_ro"] || e.super["shutdown"]
	if dead || shut && !e.super["ro"] {
		return roError
	}
	if !e.super["ro"] {
		if !e.super["rw"] {
			return roUnknown
		}
		return roNone
	}
	pointRO, known := false, false
	otherRO := false // ту же ФС целиком (или другой ее подтом) держат ro: remount,ro там закрыл и эту
	for _, h := range host {
		if h.dev != e.dev {
			continue
		}
		if h.mount == e.mount {
			pointRO, known = h.ro, true // точка поверх точки: видна последняя
		} else if h.ro && h.whole {
			otherRO = true
		}
	}
	switch {
	case !known:
		return roUnknown // /proc/1 закрыт (hidepid): сбой это или так смонтировали, не узнать
	case !pointRO && roByKernelFS[e.fs]:
		if !shut && (e.devRO || otherRO) {
			return roUnknown
		}
		return roError
	case e.mount == "/" && fstabRootRW(fstab):
		return roBoot
	}
	return roAsked
}

// writeState - roState с тем, чего в mountinfo не видно: устройство ro и отказ ext4.
func writeState(root string, e mountEnt, host []mountEnt, dead bool, fstab string) string {
	e.devRO = e.super["ro"] && deviceRO(root, e)
	st := roState(e, host, dead, fstab)
	// ошибки копит и раздел, который смонтировали ro намеренно: пробуем, только пока суперблок rw
	if st != roNone || !strings.HasPrefix(e.fs, "ext") {
		return st
	}
	// ядро запоминает права корня: на мертвом диске их уже не прочитать, и ext4Shut каталог не откроет
	_ = syscall.Access(e.mount, 4)
	dev, gone := ext4Doubt(root, e)
	if dev != "" {
		st = ext4Shut(root, dev, func(urgent bool) error {
			return askFsync(superID(root, dev), e.mount, time.Now(), urgent, fsyncDir)
		}, readKmsg)
	}
	if gone && st == roNone {
		return roUnknown // диска уже нет, но ядро запись еще не закрывало
	}
	return st
}

// deviceRO - блочное устройство раздела ro. У btrfs номер устройства свой, ищем по имени.
func deviceRO(root string, e mountEnt) bool {
	b, err := os.ReadFile(filepath.Join(root, "/sys/dev/block", e.dev, "ro"))
	if err != nil {
		if p, err := filepath.EvalSymlinks(filepath.Join(root, e.src)); err == nil {
			b, _ = os.ReadFile(filepath.Join(root, "/sys/class/block", filepath.Base(p), "ro"))
		}
	}
	return strings.TrimSpace(string(b)) == "1"
}

func readFstab() string {
	f, err := os.Open("/etc/fstab")
	if err != nil {
		return ""
	}
	defer f.Close()
	b, _ := io.ReadAll(io.LimitReader(f, fstabMax))
	return string(b)
}

// devNum - "8:1" в виде Stat_t.Dev: у остановленной XFS stat не ответит, а дедуп идет по нему.
func devNum(s string) uint64 {
	a, b, _ := strings.Cut(s, ":")
	major, err1 := strconv.ParseUint(a, 10, 32)
	minor, err2 := strconv.ParseUint(b, 10, 32)
	if err1 != nil || err2 != nil {
		return 0
	}
	return minor&0xff | major&0xfff<<8 | minor&^0xff<<12 | major&^0xfff<<32
}

// xfsDead - ФС аварийно остановлена: stat ее корня - EIO, хотя он всегда в памяти.
func xfsDead(fs string, err error) bool {
	return fs == "xfs" && err == syscall.EIO
}

// ext4Doubt - имя устройства, если ext4 могла закрыть запись, а mountinfo показывает rw. Ядра до 5.14
// ставят при ошибке флаг ro, с 6.15 есть emergency_ro: там mountinfo говорит сам. Между ними (6.12,
// стабильные 5.15.168+, 6.1.113+, 6.6.57+ и 5.14 из RHEL 9) о закрытии там ни слова. Повод проверить, но
// не ответ - ошибки у ФС: счетчик хранится на диске и переживает монтирование. gone - диск пропал с шины:
// ссылки на него в /sys уже нет, а счетчик ядро не трогает. У dm и LVM поверх него ссылка остается, и
// ошибки считаются.
func ext4Doubt(root string, e mountEnt) (dev string, gone bool) {
	kernel := sysWord(root, "/proc/sys/kernel/osrelease")
	if verCmp(kernel, "5.14") < 0 || verCmp(kernel, "6.15") >= 0 {
		return "", false
	}
	link, err := os.Readlink(filepath.Join(root, "/sys/dev/block", e.dev))
	if gone = err != nil; gone {
		if link, err = os.Readlink(filepath.Join(root, e.src)); err != nil { // /dev/disk/by-uuid/...
			link = e.src
		}
	}
	dev = filepath.Base(link)
	if gone && superID(root, dev) == 0 {
		return "", true // /dev/root: имени не узнать
	}
	if n := sysWord(root, "/sys/fs/ext4", dev, "errors_count"); !gone && (n == "" || n == "0") {
		return "", false
	}
	return dev, gone
}

// superID - номер каталога смонтированной ФС в /sys. Ядро раздает их по кругу, и у того же раздела,
// смонтированного заново, он другой, а номера монтирований в mountinfo сразу идут в дело снова.
func superID(root, dev string) uint64 {
	var st syscall.Stat_t
	if syscall.Stat(filepath.Join(root, "/sys/fs/ext4", dev), &st) != nil {
		return 0
	}
	return uint64(st.Ino)
}

func sysWord(path ...string) string {
	b, _ := os.ReadFile(filepath.Join(path...))
	return strings.TrimSpace(string(b))
}

// ext4Shut - закрыта ли запись, со слов самого ядра: из его журнала, а если строки о разделе оттуда уже
// вытеснены - по fsync корня раздела (открыт на чтение). У закрытой ext4 на 6.6+ он сразу дает EIO или
// EROFS, у живой проходит и ничего на диск не пишет. На 5.15 и 6.1 он проходит и у закрытой (ее держит
// только оборванный журнал ФС): там отвечает один журнал ядра.
//
// Чего не увидеть: на 5.15 раздел закрылся, его отмонтировали и смонтировали снова, а строку "mounted
// filesystem" ядро придержало (не больше 64 таких строк за 30 с: загрузка узла с сотней томов). Ядро 5.15
// об отмонтировании не пишет вовсе (6.1 и новее пишут), и здесь будет err у живого раздела - до
// следующей строки о нем в журнале.
func ext4Shut(root, dev string, ask func(urgent bool) error, kmsg func(func(string)) bool) string {
	st := roUnknown
	if !kmsg(func(msg string) { st = ext4Said(st, dev, msg) }) {
		st = roUnknown
	}
	flagged := verCmp(sysWord(root, "/proc/sys/kernel/osrelease"), "6.6") >= 0
	// до 6.6 без журнала ФС ядро пишет, что закрыло запись, а флага ставить некуда: ext4 принимает ее дальше,
	// и дойдет ли она до диска, отсюда не видно - ни "закрыт", ни "пишется" утверждать нельзя
	open := !flagged && sysWord(root, "/sys/fs/ext4", dev, "journal_task") == "<none>"
	if st == roError && !flagged && !open {
		return roError
	}
	err := ask(st != roNone)
	if st == roError && flagged && err != nil {
		return roError // fsync не опроверг слова ядра: отказал сам, каталог не открыть, диск завис
	}
	var pe *os.PathError
	switch {
	case errors.As(err, &pe) && pe.Op == "sync" && (pe.Err == syscall.EIO || pe.Err == syscall.EROFS):
		if st == roNone {
			return roUnknown // отказал диск, а ФС ядро не закрывало
		}
		return roError
	case err == nil && flagged, (err == nil || errors.Is(err, syscall.EACCES)) && (open && st != roError || st == roNone):
		return roNone
	}
	return roUnknown
}

// ext4Said - что строка журнала ядра меняет в состоянии раздела. Время строк не сверяем: их порядок
// от часов не зависит. "mounting fs with errors" ядро пишет при каждом монтировании ФС с ошибками.
func ext4Said(st, dev, msg string) string {
	if rest, ok := strings.CutPrefix(msg, "EXT4-fs ("+dev+"): "); ok {
		switch {
		case strings.HasPrefix(rest, "mounted filesystem"), strings.HasPrefix(rest, "warning: mounting fs with errors"):
			return roNone
		case strings.HasPrefix(rest, "Remounting filesystem read-only"), strings.HasPrefix(rest, "shut down requested"):
			return roError
		case strings.HasPrefix(rest, "unmounting filesystem"):
			return roUnknown // дальше под этим именем уже другое монтирование, а строку о нем ядро могло придержать
		}
	} else if strings.HasPrefix(msg, "EXT4-fs error (device "+dev+")") && strings.Contains(msg, "Detected aborted journal") {
		return roError
	}
	return st
}

const (
	fsyncWait  = 3 * time.Second
	fsyncEvery = time.Minute
)

type fsyncProbe struct {
	busy, asked bool
	err         error
	next        time.Time
}

var (
	fsyncMu     sync.Mutex
	fsyncProbes = map[uint64]*fsyncProbe{} // по superID
)

// askFsync - ответ fsync корня раздела, не старше fsyncEvery. Пока каталог открыт, umount получает busy, а
// на медленном диске это доли секунды: поэтому не чаще раза в минуту, а только что смонтированный раздел,
// о котором уже сказал журнал ядра (urgent=false), минуту не трогаем вовсе. На зависшем диске fsync не
// вернется, а отчет ждать не должен: второй не запускаем, запоздавший ответ достанется следующему отчету.
func askFsync(id uint64, dir string, now time.Time, urgent bool, run func(string) error) error {
	fsyncMu.Lock()
	for k, p := range fsyncProbes {
		if k != id && !p.busy && now.Sub(p.next) > fsyncEvery {
			delete(fsyncProbes, k) // отмонтирован
		}
	}
	p := fsyncProbes[id]
	if p == nil {
		p = &fsyncProbe{next: now.Add(fsyncEvery)}
		fsyncProbes[id] = p
	}
	busy, err := p.busy, p.err
	if busy || now.Before(p.next) && (p.asked || !urgent) {
		fsyncMu.Unlock()
		if busy {
			return os.ErrDeadlineExceeded
		}
		return err
	}
	p.busy, p.asked, p.next = true, true, now.Add(fsyncEvery)
	fsyncMu.Unlock()
	done := make(chan error, 1)
	go func() {
		err := run(dir)
		fsyncMu.Lock()
		p.busy, p.err = false, err
		fsyncMu.Unlock()
		done <- err
	}()
	select {
	case err := <-done:
		return err
	case <-time.After(fsyncWait):
		return os.ErrDeadlineExceeded
	}
}

func fsyncDir(dir string) error {
	f, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}
