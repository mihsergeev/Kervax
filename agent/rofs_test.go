package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
)

const rofsFstab = "# <fs> <mount> <type> <options>\nUUID=11111111-2222 / ext4 errors=remount-ro 0 1\n" +
	"/dev/sdb1 /data ext4 defaults 0 2\n"

func roOf(t *testing.T, self, host, fstab string, dead bool) string {
	t.Helper()
	m := parseMounts(strings.NewReader(self))
	if len(m) != 1 {
		t.Fatalf("строк: %d (%q)", len(m), self)
	}
	m[0].devRO = strings.Contains(self, "vg-snap")
	return roState(m[0], parseMounts(strings.NewReader(host)), dead, fstab)
}

const twoSubvols = "71 42 0:61 /@a /a ro - btrfs /dev/sdb1 ro,subvolid=256,subvol=/@a\n" +
	"72 42 0:61 /@b,c /b rw - btrfs /dev/sdb1 ro,subvolid=257,subvol=/@b,c\n"

// Строки сняты с настоящих ядер. self - пространство агента под ProtectSystem=strict (точка всегда
// ro), host - процесс 1.
func TestRoState(t *testing.T) {
	for _, c := range []struct {
		name, self, host, want string
		dead                   bool
	}{
		{"песочница: раздел пишется", "365 399 8:17 / /data ro,relatime shared:5 - ext4 /dev/sdb1 rw",
			"65 42 8:17 / /data rw,relatime shared:5 - ext4 /dev/sdb1 rw", "", false},
		{"ext4 до 6.15: ядро закрыло запись", "365 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro,errors=remount-ro",
			"65 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 ro,errors=remount-ro", "err", false},
		{"ext4 с 6.15: emergency_ro", "365 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 rw,errors=remount-ro,emergency_ro",
			"65 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 rw,errors=remount-ro,emergency_ro", "err", false},
		{"ext4 с 6.15: ошибка, пока раздел намеренно ro", "365 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro,emergency_ro",
			"65 42 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro,emergency_ro", "set", false},
		{"ext4 с 6.15: сбой, устройство тоже стало ro", "36 29 253:4 / /mnt/snap rw - ext4 /dev/mapper/vg-snap ro,emergency_ro",
			"36 29 253:4 / /mnt/snap rw - ext4 /dev/mapper/vg-snap ro,emergency_ro", "err", false},
		{"ext4 shutdown", "365 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 rw,shutdown", "", "err", false},
		{"btrfs: forced readonly", "372 399 0:61 / /data ro,relatime - btrfs /dev/sdb1 ro,ssd,subvolid=5,subvol=/",
			"72 42 0:61 / /data rw,relatime - btrfs /dev/sdb1 ro,ssd,subvolid=5,subvol=/", "err", false},
		{"xfs: остановка видна только по EIO", "368 399 8:17 / /data ro,relatime - xfs /dev/sdb1 rw,inode64",
			"68 42 8:17 / /data rw,relatime - xfs /dev/sdb1 rw,inode64", "err", true},
		{"mount -o ro", "366 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro",
			"66 42 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro", "set", false},
		{"bind-ro поверх rw", "367 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 rw",
			"67 42 8:17 / /data ro,relatime - ext4 /dev/sdb1 rw", "", false},
		{"zfs set readonly=on меняет один суперблок", "367 399 0:70 / /data ro,relatime - zfs tank/data ro,xattr",
			"67 42 0:70 / /data rw,relatime - zfs tank/data ro,xattr", "set", false},
		{"старый ntfs всегда ro", "367 399 8:17 / /data ro,relatime - ntfs /dev/sdb1 ro",
			"67 42 8:17 / /data rw,relatime - ntfs /dev/sdb1 ro", "set", false},
		{"процесс 1 закрыт hidepid: неизвестно", "366 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro", "", roUnknown, false},
		{"процесс 1 закрыт, песочница без strict: remount,ro руками до копии точки не доходит",
			"66 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 ro", "", roUnknown, false},
		{"процесс 1 закрыт, раздел пишется", "366 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 rw", "", "", false},
		{"агент без песочницы", "66 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 ro", "66 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 ro", "err", false},
		{"btrfs: remount,ro одного подтома, он сам", "71 42 0:61 /@a /a ro - btrfs /dev/sdb1 ro,subvolid=256,subvol=/@a", twoSubvols, "set", false},
		{"btrfs: remount,ro одного подтома, сосед", "72 42 0:61 /@b,c /b rw - btrfs /dev/sdb1 ro,subvolid=257,subvol=/@b,c", twoSubvols, roUnknown, false},
		{"btrfs: сбой, подтомов несколько", "72 42 0:61 /@b,c /b rw - btrfs /dev/sdb1 ro,subvolid=257,subvol=/@b,c",
			strings.Replace(twoSubvols, "/a ro", "/a rw", 1), "err", false},
		{"ФС смонтирована дважды, вторую точку держат ro", "72 42 8:17 / /data rw - ext4 /dev/sdb1 ro",
			"72 42 8:17 / /data rw - ext4 /dev/sdb1 ro\n73 42 8:17 / /srv/ro ro - ext4 /dev/sdb1 ro", roUnknown, false},
		{"сбой, а каталог раздела отдан через bind-ro", "72 42 8:17 / /data rw - ext4 /dev/sdb1 ro",
			"72 42 8:17 / /data rw - ext4 /dev/sdb1 ro\n73 42 8:17 /www /srv/www ro - ext4 /dev/sdb1 ro", "err", false},
		{"сбой, рядом ro другой раздел", "72 42 8:17 / /data rw - ext4 /dev/sdb1 ro",
			"72 42 8:17 / /data rw - ext4 /dev/sdb1 ro\n73 42 8:33 / /iso ro - ext4 /dev/sdc1 ro", "err", false},
		{"на том же месте другое устройство", "366 399 8:17 / /data ro - ext4 /dev/sdb1 ro",
			"66 42 8:33 / /data rw - ext4 /dev/sdc1 ro", roUnknown, false},
		{"снимок LVM: оба флага", "366 399 253:4 / /mnt/snap ro - xfs /dev/mapper/vg-snap ro,norecovery",
			"66 42 253:4 / /mnt/snap ro - xfs /dev/mapper/vg-snap ro,norecovery", "set", false},
		{"корень остался ro после загрузки", "30 1 8:1 / / ro,relatime - ext4 /dev/sda1 ro",
			"42 1 8:1 / / ro,relatime - ext4 /dev/sda1 ro", "boot", false},
		{"снимок, util-linux 2.41: ro только у суперблока", "36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro",
			"36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro", roUnknown, false},
		{"раздел на устройстве ro сломался", "36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro", "", "err", true},
		{"нет флагов суперблока", "30 1 8:1 / / ro,relatime - ext4 /dev/sda1 errors=remount-ro", "", roUnknown, false},
	} {
		if got := roOf(t, c.self, c.host, rofsFstab, c.dead); got != c.want {
			t.Errorf("%s: %q, нужно %q", c.name, got, c.want)
		}
	}
}

