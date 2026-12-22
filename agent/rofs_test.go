package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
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
	s := roState(m[0], parseMounts(strings.NewReader(host)), dead, fstab)
	if s == nil {
		return "неизвестно"
	}
	return *s
}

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
		{"процесс 1 закрыт hidepid: неизвестно", "366 399 8:17 / /data ro,relatime - ext4 /dev/sdb1 ro", "", "неизвестно", false},
		{"агент без песочницы: свой rw - настоящий", "66 42 8:17 / /data rw,relatime - ext4 /dev/sdb1 ro", "", "err", false},
		{"на том же месте другое устройство", "366 399 8:17 / /data ro - ext4 /dev/sdb1 ro",
			"66 42 8:33 / /data rw - ext4 /dev/sdc1 ro", "неизвестно", false},
		{"снимок LVM: оба флага", "366 399 253:4 / /mnt/snap ro - xfs /dev/mapper/vg-snap ro,norecovery",
			"66 42 253:4 / /mnt/snap ro - xfs /dev/mapper/vg-snap ro,norecovery", "set", false},
		{"корень остался ro после загрузки", "30 1 8:1 / / ro,relatime - ext4 /dev/sda1 ro",
			"42 1 8:1 / / ro,relatime - ext4 /dev/sda1 ro", "boot", false},
		{"снимок, util-linux 2.41: ro только у суперблока", "36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro",
			"36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro", "неизвестно", false},
		{"раздел на устройстве ro сломался", "36 29 253:4 / /mnt/snap rw,relatime - ext4 /dev/mapper/vg-snap ro", "", "err", true},
		{"нет флагов суперблока", "30 1 8:1 / / ro,relatime - ext4 /dev/sda1 errors=remount-ro", "", "неизвестно", false},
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

// "" (пишется) и отсутствие поля (неизвестно) панель различает
func TestDiskRoJSON(t *testing.T) {
	rw := ""
	for _, c := range []struct {
		d    disk
		want string
	}{
		{disk{Mount: "/"}, `{"mount":"/","used":0,"total":0,"avail":0}`},
		{disk{Mount: "/", RO: &rw}, `{"mount":"/","used":0,"total":0,"avail":0,"ro":""}`},
	} {
		if b, _ := json.Marshal(c.d); string(b) != c.want {
			t.Errorf("%s, нужно %s", b, c.want)
		}
	}
}

