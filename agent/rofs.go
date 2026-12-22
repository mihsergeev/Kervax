package main

import (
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
// ничего не теряет. Флаг точки берем из /proc/1/mountinfo: в пространстве самого агента
// ProtectSystem=strict делает ro все точки. Исключение: устройство само только для чтения (снимок LVM,
// вторичный DRBD, образ), и mount из util-linux 2.41 ставит ro одному суперблоку (devRO). Две ФС в mountinfo о сбое молчат: XFS (xfsDead) и ext4 на
// части ядер (ext4Shut).
const (
	roNone   = ""     // пишется
	roError  = "err"  // запись закрыло ядро
	roBoot   = "boot" // корень так и не стал rw, хотя в /etc/fstab он не ro
	roAsked  = "set"  // смонтирован только для чтения
	fstabMax = 1 << 20
)

// ФС, которые при сбое закрывает само ядро. У zfs readonly=on меняет один суперблок, старый драйвер
// ntfs всегда ro: у них пара "точка rw, суперблок ro" ничего не значит.
var roByKernelFS = map[string]bool{
	"ext2": true, "ext3": true, "ext4": true, "xfs": true, "btrfs": true,
	"f2fs": true, "jfs": true, "reiserfs": true,
}

type mountEnt struct {
	dev, mount, fs, src string // dev - "8:1"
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
		e := mountEnt{dev: h[2], mount: unescapeMount(h[4]), fs: t[0], src: unescapeMount(t[1]), super: optSet(t[len(t)-1])}
		e.ro = optSet(h[5])["ro"]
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

// roState - что с записью на раздел; nil - неизвестно (для панели это не алерт и не отбой).
// host - точки монтирования процесса 1, dead - ФС остановлена, хотя в mountinfo этого нет.
func roState(e mountEnt, host []mountEnt, dead bool, fstab string) *string {
	is := func(s string) *string { return &s }
	// ext4 с ядра 6.15 флаг суперблока при ошибке не ставит, а пишет в опции emergency_ro
	if dead || e.super["emergency_ro"] || e.super["shutdown"] {
		return is(roError)
	}
	if !e.super["ro"] {
		if !e.super["rw"] {
			return nil
		}
		return is(roNone)
	}
	pointRO, known := e.ro, !e.ro // rw песочница не добавляет: такому флагу верим и у себя
	for _, h := range host {
		if h.mount == e.mount && h.dev == e.dev {
			pointRO, known = h.ro, true // точка поверх точки: видна последняя
		}
	}
	switch {
	case !known, !pointRO && e.devRO:
		return nil // /proc/1 закрыт (hidepid) или устройство ro: сбой это или так смонтировали, не узнать
	case !pointRO && roByKernelFS[e.fs]:
		return is(roError)
	case e.mount == "/" && fstabRootRW(fstab):
		return is(roBoot)
	}
	return is(roAsked)
}

// writeState - roState с тем, чего в mountinfo не видно: устройство ro и отказ ext4.
func writeState(root string, e mountEnt, host []mountEnt, dead bool, fstab string, now time.Time) *string {
	e.devRO = e.super["ro"] && deviceRO(root, e)
	st := roState(e, host, dead, fstab)
	// ошибки копит и раздел, который смонтировали ro намеренно: судим по ним, только пока суперблок rw
	if st != nil && *st == roNone && strings.HasPrefix(e.fs, "ext") && e.super["rw"] {
		if shut := ext4Shut(root, e.dev, now); shut == nil {
			return nil
		} else if *shut {
			return roState(e, host, true, fstab)
		}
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

// ext4Shut - ext4 закрыла запись, а mountinfo показывает rw. С ядра 6.12 (и в стабильных 5.15.168+,
// 6.1.113+, 6.6.57+) флаг ro при ошибке не ставится, а emergency_ro появился только в 6.15. Остается
// sysfs: ошибка после монтирования и errors=remount-ro, при errors=continue - отказ журнала. Счетчик
// ошибок хранится на диске и переживает перемонтирование, поэтому время последней ошибки сверяем с
// запуском потока jbd2: он живет, пока ФС смонтирована. nil - не узнать.
func ext4Shut(root, dev string, now time.Time) *bool {
	is := func(b bool) *bool { return &b }
	link, err := os.Readlink(filepath.Join(root, "/sys/dev/block", dev))
	if err != nil {
		return is(false)
	}
	name := filepath.Base(link)
	read := func(path ...string) string {
		b, _ := os.ReadFile(filepath.Join(append([]string{root}, path...)...))
		return strings.TrimSpace(string(b))
	}
	fn := read("/sys/fs/ext4", name, "last_error_func")
	if n := read("/sys/fs/ext4", name, "errors_count"); n == "" || n == "0" || fn == "" {
		return is(false) // ошибок нет или ядро старое: там флаг ro ставится
	}
	last, err := strconv.ParseInt(read("/sys/fs/ext4", name, "last_error_time"), 10, 64)
	start := jbd2Start(root, name)
	up, err2 := strconv.ParseFloat(strings.SplitN(read("/proc/uptime")+" ", " ", 2)[0], 64)
	if err != nil || err2 != nil || start == 0 {
		return nil
	}
	key := name + ":" + strconv.FormatUint(start, 10)
	if _, ok := ext4Seen.Load(key); ok {
		return is(true)
	}
	mounted := float64(now.Unix()) - up + float64(start)/clkTck
	if float64(last) <= mounted+2 { // секунды и округление
		return is(false)
	}
	for _, o := range strings.Fields(read("/proc/fs/ext4", name, "options")) {
		if o == "errors=remount-ro" {
			fn = "ext4_journal_check_start"
		}
	}
	if fn != "ext4_journal_check_start" {
		return nil // errors=continue: ошибка была, но пишет ли ФС дальше, отсюда не видно
	}
	ext4Seen.Store(key, true)
	return is(true)
}

// при errors=continue отказ журнала в sysfs затирает следующая ошибка, а запись вернет только новое
// монтирование
var ext4Seen sync.Map

// jbd2Start - когда запущен поток журнала раздела, в тиках от загрузки. Имя потока обрезано до 15 знаков.
func jbd2Start(root, name string) uint64 {
	comms, _ := filepath.Glob(filepath.Join(root, "/proc/[0-9]*/comm"))
	for _, p := range comms {
		b, _ := os.ReadFile(p)
		c := strings.TrimSpace(string(b))
		if want := "jbd2/" + name + "-"; !strings.HasPrefix(c, want) && !(len(c) == 15 && strings.HasPrefix(want, c)) {
			continue
		}
		b, _ = os.ReadFile(filepath.Join(filepath.Dir(p), "stat"))
		_, rest, _ := strings.Cut(string(b), ") ")
		if f := strings.Fields(rest); len(f) > 19 {
			n, _ := strconv.ParseUint(f[19], 10, 64)
			return n
		}
	}
	return 0
}