func TestRootMeantReadOnly(t *testing.T) {
	line := "42 1 8:1 / / ro,relatime - ext4 /dev/sda1 ro"
	for _, fstab := range []string{
		"/dev/sda1 / ext4 ro,noatime 0 1\n", // так и задумано
		"",                                  // нет записи (образ только для чтения)
		"# /dev/sda1 / ext4 defaults 0 1\n",
	} {
		if got := roOf(t, line, line, fstab, false); got != "set" {
			t.Errorf("fstab %q: %q", fstab, got)
		}
	}
}

func TestParseMounts(t *testing.T) {
	m := parseMounts(strings.NewReader("кривая строка\n1 2 8:1 / /a rw - ext4\n" +
		"65 42 8:17 / /mnt/my\\040disk\\134x rw,relatime shared:5 master:2 - ext4 /dev/mapper/vg\\040a rw,errors=remount-ro\n" +
		"66 42 8:18 / /mnt/a\\04 rw - xfs /dev/sdc1 rw\n"))
	if len(m) != 2 {
		t.Fatalf("%+v", m)
	}
	if m[0].mount != `/mnt/my disk\x` || m[0].src != "/dev/mapper/vg a" || m[0].fs != "ext4" || m[0].ro {
		t.Errorf("пути: %+v", m[0])
	}
	if m[1].mount != `/mnt/a\04` {
		t.Errorf("обрывок escape: %q", m[1].mount)
	}
}

// Остановленная XFS не отвечает на stat: номер устройства берем из mountinfo, иначе два ее маунта
// были бы двумя разделами, а сама она пропала бы из отчета
func TestXfsDead(t *testing.T) {
	if !xfsDead("xfs", syscall.EIO) || xfsDead("xfs", syscall.EACCES) || xfsDead("ext4", syscall.EIO) || xfsDead("xfs", nil) {
		t.Error("остановка XFS - только EIO")
	}
	for s, want := range map[string]uint64{"8:1": 0x801, "259:3": 0x10303, "253:300": 0x10fd2c, "": 0, "x:1": 0} {
		if got := devNum(s); got != want {
			t.Errorf("%s: %#x, нужно %#x", s, got, want)
		}
	}
}