// Ядра, где ext4 после сбоя в mountinfo остается rw (снято с 5.15): ядро загружено в 1000, раздел
// смонтирован на 537-й секунде, то есть в 1537
func TestExt4Shut(t *testing.T) {
	mk := func(t *testing.T, dev string, files map[string]string) string {
		root := t.TempDir()
		files["/proc/uptime"] = "600.00 1.00"
		files["/proc/77/stat"] = "77 (jbd2/" + dev + ") S 2 0 0 0 -1 2129984 0 0 0 0 0 1 0 0 20 0 1 0 53752 0 0"
		for p, body := range files {
			p = filepath.Join(root, p)
			if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(p, []byte(body+"\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.MkdirAll(filepath.Join(root, "/sys/dev/block"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink("../../devices/virtual/block/"+dev, filepath.Join(root, "/sys/dev/block/253:0")); err != nil {
			t.Skip("нет символических ссылок:", err)
		}
		return root
	}
	for _, c := range []struct{ name, count, fn, last, opt, comm, want string }{
		{"ошибок нет", "0", "", "0", "errors=remount-ro", "jbd2/dm-0-8", "пишется"},
		{"ошибка после монтирования, errors=remount-ro", "2", "__ext4_find_entry", "1540", "errors=remount-ro", "jbd2/dm-0-8", "закрыта"},
		{"старая ошибка: ФС с тех пор смонтировали заново", "5", "ext4_journal_check_start", "1530", "errors=remount-ro", "jbd2/dm-0-8", "пишется"},
		{"errors=continue: журнал отказал", "3", "ext4_journal_check_start", "1540", "errors=continue", "jbd2/dm-0-8", "закрыта"},
		{"errors=continue: просто ошибка", "1", "__ext4_find_entry", "1540", "errors=continue", "jbd2/dm-0-8", "неизвестно"},
		{"потока журнала не видно (hidepid, ФС без журнала)", "2", "__ext4_find_entry", "1540", "errors=remount-ro", "kworker/0:1", "неизвестно"},
		{"поток другого раздела", "2", "__ext4_find_entry", "1540", "errors=remount-ro", "jbd2/dm-01-8", "неизвестно"},
		{"старое ядро без last_error_func: там ставится флаг ro", "2", "-", "1540", "errors=remount-ro", "jbd2/dm-0-8", "пишется"},
		{"время не разобрать", "2", "__ext4_find_entry", "вчера", "errors=remount-ro", "jbd2/dm-0-8", "неизвестно"},
	} {
		ext4Seen = sync.Map{}
		files := map[string]string{
			"/sys/fs/ext4/dm-0/errors_count": c.count, "/sys/fs/ext4/dm-0/last_error_time": c.last,
			"/sys/fs/ext4/dm-0/last_error_func": c.fn, "/proc/fs/ext4/dm-0/options": "rw\n" + c.opt, "/proc/77/comm": c.comm,
		}
		if c.fn == "-" {
			delete(files, "/sys/fs/ext4/dm-0/last_error_func")
		}
		if got := shutWord(ext4Shut(mk(t, "dm-0", files), "253:0", time.Unix(1600, 0))); got != c.want {
			t.Errorf("%s: %s, нужно %s", c.name, got, c.want)
		}
	}

	// раздел целиком: ошибки на намеренно ro и сбой на пишущем
	for _, c := range []struct{ line, want string }{
		{"36 29 253:0 / /data ro,relatime - ext4 /dev/mapper/x ro", roAsked},
		{"36 29 253:0 / /data rw,relatime - ext4 /dev/mapper/x rw,errors=remount-ro", roError},
		{"36 29 253:0 / /data rw,relatime - xfs /dev/mapper/x rw", roNone},
	} {
		ext4Seen = sync.Map{}
		root := mk(t, "dm-0", map[string]string{
			"/sys/fs/ext4/dm-0/errors_count": "2", "/sys/fs/ext4/dm-0/last_error_time": "1540",
			"/sys/fs/ext4/dm-0/last_error_func": "__ext4_find_entry", "/proc/77/comm": "jbd2/dm-0-8",
			"/proc/fs/ext4/dm-0/options": "errors=remount-ro",
		})
		m := parseMounts(strings.NewReader(c.line))
		if got := writeState(root, m[0], m, false, "", time.Unix(1600, 0)); got == nil || *got != c.want {
			t.Errorf("%s: %v, нужно %q", c.line, got, c.want)
		}
	}
	// снимок: устройство ro, а mount поставил ro одному суперблоку
	root := t.TempDir()
	_ = os.MkdirAll(filepath.Join(root, "/sys/dev/block/253:0"), 0o755)
	_ = os.WriteFile(filepath.Join(root, "/sys/dev/block/253:0/ro"), []byte("1\n"), 0o644)
	m := parseMounts(strings.NewReader("36 29 253:0 / /snap rw,relatime - xfs /dev/mapper/x ro"))
	if got := writeState(root, m[0], m, false, "", time.Unix(1600, 0)); got != nil {
		t.Errorf("устройство ro: %q", *got)
	}

	// отказ журнала затерла следующая ошибка: запись от этого не вернулась
	ext4Seen = sync.Map{}
	root = mk(t, "nvme0n1p12", map[string]string{
		"/sys/fs/ext4/nvme0n1p12/errors_count": "3", "/sys/fs/ext4/nvme0n1p12/last_error_time": "1540",
		"/sys/fs/ext4/nvme0n1p12/last_error_func": "ext4_journal_check_start", "/proc/77/comm": "jbd2/nvme0n1p12",
		"/proc/fs/ext4/nvme0n1p12/options": "errors=continue",
	})
	for _, fn := range []string{"ext4_journal_check_start", "__ext4_find_entry"} {
		_ = os.WriteFile(filepath.Join(root, "/sys/fs/ext4/nvme0n1p12/last_error_func"), []byte(fn), 0o644)
		if got := shutWord(ext4Shut(root, "253:0", time.Unix(1600, 0))); got != "закрыта" {
			t.Errorf("%s: %s", fn, got)
		}
	}
}

func shutWord(b *bool) string {
	switch {
	case b == nil:
		return "неизвестно"
	case *b:
		return "закрыта"
	}
	return "пишется"
}