// "" - это "пишется" и уходит всегда: поля нет только у агента до 2.82
func TestDiskRoJSON(t *testing.T) {
	if b, _ := json.Marshal(disk{Mount: "/"}); string(b) != `{"mount":"/","used":0,"total":0,"avail":0,"ro":""}` {
		t.Errorf("%s", b)
	}
}

// Какая точка представляет ФС и чье у нее состояние
func TestDiskMounts(t *testing.T) {
	eio := map[uint64]bool{devNum("8:49"): true}
	for _, c := range []struct {
		name, info string
		dev        map[string]string // что видно по пути
		want       []string
	}{
		{"здоровый диск поверх сломанного", "30 1 8:1 / / rw - ext4 /dev/sda1 rw\n" +
			"65 30 8:17 / /data rw - ext4 /dev/sdb1 ro\n66 65 8:33 / /data rw - ext4 /dev/sdc1 rw",
			map[string]string{"/": "8:1", "/data": "8:33"}, []string{"/ 8:1", "/data 8:33"}},
		{"сломанный поверх здорового", "65 30 8:33 / /data rw - ext4 /dev/sdc1 rw\n66 65 8:17 / /data rw - ext4 /dev/sdb1 ro",
			map[string]string{"/data": "8:17"}, []string{"/data 8:17"}},
		{"остановленная XFS поверх здоровой", "65 30 8:33 / /data rw - ext4 /dev/sdc1 rw\n66 65 8:49 / /data rw - xfs /dev/sdd1 rw",
			map[string]string{"/data": "8:49"}, []string{"/data 8:49 остановлена"}},
		{"остановленная XFS под здоровой", "65 30 8:49 / /data rw - xfs /dev/sdd1 rw\n66 65 8:33 / /data rw - ext4 /dev/sdc1 rw",
			map[string]string{"/data": "8:33"}, []string{"/data 8:33"}},
		{"поверх смонтирован btrfs: номер по пути свой", "65 30 8:17 / /data rw - ext4 /dev/sdb1 ro\n66 65 0:61 / /data rw - btrfs /dev/sdc1 rw,subvolid=5,subvol=/",
			map[string]string{"/data": "0:77"}, []string{"/data 0:61"}},
		{"родителя накрыли другой ФС", "65 30 8:17 / /srv/a rw - ext4 /dev/sdb1 ro\n66 30 0:61 / /srv/b rw - btrfs /dev/sdc1 ro\n67 30 0:50 / /srv rw - tmpfs t rw",
			map[string]string{"/srv/a": "0:50", "/srv/b": "0:50"}, nil},
		{"bind раньше самой ФС", "65 30 8:33 / /srv rw - ext4 /dev/sdc1 rw\n66 65 8:17 /www /srv/www rw - ext4 /dev/sdb1 ro\n67 30 8:17 / /data ro - ext4 /dev/sdb1 ro",
			map[string]string{"/srv": "8:33", "/srv/www": "8:17", "/data": "8:17"}, []string{"/srv 8:33", "/data 8:17"}},
		{"bind позже, и ФС смонтирована дважды", "65 30 8:17 / /data rw - ext4 /dev/sdb1 rw\n66 30 8:17 /www /srv/www rw - ext4 /dev/sdb1 rw\n67 30 8:17 / /two rw - ext4 /dev/sdb1 rw",
			map[string]string{"/data": "8:17", "/srv/www": "8:17", "/two": "8:17"}, []string{"/data 8:17"}},
		{"только bind (контейнер)", "65 30 8:17 /lxc/a / rw - ext4 /dev/sdb1 rw\n66 65 8:17 /lxc/b /b rw - ext4 /dev/sdb1 rw",
			map[string]string{"/": "8:17", "/b": "8:17"}, []string{"/ 8:17"}},
		{"подтомы btrfs - отдельные разделы, bind внутрь - нет", "65 30 0:61 /@ / rw - btrfs /dev/sdb1 rw,subvolid=256,subvol=/@\n" +
			"66 65 0:61 /@home /home rw - btrfs /dev/sdb1 rw,subvolid=257,subvol=/@home\n67 65 0:61 /@/opt/x /opt/x rw - btrfs /dev/sdb1 rw,subvolid=256,subvol=/@",
			map[string]string{"/": "0:70", "/home": "0:71", "/opt/x": "0:70"}, []string{"/ 0:61", "/home 0:61"}},
		{"точка недоступна", "65 30 8:17 / /data rw - ext4 /dev/sdb1 rw", nil, nil},
	} {
		m, dead := diskMounts(parseMounts(strings.NewReader(c.info)), func(p string) (uint64, error) {
			d, ok := c.dev[p]
			if !ok {
				return 0, syscall.EACCES
			}
			if n := devNum(d); !eio[n] {
				return n, nil
			}
			return 0, syscall.EIO
		})
		var got []string
		for i, e := range m {
			w := e.mount + " " + e.dev
			if dead[i] {
				w += " остановлена"
			}
			got = append(got, w)
		}
		if !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: %q, нужно %q", c.name, got, c.want)
		}
	}
}

// Ядра, где ext4 после сбоя в mountinfo остается rw: ошибки в суперблоке - повод спросить само ядро, а
// не ответ. Ни часы, ни время монтирования ни на что не влияют
func TestExt4Shut(t *testing.T) {
	mk := func(t *testing.T, count, kernel, journal string) string {
		root := t.TempDir()
		for p, body := range map[string]string{"/sys/fs/ext4/dm-0/errors_count": count, "/proc/sys/kernel/osrelease": kernel,
			"/sys/fs/ext4/dm-0/journal_task": journal, "/sys/dev/block/x": ""} {
			p = filepath.Join(root, p)
			if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(p, []byte(body+"\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.Symlink("../../devices/virtual/block/dm-0", filepath.Join(root, "/sys/dev/block/253:0")); err != nil {
			t.Skip("нет символических ссылок:", err)
		}
		return root
	}
	const k515, k612 = "5.15.0-208-generic", "6.12.90+deb13-amd64"
	for _, c := range []struct{ name, count, kernel, dev, want string }{
		{"ошибок нет", "0", k612, "253:0", ""},
		{"ошибки были", "2", k612, "253:0", "dm-0"},
		{"ошибки были, старое ядро", "2", k515, "253:0", "dm-0"},
		{"ядро с emergency_ro говорит само", "2", "6.15.0-1-generic", "253:0", ""},
		{"и новее", "2", "7.0.0-48-generic", "253:0", ""},
		{"счетчика нет", "", k612, "253:0", ""},
		{"устройства в sysfs нет", "2", k612, "253:9", ""},
	} {
		if got := ext4Doubt(mk(t, c.count, c.kernel, "77"), c.dev); got != c.want {
			t.Errorf("%s: %q", c.name, got)
		}
	}

	eio := &os.PathError{Op: "sync", Err: syscall.EIO}
	openEIO, denied := &os.PathError{Op: "open", Err: syscall.EIO}, &os.PathError{Op: "open", Err: syscall.EACCES}
	const (
		mounted = "EXT4-fs (dm-0): mounted filesystem with ordered data mode. Opts: errors=remount-ro. Quota mode: none."
		again   = "EXT4-fs (dm-0): warning: mounting fs with errors, running e2fsck is recommended"
		failed  = "EXT4-fs error (device dm-0): __ext4_find_entry:1663: inode #2: comm ls: reading directory lblock 0"
		shut    = "EXT4-fs (dm-0): Remounting filesystem read-only"
		aborted = "EXT4-fs error (device dm-0): ext4_journal_check_start:83: comm touch: Detected aborted journal"
		other   = "EXT4-fs (dm-01): Remounting filesystem read-only"
	)
	for _, c := range []struct {
		name, kernel, journal string
		err                   error
		log                   []string
		want                  string
	}{
		{"6.12: живая", k612, "77", nil, nil, roNone},
		{"6.12: закрыта", k612, "77", eio, []string{mounted, shut}, roError},
		{"6.12: закрыта, строки уже вытеснены", k612, "77", eio, nil, roError},
		{"fsync отказал из-за диска, ФС ядро не закрывало", k612, "77", eio, []string{again, mounted, failed}, roUnknown},
		{"остановлена вызовом shutdown", k612, "77", eio, []string{mounted, "EXT4-fs (dm-0): shut down requested (1)"}, roError},
		{"6.15: EROFS", k612, "77", &os.PathError{Op: "sync", Err: syscall.EROFS}, nil, roError},
		{"6.12: закрылась раньше, чем агент ее увидел: каталог не открыть", k612, "77", openEIO, []string{mounted, shut}, roError},
		{"6.12: каталог не прочитать, но ядро ФС не закрывало", k612, "77", openEIO, []string{mounted}, roUnknown},
		{"каталог не прочитать, в журнале ядра пусто", k612, "77", openEIO, nil, roUnknown},
		{"корень раздела 0700: закрыта", k612, "77", denied, []string{mounted, shut}, roError},
		{"корень раздела 0700: живая", k612, "77", denied, []string{mounted, failed}, roNone},
		{"корень раздела 0700: не узнать", k612, "77", denied, nil, roUnknown},
		{"диск завис", k612, "77", os.ErrDeadlineExceeded, []string{mounted}, roUnknown},
		{"5.15: ошибка, errors=continue", k515, "77", nil, []string{mounted, failed}, roNone},
		{"5.15: закрыта", k515, "77", nil, []string{mounted, failed, shut, failed}, roError},
		{"5.15: оборван журнал ФС", k515, "77", nil, []string{mounted, aborted}, roError},
		{"5.15: закрыта, строка о монтировании вытеснена", k515, "77", nil, []string{shut}, roError},
		{"5.15: смонтирована заново со старой ошибкой", k515, "77", nil, []string{mounted, failed, shut, again, mounted}, roNone},
		{"5.15: то же, строку mounted ядро придержало", k515, "77", nil, []string{shut, again}, roNone},
		{"5.15: закрылся другой раздел", k515, "77", nil, []string{mounted, other}, roNone},
		{"5.15: ничего о разделе не осталось", k515, "77", nil, []string{other}, roUnknown},
		{"5.15: ФС без журнала пишет и после ошибки", k515, "<none>", nil, []string{mounted, shut}, roNone},
		{"6.1: ошибка, пока раздел намеренно ro, потом remount,rw", "6.1.0-59-amd64", "77", nil, []string{mounted, failed, again}, roNone},
	} {
		got := ext4Shut(mk(t, "2", c.kernel, c.journal), "dm-0", "/data", func(string) error { return c.err }, func(each func(string)) bool {
			for _, m := range c.log {
				each(m + "\n SUBSYSTEM=block\n")
			}
			return true
		})
		if got != c.want {
			t.Errorf("%s: %q, нужно %q", c.name, got, c.want)
		}
	}
	if got := ext4Shut(mk(t, "2", k515, "77"), "dm-0", "/data", func(string) error { return nil }, func(each func(string)) bool {
		each(shut)
		return false
	}); got != roUnknown {
		t.Errorf("журнал ядра прочитан не весь: %q", got)
	}

	// раздел целиком: пробуем только rw-суперблок ext4 с ошибками, и ответ пробы - ответ раздела
	root, dir := mk(t, "2", k612, "77"), t.TempDir()
	for _, c := range []struct{ line, want string }{
		{"36 29 253:0 / /нет ro,relatime - ext4 /dev/mapper/x ro", roAsked},
		{"36 29 253:0 / /нет rw,relatime - xfs /dev/mapper/x rw", roNone},
		{"36 29 253:0 / /нет rw,relatime - ext4 /dev/mapper/x rw", roUnknown},
		{"36 29 253:0 / " + dir + " rw,relatime - ext4 /dev/mapper/x rw", roNone}, // живая со старой ошибкой
	} {
		m := parseMounts(strings.NewReader(c.line))
		if got := writeState(root, m[0], m, false, ""); got != c.want {
			t.Errorf("%s: %q, нужно %q", c.line, got, c.want)
		}
	}
	// снимок: устройство ro, а mount поставил ro одному суперблоку
	root = t.TempDir()
	_ = os.MkdirAll(filepath.Join(root, "/sys/dev/block/253:0"), 0o755)
	_ = os.WriteFile(filepath.Join(root, "/sys/dev/block/253:0/ro"), []byte("1\n"), 0o644)
	m := parseMounts(strings.NewReader("36 29 253:0 / /snap rw,relatime - xfs /dev/mapper/x ro"))
	if got := writeState(root, m[0], m, false, ""); got != roUnknown {
		t.Errorf("устройство ro: %q", got)
	}
}

// Прошлый fsync так и не вернулся (диск завис): второй не запускаем, отчет не ждет
func TestFsyncDirBusy(t *testing.T) {
	dir := t.TempDir()
	fsyncBusy.Store(dir, true)
	if err := fsyncDir(dir); err != os.ErrDeadlineExceeded {
		t.Error(err)
	}
	fsyncBusy.Delete(dir)
	if err := fsyncDir(dir); err != nil {
		t.Error(err)
	}
	if _, busy := fsyncBusy.Load(dir); busy {
		t.Error("отметка осталась")
	}
	if err := fsyncDir(filepath.Join(dir, "нет")); !os.IsNotExist(err) {
		t.Error(err)
	}
}
