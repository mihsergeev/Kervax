// Без post-quantum ключа (X25519MLKEM768) в TLS ClientHello, как у агента на Go 1.22:
// с ним рукопожатие разрастается до двух пакетов, а ноды в РФ стоят за DPI, который
// рвет соединения по мелочам. По go.mod это и так умолчание, директива держит его
// явно - на случай, если go.mod поднимут.
//go:debug tlsmlkem=0

// Kervax agent — собирает метрики локально и шлёт их НАРУЖУ на панель по HTTPS.
// Чистый Go (без cgo) → статический бинарь, ноль зависимостей на сервере.
// Панель не имеет доступа к серверу: агент только POST-ит метрики своим токеном.
package main

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const version = "2.84"

// Публичный ключ для проверки подписи релизов агента (Ed25519, base64).
// ПУСТО по умолчанию → самообновление ВЫКЛЮЧЕНО (агент никогда не заменяет себя).
// Значение инжектится при сборке: go build -ldflags "-X main.updatePubKeyB64=<pub>"
// (панель берёт его из KERVAX_AGENT_PUBKEY, релиз — из agent-signing/kervax-agent.pub).
// Приватная половина живёт ОФЛАЙН и никогда не попадает на панель — даже взломанная
// панель не подделает подпись. См. agent-signing/ и README.
var updatePubKeyB64 = ""

// Причина последнего отказа самообновления — уходит в отчёт, чтобы её было видно
// в панели, а не только в journalctl конкретной ноды. Самая частая причина —
// панель собрана НЕ с тем пубключом, которым подписан релиз.
var (
	lastUpdateError atomic.Value // string
	rejectedVersion atomic.Value // string — отвергнута ОКОНЧАТЕЛЬНО, больше не пробуем
	updateRetryAt   atomic.Value // time.Time — не раньше этого момента после временной неудачи
	updateLaterFor  atomic.Value // string — версия, отказ которой ждет своей паузы (laterError)
	// func() bool - причина отказа ушла, паузу можно не ждать (nil - ждать целиком)
	updateLaterReady atomic.Value
	updateLaterAt    atomic.Value // time.Time — до этого момента ее не пробуем; другие версии - сразу
)

// разделы меньше этого не мониторим (мелкая системщина: /boot и т.п.)
const minDiskBytes = 2 << 30 // 2 ГиБ

// host:port панели — цель UDP-«дозвона» для выбора адреса-источника (локального IP)
var dialTarget string

// agentProxy - хост:порт прокси до панели (без логина и пароля), "" - напрямую
var agentProxy string

// dialTargetFromURL — host:port из URL панели (порт по схеме, если не задан).
func lastUpdateErrorText() string {
	v, _ := lastUpdateError.Load().(string)
	// панель принимает 300 символов; режем по символам, а не по байтам: кириллица вдвое
	// длиннее в байтах, и срез по байтам обрывал текст на середине и посреди буквы
	if r := []rune(v); len(r) > 300 {
		v = string(r[:300])
	}
	return v
}

func dialTargetFromURL(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" {
		return ""
	}
	port := u.Port()
	if port == "" {
		if u.Scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	return net.JoinHostPort(u.Hostname(), port)
}

// localIP — адрес, которым агент дотягивается до панели. UDP-Dial не шлёт пакетов,
// но ядро выбирает исходящий интерфейс/адрес по таблице маршрутизации.
func localIP() string {
	if dialTarget == "" {
		return ""
	}
	c, err := net.Dial("udp", dialTarget)
	if err != nil {
		return ""
	}
	defer c.Close()
	if a, ok := c.LocalAddr().(*net.UDPAddr); ok {
		return a.IP.String()
	}
	return ""
}

type disk struct {
	Mount      string `json:"mount"`
	Used       uint64 `json:"used"`
	Total      uint64 `json:"total"`
	Avail      uint64 `json:"avail"`                 // доступно не-root процессам: без резерва ext4
	Inodes     uint64 `json:"inodes,omitempty"`      // всего inode; 0 - у ФС их нет (btrfs)
	InodesUsed uint64 `json:"inodes_used,omitempty"` // занято inode
	// 2.82: только чтение (rofs.go): "" - пишется, err, boot, set, unk - не узнать
	RO  string `json:"ro"`
	Dev string `json:"dev,omitempty"` // чем смонтирован и какая ФС - только когда не пишется
	FS  string `json:"fs,omitempty"`
}

type report struct {
	Hostname     string        `json:"hostname"`
	OS           string        `json:"os"`
	AgentVersion string        `json:"agent_version"`
	CPUModel     string        `json:"cpu_model"` // напр. «AMD Ryzen 9 7900X3D»
	IsVM         bool          `json:"is_vm"`     // виртуалка ли (hypervisor-флаг/DMI)
	Virt         string        `json:"virt"`      // тип гипервизора: Hyper-V/KVM/VMware/… ('' = железо)
	LocalIP      string        `json:"local_ip"`
	Proxy        string        `json:"proxy,omitempty"` // хост:порт прокси до панели, без логина: адрес соединения тогда не адрес ноды
	Uptime       int64         `json:"uptime_seconds"`
	CPUPercent   float64       `json:"cpu_percent"`
	MemUsed      uint64        `json:"mem_used"`
	MemTotal     uint64        `json:"mem_total"`
	SwapUsed     uint64        `json:"swap_used"`
	SwapTotal    uint64        `json:"swap_total"`
	Load         []float64     `json:"load"`
	Disks        []disk        `json:"disks"`
	DBEngines    []string      `json:"db_engines,omitempty"`   // СУБД на ноде (нужен дамп, не файловый снапшот)
	Services     []serviceInfo `json:"services,omitempty"`     // прикладные метрики (очереди RabbitMQ и т.п.)
	WebServices  []webService  `json:"web_services,omitempty"` // веб-серверы/прокси (nginx/envoy/…) + сайты
	DBStats      []dbStat      `json:"db_stats,omitempty"`     // инвентарь СУБД: базы, размеры, логины (root-хелпер dbstat-setup)
	// Сроки того, на чём кластер молча умирает: PKI control-plane, kubeconfig'и,
	// сертификат kubelet, TLS-секреты и креды Flux. Считает root-хелпер
	// kubeexpiry-setup, агент только читает готовые даты — ни ключей, ни токенов
	// он не видит. Flux — состояния Ready: срок можно проспать, а токен отозвать.
	KubeExpiry []kubeExpiry `json:"kube_expiry,omitempty"`
	Flux       []fluxState  `json:"flux,omitempty"`
	// результаты локальных проверок сайтов (панель до них не дотягивается сама)
	SiteProbes    []siteProbeResult `json:"site_probes,omitempty"`
	Links         []linkResult      `json:"links,omitempty"` // связь с другими серверами (links.go)
	NetRx         float64           `json:"net_rx"`          // байт/сек
	NetTx         float64           `json:"net_tx"`
	DiskRead      float64           `json:"disk_read"`       // байт/сек, чтение с дисков
	DiskWrite     float64           `json:"disk_write"`      // байт/сек, запись на диски
	DiskReadIOPS  float64           `json:"disk_read_iops"`  // операций чтения/сек
	DiskWriteIOPS float64           `json:"disk_write_iops"` // операций записи/сек
	// разбивка CPU по состояниям, % (для стек-графика)
	CPUCores  int     `json:"cpu_cores"`
	CPUUser   float64 `json:"cpu_user"`
	CPUSystem float64 `json:"cpu_system"`
	CPUIowait float64 `json:"cpu_iowait"`
	CPUIrq    float64 `json:"cpu_irq"`
	// per-core загрузка + частота/температура/троттлинг (null-поля = датчика нет, напр. VM)
	CPUCoresPct []float64 `json:"cpu_cores_pct"`
	CPUFreqMHz  *float64  `json:"cpu_freq"`     // средняя частота, МГц
	CPUTemp     *float64  `json:"cpu_temp"`     // температура CPU, °C
	CPUThrottle *float64  `json:"cpu_throttle"` // тепловых троттлингов за интервал
	OOMKill     *float64  `json:"oom_kill"`     // OOM-киллов за интервал (нехватка памяти)
	OOMVictim   string    `json:"oom_victim"`   // имя последнего OOM-убитого процесса (kmsg)
	// 2.42: сам счетчик ядра. Дельта за интервал терялась: на OOM цикл агента висит, вотчдог
	// его перезапускает, и убийство попадает между двумя процессами. Рост считает панель
	OOMTotal *uint64 `json:"oom_total,omitempty"`
	// память, байты (панель считает %): used=total-avail, cache=buffers+cached, free
	MemCached uint64 `json:"mem_cached"`
	MemFree   uint64 `json:"mem_free"`
	// swap-активность (байт/сек) + детальная разбивка памяти (байты)
	SwapIn  float64 `json:"swap_in"`  // подкачано с диска
	SwapOut float64 `json:"swap_out"` // вытеснено на диск
	// 2.58: major faults ноды в секунду - страницы, которые пришлось читать с диска. Когда swap
	// уже забит, своп почти стоит, а память все равно кончилась: ядро выкидывает код и кэш
	// процессов и тут же читает их снова. Так зависал сервер с двумя сборками Gradle: swap_in
	// 170 КБ/с, а major faults больше тысячи в секунду. nil - первый отчет после запуска
	MajFlt       *float64 `json:"majflt,omitempty"`
	MemSlab      uint64   `json:"mem_slab"`      // память ядра (slab-аллокатор)
	MemDirty     uint64   `json:"mem_dirty"`     // «грязные» страницы (ждут записи)
	MemWriteback uint64   `json:"mem_writeback"` // активно пишутся на диск
	// разбивка по интерфейсам/устройствам (для overlay-графиков)
	NetIfaces []ifaceRate `json:"net_ifaces"` // rx/tx по каждому NIC, байт/сек
	DiskDevs  []devRate   `json:"disk_devs"`  // %util/await/°C по каждому диску
	// топ-процессы (снапшот): по CPU и по памяти
	TopCPU []procStat `json:"top_cpu"`
	TopMem []procStat `json:"top_mem"`
	// кто ест CPU группами: одинаковые процессы одного владельца (контейнер, под, юнит)
	// складываются, и видно, сколько из них давно крутят ядро вхолостую
	CPUGroups []cpuGroup `json:"cpu_groups,omitempty"`
	// кто пишет на диск за последний час: контейнеры, поды и юниты systemd по io.stat их cgroup
	DiskWriters   []ioWriter `json:"disk_writers,omitempty"`
	DiskWritersV1 bool       `json:"disk_writers_v1,omitempty"` // cgroup v1: отложенная запись в счетчики не попадает
	// контейнеры, поды и юниты у своего лимита памяти: давление и major faults их cgroup. Без
	// omitempty: пустой список - "никого у лимита", поля нет - агент старый
	MemLimits []memLimit `json:"mem_limits"`
	// кто качает трафик за последний час: контейнеры и поды по счетчикам их сетевого пространства
	NetUsers []netUser `json:"net_users,omitempty"`
	// видеокарты NVIDIA на шине PCI (2.36): по ним панель просит helper gpu-setup и видит потерянную карту
	GPUPCI []gpuPCI `json:"gpu_pci,omitempty"`
	// LLM-сервисы (vLLM, SGLang, TEI) и их метрики за последние минуты (2.36)
	LLM []llmInfo `json:"llm,omitempty"`
	// таблица conntrack + сокеты (мгновенные значения)
	ConntrackCount float64 `json:"conntrack_count"`
	ConntrackMax   float64 `json:"conntrack_max"`
	SockUsed       float64 `json:"sock_used"`   // всего сокетов (v4)
	SockTCP        float64 `json:"sock_tcp"`    // TCP inuse (v4+v6)
	SockTW         float64 `json:"sock_tcp_tw"` // TCP time-wait (v4)
	SockUDP        float64 `json:"sock_udp"`    // UDP inuse (v4+v6)
	// самодиагностика прав, зависящих от systemd-ЮНИТА (не от бинаря — OTA юнит не
	// меняет). Панель по ним подсказывает, что дописать в юнит на ноде. Расширяемо:
	// новая фича, требующая юнита → новый ключ здесь + в install.sh + в реестре панели.
	Caps map[string]bool `json:"caps,omitempty"`
	// 2.83: источники (backup, clock, disks, llm, services), которые молчат дольше staleKeep или с самого
	// старта агента. Их данных в отчете нет или они старые: по ним нельзя ни закрывать, ни открывать
	Uncollected []string `json:"uncollected,omitempty"`

	// Почему не поехало самообновление. Агент отказывает безопасно — но раньше
	// молча: причина оставалась в journalctl ноды, а панель показывала лишь
	// «цель 2.0 / версия 1.99» без объяснений. Самая частая причина — панель
	// собрана НЕ с тем пубключом, которым подписан релиз; на парке в десятки
	// нод искать это по логам каждой ноды невозможно.
	UpdateError string `json:"update_error,omitempty"`
	// 2.74: идет слив перед exec обновления - панель новых команд не выдает (они ждут в очереди)
	Draining bool `json:"draining,omitempty"`
	// 2.74: процесс - проба новой версии, штатный бинарь еще прежний. Панель цель обновления не
	// снимает, пока проба не принята: упадет - прежняя версия повторит
	Trial bool `json:"trial,omitempty"`
	// 2.75: с какой версии идет проба - к ней вернет systemd, если проба сорвется (панель
	// показывает «на пробе» в карточке и в ходе обновления)
	TrialFrom string `json:"trial_from,omitempty"`
	// Docker на ноде (nil = не установлен). Present без Access = docker есть, но
	// агент не видит сокет (нет доступа) → панель подскажет безопасную настройку.
	Docker *dockerInfo `json:"docker,omitempty"`
	// Kubernetes на ноде (nil = не установлен). Present без Access = кластер есть,
	// но нет /etc/kervax/kube.json (SA-токена) → панель подскажет kube-setup.sh.
	Kube *kubeInfo `json:"kube,omitempty"`
	// restic-бэкап на ноде (nil = следов не найдено). Статус снимается unprivileged:
	// метрики node_exporter (rk.prom) + read-only `systemctl show/is-*`.
	Backup *backupInfo `json:"backup,omitempty"`
	// сервер бэкапов (rest-server) на ноде (nil = не бэкап-сервер). Детект по docker;
	// per-repo статистика — через helper (backupserver-setup.sh), без паролей.
	BackupServer *backupServerInfo `json:"backup_server,omitempty"`
	// версии установленных setup-скриптов ({backup-setup:1, kube-setup:1, …}) — панель
	// сверяет с раздаваемыми и флагует устаревшие helper'ы (нужен ручной re-install).
	SetupVersions map[string]string `json:"setup_versions,omitempty"`
	// часы: статус синхронизации (timedatectl, unprivileged) + локальное wall-clock время
	// на момент отправки. Панель по clock_unix считает РЕАЛЬНЫЙ сдвиг относительно своих
	// (точных) часов — работает даже если у ноды закрыт исходящий и до NTP не достучаться.
	Clock     *clockInfo `json:"clock,omitempty"`
	ClockUnix int64      `json:"clock_unix,omitempty"`
	// DNS ноды: резолверы и время их ответа (фоновый замер, последний снимок; nil - еще не мерили)
	DNS *dnsInfo `json:"dns,omitempty"`
	// 2.56: сколько мелких и больших кусков с панели дошло из последних замеров (netProbeLoop),
	// адрес подключения к панели (connect=, туннель GRE до хоста панели) и откатился ли агент на
	// прямое соединение, потому что по этому адресу панель не ответила
	NetProbe    *netProbe `json:"net_probe,omitempty"`
	Connect     string    `json:"connect,omitempty"`
	ConnectDown bool      `json:"connect_down,omitempty"`
	// Агент 2.26: что слушает нода и по каким публичным адресам её видно (панель проверяет
	// порты снаружи), давление на ресурсы, процессы, зависшие на диске, файловые дескрипторы,
	// TCP и обновления ОС. Пусто или nil - источника нет (старое ядро) или еще не мерили.
	Listen *[]listenSock      `json:"listen,omitempty"`
	IPs    []string           `json:"ips,omitempty"`
	PSI    map[string]float64 `json:"psi,omitempty"`
	DState *dstateInfo        `json:"dstate,omitempty"`
	Fds    *fdInfo            `json:"fds,omitempty"`
	TCP    *tcpRates          `json:"tcp,omitempty"`
	OSUpd  *osUpdates         `json:"os_upd,omitempty"`
	// Агент 2.28: пакеты. В отчете только отпечаток списка (сам список - по просьбе панели,
	// кусками, см. uploadPkgs) и новые строки журнала установок.
	Pkgs  *pkgSum `json:"pkgs,omitempty"`
	PkgEv []pkgEv `json:"pkg_ev,omitempty"`
	// Готовые JSON-блоки root-хелперов из /var/lib/kervax/report.d/<имя>.json. Агент их не
	// разбирает, а пересылает как есть: хелпер, которому нужно что-то сообщить панели
	// (например, найденные на ноде свои бэкапы), больше не требует нового агента.
	Extras map[string]json.RawMessage `json:"extras,omitempty"`
}

// статус синхронизации времени (unprivileged: timedatectl + is-active демона). Сам оффсет
// от NTP-демона не читаем — авторитетный сдвиг панель меряет по clock_unix; этот блок лишь
// объясняет ПОЧЕМУ (нет живого демона / NTP выключен / не синхронизировано).
type clockInfo struct {
	Synced  bool   `json:"synced"`            // NTPSynchronized=yes
	NTP     bool   `json:"ntp"`               // NTP=yes (синхронизация включена)
	Service string `json:"service,omitempty"` // активный демон времени (systemd-timesyncd/chronyd/…)
}

// снимок сервера бэкапов (rest-server). Репозитории видим как папки (config+snapshots),
// свежесть = mtime самого свежего файла — без restic/паролей. Валидность/полнота.
type backupServerInfo struct {
	Present       bool   `json:"present"`
	Running       bool   `json:"running"` // контейнер rest-server запущен
	Version       string `json:"version,omitempty"`
	HelperVersion int    `json:"helper_version,omitempty"` // версия backupserver-helper (панель флагует старые)
	TLSFront      bool   `json:"tls_front,omitempty"`      // поднят self-signed TLS-фронт (caddy) → клиенты могут по HTTPS
	TLSPort       int    `json:"tls_port,omitempty"`       // порт TLS-фронта (обычно 64101)
	// HTTP-порт rest-server: панель разворачивает его на выбранном порту и по нему
	// же должна создавать репозиторий клиента. Без этого поля она подставляла
	// константу 64100 — сервер на другом порту разворачивался, а настройка
	// клиента падала на init репозитория.
	Port int `json:"port,omitempty"`
	// место на томе С РЕПОЗИТОРИЯМИ (df по каталогу данных, снимает root-helper):
	// репозитории часто лежат на отдельном диске, и общая метрика диска ноды про
	// заполнение хранилища бэкапов ничего не говорит
	DataDir   string     `json:"data_dir,omitempty"`
	DiskTotal int64      `json:"disk_total,omitempty"`
	DiskUsed  int64      `json:"disk_used,omitempty"`
	DiskFree  int64      `json:"disk_free,omitempty"`
	Repos     []repoStat `json:"repos,omitempty"`
	// helper could not read the storage (unmounted): no repos is "unknown", not "none"
	StorageUnavailable bool `json:"storage_unavailable,omitempty"`
}

type repoStat struct {
	Name         string `json:"name"`
	Valid        bool   `json:"valid"` // есть config = валидный restic-репо
	SizeBytes    int64  `json:"size_bytes,omitempty"`
	Snapshots    int    `json:"snapshots"`
	LastActivity int64  `json:"last_activity,omitempty"` // epoch mtime самого свежего снапшота
	Locked       bool   `json:"locked,omitempty"`
	LockTs       int64  `json:"lock_ts,omitempty"` // mtime свежего лока: живой бэкап освежает его раз в 5 мин
	// Состояние РОТАЦИИ (метрики prune-скрипта, backupserver-setup 0.19+). Отдельно от
	// снапшотов и размера: «бэкап снялся» и «старое вычищается» — разные величины, и
	// именно вторую система раньше не мерила вовсе.
	RotationTs      int64 `json:"rotation_ts,omitempty"`     // когда чистка отрабатывала
	RotationOK      int   `json:"rotation_ok"`               // -1 нет данных, 0/1 — rc команд
	RotationRemoved int   `json:"rotation_removed"`          // снапшотов удалено за прогон (-1 нет данных)
	OldestSnapshot  int64 `json:"oldest_snapshot,omitempty"` // время самого старого снапшота
	// политика хранения из prune-скрипта (без паролей): сколько держим копий
	KeepLast    int `json:"keep_last,omitempty"`
	KeepDaily   int `json:"keep_daily,omitempty"`
	KeepWeekly  int `json:"keep_weekly,omitempty"`
	KeepMonthly int `json:"keep_monthly,omitempty"`
}

// снимок статуса restic-бэкапа (read-only, без секретов). Обфускация клиента
// сохраняется — панель видит только «бэкапится/свежесть/успех», не пароли/сервер.
type backupInfo struct {
	Present       bool   `json:"present"`
	ResticFound   bool   `json:"restic_found"`
	ResticVersion string `json:"restic_version,omitempty"`
	Configured    bool   `json:"configured"`    // есть systemd timer/service бэкапа
	TimerEnabled  *bool  `json:"timer_enabled"` // null - systemd не ответил, не знаем
	TimerActive   *bool  `json:"timer_active"`
	ServiceResult string `json:"service_result,omitempty"` // success/failed/… (последний прогон)
	MetricPresent bool   `json:"metric_present"`
	Success       *int   `json:"success,omitempty"`        // 1/0 из метрики (nil = метрики нет)
	Skipped       int    `json:"skipped,omitempty"`        // прошлый прогон пропущен (лок занят)
	LastBackupTs  int64  `json:"last_backup_ts,omitempty"` // epoch последнего бэкапа (метрика)
	DurationSec   int64  `json:"duration_sec,omitempty"`   // длительность restic (без дампов)
	// полная длительность запуска сервиса: дампы (ExecStartPre) + restic. Позволяет понять,
	// во сколько реально закончился бэкап, а не только restic-фаза. Из systemd (моно-метки).
	FullDurationSec int64      `json:"full_duration_sec,omitempty"`
	StartedTs       int64      `json:"started_ts,omitempty"` // epoch старта последнего запуска (с дампами)
	TsSource        string     `json:"ts_source,omitempty"`  // "" = из метрики, "systemd" = фолбэк по юниту
	Dumps           []dumpStat `json:"dumps,omitempty"`      // включённые дампы СУБД (состояние, не разовый ответ)
	Notes           []string   `json:"notes,omitempty"`
	// управление (Фаза 2): доступно, если установлен привилегированный helper
	// (backup-setup.sh → /lib65/kervax/kervax-backup-helper + sudoers). БЕЗ секретов.
	Manageable    bool     `json:"manageable"`
	Mode          string   `json:"mode,omitempty"`     // include/exclude
	Schedule      string   `json:"schedule,omitempty"` // HH:MM
	Includes      []string `json:"includes,omitempty"`
	Excludes      []string `json:"excludes,omitempty"`
	Missing       []string `json:"missing,omitempty"`        // из includes: каталога нет или его диск не смонтирован
	RepoDest      string   `json:"repo_dest,omitempty"`      // куда бэкапится (rest://host:port/name БЕЗ пароля)
	HelperVersion int      `json:"helper_version,omitempty"` // версия backup-helper (панель флагует старые)
}

// снимок Kubernetes на ноде (read-only). Агент ходит в kube-API по токену
// выделенного ServiceAccount с УЗКИМ RBAC (см. kube-setup.sh) — не cluster-admin.
type kubeInfo struct {
	PodsComplete bool           `json:"pods_complete"` // only a successful complete bulk list proves absence
	Present      bool           `json:"present"`
	Access       bool           `json:"access"`            // прочитан kube.json и опрошен kube-api
	Flavor       string         `json:"flavor,omitempty"`  // k0s/k3s/microk8s/kubeadm/kubernetes
	Version      string         `json:"version,omitempty"` // серверная k8s-версия (gitVersion)
	Nodes        []kubeNode     `json:"nodes,omitempty"`
	Namespaces   int            `json:"namespaces,omitempty"`
	Workloads    []kubeWorkload `json:"workloads,omitempty"`
	Pods         []kubePod      `json:"pods,omitempty"`
	CronJobs     []kubeCronJob  `json:"cronjobs,omitempty"` // панель по ним видит уже настроенные дампы
	Volumes      []kubeVolume   `json:"volumes,omitempty"`  // тома: панель сверяет их с покрытием бэкапа
	// упавшие за неделю Job, запущенные не по расписанию CronJob (миграции, разовые задачи)
	FailedJobs []kubeJob `json:"failed_jobs,omitempty"`
	// cronjobs and failed_jobs are omitempty: without these an empty list looks like a 403/timeout
	CronJobsComplete bool `json:"cronjobs_complete"`
	JobsComplete     bool `json:"jobs_complete"`
	// сервисы NodePort и LoadBalancer: порты, открытые на каждой ноде кластера
	NodePorts []kubeNodePort `json:"nodeports,omitempty"`
	// 2.83: false - раздел не прочитан целиком (kube-api молчит, 403), в нем прежнее (keepKubeSections),
	// часть или пусто: пропавшее из него не пропало
	NodePortsComplete bool     `json:"nodeports_complete"`
	VolumesComplete   bool     `json:"volumes_complete"`
	RoutesComplete    bool     `json:"routes_complete"`
	routesRead        bool     `json:"-"` // то же, но 403 - ответ: у старых прав kube-setup он постоянный
	ingressHosts      []string `json:"-"` // хосты из Ingress → вешаем на web_services, в отчёт не дублируем
	// хосты маршрутов (Ingress, HTTPRoute) по backend-сервису "ns/сервис": {"h": первые по
	// алфавиту, "n": всего}. В алерте 5xx пода панель называет его сайты, а не голое имя
	RouteHosts map[string]kubeRouteHosts `json:"route_hosts,omitempty"`
}

// kubeJob - упавший Job: когда и почему (BackoffLimitExceeded, DeadlineExceeded)
type kubeJob struct {
	NS     string `json:"ns"`
	Name   string `json:"name"`
	Ts     int64  `json:"ts,omitempty"`
	Reason string `json:"reason,omitempty"`
}

// kubeNodePort - порт сервиса, открытый на всех нодах кластера (или балансировщиком)
type kubeNodePort struct {
	NS       string `json:"ns"`
	Name     string `json:"name"`
	Type     string `json:"type"` // NodePort/LoadBalancer
	Port     int    `json:"port"`
	NodePort int    `json:"node_port"`
	Proto    string `json:"proto,omitempty"`
}

// kubeVolume — постоянный том кластера. Панели важно ОДНО: лежат ли данные каталогом на
// этой ноде (hostPath/local — restic заберёт их файловым бэкапом) или снаружи (nfs/csi —
// не заберёт никогда, нужен свой механизм). Содержимого томов не читаем, только спеку.
type kubeVolume struct {
	Name     string `json:"name"`
	Claim    string `json:"claim,omitempty"` // ns/name PVC — по нему человек узнаёт «чей» том
	Kind     string `json:"kind"`            // hostPath/local/nfs/csi/…
	Path     string `json:"path,omitempty"`  // каталог на ноде (только hostPath/local)
	Node     string `json:"node,omitempty"`  // нода из nodeAffinity: том локален для НЕЁ
	Capacity string `json:"capacity,omitempty"`
	Class    string `json:"class,omitempty"`
}

// kubeCronJob — расписание задания. Нужен, чтобы не ныть «настройте дамп» там, где он
// давно настроен. Секретов НЕ содержит: только имена/расписание/образ.
type kubeCronJob struct {
	NS       string `json:"ns"`
	Name     string `json:"name"`
	Schedule string `json:"schedule,omitempty"`
	Suspend  bool   `json:"suspend,omitempty"`
	Image    string `json:"image,omitempty"`
	// статус прогонов — для мониторинга дамп-CronJob'ов (панель алертит на сбой/несвежесть)
	LastSchedule int64 `json:"last_schedule,omitempty"` // unix: последний запуск по расписанию
	LastSuccess  int64 `json:"last_success,omitempty"`  // unix: последний УСПЕШНЫЙ прогон
	Active       int   `json:"active,omitempty"`        // сколько Job'ов сейчас выполняется
	// почему CronJob не запускается или упал (агент 2.50): панель пишет причину в строке и в алерте
	ActiveJob string       `json:"active_job,omitempty"` // какой Job идет сейчас (при Forbid висящий держит новые)
	Policy    string       `json:"policy,omitempty"`     // concurrencyPolicy, если не Allow: Forbid/Replace
	Deadline  int64        `json:"deadline,omitempty"`   // startingDeadlineSeconds
	FailKeep  *int         `json:"fail_keep,omitempty"`  // failedJobsHistoryLimit: сколько упавших Job хранится
	TTL       *int64       `json:"ttl,omitempty"`        // ttlSecondsAfterFinished у Job: удаляется после конца
	Last      *kubeCronRun `json:"last,omitempty"`       // последний Job
	Ev        *kubeCronEv  `json:"ev,omitempty"`         // последнее значимое событие CronJob (не создан Job и т.п.)
}

// kubeCronRun - последний Job CronJob'а: чем кончился и, если упал, почему. Под и строка лога -
// только у упавшего, один раз на Job. Gone - Job уже удален по истории (failedJobsHistoryLimit,
// ttlSecondsAfterFinished): что о нем известно, агент помнит с тех пор, как видел его, или знает
// из события SawCompletedJob
type kubeCronRun struct {
	Job    string `json:"job"`
	St     string `json:"st"`               // ok / failed / running
	T      int64  `json:"t,omitempty"`      // startTime
	Done   int64  `json:"done,omitempty"`   // completionTime или когда упал
	Reason string `json:"reason,omitempty"` // BackoffLimitExceeded / DeadlineExceeded
	Msg    string `json:"msg,omitempty"`    // сообщение условия Failed
	Pod    string `json:"pod,omitempty"`
	PR     string `json:"pr,omitempty"`  // причина пода: OOMKilled / Error / ImagePullBackOff / Evicted
	X      *int   `json:"x,omitempty"`   // код выхода контейнера
	Log    string `json:"log,omitempty"` // строка из конца лога, похожая на ошибку, без секретов
	Gone   bool   `json:"gone,omitempty"`

	retry time.Time // лог не отдали: спросить не раньше
}

// kubeCronEv - событие CronJob, объясняющее, почему нет запусков: FailedCreate, MissSchedule,
// TooManyMissedTimes, JobAlreadyActive (Forbid), InvalidSchedule. События кластер хранит час, а
// ежедневный CronJob пишет их раз в сутки, поэтому агент держит последнее в памяти
type kubeCronEv struct {
	R string `json:"r"`
	M string `json:"m,omitempty"`
	T int64  `json:"t"`
	W bool   `json:"w,omitempty"` // Warning
}

type kubeNode struct {
	Name    string   `json:"name"`
	Ready   bool     `json:"ready"`
	Roles   string   `json:"roles,omitempty"`   // control-plane/worker
	Version string   `json:"version,omitempty"` // версия kubelet
	IP      string   `json:"ip,omitempty"`
	Use     *kubeUse `json:"use,omitempty"` // сколько занято сейчас (metrics-server)
	Cap     *kubeUse `json:"cap,omitempty"` // сколько есть всего (status.capacity)
	// MemoryPressure/DiskPressure/PIDPressure/NetworkUnavailable в статусе True: kubelet уже
	// выселяет поды или не пускает новые
	Pressure []string `json:"pressure,omitempty"`
}

// kubeUse - CPU в милликорах и память в байтах: использование пода или ноды по
// metrics-server (как kubectl top) или объем ноды.
type kubeUse struct {
	Ts   int64  `json:"ts,omitempty"` // metrics.k8s.io sample timestamp; capacity has no timestamp
	CPUm uint64 `json:"cpu_m"`
	Mem  uint64 `json:"mem"`
}

type kubeWorkload struct {
	NS      string `json:"ns"`
	Kind    string `json:"kind"` // Deployment/StatefulSet/DaemonSet
	Name    string `json:"name"`
	Ready   int    `json:"ready"`
	Desired int    `json:"desired"`
}

type kubePod struct {
	NS       string    `json:"ns"`
	Name     string    `json:"name"`
	Phase    string    `json:"phase"`    // Running/Pending/Succeeded/Failed/Unknown
	Ready    bool      `json:"ready"`    // все контейнеры ready
	Restarts int       `json:"restarts"` // сумма restartCount
	Node     string    `json:"node,omitempty"`
	Reason   string    `json:"reason,omitempty"` // CrashLoopBackOff/ImagePullBackOff/OOMKilled…
	Owner    string    `json:"owner,omitempty"`  // kind контроллера (Job/ReplicaSet/StatefulSet/DaemonSet/Node) — отличить историю Job'ов от живых воркоадов
	Image    string    `json:"image,omitempty"`  // заполняется ТОЛЬКО у СУБД-подов (аудит бэкапа)
	Cred     *kubeCred `json:"cred,omitempty"`   // откуда СУБД-под берёт креды (ССЫЛКИ, не значения) — для автоподстановки в манифест дампа
	// Только у подов ЭТОЙ ноды (их cgroup видна агенту): память как в kubectl top и
	// контроллер для кнопки "перезапустить" в разделе "Память" (deployment/имя и т.п.)
	Mem  uint64  `json:"mem,omitempty"`
	CPU  float64 `json:"cpu,omitempty"` // % одного ядра по cgroup пода, как top
	Ctrl string  `json:"ctrl,omitempty"`
	// Только у подов контроллеров (Deployment, StatefulSet, DaemonSet): нет лимита памяти у
	// какого-то контейнера (один под может съесть ноду) и нет ни liveness, ни readiness проб
	// (зависший под так и висит "работающим"). Msg - почему под не встает в расписание.
	NoLim   bool   `json:"nolim,omitempty"`
	NoProbe bool   `json:"noprobe,omitempty"`
	Msg     string `json:"msg,omitempty"`
	// По всему кластеру, если есть metrics-server: память и CPU пода, где бы он ни работал.
	// Нужно там, где на ноде с агентом своих подов нет (контроллер k0s без воркера).
	Use *kubeUse `json:"use,omitempty"`
	// начало metadata.uid (8 символов): агент воркера без доступа к kube-api знает свои поды
	// только по uid из cgroup ("pod 56279ecf"), и по этому полю панель находит их имена
	U string `json:"u,omitempty"`
	// Только у подов с перезапусками: как кончился прошлый запуск контейнера, который
	// перезапускался последним (kubectl describe: Last State). По нему панель пишет причину
	// в алерте и в разделе "Перезапуски": OOMKilled при лимите, убит по пробе, exit 1 и строка лога
	Last  *kubeLast `json:"last,omitempty"`
	ip    string    // podIP: нужен агенту для скрейпа метрик, в отчёт НЕ уходит (строчная = не сериализуется)
	local bool      // cgroup пода найдена на этой ноде; не опрашиваем БД соседних нод
	uid   string    // metadata.uid: по нему под находится в cgroup ноды
	ctrl  string    // контроллер; в отчет - только у подов этой ноды (Ctrl)
}

// kubeLast - прошлое завершение контейнера пода (lastState.terminated). Probe/PMsg - из событий
// пода (kubelet убил по liveness или startup пробе и что она ответила), Log - строка из конца лога
// прошлого запуска (ошибка, с которой процесс вышел). События живут час, лог прошлого запуска -
// до следующего перезапуска, поэтому их агент берет один раз на каждое новое завершение.
type kubeLast struct {
	C     string `json:"c"`
	R     string `json:"r,omitempty"` // OOMKilled / Error / Completed
	X     int    `json:"x"`           // exit code
	T     int64  `json:"t,omitempty"` // finishedAt, unix
	Lim   string `json:"lim,omitempty"`
	Probe string `json:"probe,omitempty"` // liveness / startup
	PMsg  string `json:"pmsg,omitempty"`
	Log   string `json:"log,omitempty"`
	Msg   string `json:"msg,omitempty"` // terminated.message (terminationMessagePath)
}

// kubeCred — как СУБД-под получает логин/пароль. Панель воспроизведёт это в CronJob-дампе
// ТЕМ ЖЕ способом (envFrom/secretKeyRef) — секреты не читаются и не хранятся, шлём только
// ССЫЛКИ (имена секретов/ключей) и plain-значения НЕсекретных переменных (user/database).
type kubeCred struct {
	EnvFrom []string     `json:"env_from,omitempty"` // secretRef из envFrom (весь секрет оптом)
	Env     []kubeEnvRef `json:"env,omitempty"`      // кред-переменные: имя + источник
}

type kubeEnvRef struct {
	Name   string `json:"name"`             // MARIADB_PASSWORD, POSTGRES_USER, …
	Value  string `json:"value,omitempty"`  // plain-значение — ТОЛЬКО у НЕсекретных (user/database); пароли сюда НЕ попадают
	Secret string `json:"secret,omitempty"` // secretKeyRef.name
	Key    string `json:"key,omitempty"`    // secretKeyRef.key
}

// ---- сервисы: прикладные метрики, которые видны БЕЗ кредов и без exec ----

type queueStat struct {
	Name    string `json:"name"`
	VHost   string `json:"vhost,omitempty"`
	Ready   int64  `json:"ready"`
	Unacked int64  `json:"unacked,omitempty"`
	// потребителей у очереди (2.38): 0 - воркер умер, очередь никто не разбирает. Указатель:
	// ноль надо отдать, а не потерять в omitempty; нет метрики (старый RabbitMQ) - поля нет
	Consumers *int64 `json:"consumers,omitempty"`
}

type serviceInfo struct {
	Kind   string      `json:"kind"`             // rabbitmq
	Source string      `json:"source,omitempty"` // «под ns/name» или «контейнер name»
	Queues []queueStat `json:"queues,omitempty"`
	Total  int         `json:"total,omitempty"` // всего очередей (список может быть урезан)
	Qdrant *qdrantInfo `json:"qdrant,omitempty"`
}

// сколько очередей максимум шлём: у клиента их 77, гонять все в КАЖДОМ отчёте — мусор.
// Шлём непустые, добивая пустыми до лимита (чтобы список не выглядел пустым на простое).
const maxQueuesReported = 40

var reQueueMetric = regexp.MustCompile(
	`^rabbitmq_detailed_queue_(messages_ready|messages_unacked|consumers)\{([^}]*)\}\s+([0-9.e+]+)`)

// rabbitQueues — очереди инстанса RabbitMQ через prometheus-плагин (порт 15692).
// Именно он, а не management API: /metrics отдаётся БЕЗ авторизации, т.е. панели не нужны
// ни пароли, ни kubectl exec. Если плагин не включён — просто вернём пусто.
func rabbitQueues(ip string) ([]queueStat, int) {
	// свой же хост или контейнер: прокси окружения (HTTP_PROXY) тут ни к чему, как у соседей
	cl := &http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	url := "http://" + ip + ":15692/metrics/detailed?family=queue_coarse_metrics&family=queue_consumer_count"
	resp, err := cl.Get(url)
	if err != nil {
		return nil, 0
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, 0
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, 0
	}
	idx := map[string]*queueStat{}
	for _, ln := range strings.Split(string(body), "\n") {
		m := reQueueMetric.FindStringSubmatch(ln)
		if m == nil {
			continue
		}
		var vhost, queue string
		for _, kv := range strings.Split(m[2], ",") {
			k, v, ok := strings.Cut(kv, "=")
			if !ok {
				continue
			}
			v = strings.Trim(v, `"`)
			switch strings.TrimSpace(k) {
			case "vhost":
				vhost = v
			case "queue":
				queue = v
			}
		}
		if queue == "" {
			continue
		}
		val, _ := strconv.ParseFloat(m[3], 64)
		key := vhost + "\x00" + queue
		q := idx[key]
		if q == nil {
			q = &queueStat{Name: queue, VHost: vhost}
			idx[key] = q
		}
		switch m[1] {
		case "messages_ready":
			q.Ready = int64(val)
		case "messages_unacked":
			q.Unacked = int64(val)
		default:
			n := int64(val)
			q.Consumers = &n
		}
	}
	all := make([]queueStat, 0, len(idx))
	for _, q := range idx {
		all = append(all, *q)
	}
	// сначала самые глубокие: если список урежется, потеряем пустые, а не проблемные
	sort.Slice(all, func(i, j int) bool {
		a, b := all[i].Ready+all[i].Unacked, all[j].Ready+all[j].Unacked
		if a != b {
			return a > b
		}
		return all[i].Name < all[j].Name
	})
	total := len(all)
	if len(all) > maxQueuesReported {
		all = all[:maxQueuesReported]
	}
	return all, total
}

// collectServices — прикладные метрики сервисов, которые читаются БЕЗ секретов и без
// exec. Сейчас это RabbitMQ (prometheus-плагин на 15692). Инстансы берём из уже собранных
// docker-контейнеров и kube-подов, IP — их внутренние (в отчёт IP не уходит).
func collectServices(dk *dockerInfo, kube *kubeInfo) []serviceInfo {
	var out []serviceInfo
	add := func(kind, source, ip string) {
		if ip == "" {
			return
		}
		if qs, total := rabbitQueues(ip); total > 0 {
			out = append(out, serviceInfo{Kind: kind, Source: source, Queues: qs, Total: total})
		}
	}
	if dk != nil && dk.Access {
		for _, c := range dk.Containers {
			if c.State == "running" && strings.Contains(strings.ToLower(c.Image), "rabbitmq") {
				add("rabbitmq", "контейнер "+c.Name, c.ip)
			}
		}
	}
	if kube != nil && kube.Access {
		for _, p := range kube.Pods {
			if p.Phase == "Running" && strings.Contains(strings.ToLower(p.Image), "rabbitmq") {
				add("rabbitmq", "под "+p.NS+"/"+p.Name, p.ip)
			}
		}
	}
	return out
}

// dbImageLike — грубый фильтр «похоже на СУБД» для образов подов. Намеренно широкий:
// точное сопоставление образ→движок делает панель, ей же проще добавлять новые движки.
func dbImageLike(image string) bool {
	l := strings.ToLower(image)
	// prometheus-экспортеры (postgres-exporter, redis-exporter, mysqld-exporter…) содержат
	// имя движка в образе, но САМИ данных не хранят — только читают метрики из базы.
	// Считать их СУБД = ложная находка «нужен дамп». То же для postgrest (REST-обёртка).
	if strings.Contains(l, "exporter") || strings.Contains(l, "postgrest") {
		return false
	}
	if vectorDBImage(l) != "" || grafanaImage(l) {
		return true
	}
	for _, k := range []string{
		"postgres", "postgis", "timescale", "mysql", "mariadb", "percona", "mongo",
		"clickhouse", "elasticsearch", "opensearch", "redis", "valkey", "influxdb",
		"victoriametrics", "etcd", "cockroach", "cassandra", "zookeeper", "kafka",
		"neo4j", "rabbitmq", "couchdb", "mssql", "sqlserver", "minio", "vault",
		"keydb", "dragonfly", "scylla", "arango", "rethinkdb", "memcached", "surreal",
	} {
		if strings.Contains(l, k) {
			return true
		}
	}
	return false
}

// grafanaImage — сама Grafana (grafana.db на томе пода), а не любой образ org grafana/:
// у loki, promtail, alloy, tempo, mimir, k6 своей grafana.db нет. Правило то же, что
// _GRAFANA_IMAGE у панели: последний сегмент пути grafana, grafana-oss или grafana-enterprise.
func grafanaImage(image string) bool {
	path := strings.ToLower(image)
	if i := strings.IndexByte(path, '@'); i >= 0 {
		path = path[:i]
	}
	if i := strings.LastIndexByte(path, ':'); i > strings.LastIndexByte(path, '/') {
		path = path[:i]
	}
	switch path[strings.LastIndexByte(path, '/')+1:] {
	case "grafana", "grafana-oss", "grafana-enterprise":
		return true
	}
	return false
}

// Match the server image, not a repository substring: qdrant-client,
// milvus-backup and Weaviate modules are not database processes.
func vectorDBImage(image string) string {
	ref := strings.ToLower(image)
	for _, marker := range []string{"exporter", "operator", "client", "backup", "migrat", "-tool"} {
		if strings.Contains(ref, marker) {
			return ""
		}
	}
	path := ref
	if i := strings.IndexByte(ref, '@'); i >= 0 {
		path = path[:i]
	}
	if i := strings.LastIndexByte(path, ':'); i > strings.LastIndexByte(path, '/') {
		path = path[:i]
	}
	name := path[strings.LastIndexByte(path, '/')+1:]
	switch name {
	case "qdrant", "milvus", "weaviate":
		return name
	case "chroma":
		if path == "chromadb/chroma" || path == "chroma-core/chroma" || strings.HasSuffix(path, "/chromadb/chroma") || strings.HasSuffix(path, "/chroma-core/chroma") {
			return name
		}
	}
	return ""
}

// снимок Docker на ноде (read-only)
type dockerInfo struct {
	ContainersComplete bool              `json:"containers_complete"` // socket/version access is not a successful inventory
	Present            bool              `json:"present"`
	Access             bool              `json:"access"` // агент смог прочитать сокет
	Version            string            `json:"version,omitempty"`
	APIVersion         string            `json:"api_version,omitempty"`
	Compose            string            `json:"compose,omitempty"`
	Containers         []dockerContainer `json:"containers,omitempty"`
}

type dockerContainer struct {
	// начало id (12 знаков, как в docker ps): OOM в журнале ядра называет контейнер только по
	// cgroup docker-<id>.scope, и по этому полю панель находит его имя (2.46)
	ID       string   `json:"id,omitempty"`
	Name     string   `json:"name"`
	Image    string   `json:"image"`
	State    string   `json:"state"`            // running / exited / paused / restarting / created
	Status   string   `json:"status"`           // «Up 3 hours (healthy)» / «Exited (0) 2 days ago»
	Restarts int      `json:"restarts"`         // RestartCount демона — детект crash-loop на бэкенде
	Policy   string   `json:"policy,omitempty"` // restart-policy: no/always/unless-stopped/on-failure
	Health   string   `json:"health,omitempty"` // healthy/unhealthy/starting (если есть healthcheck)
	Binds    []string `json:"binds,omitempty"`  // хост-пути bind-mount'ов (аудит покрытия бэкапа)
	Mem      uint64   `json:"mem,omitempty"`    // память работающего контейнера, байты (как docker stats)
	CPU      float64  `json:"cpu,omitempty"`    // CPU работающего контейнера, % одного ядра (как top)
	// У остановленного: почему он лежит. docker stop не снимает restart-policy, и без этих полей
	// остановленный руками контейнер выглядел для панели так же, как упавший.
	Err      string `json:"err,omitempty"`       // State.Error: докер пытался его запустить и не смог
	Exit     *int   `json:"exit,omitempty"`      // State.ExitCode; у работающего нет
	MaxRetry int    `json:"max_retry,omitempty"` // on-failure:N - сколько раз докер его перезапустит
	OOM      bool   `json:"oom,omitempty"`       // остановленный убит OOM-киллером
	// Версия из метки образа и дата его сборки (до 2.35 - только у внешних прокси). По тегу
	// возраст не понять: traefik:latest на одной ноде оказался сборкой 2021 года.
	ImgVer     string `json:"img_ver,omitempty"`     // org.opencontainers.image.version
	ImgCreated int64  `json:"img_created,omitempty"` // сборка образа, unix-секунды
	// Версии из окружения образа (2.35): официальные образы пишут их в ENV (PHP_VERSION,
	// NGINX_VERSION, у bitnami - BITNAMI_APP_NAME и APP_VERSION), и их наследуют образы
	// приложений, собранные поверх. По ним панель видит PHP 7.4 в образе shop-app:prod и версию
	// nginx:latest. Только ключи из imageVerKeys: в остальном окружении контейнера пароли.
	Ver map[string]string `json:"ver,omitempty"`
	// опубликованные порты (docker -p): какой контейнер стоит за портом, открытым на хосте
	Ports []dockerPort `json:"ports,omitempty"`
	// Ключи от хоста: --privileged, опасные --cap-add, --pid=host и какие bind-монтирования только
	// на чтение (остальные из binds - на запись). Взлом приложения в таком контейнере - root на сервере.
	Priv    bool     `json:"priv,omitempty"`
	Caps    []string `json:"caps,omitempty"` // только из hostCaps, без префикса CAP_
	PidHost bool     `json:"pid_host,omitempty"`
	RO      []string `json:"ro,omitempty"`
	// Что осталось у главного процесса (2.57), только у работающих с опасными caps: cap_add выдает
	// права и тому, кто на старте сбрасывает их и переходит на uid приложения (setpriv, gosu,
	// su-exec). Нет поля - не прочитали, панель судит по cap_add.
	Proc *procPrivs `json:"proc,omitempty"`
	// Docker внутри работающего privileged-контейнера (dindScan): privileged у CI-агента часто ради
	// docker build в сборках, и совет убрать его ломает CI. Нет поля - процессы не видны (hidepid).
	Dind *dindInfo `json:"dind,omitempty"`
	// Откуда запущен (метки compose) и тома на запись: по ним панель пишет шаги "как исправить"
	// с готовыми путями (cd в папку проекта, имя сервиса, что копировать перед обновлением), без
	// поиска по меткам на самой ноде. Пустой объект - контейнер запущен не из compose
	Compose *dockerCompose `json:"compose,omitempty"`
	Vols    []string       `json:"vols,omitempty"` // каталоги named volumes на запись
	// Кто поднимет его после перезагрузки, если не докер: docker run --rm без restart
	// policy обычно запускает юнит systemd (ExecStart=docker run --rm --name ...), и restart no
	// у такого контейнера - не ошибка. Unit - этот юнит, UnitOn - он включен (enable).
	AutoRm      bool   `json:"auto_rm,omitempty"`
	Unit        string `json:"unit,omitempty"`
	UnitOn      bool   `json:"unit_on,omitempty"`
	imageID     string // id образа: по нему дата сборки из /images/json
	ip          string // IP контейнера для скрейпа метрик; в отчёт НЕ уходит (строчная)
	id          string // id контейнера: по нему процесс находит свой контейнер (cpu_groups)
	hostNetwork bool   // HostConfig.NetworkMode=host: API локального workload доступен на loopback
}

// права процесса из /proc/<pid>/status. Uid - наименьший из real, effective, saved и fs: при
// любом нулевом процесс может вернуть себе root. Caps - опасные (hostCaps) из CapEff, CapPrm и
// CapAmb: из permitted процесс поднимет их в effective сам. NNP - no_new_privs, без него права
// вернутся через setuid-бинарь или file capabilities из образа.
type procPrivs struct {
	Uid  int      `json:"uid"`
	Caps []string `json:"caps,omitempty"`
	NNP  bool     `json:"nnp"`
}

// Docker внутри контейнера по процессам и cgroup: агенту без root не прочитать /var/lib/docker
// контейнера и не достучаться до его сокета, а /proc/<pid>/stat и cgroup открыты всем. Dockerd -
// внутри есть процесс dockerd; Up и CPU - сколько он работает и сколько съел вместе с дочерними
// (pull, распаковка и push слоев идут в нем самом); Run - контейнеров внутри сейчас (по
// containerd-shim); Ran - внутри уже запускались контейнеры или шаги сборки (cgroup v2:
// подкаталоги docker/buildkit в cgroup контейнера остаются и после их выхода).
type dindInfo struct {
	Dockerd bool  `json:"dockerd"`
	Up      int64 `json:"up,omitempty"`
	CPU     int64 `json:"cpu,omitempty"`
	Run     int   `json:"run,omitempty"`
	Ran     bool  `json:"ran,omitempty"`
}

// метки com.docker.compose.* контейнера; files - через запятую, как в метке
type dockerCompose struct {
	Project string `json:"project,omitempty"`
	Service string `json:"service,omitempty"`
	Dir     string `json:"dir,omitempty"`
	Files   string `json:"files,omitempty"`
}

// пропускная способность одного сетевого интерфейса, байт/сек + ошибки/дропы, пакетов/сек
type ifaceRate struct {
	If    string  `json:"if"`
	Rx    float64 `json:"rx"`
	Tx    float64 `json:"tx"`
	Errs  float64 `json:"errs"`  // rx+tx ошибок в секунду
	Drops float64 `json:"drops"` // rx+tx дропнутых пакетов в секунду
	// 2.31: счетчики байт с загрузки и настоящая ли это сетевая карта - из них панель
	// считает трафик за день и за месяц (physIface)
	RxTotal uint64 `json:"rx_total"`
	TxTotal uint64 `json:"tx_total"`
	Phys    bool   `json:"phys,omitempty"`
}

// загрузка/задержка/температура одного дискового устройства
type devRate struct {
	Dev   string   `json:"dev"`
	Util  float64  `json:"util"`  // % времени, когда диск был занят I/O (как iostat %util)
	Await float64  `json:"await"` // средняя задержка операции, мс (как iostat await)
	Temp  *float64 `json:"temp"`  // °C из hwmon (drivetemp/nvme); null = датчика нет (напр. VM)
	// датчик есть, но не отвечает, а прежнее значение устарело: температура неизвестна, а не "датчика нет"
	TempLate bool `json:"temp_late,omitempty"`
}

// строка топа процессов (снапшот, не тайм-серия)
type procStat struct {
	Pid     int     `json:"pid"`
	Comm    string  `json:"comm"`
	Cmdline string  `json:"cmdline,omitempty"` // полная командная строка (обрезана)
	User    string  `json:"user,omitempty"`    // владелец процесса
	CPU     float64 `json:"cpu"`               // % одного ядра (как top, может быть >100 у многопоточных)
	RSS     uint64  `json:"rss"`               // резидентная память, байты
	Shared  uint64  `json:"shared,omitempty"`  // общая память (RssShmem: shared_buffers и т.п.), байты
	Threads int     `json:"threads,omitempty"` // число потоков
	State   string  `json:"state,omitempty"`   // состояние: R/S/D/Z/…
	// 2.58, только в top_mem: чей процесс (container | pod | unit и имя, как в cpu_groups). Когда
	// сервер замолкает без памяти, панель называет по ним, какой контейнер ее съел
	Kind  string `json:"kind,omitempty"`
	Owner string `json:"owner,omitempty"`
}

type cpuStat struct {
	user, system, iowait, irq, idle, total uint64
}

type config struct {
	Interval       int             `json:"interval"`
	Update         *updateWish     `json:"update"` // != nil → панель просит обновиться
	DockerCommands []dockerCommand `json:"docker_commands"`
	// Панель раздаёт очередь И в ответе на отчёт, И в /commands — кто первый спросил,
	// тот и забрал (при выдаче команда помечается running). Здесь был только docker:
	// kube- и backup-команды, попавшие в ответ на отчёт, агент молча выбрасывал, и они
	// навсегда зависали в running. На здоровых нодах опрос (раз в секунду) почти всегда
	// успевал первым и это не всплывало; на ноде с деградировавшим опросом чаще успевал
	// отчёт — и «обновить restic» из панели там не срабатывало никогда.
	KubeCommands   []kubeCommand   `json:"kube_commands"`
	BackupCommands []backupCommand `json:"backup_commands"`
	// Сайты этого сервера, которые панель проверить не может (белый список IP
	// снаружи рвёт соединение). Проверяем их сами — см. runSiteProbes.
	SiteProbes []siteProbe `json:"site_probes"`
	// Связь с другими серверами: куда пробовать открыть TCP-соединение (links.go)
	Links []linkTask `json:"links"`
	// Панели нужен список пакетов: отпечаток в отчете не совпал с тем, что у нее есть
	WantPkgs bool `json:"want_pkgs"`
}

// Задание на локальную проверку сайта. URL здесь — НЕ адрес, куда идти: соединяемся
// всегда с localhost, а из URL берём имя (Host и SNI), схему, порт и путь. Поэтому
// панель, даже захваченная, не может послать агента ни на какой другой хост —
// сканировать внутреннюю сеть через агентов не выйдет.
type siteProbe struct {
	ID             int    `json:"id"`
	URL            string `json:"url"`
	Method         string `json:"method"`
	TimeoutMs      int    `json:"timeout_ms"`
	Interval       int    `json:"interval"`
	ExpectedStatus string `json:"expected_status"`
	KeywordUp      string `json:"keyword_up"`
	KeywordDown    string `json:"keyword_down"`
	Headers        string `json:"headers"` // JSON-объект, как в панели
	AuthUser       string `json:"auth_user"`
	AuthPass       string `json:"auth_pass"`
	IgnoreTLS      bool   `json:"ignore_tls"`
}

// Что уходит обратно: факты, а не тело. Ключевые слова агент ищет сам — содержимое
// закрытой страницы не должно покидать сервер.
type siteProbeResult struct {
	ID          int    `json:"id"`
	Code        int    `json:"code"`
	LatencyMs   int    `json:"latency_ms"`
	Error       string `json:"error,omitempty"`
	KwUpFound   bool   `json:"kw_up_found"`
	KwDownFound bool   `json:"kw_down_found"`
	// Срок сертификата, снятый с ТОГО ЖЕ соединения, которым проверяли сайт. Панель
	// до закрытого сайта не дотягивается и свою проверку сделать не может — а тут
	// сертификат и так лежит в руках, второй раз ходить незачем. 0 = сайт по HTTP
	// либо сертификата не отдали.
	CertExpires int64  `json:"cert_expires,omitempty"`
	CertIssuer  string `json:"cert_issuer,omitempty"`
	// каким путём проверен сайт: "" — через localhost, "cluster:<ns>/<сервис>:<порт>" — сервис
	// кластера в обход шлюза (см. probeSiteCluster)
	Via string `json:"via,omitempty"`
}

// docker-действие из очереди панели (исполняется через read-only proxy)
type dockerCommand struct {
	ID        int    `json:"id"`
	Container string `json:"container"`
	Action    string `json:"action"` // restart / stop / start / logs
	Tail      int    `json:"tail"`
	Since     int    `json:"since"` // logs за последние N сек (0 = tail)
}

type kubeCommand struct {
	ID     int    `json:"id"`
	NS     string `json:"ns"`
	Kind   string `json:"kind"` // deployment/statefulset/daemonset/pod
	Name   string `json:"name"`
	Action string `json:"action"` // rollout_restart / delete_pod / logs / logs_prev (лог прошлого запуска)
	Tail   int    `json:"tail"`
	Since  int    `json:"since"`
}

type backupCommand struct {
	ID       int      `json:"id"`
	Action   string   `json:"action"`   // set_paths/set_schedule/run_now/provision/to_https (клиент); deploy_server/provision_client/deploy_tls_front/get_cert/allow_tls (бэкап-сервер)
	Mode     string   `json:"mode"`     // include/exclude
	Paths    []string `json:"paths"`    // пути (set_paths/provision)
	Schedule string   `json:"schedule"` // HH:MM
	// provision (клиент, создать бэкап с нуля)
	RepoURL       string `json:"repo_url,omitempty"`
	Repopass      string `json:"repopass,omitempty"`
	Delay         string `json:"delay,omitempty"`
	ResticVersion string `json:"restic_version,omitempty"`
	CacertB64     string `json:"cacert_b64,omitempty"`
	// provision_client / deploy_tls_front (бэкап-сервер)
	Name        string `json:"name,omitempty"`
	Hpass       string `json:"hpass,omitempty"`
	ClientIP    string `json:"client_ip,omitempty"`
	KeepLast    int    `json:"keep_last,omitempty"`
	KeepDaily   int    `json:"keep_daily,omitempty"`
	KeepWeekly  int    `json:"keep_weekly,omitempty"`
	KeepMonthly int    `json:"keep_monthly,omitempty"`
	SanIP       string `json:"san_ip,omitempty"`
	SanDNS      string `json:"san_dns,omitempty"`
	Port        int    `json:"port,omitempty"`         // deploy_server: порт rest-server
	Mount       string `json:"mount,omitempty"`        // disk_fix analyze: раздел, который разобрать
	Engine      string `json:"engine,omitempty"`       // dump_setup: pg/mysql/ch
	Container   string `json:"container,omitempty"`    // dump_setup: имя контейнера ("" = нативно)
	DumpDir     string `json:"dump_dir,omitempty"`     // dump_setup: каталог дампов
	DumpKeep    int    `json:"dump_keep,omitempty"`    // dump_setup: сколько последних хранить
	DumpMinFree int    `json:"dump_minfree,omitempty"` // dump_setup: минимум свободного места, %

	StorageMount string `json:"storage_mount,omitempty"` // deploy_server: точка монтирования для данных
	// unit_journal: журнал юнита (Name, или _all / _kernel) за Since минут, не больше Lines
	// строк, приоритет не ниже Prio (err / warning / info)
	Since int    `json:"since,omitempty"`
	Lines int    `json:"lines,omitempty"`
	Prio  string `json:"prio,omitempty"`
	// mirror_allow (основной сервер бэкапов): ключ резервного и какие репозитории ему можно читать
	PubKey string   `json:"pubkey,omitempty"`
	Repos  []string `json:"repos,omitempty"`
	// mirror (резервный сервер): какие репозитории с каких основных копировать
	Sources []mirrorSource `json:"sources,omitempty"`
}

// mirrorSource - основной сервер бэкапов для резервного: адрес, порт и ключ хоста SSH и какие
// его репозитории копировать
type mirrorSource struct {
	Name    string   `json:"name"`
	Host    string   `json:"host"`
	Port    int      `json:"port"`
	HostKey string   `json:"hostkey"`
	Repos   []string `json:"repos"`
}

// панель кладёт это в ответ, когда для сервера выставлена target-версия
type updateWish struct {
	Version string `json:"version"`
}

// подписанный манифест релиза (ровно эти байты подписаны офлайн-ключом)
type artifact struct {
	SHA256 string `json:"sha256"`
	Size   int    `json:"size"`
}
type manifest struct {
	Version    string              `json:"version"`
	ReleasedAt string              `json:"released_at"`
	Artifacts  map[string]artifact `json:"artifacts"`
}

// otaMaxAge - сколько живет подписанный манифест. Анти-откат не пускает назад, но панель (или тот,
// кто ее взломал) могла поставить любой старый подписанный выпуск новее текущего, в том числе с
// уже закрытой дырой. Срок берется из подписанного released_at (его пишет release.py), так что
// без ключа подписи его не подделать; выпуски идут чаще, и свежий манифест есть всегда
const otaMaxAge = 120 * 24 * time.Hour

// manifestFresh - released_at манифеста не старше otaMaxAge и не из будущего (сутки на часы)
func manifestFresh(m manifest, now time.Time) error {
	t, err := time.Parse(time.RFC3339Nano, m.ReleasedAt)
	if err != nil {
		return fmt.Errorf("в манифесте нет даты выпуска - отказ")
	}
	if now.Sub(t) > otaMaxAge {
		return fmt.Errorf("манифест %s выпущен %s, старше %d дней - отказ (нужен свежий выпуск)",
			m.Version, t.Format("2006-01-02"), int(otaMaxAge.Hours()/24))
	}
	if t.Sub(now) > 24*time.Hour {
		return fmt.Errorf("дата выпуска манифеста %s в будущем - отказ", t.Format("2006-01-02"))
	}
	return nil
}

// versionNewer — a строго новее b (сравнение по dotted-числам): анти-откат.
func versionNewer(a, b string) bool {
	pa, pb := strings.Split(a, "."), strings.Split(b, ".")
	for i := 0; i < len(pa) || i < len(pb); i++ {
		var x, y int
		if i < len(pa) {
			x, _ = strconv.Atoi(pa[i])
		}
		if i < len(pb) {
			y, _ = strconv.Atoi(pb[i])
		}
		if x != y {
			return x > y
		}
	}
	return false
}

// Скачивание бинаря кусками. Одним куском 6 МБ на плохом канале не доходят: передача
// рвётся молча и всё начинается сначала — на ноде за DPI OTA не проходила вообще.
// Куском в мегабайт (при неудаче — вдвое меньше, вплоть до 64 КБ) доходит, а уже
// принятое не перекачивается. Каждый кусок — своё соединение: счётчик байт, по которому
// нас рубят, обнуляется (см. panelTransport).
// Замерено на ноде за DPI: обрыв — лотерея на КАЖДОЕ соединение (три куска по
// мегабайту из шести пришли целиком, остальные умерли на ~12 КБ), причём окна везения
// чередуются. Поэтому бюджет считаем по неудачам ПОДРЯД и обнуляем на каждом принятом
// куске: иначе общий счётчик выгорал раньше, чем файл собирался.
// Замерено еще раз 05.10.2026 на demo-web-a: соединение замерзает на ~16 КБ вместе с
// TLS-рукопожатием (тела приходит 11 КБ), куски по 8 КБ проходят всегда (10 из 10, по
// 0.1 с), по 12 КБ - 7 из 10, по 32 КБ - 1 из 10. Минимальный кусок был 64 КБ, и OTA
// держалась на везении: 0.02-0.5 МБ/мин, 55 минут на сжатый бинарь. Теперь при неудаче
// кусок режется сразу в 8 раз до 8 КБ, выше половины того, что не прошло, до конца
// попытки не растет, замерзшее соединение рвется после dlIdle тишины, а пришедшее из
// оборванного куска не выбрасывается. На таком канале это ~40 с на 3 МБ.
// одно самообновление за раз: отчёты идут каждые 15-30с, а докачка длится минутами
var updating atomic.Bool

// dlProgress - текущая попытка обновления что-то докачала: тогда следующая начинается почти
// сразу (updateRetryQuick), а не через updateRetryPause.
var dlProgress atomic.Bool

const (
	dlChunkMax    = 1 << 20
	dlChunkMin    = 8 << 10 // за DPI проходит всегда (см. выше); 64 КБ проходили через раз
	dlFailsMax    = 8       // неудач ПОДРЯД без единого байта, после которых сдаёмся
	dlAttemptsMax = 4000    // страховка от бесконечного цикла: 7.5 МБ по 8 КБ - это ~920 кусков
	// Пауза перед повтором после ВРЕМЕННОЙ неудачи обновления, если попытка не набрала
	// ничего: канал за пять минут не исправится, долбить панель незачем.
	updateRetryPause = 5 * time.Minute
	// Попытка докачала часть и не уложилась по времени: продолжаем со следующим отчетом.
	updateRetryQuick = 20 * time.Second
	// Предел на ОДНУ попытку скачивания. Без него плохой канал держал попытку часами:
	// куски то проходят, то нет, счётчик неудач подряд сбрасывается на каждом удачном,
	// и цикл живёт до 400 попыток по минуте. Всё это время новых попыток не начиналось,
	// а нода выглядела молчащей. Теперь попытка гарантированно завершается, набранное
	// остаётся на диске, и следующая продолжает с того же места.
	dlTotalMax = 10 * time.Minute
)

// Пауза после неудачи, удваивается до dlBackoffMax. Без неё восемь попыток сгорали
// за миллисекунды: 502 от прокси во время перезапуска панели — это мгновенный ответ,
// а не таймаут, так что «неудачи подряд» кончались раньше, чем панель успевала
// подняться. Переменные, а не константы: тесту нужно их обнулить.
var (
	dlBackoff    = 2 * time.Second
	dlBackoffMax = 30 * time.Second
	// Столько тишины в ответе - и соединение считаем замерзшим. Замерзшее не оживает, а ждать
	// его до таймаута клиента (минута) значило терять минуту на каждом куске.
	dlIdle = 5 * time.Second
)

// fetchRange — один кусок [from..to]. noRange=true, если панель не умеет Range —
// тогда зовущий откатывается на обычное скачивание целиком. При обрыве отдает то, что
// успело прийти, вместе с ошибкой: кусок начинается с того байта, что просили (это
// подтверждает Content-Range), и выбрасывать пришедшее - значит качать его по кругу.
func fetchRange(client *http.Client, u string, from, to int) (b []byte, noRange bool, err error) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	idle := time.AfterFunc(dlIdle, cancel) // тишина дольше dlIdle - рвем; перезаводится на данных
	defer idle.Stop()
	req, err := http.NewRequestWithContext(ctx, "GET", u, nil)
	if err != nil {
		return nil, false, err
	}
	req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", from, to))
	resp, err := client.Do(req)
	if err != nil {
		return nil, false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusPartialContent {
		// 200 = отдали файл целиком, Range не поддержан; прочее — честная ошибка
		return nil, resp.StatusCode == http.StatusOK, fmt.Errorf("HTTP %d вместо 206", resp.StatusCode)
	}
	if cr := resp.Header.Get("Content-Range"); !strings.HasPrefix(cr, fmt.Sprintf("bytes %d-", from)) {
		return nil, false, fmt.Errorf("Content-Range %q не с байта %d", cr, from)
	}
	want := to - from + 1
	idle.Reset(dlIdle)
	b, err = io.ReadAll(&idleReader{r: io.LimitReader(resp.Body, int64(want)), idle: idle})
	if err != nil {
		return b, false, err
	}
	if len(b) != want {
		return b, false, fmt.Errorf("кусок короче: %d из %d", len(b), want)
	}
	return b, false, nil
}

// idleReader перезаводит таймер тишины на каждом пришедшем куске данных.
type idleReader struct {
	r    io.Reader
	idle *time.Timer
}

func (ir *idleReader) Read(p []byte) (int, error) {
	n, err := ir.r.Read(p)
	if n > 0 {
		ir.idle.Reset(dlIdle)
	}
	return n, err
}

// partPath — где копится недокачанный бинарь. Имя включает версию и размер: после
// нового релиза старый огрызок не должен выдать себя за начало нового файла.
// Каталог тот же, что у бинаря агента, — единственный, куда systemd разрешает писать.
func partPath(ver string, size int) string {
	self, err := os.Executable()
	if err != nil {
		return ""
	}
	if resolved, e := filepath.EvalSymlinks(self); e == nil {
		self = resolved
	}
	safe := strings.Map(func(r rune) rune {
		if (r >= '0' && r <= '9') || r == '.' {
			return r
		}
		return '-'
	}, ver)
	return filepath.Join(filepath.Dir(self), fmt.Sprintf(".update-%s-%d.part", safe, size))
}

// cleanStaleParts убирает огрызки обновлений версий не новее текущей. До 2.12 каждый
// успешный самоапдейт оставлял полный .part рядом с бинарем (defer не срабатывал из-за
// exec) - по 6-7 МБ на релиз, на старых нодах набралось по 50 МБ. Огрызок более новой
// версии не трогаем: это недокачанное обновление, следующий заход его продолжит.
func cleanStaleParts() {
	self, err := os.Executable()
	if err != nil {
		return
	}
	if resolved, e := filepath.EvalSymlinks(self); e == nil {
		self = resolved
	}
	files, _ := filepath.Glob(filepath.Join(filepath.Dir(self), ".update-*.part"))
	for _, p := range files {
		name := strings.TrimSuffix(strings.TrimPrefix(filepath.Base(p), ".update-"), ".part")
		i := strings.LastIndex(name, "-")
		if i <= 0 {
			continue
		}
		if !versionNewer(name[:i], version) {
			os.Remove(p)
		}
	}
}

// httpGetChunked — скачивание с докачкой. size берём из ПОДПИСАННОГО манифеста, так что
// на него можно опираться при выделении памяти; sha256 всё равно проверяется зовущим.
//
// Прогресс ПЕРЕЖИВАЕТ неудачную попытку: скачанное дописывается в файл рядом с бинарём,
// и следующий заход продолжает с того же места. Без этого на канале, который рвёт
// длинную передачу, обновление не доезжало НИКОГДА: агент честно набирал ~3.5 МБ из
// 5.7, упирался в предел неудач, терял всё и на следующем цикле начинал с нуля — так
// две ноды за DPI простояли на старой версии пять дней, повторяя одну и ту же ошибку.
func httpGetChunked(u string, size int, ver string) ([]byte, error) {
	return httpGetChunkedFrom(u, size, ver, nil)
}

// httpGetChunkedFrom - то же; *resumed = true, если скачанное начато с огрызка прошлой попытки
func httpGetChunkedFrom(u string, size int, ver string, resumed *bool) ([]byte, error) {
	if size <= 0 || size > 128<<20 {
		return nil, fmt.Errorf("нереальный размер артефакта: %d", size)
	}
	part := partPath(ver, size)
	buf := make([]byte, 0, size)
	// Дописываем по мере скачивания. Если файл открыть не вышло (нет прав, нет места) —
	// работаем как раньше, в памяти: обновление важнее, чем возможность его возобновить.
	// Огрызок общий у экземпляров агента с общим бинарем (kervax-agent и kervax-agent@<имя>):
	// два скачивания одной версии сразу дописывали в него вперемешку, докачка собирала из
	// этого бинарь, и sha256 отвергал версию навсегда. Файл держим под flock; занят другим
	// экземпляром - качаем только в памяти, его огрызок не трогаем.
	var f *os.File
	if part != "" {
		if fh, err := os.OpenFile(part, os.O_CREATE|os.O_RDWR|os.O_APPEND, 0o600); err == nil {
			if lerr := flockFn(int(fh.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); errors.Is(lerr, syscall.EWOULDBLOCK) {
				fh.Close()
			} else {
				f = fh
				defer f.Close()
				if old, err := io.ReadAll(io.LimitReader(fh, int64(size))); err == nil && len(old) > 0 && len(old) < size {
					buf = append(buf, old...) // продолжаем прошлую попытку
					if resumed != nil {
						*resumed = true
					}
				} else if err == nil && len(old) >= size {
					fh.Truncate(0) // мусор: столько байт не бывает, качаем заново
				}
			}
		}
	}
	client := panelClient(60 * time.Second)
	// ceiling - выше этого кусок до конца попытки не растет: половина того, что не прошло.
	// Без потолка кусок после каждой удачи рос обратно, и каждый второй снова замерзал.
	chunk, ceiling, fails, attempts := dlChunkMax, dlChunkMax, 0, 0
	wait := dlBackoff
	deadline := time.Now().Add(dlTotalMax)
	for len(buf) < size {
		if attempts++; attempts > dlAttemptsMax {
			return nil, fmt.Errorf("слишком много попыток, взято %d из %d байт", len(buf), size)
		}
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("не уложились в %s, взято %d из %d байт (продолжим с этого места)",
				dlTotalMax, len(buf), size)
		}
		end := len(buf) + chunk - 1
		if end > size-1 {
			end = size - 1
		}
		t0 := time.Now()
		part2, noRange, err := fetchRange(client, u, len(buf), end)
		if noRange {
			return httpGetLimited(u, int64(size)+1)
		}
		if len(part2) > 0 { // в том числе из оборванного куска: он с правильного места
			buf = append(buf, part2...)
			dlProgress.Store(true)
			if f != nil {
				if _, werr := f.Write(part2); werr != nil {
					f.Close()
					f = nil // дальше только в памяти
				}
			}
		}
		if err != nil {
			// Канал не тянет столько за одно соединение: режем кусок сразу в 8 раз (с мегабайта
			// до 8 КБ за три неудачи, а не за семь) и выше половины несостоявшегося не растем.
			ceiling = max(dlChunkMin, chunk/2)
			chunk = max(dlChunkMin, chunk/8)
			if len(part2) > 0 {
				fails, wait = 0, dlBackoff // канал живой, просто кусок великоват
				continue
			}
			if fails++; fails >= dlFailsMax {
				// Файл НЕ удаляем: набранное пригодится следующей попытке.
				return nil, fmt.Errorf("на %d/%d байт: %w (продолжим с этого места)",
					len(buf), size, err)
			}
			// Пауза - для панели, которая отвечает мгновенной ошибкой (502 во время ее
			// перезапуска). Запрос, который сам провисел дольше паузы, уже подождал за нее.
			if time.Since(t0) < wait {
				time.Sleep(wait)
			}
			if wait < dlBackoffMax {
				wait *= 2
			}
			continue
		}
		fails, wait = 0, dlBackoff
		if chunk < ceiling {
			chunk = min(chunk*2, ceiling)
		}
	}
	return buf, nil
}

// errNoCompressed - панель сжатого бинаря не отдает (старая или архив не прошел ее проверку):
// это не поломка, просто качаем несжатый.
var errNoCompressed = errors.New("сжатого бинаря нет")

// errGzBroken - сжатый скачан, но не распаковался или распаковался не в тот бинарь: его
// докачивать бесполезно, берем несжатый. Обрыв и нехватка времени - НЕ это.
var errGzBroken = errors.New("сжатый архив не подошел")

// fetchCompressed - бинарь, скачанный сжатым (gzip) с той же докачкой по кускам, распакованный
// и сверенный с подписанным манифестом. Размер архива панель сообщает на HEAD; он не подписан,
// но и не нужен для доверия: распакованное читается не больше подписанного размера (бомба
// не раздует память) и обязано совпасть по sha256. Огрызок архива копится рядом с бинарем
// под своим размером, так что с огрызком несжатого не путается.
func fetchCompressed(u, ver string, art artifact) ([]byte, error) {
	size, err := headSize(u)
	if err != nil || size <= 0 || size >= art.Size {
		return nil, errNoCompressed
	}
	gz, err := httpGetChunked(u, size, ver)
	if err != nil {
		return nil, err
	}
	pp := partPath(ver, size)
	bin, err := gunzipLimited(gz, art.Size)
	if err == nil {
		sum := sha256.Sum256(bin)
		if hex.EncodeToString(sum[:]) != art.SHA256 {
			err = fmt.Errorf("sha256 распакованного не совпал с подписанным")
		}
	}
	if pp != "" {
		os.Remove(pp) // готов или битый - в любом случае больше не нужен
	}
	if err != nil {
		return nil, fmt.Errorf("%w: %v", errGzBroken, err)
	}
	return bin, nil
}

// downloadBinary - бинарь новой версии: сначала сжатый, в 2.4 раза меньше. Несжатый - только
// если сжатого нет (панель старше 1.4.86) или архив не подошел. Обрыв и нехватка времени -
// не повод переключаться: огрызок сжатого лежит рядом, и следующая попытка докачает его. Агенты
// 2.18-2.19 переключались на любой ошибке, и на медленном канале попытки по очереди тянули оба
// файла: demo-web-a потратил на несжатый 3 МБ, которых хватило бы на весь сжатый.
func downloadBinary(base, ver string, art artifact) ([]byte, error) {
	bin, gzErr := fetchCompressed(base+"/api/agent/download-gz/"+runtime.GOARCH, ver, art)
	if gzErr == nil {
		return bin, nil
	}
	if !errors.Is(gzErr, errNoCompressed) && !errors.Is(gzErr, errGzBroken) {
		return nil, fmt.Errorf("скачивание сжатого бинаря: %w", gzErr)
	}
	if errors.Is(gzErr, errGzBroken) {
		fmt.Printf("kervax-agent: %v, качаю несжатый\n", gzErr)
	}
	u := base + "/api/agent/download/" + runtime.GOARCH
	resumed := false
	bin, err := httpGetChunkedFrom(u, art.Size, ver, &resumed)
	key := ver + " " + art.SHA256
	if err == nil && resumed && !artifactMatches(bin, art) && resumeMismatch.Swap(key) != key {
		// Огрызок прошлой попытки мог испортиться (сбой питания до записи данных на диск, порча
		// файла), и склейка с ним не сходится с подписанным sha256. Это еще не подмена: огрызок
		// выбрасываем и качаем с нуля. Вердикт выносит selfUpdate - по скачанному целиком или по
		// второму несовпадению этой версии: на канале, который за попытку файл целиком не тянет,
		// скачивание с нуля тоже кончается докачкой, и без этого чужой бинарь качался бы по кругу.
		fmt.Printf("kervax-agent: докачанный бинарь %s не сошелся с подписанным, качаю заново с нуля\n", ver)
		if pp := partPath(ver, art.Size); pp != "" {
			os.Remove(pp)
		}
		bin, err = httpGetChunked(u, art.Size, ver)
	}
	if err != nil {
		return nil, fmt.Errorf("скачивание бинаря: %w", err)
	}
	if artifactMatches(bin, art) {
		resumeMismatch.CompareAndSwap(key, "") // порча была своя: следующая снова получит перекачку
	}
	return bin, nil
}

// resumeMismatch - "<версия> <sha256>", у которой докачка уже раз не сошлась с подписанным
var resumeMismatch atomic.Value // string

// artifactMatches - размер и sha256 совпали с подписанным манифестом
func artifactMatches(bin []byte, art artifact) bool {
	sum := sha256.Sum256(bin)
	return len(bin) == art.Size && hex.EncodeToString(sum[:]) == art.SHA256
}

// headSize - размер файла по HEAD (Content-Length); не 200 - ошибка.
func headSize(u string) (int, error) {
	client := panelClient(30 * time.Second)
	req, err := http.NewRequest("HEAD", u, nil)
	if err != nil {
		return 0, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, err
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return int(resp.ContentLength), nil
}

// gunzipLimited - распаковка не больше size байт; распакованное обязано быть ровно size.
func gunzipLimited(gz []byte, size int) ([]byte, error) {
	zr, err := gzip.NewReader(bytes.NewReader(gz))
	if err != nil {
		return nil, err
	}
	defer zr.Close()
	out, err := io.ReadAll(io.LimitReader(zr, int64(size)+1))
	if err != nil {
		return nil, err
	}
	if len(out) != size {
		return nil, fmt.Errorf("распаковано %d байт вместо %d", len(out), size)
	}
	return out, nil
}

// httpGetLimited — GET с таймаутом и лимитом тела (враждебная панель не заольёт память).
func httpGetLimited(u string, max int64) ([]byte, error) {
	client := panelClient(60 * time.Second)
	resp, err := client.Get(u)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return io.ReadAll(io.LimitReader(resp.Body, max))
}

// Окончательный отказ — тот, который не починится сам: подпись не сошлась, sha не тот,
// версия не та. Повторять его бессмысленно, и агент такую версию больше не трогает.
// Всё остальное (не скачался манифест, оборвался бинарь, кончилось место) — временное:
// раньше ЛЮБАЯ первая неудача помечала версию отвергнутой навсегда, и нода за плохим
// каналом не пыталась обновиться больше ни разу — стояла на старой версии, пока
// кто-нибудь не заметит.
type permError struct{ err error }

func (e permError) Error() string { return e.err.Error() }
func (e permError) Unwrap() error { return e.err }

func permanent(err error) error { return permError{err} }

func isPermanent(err error) bool {
	var p permError
	return errors.As(err, &p)
}

// Результаты последних локальных проверок: собираются по своему расписанию, а
// уезжают со следующим отчётом.
var (
	siteKnown atomic.Value // *map[int]bool — задания, присланные панелью в прошлый раз
	siteMu    sync.Mutex
	siteLast  = map[int]siteProbeResult{}
	siteRunAt = map[int]time.Time{}
)

// Проверка изнутри ходит только на порты сайтов. На localhost ноды слушают и чужие для нее
// службы: прокси docker-сокета на 2375 отдавал env контейнеров по GET и останавливал их по
// POST, и учетка с правом заводить мониторы доставала так пароли и гасила контейнеры
var localProbePorts = map[string]bool{"80": true, "443": true}

var errLocalProbePort = errors.New("проверка изнутри ходит только на порты 80 и 443")

// localProbeMethod - метод проверки изнутри: только чтение
func localProbeMethod(m string) (string, bool) {
	m = strings.ToUpper(strings.TrimSpace(m))
	if m == "" {
		m = "GET"
	}
	return m, m == "GET" || m == "HEAD"
}

// localProbeTargetOK - адрес и метод проверки изнутри до того, как что-то отправлено: http(s),
// порт сайта, только чтение. Ни localhost, ни сервис кластера с другим портом или методом не
// трогаются
func localProbeTargetOK(p siteProbe) error {
	u, err := url.Parse(p.URL)
	if err != nil {
		return err
	}
	port := u.Port()
	switch u.Scheme {
	case "http":
		if port == "" {
			port = "80"
		}
	case "https":
		if port == "" {
			port = "443"
		}
	default:
		return fmt.Errorf("проверка изнутри ходит только по http и https")
	}
	if !localProbePorts[port] {
		return errLocalProbePort
	}
	if m, ok := localProbeMethod(p.Method); !ok {
		return fmt.Errorf("проверка изнутри делает только GET и HEAD, а не %s", m)
	}
	return nil
}

// localDialer — транспорт, который ВСЕГДА идёт на localhost, каким бы ни был хост в
// URL. Порт и схема берутся из URL, имя — уходит в Host и SNI, так что сервер отдаёт
// тот же виртуальный хост и тот же сертификат, что и настоящему посетителю.
// own - свой адрес сервера вместо localhost (см. ownFrontIP): его выбирает сам агент
// из адресов своих интерфейсов, не панель.
func localDialer(timeout time.Duration, insecure bool, own string) *http.Transport {
	d := &net.Dialer{Timeout: timeout}
	return &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			_, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			if !localProbePorts[port] {
				return nil, errLocalProbePort
			}
			if own != "" {
				return d.DialContext(ctx, network, net.JoinHostPort(own, port))
			}
			conn, err := d.DialContext(ctx, network, net.JoinHostPort("127.0.0.1", port))
			if err == nil {
				return conn, nil
			}
			// IPv6-only локалхост встречается на нодах без IPv4-лупбека
			if conn6, err6 := d.DialContext(ctx, network, net.JoinHostPort("::1", port)); err6 == nil {
				return conn6, nil
			}
			// Не удалось ни так, ни так — отдаём ошибку IPv4: лупбек v4 есть почти везде,
			// и она говорит о главном. Раньше в панель уходила ошибка запасного ::1, и
			// «порт закрыт на 127.0.0.1» читалось как странная беда с IPv6.
			return nil, err
		},
		TLSClientConfig:   &tls.Config{InsecureSkipVerify: insecure}, //nolint:gosec // по настройке монитора
		DisableKeepAlives: true,
		Proxy:             nil, // прокси окружения тут только помешают: цель — свой же хост
	}
}

// probeSite - проверка сайта изнутри сервера. Сначала как всегда, через localhost. Порт там
// закрыт - тот же порт на своих адресах сервера (прокси бывает опубликован только на одном из
// них). Если и так отказ, обрыв или 403 (сайт в Kubernetes: шлюз на localhost не слушает, а его
// белый список не пускает саму ноду), а домен маршрутизирует кластер - проверяем сервис этого
// маршрута напрямую, в обход шлюза. Обрыв или 403 от caddy или nginx (их белый список не пускает
// и сам сервер) - бэкенд, куда прокси отправляет этот домен, тоже напрямую.
func probeSite(p siteProbe) siteProbeResult {
	if err := localProbeTargetOK(p); err != nil {
		return siteProbeResult{ID: p.ID, KwUpFound: true, Error: err.Error()}
	}
	res := probeSiteLocal(p)
	front := "127.0.0.1"
	if probeRefused(res.Error) {
		if ip := ownFrontIP(p); ip != "" {
			res = probeSiteAt(p, ip)
			res.Via = "addr:" + ip
			front = ip
		}
	}
	if res.Error == "" && res.Code != 403 {
		return res
	}
	if cr, ok := probeSiteCluster(p); ok {
		return cr
	}
	if res.Code == 403 || probeDropped(res.Error) {
		if pr, ok := probeSiteProxy(p, front); ok {
			return pr
		}
	}
	return res
}

// probeRefused - порт никто не слушает: на этом адресе веб-сервера нет
func probeRefused(err string) bool {
	return strings.Contains(err, "connection refused")
}

// probeDropped - соединение приняли и оборвали: так caddy (abort) и nginx (444) не пускают
// адрес не из белого списка
func probeDropped(err string) bool {
	return strings.HasSuffix(err, "EOF") || strings.Contains(err, "reset by peer") ||
		strings.Contains(err, "forcibly closed")
}

func probeTimeout(p siteProbe) time.Duration {
	timeout := time.Duration(p.TimeoutMs) * time.Millisecond
	if timeout <= 0 || timeout > 60*time.Second {
		timeout = 10 * time.Second
	}
	return timeout
}

// probeRequest — запрос проверки: метод, заголовки и basic auth монитора. Изнутри только
// GET и HEAD: POST на localhost ноды - уже не проверка, а действие
func probeRequest(p siteProbe, target string) (*http.Request, error) {
	method, ok := localProbeMethod(p.Method)
	if !ok {
		return nil, fmt.Errorf("проверка изнутри делает только GET и HEAD, а не %s", method)
	}
	req, err := http.NewRequest(method, target, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "kervax-agent/"+version+" (local probe)")
	if p.Headers != "" {
		var hdr map[string]string
		if json.Unmarshal([]byte(p.Headers), &hdr) == nil {
			for k, v := range hdr {
				req.Header.Set(k, v)
			}
		}
	}
	if p.AuthUser != "" {
		req.SetBasicAuth(p.AuthUser, p.AuthPass)
	}
	return req, nil
}

// probeKeywords — ключевые слова ищем сами: тело закрытой страницы с сервера не уходит
func probeKeywords(p siteProbe, resp *http.Response, res *siteProbeResult) {
	if p.KeywordUp == "" && p.KeywordDown == "" {
		return
	}
	// читаем ограниченно: ключевые слова ищут в начале страницы, а тянуть
	// многомегабайтный ответ на каждой проверке незачем
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 512<<10))
	text := string(body)
	if p.KeywordUp != "" {
		res.KwUpFound = strings.Contains(text, p.KeywordUp)
	}
	if p.KeywordDown != "" {
		res.KwDownFound = strings.Contains(text, p.KeywordDown)
	}
}

// redirectOnlyStatus сохраняет мониторы, которые намеренно проверяют сам 3xx.
// Обычный 200-399 требует ответа приложения после перенаправления.
func redirectOnlyStatus(spec string) bool {
	spec = strings.TrimSpace(spec)
	if spec == "" {
		return false
	}
	hasRedirect := false
	for _, part := range strings.Split(spec, ",") {
		part = strings.TrimSpace(part)
		bounds := strings.Split(part, "-")
		if len(bounds) < 1 || len(bounds) > 2 {
			return false
		}
		lo, err := strconv.Atoi(strings.TrimSpace(bounds[0]))
		if err != nil {
			return false
		}
		hi := lo
		if len(bounds) == 2 {
			hi, err = strconv.Atoi(strings.TrimSpace(bounds[1]))
			if err != nil {
				return false
			}
		}
		if lo < 300 || hi > 399 || lo > hi {
			return false
		}
		hasRedirect = true
	}
	return hasRedirect
}

func probeURLPort(u *url.URL) string {
	if port := u.Port(); port != "" {
		return port
	}
	if u.Scheme == "https" {
		return "443"
	}
	return "80"
}

// DNS-имена сравниваем без учёта только ASCII-регистра. Unicode EqualFold
// считает, например, латинские s и ſ равными, хотя это разные virtual hosts.
func sameProbeHostname(a, b string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := 0; i < len(a); i++ {
		x, y := a[i], b[i]
		if x >= 'A' && x <= 'Z' {
			x += 'a' - 'A'
		}
		if y >= 'A' && y <= 'Z' {
			y += 'a' - 'A'
		}
		if x != y {
			return false
		}
	}
	return true
}

// probeRedirect привязывает каждый переход к уже выбранному маршруту. backend == nil:
// соединение остаётся на localhost/своём IP; иначе это тот же сервис кластера или
// бэкенд прокси. Присланный сервером Location не может выбрать новый upstream.
func probeRedirect(p siteProbe, public, backend *url.URL) func(*http.Request, []*http.Request) error {
	return func(req *http.Request, via []*http.Request) error {
		if redirectOnlyStatus(p.ExpectedStatus) {
			return http.ErrUseLastResponse
		}
		if len(via) >= 10 {
			return errors.New("слишком много перенаправлений")
		}
		if req.URL.User != nil || (req.URL.Scheme != "http" && req.URL.Scheme != "https") {
			return errors.New("недопустимый адрес перенаправления")
		}
		if backend == nil {
			if !sameProbeHostname(req.URL.Hostname(), public.Hostname()) || !localProbePorts[probeURLPort(req.URL)] {
				return errors.New("перенаправление за пределы локального сайта")
			}
		} else if sameProbeHostname(req.URL.Hostname(), public.Hostname()) && localProbePorts[probeURLPort(req.URL)] {
			// Абсолютный URL сайта всё равно ведём через тот же выбранный backend.
			if req.URL.Scheme != public.Scheme || probeURLPort(req.URL) != probeURLPort(public) {
				return errors.New("перенаправление сменило origin: шлюз для конечного адреса не проверен")
			}
			req.URL.Scheme, req.URL.Host = backend.Scheme, backend.Host
			req.Host = public.Host
			// Go убирает Authorization/Cookie при смене URL-хоста с backend на
			// публичное имя. После проверки origin возвращаем исходные заголовки:
			// сетевое соединение всё равно останется на том же backend.
			req.Header = via[0].Header.Clone()
			return nil
		} else if !sameProbeHostname(req.URL.Hostname(), backend.Hostname()) || req.URL.Port() != backend.Port() || req.URL.Scheme != backend.Scheme {
			return errors.New("перенаправление за пределы выбранного сервиса")
		}
		if backend == nil {
			if via[len(via)-1].URL.Scheme == "https" && req.URL.Scheme != "https" {
				return errors.New("перенаправление с HTTPS на HTTP")
			}
			if (p.AuthUser != "" || p.Headers != "" || public.User != nil) &&
				(req.URL.Scheme != public.Scheme || probeURLPort(req.URL) != probeURLPort(public)) {
				return errors.New("перенаправление с учётными данными на другой origin")
			}
		} else {
			req.Host = public.Host
		}
		return nil
	}
}

func probeFinalResponse(p siteProbe, resp *http.Response, res *siteProbeResult) {
	res.Code = resp.StatusCode
	if res.Code >= 300 && res.Code <= 399 && !redirectOnlyStatus(p.ExpectedStatus) {
		res.Error = "перенаправление без конечного ответа приложения"
		return
	}
	probeKeywords(p, resp, res)
}

func probeSiteLocal(p siteProbe) siteProbeResult {
	return probeSiteAt(p, "")
}

// probeSiteAt - проверка через localhost (own = "") или через свой адрес сервера
func probeSiteAt(p siteProbe, own string) siteProbeResult {
	res := siteProbeResult{ID: p.ID, KwUpFound: true}
	timeout := probeTimeout(p)
	req, err := probeRequest(p, p.URL)
	if err != nil {
		res.Error = err.Error()
		return res
	}
	client := &http.Client{
		Timeout:       timeout,
		Transport:     localDialer(timeout, p.IgnoreTLS, own),
		CheckRedirect: probeRedirect(p, req.URL, nil),
	}
	start := time.Now()
	resp, err := client.Do(req)
	res.LatencyMs = int(time.Since(start).Milliseconds())
	if err != nil {
		res.Error = err.Error()
		return res
	}
	defer resp.Body.Close()
	probeFinalResponse(p, resp, &res)
	// Сертификат берём из состояния уже установленного соединения: отдельного
	// рукопожатия не делаем, и на сайт по HTTP это просто не сработает — там TLS нет.
	if resp.TLS != nil && len(resp.TLS.PeerCertificates) > 0 {
		leaf := resp.TLS.PeerCertificates[0]
		res.CertExpires = leaf.NotAfter.Unix()
		res.CertIssuer = leaf.Issuer.CommonName
	}
	return res
}

// ---- проверка сайта изнутри кластера, в обход шлюза ----
// Сайт в Kubernetes публикует шлюз (Envoy Gateway, ingress-nginx), а на localhost его нет:
// шлюз слушает адрес ноды или LoadBalancer. Белый список шлюза при этом не пускает ни панель,
// ни саму ноду, и проверка изнутри упиралась в «порт закрыт» или 403 — чинилось это только
// добавлением адресов в вайтлист. Здесь агент по маршрутам кластера (HTTPRoute, Ingress)
// находит сервис, который обслуживает этот домен и путь, и спрашивает его напрямую: так
// видно, живо ли само приложение. Сертификат берём у шлюза TLS-рукопожатием — оно проходит
// и при белом списке, тот отказывает уже на уровне HTTP.
//
// Куда идти, агент решает САМ по объектам кластера: панель присылает только URL и направить
// агента на произвольный адрес не может — только в сервисы, на которые кластер отправляет
// этот домен.
type kubeRouteRule struct {
	path  string // "" — любой путь
	exact bool
	ns    string
	svc   string
	ip    string // ClusterIP сервиса
	port  int
}

type kubeRouteTable struct {
	rules map[string][]kubeRouteRule // хост (или *.суффикс) → правила
	tls   map[string]string          // хост → адрес шлюза для сертификата ("ip:443")
}

var (
	kubeRoutes   atomic.Value // *kubeRouteTable
	kubeRoutesMu sync.Mutex
	kubeRoutesAt time.Time
)

// wildcard: *.example.com из маршрута подходит к a.example.com
func hostLookup[T any](m map[string]T, host string) (T, bool) {
	host = strings.ToLower(host)
	if v, ok := m[host]; ok {
		return v, true
	}
	if i := strings.Index(host, "."); i > 0 {
		v, ok := m["*"+host[i:]]
		return v, ok
	}
	var zero T
	return zero, false
}

// match — правило для пути: точное совпадение, иначе самый длинный префикс (по границе
// сегмента, как в Gateway API: /api подходит к /api и /api/x, но не к /apix)
func (rt *kubeRouteTable) match(host, path string) (kubeRouteRule, bool) {
	rules, _ := hostLookup(rt.rules, host)
	best, found := -1, kubeRouteRule{}
	for _, r := range rules {
		if r.exact {
			if path == r.path {
				return r, true
			}
			continue
		}
		pre := strings.TrimRight(r.path, "/")
		if pre == "" || path == pre || strings.HasPrefix(path, pre+"/") {
			if len(pre) > best {
				best, found = len(pre), r
			}
		}
	}
	return found, best >= 0
}

// kubeRefreshRoutes — таблица «домен → путь → сервис» из маршрутов кластера. Раз в минуту:
// маршруты меняются выкатом, а не каждые 15 секунд, и гонять список сервисов в каждом цикле
// незачем.
func kubeRefreshRoutes(cl *http.Client, kc *kubeConf) {
	kubeRoutesMu.Lock()
	if time.Since(kubeRoutesAt) < time.Minute {
		kubeRoutesMu.Unlock()
		return
	}
	kubeRoutesAt = time.Now()
	kubeRoutesMu.Unlock()

	var svcs struct {
		Items []struct {
			Metadata struct {
				Name      string            `json:"name"`
				Namespace string            `json:"namespace"`
				Labels    map[string]string `json:"labels"`
			} `json:"metadata"`
			Spec struct {
				ClusterIP string `json:"clusterIP"`
				Ports     []struct {
					Name string `json:"name"`
					Port int    `json:"port"`
				} `json:"ports"`
			} `json:"spec"`
			Status struct {
				LoadBalancer struct {
					Ingress []struct {
						IP string `json:"ip"`
					} `json:"ingress"`
				} `json:"loadBalancer"`
			} `json:"status"`
		} `json:"items"`
	}
	if kubeGet(cl, kc, "/api/v1/services", &svcs) != nil {
		return
	}
	type svcInfo struct {
		ip    string
		named map[string]int
	}
	svcBy := map[string]svcInfo{}
	gateways := map[string]string{} // "ns/шлюз" → "ip:443"
	for _, s := range svcs.Items {
		info := svcInfo{ip: s.Spec.ClusterIP, named: map[string]int{}}
		has443 := false
		for _, p := range s.Spec.Ports {
			info.named[p.Name] = p.Port
			has443 = has443 || p.Port == 443
		}
		svcBy[s.Metadata.Namespace+"/"+s.Metadata.Name] = info
		// data plane Envoy Gateway: сервис помечен шлюзом, которому принадлежит
		if gw := s.Metadata.Labels["gateway.envoyproxy.io/owning-gateway-name"]; gw != "" && has443 {
			addr := s.Spec.ClusterIP
			if ing := s.Status.LoadBalancer.Ingress; len(ing) > 0 && ing[0].IP != "" {
				addr = ing[0].IP
			}
			if addr != "" && addr != "None" {
				gateways[s.Metadata.Labels["gateway.envoyproxy.io/owning-gateway-namespace"]+"/"+gw] = net.JoinHostPort(addr, "443")
			}
		}
	}
	rt := &kubeRouteTable{rules: map[string][]kubeRouteRule{}, tls: map[string]string{}}
	add := func(host, ns, svc string, port int, portName, path string, exact bool) {
		info, ok := svcBy[ns+"/"+svc]
		if !ok || info.ip == "" || info.ip == "None" {
			return // сервиса нет или он headless — ClusterIP, куда стучаться, нет
		}
		if port == 0 && portName != "" {
			port = info.named[portName]
		}
		if host == "" || port == 0 {
			return
		}
		if !exact && strings.TrimRight(path, "/") == "" {
			path = ""
		}
		h := strings.ToLower(host)
		rt.rules[h] = append(rt.rules[h], kubeRouteRule{path: path, exact: exact, ns: ns, svc: svc, ip: info.ip, port: port})
	}

	// Gateway API
	var hr struct {
		Items []struct {
			Metadata struct {
				Namespace string `json:"namespace"`
			} `json:"metadata"`
			Spec struct {
				Hostnames  []string `json:"hostnames"`
				ParentRefs []struct {
					Name      string `json:"name"`
					Namespace string `json:"namespace"`
				} `json:"parentRefs"`
				Rules []struct {
					Matches []struct {
						Path *struct {
							Type  string `json:"type"`
							Value string `json:"value"`
						} `json:"path"`
					} `json:"matches"`
					BackendRefs []struct {
						Name      string `json:"name"`
						Namespace string `json:"namespace"`
						Kind      string `json:"kind"`
						Port      int    `json:"port"`
					} `json:"backendRefs"`
				} `json:"rules"`
			} `json:"spec"`
		} `json:"items"`
	}
	err := kubeGet(cl, kc, "/apis/gateway.networking.k8s.io/v1/httproutes", &hr)
	if err != nil && !kubeSilent(err) {
		err = kubeGet(cl, kc, "/apis/gateway.networking.k8s.io/v1beta1/httproutes", &hr)
	}
	if kubeSilent(err) {
		return // таблица без половины маршрутов хуже прежней
	}
	for _, r := range hr.Items {
		ns := r.Metadata.Namespace
		for _, rule := range r.Spec.Rules {
			// правило без бэкенда — редирект http→https и прочие фильтры: проверять нечего
			if len(rule.BackendRefs) == 0 {
				continue
			}
			b := rule.BackendRefs[0]
			if b.Kind != "" && b.Kind != "Service" {
				continue
			}
			bns := ns
			if b.Namespace != "" {
				bns = b.Namespace
			}
			for _, h := range r.Spec.Hostnames {
				if len(rule.Matches) == 0 {
					add(h, bns, b.Name, b.Port, "", "", false)
				}
				for _, m := range rule.Matches {
					switch {
					case m.Path == nil:
						add(h, bns, b.Name, b.Port, "", "", false)
					case m.Path.Type == "" || m.Path.Type == "PathPrefix":
						add(h, bns, b.Name, b.Port, "", m.Path.Value, false)
					case m.Path.Type == "Exact":
						add(h, bns, b.Name, b.Port, "", m.Path.Value, true)
					}
				}
			}
		}
		for _, h := range r.Spec.Hostnames {
			for _, p := range r.Spec.ParentRefs {
				pns := ns
				if p.Namespace != "" {
					pns = p.Namespace
				}
				if a := gateways[pns+"/"+p.Name]; a != "" {
					rt.tls[strings.ToLower(h)] = a
				}
			}
		}
	}

	// Ingress
	var ing struct {
		Items []struct {
			Metadata struct {
				Namespace string `json:"namespace"`
			} `json:"metadata"`
			Spec struct {
				Rules []struct {
					Host string `json:"host"`
					HTTP *struct {
						Paths []struct {
							Path     string `json:"path"`
							PathType string `json:"pathType"`
							Backend  struct {
								Service *struct {
									Name string `json:"name"`
									Port struct {
										Number int    `json:"number"`
										Name   string `json:"name"`
									} `json:"port"`
								} `json:"service"`
							} `json:"backend"`
						} `json:"paths"`
					} `json:"http"`
				} `json:"rules"`
			} `json:"spec"`
		} `json:"items"`
	}
	err = kubeGet(cl, kc, "/apis/networking.k8s.io/v1/ingresses", &ing)
	if kubeSilent(err) {
		return
	}
	if err == nil {
		for _, it := range ing.Items {
			for _, rule := range it.Spec.Rules {
				if rule.HTTP == nil {
					continue
				}
				for _, p := range rule.HTTP.Paths {
					if p.Backend.Service == nil {
						continue
					}
					add(rule.Host, it.Metadata.Namespace, p.Backend.Service.Name, p.Backend.Service.Port.Number,
						p.Backend.Service.Port.Name, p.Path, p.PathType == "Exact")
				}
			}
		}
	}
	kubeRoutes.Store(rt)
}

// probeSiteCluster — проверка через сервис кластера. ok=false: домен кластер не
// маршрутизирует, проверять так нечего.
func probeSiteCluster(p siteProbe) (siteProbeResult, bool) {
	rt, _ := kubeRoutes.Load().(*kubeRouteTable)
	if rt == nil {
		return siteProbeResult{}, false
	}
	u, err := url.Parse(p.URL)
	if err != nil || u.Hostname() == "" {
		return siteProbeResult{}, false
	}
	path := u.EscapedPath()
	if path == "" {
		path = "/"
	}
	rule, ok := rt.match(u.Hostname(), path)
	if !ok {
		return siteProbeResult{}, false
	}
	res := siteProbeResult{
		ID: p.ID, KwUpFound: true,
		Via: fmt.Sprintf("cluster:%s/%s:%d", rule.ns, rule.svc, rule.port),
	}
	timeout := probeTimeout(p)
	req, err := probeRequest(p, "http://"+net.JoinHostPort(rule.ip, strconv.Itoa(rule.port))+u.RequestURI())
	if err != nil {
		res.Error = err.Error()
		return res, true
	}
	req.Host = u.Host // приложение видит тот же Host, что пришёл бы через шлюз
	client := &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			DialContext:       (&net.Dialer{Timeout: timeout}).DialContext,
			DisableKeepAlives: true,
			Proxy:             nil,
		},
		CheckRedirect: probeRedirect(p, u, req.URL),
	}
	start := time.Now()
	resp, err := client.Do(req)
	res.LatencyMs = int(time.Since(start).Milliseconds())
	if err != nil {
		res.Error = err.Error()
		return res, true
	}
	defer resp.Body.Close()
	probeFinalResponse(p, resp, &res)
	// Сертификат — у шлюза: приложение за ним отвечает по HTTP. Шлюз не отвечает вовсе — сайт
	// недоступен и посетителям, даже если приложение живо.
	if addr, ok := hostLookup(rt.tls, u.Hostname()); ok && u.Scheme == "https" {
		conn, err := tls.DialWithDialer(&net.Dialer{Timeout: timeout}, "tcp", addr,
			&tls.Config{ServerName: u.Hostname(), InsecureSkipVerify: true}) //nolint:gosec // нужны только срок и издатель
		if err != nil {
			res.Code = 0
			res.Error = "gateway " + addr + ": " + err.Error()
			return res, true
		}
		if cs := conn.ConnectionState(); len(cs.PeerCertificates) > 0 {
			res.CertExpires = cs.PeerCertificates[0].NotAfter.Unix()
			res.CertIssuer = cs.PeerCertificates[0].Issuer.CommonName
		}
		conn.Close()
	}
	return res, true
}

// ---- проверка изнутри через свои адреса сервера ----
// Веб-сервер не всегда слушает localhost: на сервере с несколькими адресами прокси бывает
// опубликован только на одном (443 соседнего адреса держит VPN), и проверка изнутри видела
// "порт закрыт". Тогда агент пробует тот же порт на адресах СВОИХ интерфейсов: это та же
// машина, а не чужой хост, и направить агента куда-то еще панель по-прежнему не может.
// Первыми идут адреса, в которые резолвится сам домен. Из ответивших по https берем тот, чей
// сертификат выписан на этот домен: соседний адрес может держать совсем другая служба.

// ownIPs - адреса интерфейсов сервера без лупбека и link-local (подменяется в тестах)
var ownIPs = func() []net.IP {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil
	}
	var out []net.IP
	for _, a := range addrs {
		n, ok := a.(*net.IPNet)
		if !ok || n.IP.IsLoopback() || n.IP.IsLinkLocalUnicast() || n.IP.IsUnspecified() || n.IP.IsMulticast() {
			continue
		}
		out = append(out, n.IP)
	}
	return out
}

// hostIPs - адреса, в которые резолвится домен (подменяется в тестах)
var hostIPs = func(host string) []net.IP {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
	if err != nil {
		return nil
	}
	out := make([]net.IP, 0, len(ips))
	for _, ip := range ips {
		out = append(out, ip.IP)
	}
	return out
}

// ownFrontIP - свой адрес сервера, на котором слушает порт сайта, "" - нет такого
func ownFrontIP(p siteProbe) string {
	u, err := url.Parse(p.URL)
	if err != nil || u.Hostname() == "" {
		return ""
	}
	port := u.Port()
	if port == "" {
		port = map[string]string{"http": "80", "https": "443"}[u.Scheme]
	}
	if !localProbePorts[port] {
		return ""
	}
	host := u.Hostname()
	own := ownIPs()
	var cands []net.IP
	seen := map[string]bool{}
	for _, ip := range hostIPs(host) {
		for _, o := range own {
			if ip.Equal(o) && !seen[o.String()] {
				seen[o.String()] = true
				cands = append(cands, o)
			}
		}
	}
	for _, o := range own {
		if !seen[o.String()] {
			seen[o.String()] = true
			cands = append(cands, o)
		}
	}
	if len(cands) > 32 {
		cands = cands[:32] // k8s-ноды с сотней адресов: порт сайта слушают первые
	}
	wait := probeTimeout(p)
	if wait > 3*time.Second {
		wait = 3 * time.Second
	}
	fallback := ""
	for _, ip := range cands {
		conn, err := net.DialTimeout("tcp", net.JoinHostPort(ip.String(), port), wait)
		if err != nil {
			continue
		}
		if u.Scheme != "https" {
			conn.Close()
			return ip.String()
		}
		tc := tls.Client(conn, &tls.Config{ServerName: host, InsecureSkipVerify: true}) //nolint:gosec // смотрим только имя в сертификате
		_ = tc.SetDeadline(time.Now().Add(wait))
		err = tc.Handshake()
		match := err == nil && len(tc.ConnectionState().PeerCertificates) > 0 &&
			tc.ConnectionState().PeerCertificates[0].VerifyHostname(host) == nil
		tc.Close()
		if match {
			return ip.String()
		}
		if fallback == "" {
			fallback = ip.String()
		}
	}
	return fallback
}

// ---- проверка в обход caddy и nginx ----
// Белый список прокси (caddy remote_ip + abort, nginx allow/deny) часто не пускает и сам
// сервер: проверка изнутри получала обрыв или 403, и чинилось это только правкой вайтлиста
// руками. Здесь агент, как с шлюзом кубера, находит бэкенд, куда прокси отправляет этот домен,
// и спрашивает его напрямую с тем же Host. Сертификат снимает TLS-рукопожатием с самого прокси:
// рукопожатие проходит, белый список отказывает уже на уровне HTTP.
//
// Куда идти, агент берет только из конфигурации прокси на своем сервере: метки
// caddy-docker-proxy, живой конфиг caddy (admin API на localhost), Caddyfile, конфиг nginx.
// Панель присылает только URL.
type proxyRoute struct {
	hosts  []string // имена сайта в нижнем регистре, "*.example.com" - маска
	path   string   // префикс пути, "" - любой
	proxy  string   // caddy, nginx
	scheme string   // http или https до бэкенда
	addr   string   // хост:порт бэкенда
	name   string   // как назвать бэкенд в мониторе: "container app-1:80" или "addr 127.0.0.1:8080"
	// прокси меняет начало пути: cut срезает (handle_path, uri strip_prefix), на его место ставит to
	// (proxy_pass с путем)
	cut, to string
	exact   bool             // nginx "location = путь": только этот путь, и он главнее префиксов
	rx      []*regexp.Regexp // regexp-локации nginx, которые заберут запрос раньше этой; nil - не разобрали
}

func orRoot(path string) string { // http://a.test - это запрос пути /
	if path == "" {
		return "/"
	}
	return path
}

// taken - путь мог уйти в regexp-локацию: что там сделают с путем, не знаем
func (r proxyRoute) taken(path string) bool {
	return slices.ContainsFunc(r.rx, func(x *regexp.Regexp) bool { return x == nil || x.MatchString(path) })
}

// uri - с каким путем и параметрами прокси спросит бэкенд
func (r proxyRoute) uri(u *url.URL) string {
	rest, ok := strings.CutPrefix(orRoot(u.EscapedPath()), r.cut)
	if r.cut == "" || !ok || r.exact && rest != "" || r.taken(orRoot(u.Path)) {
		return u.RequestURI()
	}
	rest = r.to + rest
	if !strings.HasPrefix(rest, "/") {
		rest = "/" + rest
	}
	if u.RawQuery != "" {
		rest += "?" + u.RawQuery
	}
	return rest
}

// caddyCut - что срежет handle_path с этим матчером: "/api/*" -> "/api"
func caddyCut(m string) string {
	return strings.TrimSuffix(strings.TrimSuffix(m, "*"), "/")
}

// caddyStrip - что срежет директива "uri [путь] strip_prefix X" (args - ее слова после uri)
func caddyStrip(args []string) string {
	if len(args) == 3 && (args[0] == "*" || strings.HasPrefix(args[0], "/")) {
		args = args[1:]
	}
	if len(args) != 2 || args[0] != "strip_prefix" || strings.Contains(args[1], "{") {
		return "" // именованный матчер, другая правка пути или переменная
	}
	return "/" + strings.Trim(args[1], "/")
}

var (
	proxyRoutesMu    sync.Mutex
	proxyRoutesAt    time.Time
	proxyRoutesCache []proxyRoute
	// подменяется в тестах
	proxyRoutesLoad = loadProxyRoutes
)

// proxyRoutes - таблица маршрутов прокси, раз в минуту: конфиг меняется выкаткой, а сайтов за
// белым списком на сервере бывает десяток
func proxyRoutes() []proxyRoute {
	proxyRoutesMu.Lock()
	defer proxyRoutesMu.Unlock()
	if proxyRoutesCache == nil || time.Since(proxyRoutesAt) > time.Minute {
		proxyRoutesCache = proxyRoutesLoad()
		proxyRoutesAt = time.Now()
	}
	return proxyRoutesCache
}

// matchProxyRoute - маршрут для хоста и пути: точное имя главнее маски, дальше точный путь, самый длинный
// префикс пути, при равенстве - первый найденный (метки раньше Caddyfile и nginx)
func matchProxyRoute(routes []proxyRoute, host, path string) (proxyRoute, bool) {
	host = strings.ToLower(host)
	best, bestScore := proxyRoute{}, -1
	for _, r := range routes {
		hs := -1
		for _, h := range r.hosts {
			switch {
			case h == host:
				hs = 2
			case hs < 1 && strings.HasPrefix(h, "*.") && strings.HasSuffix(host, h[1:]) &&
				!strings.Contains(strings.TrimSuffix(host, h[1:]), "."):
				hs = 1
			}
		}
		if hs < 0 || !strings.HasPrefix(path, r.path) || r.exact && path != r.path {
			continue
		}
		score := hs<<17 + len(r.path)
		if r.exact {
			score += 1 << 16
		}
		if score > bestScore {
			best, bestScore = r, score
		}
	}
	return best, bestScore >= 0
}

// proxyCtr - контейнер из списка docker: метки, адреса в сетях и смонтированные файлы
type proxyCtr struct {
	name, image, project, service string
	labels                        map[string]string
	nets                          map[string]string // сеть -> IP
	mounts                        map[string]string // путь в контейнере -> путь на хосте
}

func proxyContainers() []proxyCtr {
	if !dockerPresent() {
		return nil
	}
	var raw []struct {
		Names           []string
		Image           string
		Labels          map[string]string
		NetworkSettings struct {
			Networks map[string]struct{ IPAddress string }
		}
		Mounts []struct{ Source, Destination string }
	}
	if dockerGet(dockerHTTP(5*time.Second), "/containers/json", &raw) != nil {
		return nil
	}
	out := make([]proxyCtr, 0, len(raw))
	for _, c := range raw {
		pc := proxyCtr{image: c.Image, labels: c.Labels, nets: map[string]string{}, mounts: map[string]string{}}
		if len(c.Names) > 0 {
			pc.name = strings.TrimPrefix(c.Names[0], "/")
		}
		pc.project = c.Labels["com.docker.compose.project"]
		pc.service = c.Labels["com.docker.compose.service"]
		for n, s := range c.NetworkSettings.Networks {
			if s.IPAddress != "" {
				pc.nets[n] = s.IPAddress
			}
		}
		for _, m := range c.Mounts {
			pc.mounts[m.Destination] = m.Source
		}
		out = append(out, pc)
	}
	return out
}

func loadProxyRoutes() []proxyRoute {
	cs := proxyContainers()
	out := caddyLabelRoutes(cs)
	out = append(out, caddyAdminRoutes(cs)...)
	files := []string{"/etc/caddy/Caddyfile"}
	for _, c := range cs {
		if !strings.Contains(c.image, "caddy") {
			continue
		}
		if src := c.mounts["/etc/caddy/Caddyfile"]; src != "" {
			files = append(files, src)
		} else if src := c.mounts["/etc/caddy"]; src != "" {
			files = append(files, filepath.Join(src, "Caddyfile"))
		}
	}
	for i, f := range files {
		if b, err := os.ReadFile(f); err == nil {
			// Caddyfile из контейнера: localhost там - сам caddy, а имена - контейнеры
			out = append(out, caddyfileRoutes(string(b), cs, i == 0)...)
		}
	}
	return append(out, nginxRoutes("/etc/nginx/nginx.conf", cs)...)
}

// caddyNets - сети, в которых стоит caddy: адрес бэкенда берем из них
func caddyNets(cs []proxyCtr) map[string]bool {
	nets := map[string]bool{}
	for _, c := range cs {
		if strings.Contains(c.image, "caddy") {
			for n := range c.nets {
				nets[n] = true
			}
		}
	}
	return nets
}

// ctrIP - адрес контейнера: в сети caddy, иначе первый по имени сети
func ctrIP(c proxyCtr, nets map[string]bool) string {
	names := make([]string, 0, len(c.nets))
	for n := range c.nets {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, n := range names {
		if nets[n] {
			return c.nets[n]
		}
	}
	if len(names) > 0 {
		return c.nets[names[0]]
	}
	return ""
}

// findCtr - контейнер по имени из конфига прокси: имя контейнера или сервис compose (сначала в
// том же проекте)
func findCtr(cs []proxyCtr, name, project string) (proxyCtr, bool) {
	for _, c := range cs {
		if c.name == name {
			return c, true
		}
	}
	for pass := 0; pass < 2; pass++ {
		for _, c := range cs {
			if c.service == name && (pass == 1 || c.project == project) {
				return c, true
			}
		}
	}
	return proxyCtr{}, false
}

// upstreamAddr - адрес бэкенда из записи прокси "[схема://]хост[:порт]". inCtr: прокси в
// контейнере, имена там - контейнеры, а localhost - сам прокси (до него с хоста не дойти)
func upstreamAddr(proxy, up string, cs []proxyCtr, nets map[string]bool, project string, inCtr bool) (proxyRoute, bool) {
	scheme := "http"
	if i := strings.Index(up, "://"); i > 0 {
		switch up[:i] {
		case "https":
			scheme = "https"
		case "http", "h2c":
		default:
			return proxyRoute{}, false
		}
		up = up[i+3:]
	}
	up = strings.TrimSuffix(up, "/")
	if up == "" || strings.ContainsAny(up, "{}$/ ") {
		return proxyRoute{}, false // плейсхолдер, переменная, unix-сокет
	}
	host, port, err := net.SplitHostPort(up)
	if err != nil {
		host, port = strings.Trim(up, "[]"), "80"
		if scheme == "https" {
			port = "443"
		}
	}
	r := proxyRoute{proxy: proxy, scheme: scheme}
	ip := net.ParseIP(host)
	switch {
	case ip != nil && ip.IsLoopback() && inCtr, host == "localhost" && inCtr:
		return proxyRoute{}, false
	case ip != nil || host == "localhost":
		r.addr = net.JoinHostPort(host, port)
		r.name = "addr " + r.addr
	default:
		c, ok := findCtr(cs, host, project)
		if ok && ctrIP(c, nets) != "" {
			r.addr = net.JoinHostPort(ctrIP(c, nets), port)
			r.name = "container " + c.name + ":" + port
		} else if inCtr {
			return proxyRoute{}, false // имя из DNS docker-сети, с хоста не резолвится
		} else {
			r.addr = net.JoinHostPort(host, port)
			r.name = "addr " + r.addr
		}
	}
	return r, true
}

// caddyHosts - адреса сайта caddy ("https://a.example.com:443, b.example.com") -> имена
func caddyHosts(s string) []string {
	var out []string
	for _, f := range strings.FieldsFunc(s, func(r rune) bool { return r == ',' || r == ' ' || r == '\t' }) {
		if i := strings.Index(f, "://"); i >= 0 {
			f = f[i+3:]
		}
		if i := strings.IndexAny(f, "/"); i >= 0 {
			f = f[:i]
		}
		if h, _, err := net.SplitHostPort(f); err == nil {
			f = h
		}
		f = strings.ToLower(strings.TrimSpace(f))
		if f != "" && !strings.HasPrefix(f, ":") && !strings.ContainsAny(f, "{}") {
			out = append(out, f)
		}
	}
	return out
}

// caddyPath - путь-матчер caddy ("/api/*", "/api*") -> префикс
func caddyPath(m string) string {
	return strings.TrimSuffix(m, "*")
}

var upstreamsTpl = regexp.MustCompile(`\{\{\s*upstreams\s*([^}]*)\}\}`)

var labelOrderRe = regexp.MustCompile(`^[0-9]+_|_[0-9]+$`)

// caddyLabelRoutes - маршруты из меток caddy-docker-proxy: caddy (caddy_N) = адреса сайта,
// caddy.reverse_proxy = "{{upstreams [схема] [порт]}}" (сам контейнер) или адрес бэкенда.
// Блоки handle/route без матчера или с путем тоже
func caddyLabelRoutes(cs []proxyCtr) []proxyRoute {
	nets := caddyNets(cs)
	var out []proxyRoute
	for _, c := range cs {
		keys := make([]string, 0, len(c.labels))
		for k := range c.labels {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			if k != "caddy" && !(strings.HasPrefix(k, "caddy_") && !strings.Contains(k, ".")) {
				continue
			}
			hosts := caddyHosts(c.labels[k])
			if len(hosts) == 0 {
				continue
			}
			type rp struct{ key, path, cut string }
			cand := []rp{{k + ".reverse_proxy", "", ""}}
			for _, blk := range []string{"handle", "handle_path", "route"} {
				for _, bk := range keys {
					// порядок и номер у одинаковых директив: caddy.1_handle, caddy.handle_1
					rest := strings.TrimPrefix(bk, k+".")
					if rest == bk || strings.Contains(rest, ".") || labelOrderRe.ReplaceAllString(rest, "") != blk {
						continue
					}
					m := strings.TrimSpace(c.labels[bk])
					if m == "" || strings.HasPrefix(m, "/") {
						cut := ""
						if blk == "handle_path" {
							cut = caddyCut(m)
						}
						cut += caddyStrip(strings.Fields(c.labels[bk+".uri"]))
						cand = append(cand, rp{bk + ".reverse_proxy", caddyPath(m), cut})
					}
				}
			}
			for _, cd := range cand {
				v, ok := c.labels[cd.key]
				if !ok {
					continue
				}
				for _, r := range caddyLabelUpstream(v, c, cs, nets) {
					r.hosts, r.path, r.cut = hosts, cd.path, cd.cut
					out = append(out, r)
				}
			}
		}
	}
	return out
}

func caddyLabelUpstream(v string, c proxyCtr, cs []proxyCtr, nets map[string]bool) []proxyRoute {
	if m := upstreamsTpl.FindStringSubmatch(v); m != nil {
		scheme, port := "http", ""
		for _, a := range strings.Fields(m[1]) {
			switch {
			case a == "https":
				scheme = "https"
			case a == "http" || a == "h2c":
			default:
				if _, err := strconv.Atoi(a); err == nil {
					port = a
				}
			}
		}
		if port == "" {
			port = map[string]string{"http": "80", "https": "443"}[scheme]
		}
		ip := ctrIP(c, nets)
		if ip == "" {
			return nil
		}
		return []proxyRoute{{proxy: "caddy", scheme: scheme, addr: net.JoinHostPort(ip, port),
			name: "container " + c.name + ":" + port}}
	}
	f := strings.Fields(v)
	if len(f) > 0 && (strings.HasPrefix(f[0], "@") || strings.HasPrefix(f[0], "/") || f[0] == "*") {
		return nil // матчер у самой директивы: не знаем, подходит ли запрос
	}
	if len(f) == 0 {
		return nil
	}
	if r, ok := upstreamAddr("caddy", f[0], cs, nets, c.project, true); ok {
		return []proxyRoute{r}
	}
	return nil
}

// caddyAdminRoutes - живой конфиг caddy на самом сервере (admin API на localhost:2019): в нем
// и сайты из Caddyfile, и уже подставленные адреса бэкендов
func caddyAdminRoutes(cs []proxyCtr) []proxyRoute {
	cl := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	resp, err := cl.Get("http://127.0.0.1:2019/config/apps/http/servers")
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil
	}
	var servers map[string]struct {
		Routes []caddyJRoute `json:"routes"`
	}
	if json.NewDecoder(io.LimitReader(resp.Body, 8<<20)).Decode(&servers) != nil {
		return nil
	}
	var out []proxyRoute
	for _, s := range servers {
		out = append(out, caddyJSONRoutes(s.Routes, nil, "", "", cs)...)
	}
	return out
}

type caddyJRoute struct {
	Match []struct {
		Host []string `json:"host"`
		Path []string `json:"path"`
	} `json:"match"`
	Handle []struct {
		Handler   string        `json:"handler"`
		Strip     string        `json:"strip_path_prefix"`
		Routes    []caddyJRoute `json:"routes"`
		Upstreams []struct {
			Dial string `json:"dial"`
		} `json:"upstreams"`
		Transport *struct {
			TLS json.RawMessage `json:"tls"`
		} `json:"transport"`
	} `json:"handle"`
}

func caddyJSONRoutes(routes []caddyJRoute, hosts []string, path, cut string, cs []proxyCtr) []proxyRoute {
	var out []proxyRoute
	for _, rt := range routes {
		h, p := hosts, path
		for _, m := range rt.Match {
			if len(m.Host) > 0 {
				h = nil
				for _, x := range m.Host {
					h = append(h, strings.ToLower(x))
				}
			}
			if len(m.Path) > 0 {
				p = caddyPath(m.Path[0])
			}
		}
		for _, hd := range rt.Handle {
			switch hd.Handler {
			case "rewrite":
				if hd.Strip != "" && len(rt.Match) == 0 {
					cut = hd.Strip // handle_path: действует и на следующие маршруты этого блока
				}
			case "subroute":
				out = append(out, caddyJSONRoutes(hd.Routes, h, p, cut, cs)...)
			case "reverse_proxy":
				if len(h) == 0 || len(hd.Upstreams) == 0 {
					continue
				}
				up := hd.Upstreams[0].Dial
				if hd.Transport != nil && len(hd.Transport.TLS) > 0 {
					up = "https://" + up
				}
				if r, ok := upstreamAddr("caddy", up, cs, caddyNets(cs), "", false); ok {
					r.hosts, r.path, r.cut = h, p, cut
					out = append(out, r)
				}
			}
		}
	}
	return out
}

// confNode - директива конфига с аргументами и вложенным блоком (Caddyfile, nginx)
type confNode struct {
	args     []string
	children []confNode
}

// confTokens - слова, "{", "}", ";" и (для Caddyfile) "\n"; комментарии и кавычки снимаются
func confTokens(s string, lines bool) []string {
	var out []string
	var cur strings.Builder
	flush := func() {
		if cur.Len() > 0 {
			out = append(out, cur.String())
			cur.Reset()
		}
	}
	for i := 0; i < len(s); i++ {
		ch := s[i]
		switch {
		case ch == '"' || ch == '\'':
			j := strings.IndexByte(s[i+1:], ch)
			if j < 0 {
				j = len(s) - i - 1
			}
			cur.WriteString(s[i+1 : i+1+j])
			i += j + 1
		case ch == '#' && cur.Len() == 0:
			for i < len(s) && s[i] != '\n' {
				i++
			}
			i--
		case ch == '\n':
			flush()
			if lines {
				out = append(out, "\n")
			}
		case ch == ' ' || ch == '\t' || ch == '\r':
			flush()
		case ch == ';' || ((ch == '{' || ch == '}') && (cur.Len() == 0 || !lines)):
			// "{" вплотную к слову в Caddyfile - плейсхолдер ({$VAR}, {http.request.host})
			if lines && ch == '{' && i+1 < len(s) && s[i+1] != ' ' && s[i+1] != '\n' && s[i+1] != '\r' && s[i+1] != '\t' {
				cur.WriteByte(ch)
				continue
			}
			flush()
			out = append(out, string(ch))
		default:
			cur.WriteByte(ch)
		}
	}
	flush()
	return out
}

// confTree - дерево директив из токенов: директива кончается на ";", перевод строки или блок
func confTree(toks []string, pos *int) []confNode {
	var out []confNode
	var args []string
	for *pos < len(toks) {
		t := toks[*pos]
		*pos++
		switch t {
		case ";", "\n":
			if len(args) > 0 {
				out = append(out, confNode{args: args})
				args = nil
			}
		case "{":
			n := confNode{args: args}
			n.children = confTree(toks, pos)
			out = append(out, n)
			args = nil
		case "}":
			if len(args) > 0 {
				out = append(out, confNode{args: args})
			}
			return out
		default:
			args = append(args, t)
		}
	}
	if len(args) > 0 {
		out = append(out, confNode{args: args})
	}
	return out
}

// caddyfileRoutes - сайты Caddyfile: адреса перед "{", внутри reverse_proxy (в том числе в
// handle/handle_path/route с путем). onHost - Caddyfile самого сервера (иначе смонтирован в
// контейнер caddy)
func caddyfileRoutes(text string, cs []proxyCtr, onHost bool) []proxyRoute {
	pos := 0
	nets := caddyNets(cs)
	var out []proxyRoute
	var walk func(nodes []confNode, hosts []string, path, cut string)
	walk = func(nodes []confNode, hosts []string, path, cut string) {
		for _, n := range nodes {
			if len(n.args) > 0 && n.args[0] == "uri" { // caddy выполняет uri раньше reverse_proxy, где бы она ни стояла
				cut += caddyStrip(n.args[1:])
			}
		}
		for _, n := range nodes {
			if len(n.args) == 0 {
				continue
			}
			switch n.args[0] {
			case "reverse_proxy":
				ups := n.args[1:]
				if len(ups) > 0 && strings.HasPrefix(ups[0], "@") {
					continue // именованный матчер: не знаем, подходит ли запрос
				}
				if len(ups) > 0 && (strings.HasPrefix(ups[0], "/") || ups[0] == "*") {
					ups = ups[1:]
				}
				if len(ups) == 0 {
					for _, c := range n.children {
						if len(c.args) > 1 && c.args[0] == "to" {
							ups = c.args[1:]
						}
					}
				}
				if len(ups) == 0 {
					continue
				}
				p := path
				if len(n.args) > 1 && strings.HasPrefix(n.args[1], "/") {
					p = caddyPath(n.args[1])
				}
				if r, ok := upstreamAddr("caddy", ups[0], cs, nets, "", !onHost); ok {
					r.hosts, r.path, r.cut = hosts, p, cut
					out = append(out, r)
				}
			case "handle", "handle_path", "route":
				p := path
				if len(n.args) > 1 {
					if !strings.HasPrefix(n.args[1], "/") {
						continue // именованный матчер: не знаем, подходит ли запрос
					}
					p = caddyPath(n.args[1])
				}
				c := cut
				if n.args[0] == "handle_path" && len(n.args) > 1 {
					c = caddyCut(n.args[1])
				}
				walk(n.children, hosts, p, c)
			}
		}
	}
	for _, site := range confTree(confTokens(text, true), &pos) {
		if len(site.args) == 0 || strings.HasPrefix(site.args[0], "(") || site.children == nil {
			continue // глобальные опции и сниппеты
		}
		if hosts := caddyHosts(strings.Join(site.args, " ")); len(hosts) > 0 {
			walk(site.children, hosts, "", "")
		}
	}
	return out
}

// nginxConf - конфиг nginx с подставленными include (не глубже 8 уровней)
func nginxConf(path string, depth int) []string {
	b, err := os.ReadFile(path)
	if err != nil || depth > 8 {
		return nil
	}
	toks := confTokens(string(b), false)
	var out []string
	for i := 0; i < len(toks); i++ {
		if toks[i] == "include" && i+2 < len(toks) && toks[i+2] == ";" &&
			(i == 0 || toks[i-1] == ";" || toks[i-1] == "{" || toks[i-1] == "}") {
			pat := toks[i+1]
			if !filepath.IsAbs(pat) {
				pat = filepath.Join("/etc/nginx", pat)
			}
			files, _ := filepath.Glob(pat)
			for _, f := range files {
				out = append(out, nginxConf(f, depth+1)...)
			}
			i += 2
			continue
		}
		out = append(out, toks[i])
	}
	return out
}

// nginxRx - выражения regexp-локаций блока: "~ ^/api/", "~* \.php$"
func nginxRx(nodes []confNode) []*regexp.Regexp {
	var out []*regexp.Regexp
	for _, n := range nodes {
		if len(n.args) < 2 || n.args[0] != "location" || !strings.HasPrefix(n.args[1], "~") {
			continue
		}
		s := strings.Join(n.args[1:], "")
		if e, ok := strings.CutPrefix(s, "~*"); ok {
			s = "(?i)" + e
		} else {
			s = s[1:]
		}
		x, err := regexp.Compile(s)
		if err != nil {
			x = nil // выражение PCRE, которого Go не понимает
		}
		out = append(out, x)
	}
	return out
}

// nginxRoutes - server_name и location с proxy_pass из конфига nginx на самом сервере
func nginxRoutes(conf string, cs []proxyCtr) []proxyRoute {
	toks := nginxConf(conf, 0)
	if len(toks) == 0 {
		return nil
	}
	pos := 0
	tree := confTree(toks, &pos)
	ups := map[string]string{}
	var servers []confNode
	var scan func(nodes []confNode)
	scan = func(nodes []confNode) {
		for _, n := range nodes {
			switch {
			case len(n.args) == 2 && n.args[0] == "upstream":
				for _, c := range n.children {
					if len(c.args) > 1 && c.args[0] == "server" {
						ups[n.args[1]] = c.args[1]
						break
					}
				}
			case len(n.args) == 1 && n.args[0] == "server" && n.children != nil:
				servers = append(servers, n)
			case len(n.args) == 1 && n.args[0] == "http":
				scan(n.children)
			}
		}
	}
	scan(tree)
	var out []proxyRoute
	for _, s := range servers {
		var hosts []string
		for _, d := range s.children {
			if len(d.args) > 1 && d.args[0] == "server_name" {
				for _, h := range d.args[1:] {
					h = strings.ToLower(h)
					switch {
					case h == "_" || strings.HasPrefix(h, "~") || h == "":
					case strings.HasPrefix(h, "."):
						hosts = append(hosts, h[1:], "*"+h)
					default:
						hosts = append(hosts, h)
					}
				}
			}
		}
		if len(hosts) == 0 {
			continue
		}
		for _, loc := range s.children {
			if len(loc.args) < 2 || loc.args[0] != "location" {
				continue
			}
			path, mod := loc.args[1], ""
			if (path == "=" || path == "^~") && len(loc.args) > 2 {
				path, mod = loc.args[2], path
			}
			if !strings.HasPrefix(path, "/") {
				continue // regex-локации не разбираем
			}
			for _, d := range loc.children {
				if len(d.args) < 2 || d.args[0] != "proxy_pass" {
					continue
				}
				pp := d.args[1]
				scheme, rest := "http", pp
				if i := strings.Index(pp, "://"); i > 0 {
					scheme, rest = pp[:i], pp[i+3:]
				}
				cut, to := "", ""
				if i := strings.Index(rest, "/"); i >= 0 {
					if to = rest[i:]; !strings.Contains(to, "$") {
						cut = path // у proxy_pass есть путь: nginx ставит его вместо location
					}
					rest = rest[:i]
				}
				if a, ok := ups[rest]; ok {
					rest = a
				}
				if strings.HasPrefix(rest, "unix:") {
					continue
				}
				if r, ok := upstreamAddr("nginx", scheme+"://"+rest, cs, nil, "", false); ok {
					r.hosts, r.path, r.cut, r.to, r.exact = hosts, path, cut, to, mod == "="
					r.rx = nginxRx(loc.children)
					if mod == "" { // = и ^~ regexp-локации сервера не смотрят
						r.rx = append(r.rx, nginxRx(s.children)...)
					}
					if r.path == "/" && !r.exact {
						r.path = ""
					}
					out = append(out, r)
				}
			}
		}
	}
	return out
}

// probeSiteProxy - проверка бэкенда прокси напрямую. ok=false: на сервере не нашлось прокси,
// который знает этот домен. front - адрес, где прокси принял соединение (localhost или свой
// адрес сервера): с него снимаем сертификат
func probeSiteProxy(p siteProbe, front string) (siteProbeResult, bool) {
	u, err := url.Parse(p.URL)
	if err != nil || u.Hostname() == "" {
		return siteProbeResult{}, false
	}
	rt, ok := matchProxyRoute(proxyRoutes(), u.Hostname(), orRoot(u.EscapedPath()))
	if !ok {
		return siteProbeResult{}, false
	}
	res := siteProbeResult{ID: p.ID, KwUpFound: true, Via: "proxy:" + rt.proxy + " " + rt.name}
	timeout := probeTimeout(p)
	req, err := probeRequest(p, rt.scheme+"://"+rt.addr+rt.uri(u))
	if err != nil {
		res.Error = err.Error()
		return res, true
	}
	req.Host = u.Host // бэкенд видит тот же Host, что пришел бы через прокси
	check, seen := probeRedirect(p, u, req.URL), u
	client := &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			DialContext: (&net.Dialer{Timeout: timeout}).DialContext,
			// бэкенд за прокси по https обычно со своим внутренним сертификатом
			TLSClientConfig:   &tls.Config{ServerName: u.Hostname(), InsecureSkipVerify: true}, //nolint:gosec // сертификат сайта проверяется на прокси
			DisableKeepAlives: true,
			Proxy:             nil,
		},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if err := check(req, via); err != nil {
				return err
			}
			// Location читает посетитель: его путь снова пройдет через прокси, и тот снова срежет начало
			loc, err := seen.Parse(req.Response.Header.Get("Location"))
			if err != nil || !sameProbeHostname(loc.Hostname(), u.Hostname()) {
				return nil
			}
			seen = loc
			if to, err := url.ParseRequestURI(rt.uri(loc)); err == nil {
				req.URL.Path, req.URL.RawPath, req.URL.RawQuery = to.Path, to.RawPath, to.RawQuery
			}
			return nil
		},
	}
	start := time.Now()
	resp, err := client.Do(req)
	res.LatencyMs = int(time.Since(start).Milliseconds())
	if err != nil {
		res.Error = err.Error()
		return res, true
	}
	defer resp.Body.Close()
	probeFinalResponse(p, resp, &res)
	if u.Scheme != "https" {
		return res, true
	}
	port := u.Port()
	if port == "" {
		port = "443"
	}
	addr := net.JoinHostPort(front, port)
	conn, err := net.DialTimeout("tcp", addr, timeout)
	if err != nil {
		// бэкенд жив, а прокси не принимает соединения - посетители сайт не видят
		res.Code = 0
		res.Error = "front " + addr + ": " + err.Error()
		return res, true
	}
	tc := tls.Client(conn, &tls.Config{ServerName: u.Hostname(), InsecureSkipVerify: true}) //nolint:gosec // нужны только срок и издатель
	_ = tc.SetDeadline(time.Now().Add(timeout))
	// рукопожатие не прошло (белый список уже на уровне TLS) - просто без срока сертификата
	if tc.Handshake() == nil {
		if cs := tc.ConnectionState(); len(cs.PeerCertificates) > 0 {
			res.CertExpires = cs.PeerCertificates[0].NotAfter.Unix()
			res.CertIssuer = cs.PeerCertificates[0].Issuer.CommonName
		}
	}
	tc.Close()
	return res, true
}

// sitePar - столько сайтов проверяем разом
const sitePar = 8

var (
	siteBusy = map[int]bool{} // проверка идет или ждет очереди (под siteMu)
	siteSem  = make(chan struct{}, sitePar)
)

// runSiteProbes — прогоняет созревшие задания в фоне, каждое в своей горутине: сайт, который молчит
// до таймаута, не задерживает остальные. Каждое со своим интервалом: панель может проверять сайт раз
// в минуту, а отчёт агента идёт своим тактом.
func runSiteProbes(list []siteProbe) {
	siteMu.Lock()
	defer siteMu.Unlock()
	now := time.Now()
	for _, p := range list {
		every := max(time.Duration(p.Interval)*time.Second, 15*time.Second)
		if last, seen := siteRunAt[p.ID]; siteBusy[p.ID] || seen && now.Sub(last) < every {
			continue
		}
		siteBusy[p.ID] = true
		go func(p siteProbe) {
			siteSem <- struct{}{}
			defer func() { <-siteSem }()
			r := probeSite(p)
			siteMu.Lock()
			defer siteMu.Unlock()
			delete(siteBusy, p.ID)
			siteRunAt[p.ID] = time.Now()
			siteLast[p.ID] = r
		}(p)
	}
}

// collectSiteProbes — то, что накопили с прошлого отчёта. Чистим задания, которых
// панель больше не присылает: иначе снятый монитор жил бы в отчётах вечно.
func collectSiteProbes(known map[int]bool) []siteProbeResult {
	siteMu.Lock()
	defer siteMu.Unlock()
	out := make([]siteProbeResult, 0, len(siteLast))
	for id, r := range siteLast {
		if !known[id] {
			delete(siteLast, id)
			delete(siteRunAt, id)
			continue
		}
		out = append(out, r)
	}
	return out
}

// selfUpdate — БЕЗОПАСНОЕ самообновление. Ставит новый бинарь ТОЛЬКО если:
//  1. подпись манифеста верна (вшитый пубключ);
//  2. версия в манифесте == запрошенной панелью И строго новее текущей (анти-откат);
//  3. sha256 и размер скачанного бинаря совпали с подписанным манифестом.
//
// Иначе — отказ, продолжаем работать на текущей версии. Новый бинарь идет на пробу
// (startTrial, selfupdate.go): exec в него после слива команд, штатным он станет, когда
// продержится пробу (trialReportOK). Root не нужен: бинарь в каталоге агента-владельца.
func selfUpdate(panelURL, want string) error {
	base := strings.TrimRight(panelURL, "/")
	if trialPending() {
		return fmt.Errorf("текущая версия еще на пробе - обновимся, когда она продержится")
	}
	// анти-откат и от штатного бинаря: его мог обновить другой экземпляр агента (2.75). Штатный уже
	// новее процесса и не старше цели - переходим в него, а не пробуем
	if staged, err := stagedSelf(); err == nil {
		if inst := installedAhead(staged, want); inst != "" && versionNewer(inst, version) {
			return switchToInstalled(staged, inst)
		}
	}

	manBytes, err := httpGetLimited(base+"/api/agent/manifest", 1<<20)
	if err != nil {
		return fmt.Errorf("манифест: %w", err)
	}
	sigRaw, err := httpGetLimited(base+"/api/agent/manifest.sig", 4<<10)
	if err != nil {
		return fmt.Errorf("подпись: %w", err)
	}
	sig, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(sigRaw)))
	if err != nil {
		return permanent(fmt.Errorf("подпись не base64: %w", err))
	}
	pub, err := base64.StdEncoding.DecodeString(updatePubKeyB64)
	if err != nil || len(pub) != ed25519.PublicKeySize {
		return permanent(fmt.Errorf("некорректный вшитый пубключ"))
	}
	if !ed25519.Verify(ed25519.PublicKey(pub), manBytes, sig) {
		return permanent(fmt.Errorf("ПОДПИСЬ МАНИФЕСТА НЕВЕРНА — отказ (возможна подмена)"))
	}

	var m manifest
	if err := json.Unmarshal(manBytes, &m); err != nil {
		return permanent(fmt.Errorf("манифест не JSON: %w", err))
	}
	if m.Version != want {
		return permanent(fmt.Errorf("панель просит %s, а подписан %s — отказ", want, m.Version))
	}
	if !versionNewer(m.Version, version) {
		return permanent(fmt.Errorf("%s не новее текущей %s — отказ (анти-откат)", m.Version, version))
	}
	st := otaNowState()
	if err := manifestFresh(m, st.now); err != nil {
		return otaFreshErr(m, err, st)
	}
	art, ok := m.Artifacts[runtime.GOARCH]
	if !ok {
		return permanent(fmt.Errorf("в манифесте нет артефакта для %s", runtime.GOARCH))
	}

	// Подлинность сжатого та же: распакованный бинарь сверяется с подписанным sha256 ниже.
	self, err := selfExe()
	if err != nil {
		return err
	}
	self = stagedPath(self) // процесс снятой пробы работает из пробного файла
	bin := trialBinary(self, art)
	need := int64(art.Size)
	if bin != nil {
		need = 0 // пробный бинарь уже на диске
	}
	room := func() error { return updateRoom(self, need, partPath(m.Version, art.Size)) }
	enough := func() bool { return room() == nil }
	if err := room(); err != nil {
		return laterError{err, noRoomPause, enough}
	}
	if bin == nil {
		if bin, err = downloadBinary(base, m.Version, art); err != nil {
			return err
		}
	}
	// Дальше огрызок не нужен ни при каком исходе: либо ставим, либо он битый.
	if pp := partPath(m.Version, art.Size); pp != "" {
		defer os.Remove(pp)
	}
	sum := sha256.Sum256(bin)
	if hex.EncodeToString(sum[:]) != art.SHA256 {
		return permanent(fmt.Errorf("sha256 бинаря не совпал с подписанным — отказ (подмена)"))
	}
	if len(bin) != art.Size {
		return permanent(fmt.Errorf("размер бинаря не совпал с подписанным — отказ"))
	}

	// Огрызок убираем здесь, а не defer'ом: exec заменяет процесс раньше, чем defer
	// сработает, и докачанный файл оставался рядом с бинарем навсегда, по одному на релиз.
	if pp := partPath(m.Version, art.Size); pp != "" {
		os.Remove(pp)
	}
	err = startTrial(self, m.Version, bin)
	if errors.Is(err, syscall.ENOSPC) || errors.Is(err, syscall.EDQUOT) {
		// место кончилось уже во время записи. statfs его видит (квота) - ждем паузу целиком
		if enough() {
			enough = nil
		}
		return laterError{err, noRoomPause, enough}
	}
	return err
}

// --- сбор метрик из /proc и statfs ---

func cpuFromFields(f []string) cpuStat {
	p := make([]uint64, 10)
	for i, s := range f {
		if i >= 10 {
			break
		}
		p[i], _ = strconv.ParseUint(s, 10, 64)
	}
	var c cpuStat
	for _, v := range p {
		c.total += v
	}
	c.user = p[0] + p[1] // user + nice
	c.system = p[2]      // system
	c.idle = p[3]        // idle
	c.iowait = p[4]      // iowait
	c.irq = p[5] + p[6]  // irq + softirq
	return c
}

// readCPUAll — агрегат «cpu » + per-core «cpu0/cpu1/…» из /proc/stat одним чтением.
func readCPUAll() (agg cpuStat, cores []cpuStat) {
	f, err := os.Open("/proc/stat")
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 2 || !strings.HasPrefix(fields[0], "cpu") {
			continue
		}
		if fields[0] == "cpu" {
			agg = cpuFromFields(fields[1:])
		} else { // cpu0, cpu1, …
			cores = append(cores, cpuFromFields(fields[1:]))
		}
	}
	return
}

func round1(x float64) float64 { return float64(int64(x*10+0.5)) / 10 }

// busyPct — загрузка ядра (%) по дельте: 100 - idle%.
func busyPct(cur, prev cpuStat) float64 {
	if cur.total <= prev.total { // iowait у ядра бывает меньше прежнего, а разность беззнаковая
		return 0
	}
	dt := float64(cur.total - prev.total)
	idle := 0.0
	if cur.idle >= prev.idle {
		idle = float64(cur.idle-prev.idle) / dt * 100
	}
	return 100 - idle
}

// readFreqMHz — средняя текущая частота ядер (МГц) из /proc/cpuinfo «cpu MHz».
func readFreqMHz() (float64, bool) {
	f, err := os.Open("/proc/cpuinfo")
	if err != nil {
		return 0, false
	}
	defer f.Close()
	var sum float64
	var n int
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		if !strings.HasPrefix(sc.Text(), "cpu MHz") {
			continue
		}
		if _, v, ok := strings.Cut(sc.Text(), ":"); ok {
			if x, e := strconv.ParseFloat(strings.TrimSpace(v), 64); e == nil {
				sum += x
				n++
			}
		}
	}
	if n == 0 {
		return 0, false
	}
	return sum / float64(n), true
}

func readMilliC(path string) float64 {
	b, err := os.ReadFile(path)
	if err != nil {
		return -1
	}
	v, err := strconv.ParseFloat(strings.TrimSpace(string(b)), 64)
	if err != nil {
		return -1
	}
	return v / 1000.0 // милли-°C → °C
}

// readTempC — температура CPU (°C): hwmon coretemp/k10temp/cpu_thermal или
// thermal_zone с CPU-типом. На VM обычно НЕТ датчика → (0, false).
func readTempC() (float64, bool) {
	best := -1.0
	if ents, err := os.ReadDir("/sys/class/hwmon"); err == nil {
		for _, e := range ents {
			base := "/sys/class/hwmon/" + e.Name()
			nb, _ := os.ReadFile(base + "/name")
			nm := strings.TrimSpace(string(nb))
			if nm == "coretemp" || nm == "k10temp" || strings.Contains(nm, "cpu") {
				if t := readMilliC(base + "/temp1_input"); t > best {
					best = t
				}
			}
		}
	}
	if zones, err := os.ReadDir("/sys/class/thermal"); err == nil {
		for _, z := range zones {
			if !strings.HasPrefix(z.Name(), "thermal_zone") {
				continue
			}
			base := "/sys/class/thermal/" + z.Name()
			tb, _ := os.ReadFile(base + "/type")
			ty := strings.ToLower(strings.TrimSpace(string(tb)))
			if strings.Contains(ty, "cpu") || strings.Contains(ty, "pkg") ||
				strings.Contains(ty, "core") || strings.Contains(ty, "x86") {
				if t := readMilliC(base + "/temp"); t > best {
					best = t
				}
			}
		}
	}
	if best < 0 {
		return 0, false
	}
	return best, true
}

// readThrottleCount — суммарный накопительный счётчик тепловых троттлингов по всем
// ядрам (core+package). На VM файлов нет → (0, false).
func readThrottleCount() (uint64, bool) {
	ents, err := os.ReadDir("/sys/devices/system/cpu")
	if err != nil {
		return 0, false
	}
	var sum uint64
	found := false
	for _, e := range ents {
		if !strings.HasPrefix(e.Name(), "cpu") {
			continue
		}
		tt := "/sys/devices/system/cpu/" + e.Name() + "/thermal_throttle/"
		for _, name := range []string{"core_throttle_count", "package_throttle_count"} {
			if b, err := os.ReadFile(tt + name); err == nil {
				if v, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 64); err == nil {
					sum += v
					found = true
				}
			}
		}
	}
	return sum, found
}

func meminfo() map[string]uint64 {
	m := map[string]uint64{}
	f, err := os.Open("/proc/meminfo")
	if err != nil {
		return m
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		parts := strings.Fields(sc.Text())
		if len(parts) < 2 {
			continue
		}
		key := strings.TrimSuffix(parts[0], ":")
		v, _ := strconv.ParseUint(parts[1], 10, 64)
		m[key] = v * 1024 // кБ → байты
	}
	return m
}

// readVmstat — накопительные счётчики страниц swap in/out, major faults и OOM-киллов (/proc/vmstat).
// oomOK=false, если поля oom_kill нет (старое ядро <4.13).
func readVmstat() (swpin, swpout, majflt, oom uint64, oomOK bool) {
	f, err := os.Open("/proc/vmstat")
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		k, v, ok := strings.Cut(sc.Text(), " ")
		if !ok {
			continue
		}
		switch k {
		case "pswpin":
			swpin, _ = strconv.ParseUint(strings.TrimSpace(v), 10, 64)
		case "pswpout":
			swpout, _ = strconv.ParseUint(strings.TrimSpace(v), 10, 64)
		case "pgmajfault":
			majflt, _ = strconv.ParseUint(strings.TrimSpace(v), 10, 64)
		case "oom_kill":
			oom, _ = strconv.ParseUint(strings.TrimSpace(v), 10, 64)
			oomOK = true
		}
	}
	return
}

// readOOMVictim — имя последнего OOM-убитого процесса из кольцевого буфера ядра
// (/dev/kmsg). Best-effort: без CAP_SYSLOG при dmesg_restrict=1 вернёт "" — тогда
// панель покажет алерт без имени. Юнит агента даёт AmbientCapabilities=CAP_SYSLOG.
func readOOMVictim() string {
	return readOOMVictimPath("/dev/kmsg")
}

func readOOMVictimPath(path string) string {
	return lastOOMVictim(func(each func(string)) bool { return readKmsgPath(path, each) })
}

func lastOOMVictim(kmsg func(func(string)) bool) string {
	victim := ""
	kmsg(func(msg string) {
		if v := parseOOMVictim(msg); v != "" {
			victim = v // берём ПОСЛЕДНИЙ (самый свежий)
		}
	})
	return victim
}

// readKmsg - сообщения кольцевого буфера ядра по порядку, без метаданных. false - прочитан не весь.
func readKmsg(each func(string)) bool {
	return readKmsgPath("/dev/kmsg", each)
}

func readKmsgPath(path string, each func(string)) bool {
	// os.File.Read скрывает EAGAIN ожиданием в runtime netpoll даже с O_NONBLOCK.
	// Прямой syscall сохраняет неблокирующее чтение и не ждет новых сообщений.
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return false
	}
	defer syscall.Close(fd)
	return readKmsgRecords(func(buf []byte) (int, error) { return syscall.Read(fd, buf) }, each)
}

const kmsgMaxReads = 65536

func readKmsgRecords(read func([]byte) (int, error), each func(string)) bool {
	buf := make([]byte, 8192)
	// Поток printk может пополняться быстрее чтения; ограничиваем и ошибки,
	// и успешные записи.
	deadline := time.Now().Add(250 * time.Millisecond)
	for reads := 0; reads < kmsgMaxReads && time.Now().Before(deadline); reads++ {
		n, err := read(buf)
		if err == syscall.EINTR || err == syscall.EPIPE {
			// EPIPE: кольцо перезаписано, ядро уже передвинуло курсор к доступной записи.
			continue
		}
		if err != nil || n == 0 { // EAGAIN (буфер вычитан), EOF или недоступный журнал
			return err == nil || err == syscall.EAGAIN
		}
		line := string(buf[:n])
		if i := strings.IndexByte(line, ';'); i >= 0 { // текст после метаданных
			line = line[i+1:]
		}
		each(line)
	}
	return false
}

func parseOOMVictim(s string) string {
	// «Out of memory: Killed process 1234 (mysqld) …» / «Killed process 1234 (comm)»
	if idx := strings.Index(s, "Killed process "); idx >= 0 {
		rest := strings.TrimSpace(s[idx+len("Killed process "):])
		parts := strings.SplitN(rest, " ", 2)
		pid, comm := parts[0], ""
		if len(parts) > 1 {
			if a := strings.IndexByte(parts[1], '('); a >= 0 {
				if b := strings.IndexByte(parts[1][a+1:], ')'); b >= 0 {
					comm = parts[1][a+1 : a+1+b]
				}
			}
		}
		if comm != "" {
			return fmt.Sprintf("%s (pid %s)", comm, pid)
		}
	}
	// cgroup v2: «oom-kill:…,task=mysqld,pid=1234,…»
	if strings.Contains(s, "oom-kill:") {
		task, pid := oomKV(s, "task="), oomKV(s, "pid=")
		if task != "" {
			if pid != "" {
				return fmt.Sprintf("%s (pid %s)", task, pid)
			}
			return task
		}
	}
	return ""
}

func oomKV(s, key string) string {
	i := strings.Index(s, key)
	if i < 0 {
		return ""
	}
	rest := s[i+len(key):]
	if end := strings.IndexAny(rest, ", \n"); end >= 0 {
		return rest[:end]
	}
	return rest
}

func loadavg() []float64 {
	b, err := os.ReadFile("/proc/loadavg")
	if err != nil {
		return nil
	}
	parts := strings.Fields(string(b))
	out := make([]float64, 0, 3)
	for i := 0; i < 3 && i < len(parts); i++ {
		v, _ := strconv.ParseFloat(parts[i], 64)
		out = append(out, v)
	}
	return out
}

// суммарные счётчики rx/tx по всем интерфейсам кроме lo (/proc/net/dev)
func readNet() (rx, tx uint64) {
	f, err := os.Open("/proc/net/dev")
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := sc.Text()
		iface, data, ok := strings.Cut(line, ":")
		if !ok {
			continue // строки-заголовки без ":"
		}
		if strings.TrimSpace(iface) == "lo" {
			continue
		}
		fields := strings.Fields(data)
		if len(fields) < 9 {
			continue
		}
		r, _ := strconv.ParseUint(fields[0], 10, 64) // receive bytes
		t, _ := strconv.ParseUint(fields[8], 10, 64) // transmit bytes
		rx += r
		tx += t
	}
	return
}

type netCtr struct{ rx, tx, errs, drops uint64 }

// счётчики rx/tx + ошибки/дропы по каждому интерфейсу (/proc/net/dev),
// кроме lo и veth-пар docker'а. Порядок полей (после «iface:»):
// rx: bytes packets errs drop … | tx: bytes packets errs drop …
func readNetIfaces() map[string]netCtr {
	m := map[string]netCtr{}
	f, err := os.Open("/proc/net/dev")
	if err != nil {
		return m
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		iface, data, ok := strings.Cut(sc.Text(), ":")
		if !ok {
			continue
		}
		name := strings.TrimSpace(iface)
		if name == "lo" || strings.HasPrefix(name, "veth") {
			continue
		}
		fields := strings.Fields(data)
		if len(fields) < 9 {
			continue
		}
		r, _ := strconv.ParseUint(fields[0], 10, 64)
		t, _ := strconv.ParseUint(fields[8], 10, 64)
		var errs, drops uint64
		if len(fields) >= 12 {
			re, _ := strconv.ParseUint(fields[2], 10, 64)  // rx errs
			rd, _ := strconv.ParseUint(fields[3], 10, 64)  // rx drop
			te, _ := strconv.ParseUint(fields[10], 10, 64) // tx errs
			td, _ := strconv.ParseUint(fields[11], 10, 64) // tx drop
			errs, drops = re+te, rd+td
		}
		m[name] = netCtr{r, t, errs, drops}
	}
	return m
}

// виртуальные/служебные устройства, которые не считаем за «диск»
func skipDiskDev(name string) bool {
	for _, p := range []string{"loop", "ram", "fd", "sr", "dm-", "md", "nbd", "zram"} {
		if strings.HasPrefix(name, p) {
			return true
		}
	}
	return false
}

// раздел ли это (sda1 при наличии sda; nvme0n1p1 при наличии nvme0n1) — чтобы не
// считать I/O дважды. Цельные диски (sda, vda, nvme0n1, mmcblk0) — не разделы.
func isPartition(name string, all map[string]bool) bool {
	i := len(name)
	for i > 0 && name[i-1] >= '0' && name[i-1] <= '9' {
		i--
	}
	if i == len(name) { // нет хвостовых цифр → цельный диск
		return false
	}
	base := name[:i]
	if strings.HasSuffix(base, "p") { // nvme0n1p1 → nvme0n1
		base = base[:len(base)-1]
	}
	return base != "" && base != name && all[base]
}

// суммарные счётчики дискового I/O по цельным физическим дискам (/proc/diskstats):
// сектора (×512 = байты) прочитано/записано и число операций чтения/записи.
func readDiskIO() (rdBytes, wrBytes, rdOps, wrOps uint64) {
	f, err := os.Open("/proc/diskstats")
	if err != nil {
		return
	}
	defer f.Close()
	type row struct {
		name                   string
		rIOs, rSec, wIOs, wSec uint64
	}
	var rows []row
	names := map[string]bool{}
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 10 {
			continue
		}
		name := fields[2]
		names[name] = true
		rIOs, _ := strconv.ParseUint(fields[3], 10, 64) // reads completed
		rSec, _ := strconv.ParseUint(fields[5], 10, 64) // sectors read
		wIOs, _ := strconv.ParseUint(fields[7], 10, 64) // writes completed
		wSec, _ := strconv.ParseUint(fields[9], 10, 64) // sectors written
		rows = append(rows, row{name, rIOs, rSec, wIOs, wSec})
	}
	for _, r := range rows {
		if skipDiskDev(r.name) || isPartition(r.name, names) {
			continue
		}
		rdOps += r.rIOs
		wrOps += r.wIOs
		rdBytes += r.rSec * 512
		wrBytes += r.wSec * 512
	}
	return
}

type diskCtr struct {
	rIOs, wIOs, rTicks, wTicks, ioTicks uint64
}

// per-device счётчики для %util и await (/proc/diskstats), только цельные диски:
// rIOs/wIOs — завершённые операции; rTicks/wTicks — время в очереди/обслуживании (мс);
// ioTicks (поле 13) — время, когда устройство было занято (база для %util).
func readDiskDevs() map[string]diskCtr {
	m := map[string]diskCtr{}
	f, err := os.Open("/proc/diskstats")
	if err != nil {
		return m
	}
	defer f.Close()
	type raw struct {
		name string
		c    diskCtr
	}
	var rows []raw
	names := map[string]bool{}
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 13 {
			continue
		}
		name := fields[2]
		names[name] = true
		rIOs, _ := strconv.ParseUint(fields[3], 10, 64)
		rTicks, _ := strconv.ParseUint(fields[6], 10, 64)
		wIOs, _ := strconv.ParseUint(fields[7], 10, 64)
		wTicks, _ := strconv.ParseUint(fields[10], 10, 64)
		ioTicks, _ := strconv.ParseUint(fields[12], 10, 64)
		rows = append(rows, raw{name, diskCtr{rIOs, wIOs, rTicks, wTicks, ioTicks}})
	}
	for _, r := range rows {
		if skipDiskDev(r.name) || isPartition(r.name, names) {
			continue
		}
		m[r.name] = r.c
	}
	return m
}

// температура диска (°C) из hwmon под блочным устройством (drivetemp для SATA,
// nvme для NVMe). nil, если датчика нет (частый случай на VM без passthrough).
func readDiskTemp(dev string) *float64 {
	base := "/sys/block/" + dev + "/device/hwmon"
	ents, err := os.ReadDir(base)
	if err != nil {
		return nil
	}
	for _, e := range ents {
		if t := readMilliC(base + "/" + e.Name() + "/temp1_input"); t >= 0 {
			return &t
		}
	}
	return nil
}

// conntrack: текущее число отслеживаемых соединений и лимит таблицы (0,0 если модуль не загружен).
func readConntrack() (count, max float64) {
	rd := func(p string) float64 {
		b, err := os.ReadFile(p)
		if err != nil {
			return -1
		}
		v, _ := strconv.ParseFloat(strings.TrimSpace(string(b)), 64)
		return v
	}
	count = rd("/proc/sys/net/netfilter/nf_conntrack_count")
	max = rd("/proc/sys/net/netfilter/nf_conntrack_max")
	if max < 0 {
		max = rd("/proc/sys/net/nf_conntrack_max")
	}
	if count < 0 {
		count = 0
	}
	if max < 0 {
		max = 0
	}
	return
}

// сокеты из /proc/net/sockstat (+sockstat6): всего, TCP inuse, TCP time-wait, UDP inuse.
func readSockstat() (used, tcp, tw, udp float64) {
	pf := func(fields []string, key string) float64 {
		for i := 0; i+1 < len(fields); i++ {
			if fields[i] == key {
				v, _ := strconv.ParseFloat(fields[i+1], 64)
				return v
			}
		}
		return 0
	}
	parse := func(p string) {
		f, err := os.Open(p)
		if err != nil {
			return
		}
		defer f.Close()
		sc := bufio.NewScanner(f)
		for sc.Scan() {
			fields := strings.Fields(sc.Text())
			if len(fields) < 2 {
				continue
			}
			switch fields[0] {
			case "sockets:":
				used += pf(fields, "used")
			case "TCP:", "TCP6:":
				tcp += pf(fields, "inuse")
				tw += pf(fields, "tw") // tw есть только в v4
			case "UDP:", "UDP6:":
				udp += pf(fields, "inuse")
			}
		}
	}
	parse("/proc/net/sockstat")
	parse("/proc/net/sockstat6")
	return
}

// USER_HZ (jiffies/сек) — на практике 100 на всех Linux x86/arm; без cgo sysconf
// недоступен. Ошибка в константе лишь мас­штабирует CPU%, порядок топа не меняет.
const clkTck = 100.0

// сколько процессов слать в каждом топе
const topProcN = 8

type procSample struct {
	ticks   uint64 // utime+stime (jiffies)
	rss     uint64 // резидентная память, байты
	comm    string
	threads int
	state   string
	start   uint64 // starttime: тиков от загрузки (возраст процесса, отличить переиспользованный pid)
}

// снимок всех процессов из /proc/<pid>/stat: тики CPU (utime+stime), RSS, имя.
// comm в stat — в скобках и может содержать пробелы/скобки → берём по последней ')'.
func readProcs() map[int]procSample {
	m := map[int]procSample{}
	ents, err := os.ReadDir("/proc")
	if err != nil {
		return m
	}
	ps := uint64(os.Getpagesize())
	for _, e := range ents {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue // не числовой каталог (не PID)
		}
		b, err := os.ReadFile("/proc/" + e.Name() + "/stat")
		if err != nil {
			continue // процесс завершился между ReadDir и чтением
		}
		if p, ok := parseProcStat(string(b), ps); ok {
			m[pid] = p
		}
	}
	return m
}

// parseProcStat - одна строка /proc/<pid>/stat; page - размер страницы (rss там в страницах)
func parseProcStat(s string, page uint64) (procSample, bool) {
	op := strings.IndexByte(s, '(')
	cl := strings.LastIndexByte(s, ')')
	if op < 0 || cl < 0 || cl < op || cl+2 >= len(s) {
		return procSample{}, false
	}
	comm := s[op+1 : cl]
	tail := strings.Fields(s[cl+2:]) // поля начиная с state (поле 3)
	if len(tail) < 22 {
		return procSample{}, false
	}
	state := tail[0]                                   // поле 3
	utime, _ := strconv.ParseUint(tail[11], 10, 64)    // поле 14
	stime, _ := strconv.ParseUint(tail[12], 10, 64)    // поле 15
	threads, _ := strconv.Atoi(tail[17])               // поле 20 (num_threads)
	rssPages, _ := strconv.ParseUint(tail[21], 10, 64) // поле 24 (страницы)
	start, _ := strconv.ParseUint(tail[19], 10, 64)    // поле 22 (starttime)
	return procSample{ticks: utime + stime, rss: rssPages * page, comm: comm, threads: threads, state: state, start: start}, true
}

// приватная память процесса ≈ RSS − общая (RssShmem). Для postgres/redis это
// снимает двойной учёт shared_buffers, из-за которого все бэкенды показывали
// одинаковый гигантский RSS.
func privateRSS(p procStat) uint64 {
	if p.Shared >= p.RSS {
		return 0
	}
	return p.RSS - p.Shared
}

// topProcs строит два топ-N среза: по CPU% (дельта тиков за интервал) и по
// приватной памяти. Топ-CPU и кандидаты топа памяти обогащаются cmdline/владельцем/
// общей памятью (несколько десятков чтений /proc за интервал — дёшево).
// Возвращаемые срезы — независимые копии (append копирует значения).
func topProcs(prev, cur sample) (topCPU, topMem []procStat) {
	el := cur.at.Sub(prev.at).Seconds()
	if len(cur.procs) == 0 || el <= 0 {
		return nil, nil
	}
	list := make([]procStat, 0, len(cur.procs))
	for pid, c := range cur.procs {
		cpu := 0.0
		if p, ok := prev.procs[pid]; ok && c.ticks >= p.ticks {
			cpu = float64(c.ticks-p.ticks) / clkTck / el * 100
		}
		list = append(list, procStat{
			Pid: pid, Comm: c.comm, CPU: round1(cpu), RSS: c.rss,
			Threads: c.threads, State: c.state,
		})
	}
	// топ по CPU
	sort.Slice(list, func(i, j int) bool { return list[i].CPU > list[j].CPU })
	topCPU = append(topCPU, list[:min(topProcN, len(list))]...)
	for i := range topCPU {
		enrichProc(&topCPU[i])
	}
	// память: берём широкий набор кандидатов по RSS, обогащаем (узнаём общую
	// память), затем пересортировываем по приватной и берём топ-N. Любой процесс
	// с большой приватной памятью попадёт в кандидаты, т.к. private ≤ RSS.
	sort.Slice(list, func(i, j int) bool { return list[i].RSS > list[j].RSS })
	cand := list[:min(topProcN*3, len(list))]
	for i := range cand {
		enrichProc(&cand[i])
	}
	sort.Slice(cand, func(i, j int) bool { return privateRSS(cand[i]) > privateRSS(cand[j]) })
	topMem = append(topMem, cand[:min(topProcN, len(cand))]...)
	return topCPU, topMem
}

const procCmdlineMax = 140

// cpuGroup - кто ест CPU: процессы с одним именем у одного владельца. По отдельности 49 зависших
// chrome теряются в топе, а вместе это 45 ядер одного пода.
type cpuGroup struct {
	Comm    string  `json:"comm"`
	Kind    string  `json:"kind,omitempty"`     // container | pod | unit; пусто - без владельца
	Owner   string  `json:"owner,omitempty"`    // имя контейнера, ns/имя пода или systemd-юнит
	N       int     `json:"n"`                  // процессов группы, евших CPU за интервал
	CPU     float64 `json:"cpu"`                // % одного ядра, сумма по группе
	Spin    int     `json:"spin,omitempty"`     // из них давно крутят по ядру (см. spinNowPct)
	SpinAge int64   `json:"spin_age,omitempty"` // возраст старшего такого, секунды
}

// Процесс "крутится": сейчас занимает ядро почти целиком, почти всю жизнь занимал так же и
// живет дольше spinMinAge. История не нужна: возраст и все потраченное время есть в /proc.
// Так выглядят зависшие браузеры и воркеры в пустом цикле (на k8s-a-prc 49 chrome по ядру
// 2-52 дня). Процесс, который недавно проснулся после долгого простоя, сюда не попадет, пока
// его среднее не подтянется, - зато обычная пиковая нагрузка не попадет никогда.
const (
	spinNowPct = 90.0
	spinAvgPct = 80.0
	spinMinAge = 6 * 3600.0
)

// подменяются в тестах: cgroup процесса и время с загрузки
var (
	procCgroup = func(pid int) string {
		b, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/cgroup")
		if err != nil {
			return ""
		}
		return string(b)
	}
	procUptime = func() float64 {
		b, err := os.ReadFile("/proc/uptime")
		if err != nil {
			return 0
		}
		f := strings.Fields(string(b))
		if len(f) == 0 {
			return 0
		}
		v, _ := strconv.ParseFloat(f[0], 64)
		return v
	}
)

// procOwner - чей процесс по его /proc/<pid>/cgroup: под (uid), контейнер docker (id) или
// systemd-юнит. Под важнее контейнера: перезапускают деплоймент, а не контейнер в нем.
func procOwner(cg string) (kind, id string) {
	for _, ln := range strings.Split(cg, "\n") {
		f := strings.SplitN(ln, ":", 3)
		if len(f) != 3 || f[2] == "/" || f[2] == "" {
			continue
		}
		segs := strings.Split(strings.Trim(f[2], "/"), "/")
		for i := len(segs) - 1; i >= 0; i-- {
			if uid := podUID(segs[i]); uid != "" {
				return "pod", uid
			}
		}
		for i := len(segs) - 1; i >= 0; i-- {
			sg := segs[i]
			if strings.HasPrefix(sg, "docker-") && strings.HasSuffix(sg, ".scope") {
				return "container", strings.TrimSuffix(strings.TrimPrefix(sg, "docker-"), ".scope")
			}
			if i > 0 && segs[i-1] == "docker" && len(sg) == 64 {
				return "container", sg
			}
		}
		for i := len(segs) - 1; i >= 0; i-- {
			if strings.HasSuffix(segs[i], ".service") {
				return "unit", segs[i]
			}
		}
	}
	return "", ""
}

// ownTopMem - владельцы процессов топа памяти: cgroup читается только у них (topProcN штук)
func ownTopMem(top []procStat, conts, pods map[string]string) {
	for i := range top {
		kind, id := procOwner(procCgroup(top[i].Pid))
		top[i].Kind, top[i].Owner = kind, ownerName(kind, id, conts, pods)
	}
}

// ownerName - владелец словами: имя контейнера или пода, иначе начало id
func ownerName(kind, id string, conts, pods map[string]string) string {
	switch kind {
	case "container":
		if n := conts[id]; n != "" {
			return n
		} else if len(id) > 12 {
			return id[:12]
		}
	case "pod":
		if n := pods[id]; n != "" {
			return n
		}
		return "pod " + id[:min(8, len(id))]
	}
	return id
}

// cpuGroups - процессы, евшие CPU за интервал, сложенные по (имя, владелец). cgroup читаем только
// у них: простаивающих большинство, и /proc/<pid>/cgroup на каждый процесс каждые 15 с незачем.
func cpuGroups(prev, cur sample, conts, pods map[string]string) []cpuGroup {
	el := cur.at.Sub(prev.at).Seconds()
	if len(cur.procs) == 0 || el <= 0 {
		return nil
	}
	up := procUptime()
	by := map[string]*cpuGroup{}
	for pid, c := range cur.procs {
		p, ok := prev.procs[pid]
		if !ok || c.start != p.start || c.ticks <= p.ticks {
			continue // новый процесс, чужой pid или не ел CPU
		}
		cpu := float64(c.ticks-p.ticks) / clkTck / el * 100
		if cpu < 1 {
			continue
		}
		kind, id := procOwner(procCgroup(pid))
		owner := ownerName(kind, id, conts, pods)
		key := c.comm + "\x00" + kind + "\x00" + owner
		g := by[key]
		if g == nil {
			g = &cpuGroup{Comm: c.comm, Kind: kind, Owner: owner}
			by[key] = g
		}
		g.N++
		g.CPU += cpu
		if age := up - float64(c.start)/clkTck; up > 0 && age >= spinMinAge && cpu >= spinNowPct &&
			float64(c.ticks)/clkTck/age*100 >= spinAvgPct {
			g.Spin++
			g.SpinAge = max(g.SpinAge, int64(age))
		}
	}
	list := make([]cpuGroup, 0, len(by))
	for _, g := range by {
		g.CPU = round1(g.CPU)
		list = append(list, *g)
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].CPU != list[j].CPU {
			return list[i].CPU > list[j].CPU
		}
		return list[i].Comm < list[j].Comm
	})
	var out []cpuGroup
	for i, g := range list {
		if (i < topProcN && g.CPU >= 5) || g.Spin >= 2 {
			out = append(out, g)
		}
	}
	return out
}

// containerNames / podNames - id контейнера и uid пода в человеческие имена для cpu_groups.
func containerNames(di *dockerInfo) map[string]string {
	m := map[string]string{}
	if di != nil {
		for _, c := range di.Containers {
			if c.id != "" {
				m[c.id] = c.Name
			}
		}
	}
	return m
}

func podNames(ki *kubeInfo) map[string]string {
	m := map[string]string{}
	if ki != nil {
		for _, p := range ki.Pods {
			if p.uid != "" {
				m[p.uid] = p.NS + "/" + p.Name
			}
		}
	}
	return m
}

// cgCPU - прошлый замер процессорного времени cgroup (контейнера, пода): по разнице с ним
// считается загрузка, как у top по тикам процесса.
var cgCPU = struct {
	sync.Mutex
	m map[string]cgCPUSample
}{m: map[string]cgCPUSample{}}

type cgCPUSample struct {
	usec uint64
	at   time.Time
}

// cpuRate - % одного ядра у cgroup с прошлого замера. Первый замер - 0: сравнивать не с чем.
// Замеры, не обновлявшиеся 10 минут (контейнер удален), выкидываются.
func cpuRate(key string, usec uint64, now time.Time) float64 {
	cgCPU.Lock()
	defer cgCPU.Unlock()
	prev, ok := cgCPU.m[key]
	cgCPU.m[key] = cgCPUSample{usec, now}
	for k, v := range cgCPU.m {
		if now.Sub(v.at) > 10*time.Minute {
			delete(cgCPU.m, k)
		}
	}
	el := now.Sub(prev.at).Seconds()
	if !ok || usec < prev.usec || el <= 0 {
		return 0
	}
	return round1(float64(usec-prev.usec) / 1e6 / el * 100)
}

// cgroupUsec - потраченное cgroup процессорное время, микросекунды: usage_usec из cpu.stat
// (cgroup v2) или cpuacct.usage в наносекундах (v1).
func cgroupUsec(dir string) (uint64, bool) {
	if b, err := os.ReadFile(dir + "/cpu.stat"); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			if f := strings.Fields(ln); len(f) == 2 && f[0] == "usage_usec" {
				v, err := strconv.ParseUint(f[1], 10, 64)
				return v, err == nil
			}
		}
	}
	if ns, ok := readUintFile(dir + "/cpuacct.usage"); ok {
		return ns / 1000, true
	}
	return 0, false
}

// containerCPU - процессорное время контейнера по его cgroup; пути те же, что у containerMem.
func containerCPU(root, id string) (uint64, bool) {
	if id == "" || strings.ContainsAny(id, "/.") {
		return 0, false
	}
	for _, dir := range []string{
		root + "/system.slice/docker-" + id + ".scope",
		root + "/docker/" + id,
		root + "/cpuacct/docker/" + id,
		root + "/cpu,cpuacct/docker/" + id,
	} {
		if v, ok := cgroupUsec(dir); ok {
			return v, true
		}
	}
	return 0, false
}

// podCPU - процессорное время подов этой ноды: uid -> микросекунды. Раскладки те же, что у
// podMem, у cgroup v1 - в контроллере cpuacct.
func podCPU(root string) map[string]uint64 {
	out := map[string]uint64{}
	for _, base := range []string{root, root + "/cpuacct", root + "/cpu,cpuacct"} {
		top, err := os.ReadDir(base)
		if err != nil {
			continue
		}
		for _, e := range top {
			if e.IsDir() && strings.HasPrefix(e.Name(), "kubepods") {
				podCPUWalk(base+"/"+e.Name(), 0, out)
			}
		}
		if len(out) > 0 {
			break
		}
	}
	return out
}

func podCPUWalk(dir string, depth int, out map[string]uint64) {
	ents, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range ents {
		if !e.IsDir() {
			continue
		}
		sub := dir + "/" + e.Name()
		if uid := podUID(e.Name()); uid != "" {
			if v, ok := cgroupUsec(sub); ok {
				out[uid] = v
			}
			continue
		}
		if depth < 2 {
			podCPUWalk(sub, depth+1, out)
		}
	}
}

// ── У своего лимита памяти ─────────────────────────────────────────────────────
// Контейнер, под или юнит, упершийся в свой лимит памяти, не всегда падает по OOM: ядро
// выкидывает его кэш и код, процесс тут же читает их с диска снова, и он работает, но в разы
// медленнее (база с лимитом 384Mi отвечала по 10 секунд). Сам процент от лимита ничего не
// говорит: кэш страниц заполняет любой лимит до краев, и это нормально. Беду видно по давлению
// памяти (PSI memory full - сколько времени все процессы cgroup стоят в ожидании памяти) и по
// скорости major faults и refault - как часто вытесненное приходится читать обратно. Все это в
// файлах cgroup v2, они читаются без прав. На v1 давления нет - не собираем.

// memLimit - cgroup у лимита: в отчет попадают только те, у кого занято от memLimRatio лимита
type memLimit struct {
	Kind string  `json:"kind"`        // container / pod / unit
	Name string  `json:"name"`        // имя контейнера, ns/под, юнит; без имени - начало id
	U    string  `json:"u,omitempty"` // у пода - начало uid: имя без kube-api панель найдет по отчету контроллера
	Lim  uint64  `json:"lim"`         // действующий лимит: меньшее из memory.max и memory.high
	Cur  uint64  `json:"cur"`         // memory.current, вместе с кэшем
	Anon uint64  `json:"anon"`        // анонимная память (куча процессов), ее ядру не выкинуть
	File uint64  `json:"file"`        // файловый кэш
	Some float64 `json:"some"`        // PSI memory some avg60, %
	Full float64 `json:"full"`        // PSI memory full avg60, %
	F10  float64 `json:"f10"`         // PSI memory full avg10, %
	MF   float64 `json:"mf"`          // major faults в секунду с прошлого замера
	RF   float64 `json:"rf"`          // refault (файлы и анонимная) в секунду с прошлого замера
}

const memLimRatio = 0.9

// cgMem - прошлые счетчики cgroup для скорости faults и refault
var cgMem = struct {
	sync.Mutex
	m map[string]cgMemSample
}{m: map[string]cgMemSample{}}

type cgMemSample struct {
	mf, rf uint64
	at     time.Time
}

// memLimits - контейнеры docker, поды этой ноды и юниты systemd у своего лимита памяти. Под - одной
// строкой: из самого пода и его контейнеров берется тот, кто ближе к лимиту (лимит бывает у пода,
// а бывает только у одного контейнера). Пустой список, а не nil: так панель отличает "никого у
// лимита" от агента, который этого еще не собирает.
func memLimits(root string, conts, pods map[string]string, now time.Time) []memLimit {
	out := []memLimit{}
	if _, err := os.Stat(root + "/cgroup.controllers"); err != nil {
		return out // не cgroup v2
	}
	cgMem.Lock()
	defer cgMem.Unlock()
	for k, v := range cgMem.m {
		if now.Sub(v.at) > 10*time.Minute {
			delete(cgMem.m, k)
		}
	}
	add := func(kind, name, u string, dirs []string) {
		var best *memLimit
		for _, d := range dirs {
			m, ok := memLimitAt(d, now)
			if ok && (best == nil || float64(m.Cur)/float64(m.Lim) > float64(best.Cur)/float64(best.Lim)) {
				best = &m
			}
		}
		if best != nil {
			best.Kind, best.Name, best.U = kind, name, u
			out = append(out, *best)
		}
	}
	for _, base := range []string{root + "/system.slice", root + "/docker"} {
		ents, _ := os.ReadDir(base)
		for _, e := range ents {
			n := e.Name()
			if !e.IsDir() || (base == root+"/system.slice" && !(strings.HasPrefix(n, "docker-") && strings.HasSuffix(n, ".scope"))) {
				continue
			}
			id := strings.TrimSuffix(strings.TrimPrefix(n, "docker-"), ".scope")
			if len(id) < 12 || strings.Contains(id, ".") {
				continue
			}
			name := conts[id]
			if name == "" {
				name = id[:12]
			}
			add("container", name, "", []string{base + "/" + n})
		}
	}
	podDirs := map[string]string{}
	if top, err := os.ReadDir(root); err == nil {
		for _, e := range top {
			if e.IsDir() && strings.HasPrefix(e.Name(), "kubepods") {
				ioPodDirs(root+"/"+e.Name(), 0, podDirs)
			}
		}
	}
	for uid, d := range podDirs {
		dirs := []string{d}
		if ents, err := os.ReadDir(d); err == nil {
			for _, e := range ents {
				if e.IsDir() {
					dirs = append(dirs, d+"/"+e.Name())
				}
			}
		}
		name := pods[uid]
		if name == "" {
			name = "pod " + uid[:8]
		}
		add("pod", name, uid[:8], dirs)
	}
	if ents, err := os.ReadDir(root + "/system.slice"); err == nil {
		for _, e := range ents {
			if e.IsDir() && strings.HasSuffix(e.Name(), ".service") {
				add("unit", e.Name(), "", []string{root + "/system.slice/" + e.Name()})
			}
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Full != out[j].Full {
			return out[i].Full > out[j].Full
		}
		return out[i].MF > out[j].MF
	})
	if len(out) > 20 {
		out = out[:20]
	}
	return out
}

// memLimitAt - одна cgroup: есть лимит и занято от memLimRatio - (замер, true). Счетчики для
// скорости запоминаются у всех, кто у лимита: первый замер - скорость 0, сравнивать не с чем.
func memLimitAt(dir string, now time.Time) (memLimit, bool) {
	lim, _ := readUintFile(dir + "/memory.max") // "max" - лимита нет, 0
	if h, ok := readUintFile(dir + "/memory.high"); ok && h > 0 && (lim == 0 || h < lim) {
		lim = h
	}
	cur, ok := readUintFile(dir + "/memory.current")
	if lim == 0 || !ok || float64(cur) < memLimRatio*float64(lim) {
		return memLimit{}, false
	}
	m := memLimit{Lim: lim, Cur: cur}
	st := cgroupStats(dir + "/memory.stat")
	m.Anon, m.File = st["anon"], st["file"]
	mf := st["pgmajfault"]
	// до ядра 5.9 refault один, без деления на файлы и анонимную
	rf := st["workingset_refault_file"] + st["workingset_refault_anon"] + st["workingset_refault"]
	if prev, ok := cgMem.m[dir]; ok {
		if el := now.Sub(prev.at).Seconds(); el > 0 && mf >= prev.mf && rf >= prev.rf {
			m.MF, m.RF = round1(float64(mf-prev.mf)/el), round1(float64(rf-prev.rf)/el)
		}
	}
	cgMem.m[dir] = cgMemSample{mf, rf, now}
	m.Some, m.Full, m.F10 = memPressure(dir + "/memory.pressure")
	return m, true
}

// cgroupStats - memory.stat целиком: ключ -> значение
func cgroupStats(path string) map[string]uint64 {
	out := map[string]uint64{}
	b, err := os.ReadFile(path)
	if err != nil {
		return out
	}
	for _, ln := range strings.Split(string(b), "\n") {
		if f := strings.Fields(ln); len(f) == 2 {
			if v, err := strconv.ParseUint(f[1], 10, 64); err == nil {
				out[f[0]] = v
			}
		}
	}
	return out
}

// memPressure - из memory.pressure ("some avg10=0.00 avg60=0.00 avg300=0.00 total=0", строка
// full так же): some avg60, full avg60, full avg10
func memPressure(path string) (some, full, full10 float64) {
	b, err := os.ReadFile(path)
	if err != nil {
		return
	}
	for _, ln := range strings.Split(string(b), "\n") {
		f := strings.Fields(ln)
		if len(f) < 3 {
			continue
		}
		val := func(s, key string) float64 {
			v, _ := strconv.ParseFloat(strings.TrimPrefix(s, key+"="), 64)
			return v
		}
		switch f[0] {
		case "some":
			some = val(f[2], "avg60")
		case "full":
			full10, full = val(f[1], "avg10"), val(f[2], "avg60")
		}
	}
	return
}

// ── Кто пишет на диск ──────────────────────────────────────────────────────────
// Запись и чтение за последний час по cgroup контейнеров docker, подов этой ноды и юнитов systemd
// (плюс user.slice - сессии и cron). Рядом с прогнозом износа SSD первый вопрос - кто это пишет, а
// /proc/<pid>/io чужих процессов агенту не прочитать: он работает не от root. io.stat у cgroup открыт
// всем. На cgroup v2 туда попадает и отложенная запись (writeback относится к cgroup, испачкавшей
// страницы), на v1 видна только прямая - об этом флаг disk_writers_v1.

// ioWriter - один пишущий: что это, сколько записал и прочитал и за сколько секунд (у недавно
// запущенного окно короче часа).
type ioWriter struct {
	Kind string `json:"kind"` // container / pod / unit
	Name string `json:"name"`
	W    uint64 `json:"w"` // байт записано за окно
	R    uint64 `json:"r"` // байт прочитано за окно
	S    int    `json:"s"` // окно, секунд
}

const (
	ioStep = time.Minute      // чаще незачем: io.stat у сотни cgroup раз в 15 секунд - пустая работа
	ioKeep = 65 * time.Minute // окно - около часа
	ioTopN = 8
)

type ioSample struct {
	at   time.Time
	r, w uint64
}

var ioState = struct {
	sync.Mutex
	hist   map[string][]ioSample
	last   time.Time
	top    []ioWriter
	v1     bool
	devs   map[string]string // "259:0" -> "nvme0n1"
	devsAt time.Time
}{hist: map[string][]ioSample{}}

// ioDevName - имя блочного устройства по maj:min из /sys/dev/block, с кэшем на час. Вызывается под
// ioState.Lock.
func ioDevName(mm string) string {
	if n, ok := ioState.devs[mm]; ok {
		return n
	}
	n := ""
	if l, err := os.Readlink("/sys/dev/block/" + mm); err == nil {
		n = filepath.Base(l)
	}
	if ioState.devs == nil {
		ioState.devs = map[string]string{}
	}
	ioState.devs[mm] = n
	return n
}

// cgroupIO - прочитано и записано cgroup: io.stat (v2) или blkio.throttle.io_service_bytes (v1).
// Над RAID и LVM считается логический уровень (md, dm): с зеркалом на дисках записи вдвое больше,
// чем сделал сам процесс, а вопрос - кто пишет. loop, zram и ram - не диски.
func cgroupIO(dir string, devName func(string) string) (r, w uint64, v1, ok bool) {
	type rw struct{ r, w uint64 }
	per := map[string]*rw{}
	if b, err := os.ReadFile(dir + "/io.stat"); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			f := strings.Fields(ln)
			if len(f) < 2 {
				continue
			}
			x := &rw{}
			for _, kv := range f[1:] {
				k, v, found := strings.Cut(kv, "=")
				if !found {
					continue
				}
				n, _ := strconv.ParseUint(v, 10, 64)
				switch k {
				case "rbytes":
					x.r = n
				case "wbytes":
					x.w = n
				}
			}
			per[f[0]] = x
		}
		ok = true
	} else if b, err := os.ReadFile(dir + "/blkio.throttle.io_service_bytes"); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			f := strings.Fields(ln)
			if len(f) != 3 {
				continue
			}
			n, _ := strconv.ParseUint(f[2], 10, 64)
			x := per[f[0]]
			if x == nil {
				x = &rw{}
				per[f[0]] = x
			}
			switch f[1] {
			case "Read":
				x.r = n
			case "Write":
				x.w = n
			}
		}
		ok, v1 = true, true
	}
	if !ok {
		return
	}
	names := map[string]string{}
	logical := false
	for d := range per {
		n := devName(d)
		names[d] = n
		if strings.HasPrefix(n, "md") || strings.HasPrefix(n, "dm-") {
			logical = true
		}
	}
	for d, x := range per {
		n := names[d]
		if strings.HasPrefix(n, "loop") || strings.HasPrefix(n, "zram") || strings.HasPrefix(n, "ram") {
			continue
		}
		if (strings.HasPrefix(n, "md") || strings.HasPrefix(n, "dm-")) != logical {
			continue
		}
		r += x.r
		w += x.w
	}
	return
}

type ioTarget struct{ key, kind, id, dir string }

// ioTargets - чью запись считаем. Раскладки cgroup те же, что у containerCPU и podCPU, у v1 - в
// контроллере blkio.
func ioTargets(root string, conts map[string]string) []ioTarget {
	var out []ioTarget
	isDir := func(d string) bool {
		st, err := os.Stat(d)
		return err == nil && st.IsDir()
	}
	for id := range conts {
		if id == "" || strings.ContainsAny(id, "/.") {
			continue
		}
		for _, d := range []string{root + "/system.slice/docker-" + id + ".scope", root + "/docker/" + id, root + "/blkio/docker/" + id,
			root + "/blkio/system.slice/docker-" + id + ".scope"} {
			if isDir(d) {
				out = append(out, ioTarget{"c:" + id, "container", id, d})
				break
			}
		}
	}
	for _, base := range []string{root, root + "/blkio"} {
		pods := map[string]string{}
		if top, err := os.ReadDir(base); err == nil {
			for _, e := range top {
				if e.IsDir() && strings.HasPrefix(e.Name(), "kubepods") {
					ioPodDirs(base+"/"+e.Name(), 0, pods)
				}
			}
		}
		for uid, d := range pods {
			out = append(out, ioTarget{"p:" + uid, "pod", uid, d})
		}
		if len(pods) > 0 {
			break
		}
	}
	for _, base := range []string{root + "/system.slice", root + "/blkio/system.slice"} {
		ents, err := os.ReadDir(base)
		if err != nil {
			continue
		}
		for _, e := range ents {
			if e.IsDir() && strings.HasSuffix(e.Name(), ".service") {
				out = append(out, ioTarget{"u:" + e.Name(), "unit", e.Name(), base + "/" + e.Name()})
			}
		}
		if u := filepath.Dir(base) + "/user.slice"; isDir(u) {
			out = append(out, ioTarget{"u:user.slice", "unit", "user.slice", u})
		}
		break
	}
	return out
}

func ioPodDirs(dir string, depth int, out map[string]string) {
	ents, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range ents {
		if !e.IsDir() {
			continue
		}
		sub := dir + "/" + e.Name()
		if uid := podUID(e.Name()); uid != "" {
			out[uid] = sub
			continue
		}
		if depth < 2 {
			ioPodDirs(sub, depth+1, out)
		}
	}
}

// diskWriters - топ пишущих за последний час. Замер не чаще ioStep, между замерами отдается прошлый
// результат. Счетчик меньше прошлого (контейнер пересоздан с тем же id, cgroup новая) - история
// этой cgroup заново.
func diskWriters(root string, conts, pods map[string]string, now time.Time) ([]ioWriter, bool) {
	ioState.Lock()
	defer ioState.Unlock()
	if !ioState.last.IsZero() && now.Sub(ioState.last) < ioStep {
		return ioState.top, ioState.v1
	}
	ioState.last = now
	if now.Sub(ioState.devsAt) > time.Hour {
		ioState.devs, ioState.devsAt = nil, now
	}
	seen := map[string]bool{}
	var list []ioWriter
	v1 := false
	for _, t := range ioTargets(root, conts) {
		r, w, isV1, ok := cgroupIO(t.dir, ioDevName)
		if !ok {
			continue
		}
		v1 = v1 || isV1
		seen[t.key] = true
		h := ioState.hist[t.key]
		if n := len(h); n > 0 && (r < h[n-1].r || w < h[n-1].w) {
			h = nil
		}
		h = append(h, ioSample{now, r, w})
		for len(h) > 1 && now.Sub(h[0].at) > ioKeep {
			h = h[1:]
		}
		ioState.hist[t.key] = h
		if len(h) < 2 || (w == h[0].w && r == h[0].r) {
			continue
		}
		list = append(list, ioWriter{Kind: t.kind, Name: ioName(t, conts, pods), W: w - h[0].w, R: r - h[0].r, S: int(now.Sub(h[0].at).Seconds())})
	}
	for k := range ioState.hist {
		if !seen[k] {
			delete(ioState.hist, k)
		}
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].W != list[j].W {
			return list[i].W > list[j].W
		}
		return list[i].R > list[j].R
	})
	if len(list) > ioTopN {
		list = list[:ioTopN]
	}
	ioState.top, ioState.v1 = list, v1
	return list, v1
}

// ioName - как цель называть людям: имя контейнера или под namespace/имя, без них - начало id
func ioName(t ioTarget, conts, pods map[string]string) string {
	switch t.kind {
	case "container":
		if n := conts[t.id]; n != "" {
			return n
		} else if len(t.id) > 12 {
			return t.id[:12]
		}
	case "pod":
		if n := pods[t.id]; n != "" {
			return n
		} else if len(t.id) >= 8 {
			return "pod " + t.id[:8]
		}
	}
	return t.id
}

// ── Кто качает трафик ──────────────────────────────────────────────────────────
// Принято и отдано за последний час контейнерами docker и подами этой ноды - рядом с лимитом
// тарифа первый вопрос, кто его съел. У cgroup сетевых счетчиков нет, поэтому через процесс:
// первый pid из cgroup.procs и его /proc/<pid>/net/dev - интерфейсы его сетевого пространства,
// кроме lo. Это читается и не от root, а ссылка /proc/<pid>/ns/net - нет, поэтому пространство
// узнается по inode файла net/dev: он общий у процессов одного пространства и свой у каждого.
// Сеть хоста (network_mode: host, hostNetwork) - inode как у самого агента, такие пропускаются:
// это трафик всего сервера. Контейнеры в одном пространстве (network_mode: container:X) - одна
// строка. В счетчики входит и обмен с другими контейнерами этого сервера, не только внешний.

type netUser struct {
	Kind string `json:"kind"` // container / pod
	Name string `json:"name"`
	Rx   uint64 `json:"rx"` // байт принято за окно
	Tx   uint64 `json:"tx"` // байт отдано за окно
	S    int    `json:"s"`  // окно, секунд
}

const netTopN = 8

var netState = struct {
	sync.Mutex
	hist map[string][]ioSample // r - принято, w - отдано
	last time.Time
	top  []netUser
}{hist: map[string][]ioSample{}}

// cgroupPid - первый процесс cgroup. На v2 процессы живут только в листьях: у пода они в
// каталогах его контейнеров, у контейнера с systemd внутри - в init.scope.
func cgroupPid(dir string, depth int) string {
	if b, err := os.ReadFile(dir + "/cgroup.procs"); err == nil {
		if f := strings.Fields(string(b)); len(f) > 0 {
			return f[0]
		}
	}
	if depth >= 3 {
		return ""
	}
	ents, err := os.ReadDir(dir)
	if err != nil {
		return ""
	}
	for _, e := range ents {
		if e.IsDir() {
			if p := cgroupPid(dir+"/"+e.Name(), depth+1); p != "" {
				return p
			}
		}
	}
	return ""
}

// fileIno - inode файла, "" если его не видно
func fileIno(path string) string {
	st, err := os.Stat(path)
	if err != nil {
		return ""
	}
	if s, ok := st.Sys().(*syscall.Stat_t); ok {
		return strconv.FormatUint(uint64(s.Ino), 10)
	}
	return ""
}

// netDevBytes - принято и отдано всеми интерфейсами из net/dev, кроме lo
func netDevBytes(path string) (rx, tx uint64, ok bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, 0, false
	}
	for _, ln := range strings.Split(string(b), "\n") {
		name, rest, found := strings.Cut(ln, ":")
		if !found || strings.TrimSpace(name) == "lo" {
			continue
		}
		f := strings.Fields(rest)
		if len(f) < 9 {
			continue
		}
		r, e1 := strconv.ParseUint(f[0], 10, 64)
		w, e2 := strconv.ParseUint(f[8], 10, 64)
		if e1 != nil || e2 != nil {
			continue
		}
		rx += r
		tx += w
	}
	return rx, tx, true
}

// netUsers - кто больше всех отдал и принял за последний час. Замер не чаще ioStep, между
// замерами отдается прошлый результат. Счетчик меньше прошлого или сменились имена - пространство
// пересоздано (inode освобожденного достается следующему), его история заново.
func netUsers(root, proc string, conts, pods map[string]string, now time.Time) []netUser {
	netState.Lock()
	defer netState.Unlock()
	if !netState.last.IsZero() && now.Sub(netState.last) < ioStep {
		return netState.top
	}
	netState.last = now
	host := fileIno(proc + "/self/net/dev")
	if host == "" {
		// не отличить сеть хоста - контейнер с ней показал бы трафик всего сервера
		netState.top = nil
		return nil
	}
	type space struct {
		pid   string
		pod   bool
		names []string
	}
	spaces := map[string]*space{}
	for _, t := range ioTargets(root, conts) {
		if t.kind != "container" && t.kind != "pod" {
			continue
		}
		pid := cgroupPid(t.dir, 0)
		if pid == "" {
			continue
		}
		ino := fileIno(proc + "/" + pid + "/net/dev")
		if ino == "" || ino == host {
			continue
		}
		sp := spaces[ino]
		if sp == nil {
			sp = &space{pid: pid}
			spaces[ino] = sp
		}
		// контейнеры пода, видные и через docker (cri-dockerd), - это сам под
		if t.kind == "pod" && !sp.pod {
			sp.pod, sp.pid, sp.names = true, pid, nil
		}
		if (t.kind == "pod") == sp.pod {
			sp.names = append(sp.names, ioName(t, conts, pods))
		}
	}
	seen := map[string]bool{}
	var list []netUser
	for ino, sp := range spaces {
		rx, tx, ok := netDevBytes(proc + "/" + sp.pid + "/net/dev")
		if !ok {
			continue
		}
		sort.Strings(sp.names)
		name := strings.Join(sp.names, ", ")
		key := ino + "|" + name
		seen[key] = true
		h := netState.hist[key]
		if n := len(h); n > 0 && (rx < h[n-1].r || tx < h[n-1].w) {
			h = nil
		}
		h = append(h, ioSample{now, rx, tx})
		for len(h) > 1 && now.Sub(h[0].at) > ioKeep {
			h = h[1:]
		}
		netState.hist[key] = h
		if len(h) < 2 || (rx == h[0].r && tx == h[0].w) {
			continue
		}
		kind := "container"
		if sp.pod {
			kind = "pod"
		}
		list = append(list, netUser{Kind: kind, Name: name, Rx: rx - h[0].r, Tx: tx - h[0].w, S: int(now.Sub(h[0].at).Seconds())})
	}
	for k := range netState.hist {
		if !seen[k] {
			delete(netState.hist, k)
		}
	}
	netState.top = netTop(list, netTopN)
	return netState.top
}

// netTop - n больше всех отдавших и n больше всех принявших (хостер считает либо исходящий, либо
// весь трафик), по сумме сверху вниз
func netTop(list []netUser, n int) []netUser {
	byTotal := func(l []netUser) {
		sort.Slice(l, func(i, j int) bool {
			if a, b := l[i].Rx+l[i].Tx, l[j].Rx+l[j].Tx; a != b {
				return a > b
			}
			return l[i].Name < l[j].Name
		})
	}
	if len(list) <= n {
		byTotal(list)
		return list
	}
	pick := map[int]bool{}
	idx := make([]int, len(list))
	for i := range idx {
		idx[i] = i
	}
	sort.Slice(idx, func(a, b int) bool { return list[idx[a]].Tx > list[idx[b]].Tx })
	for _, i := range idx[:n] {
		pick[i] = true
	}
	sort.Slice(idx, func(a, b int) bool { return list[idx[a]].Rx > list[idx[b]].Rx })
	for _, i := range idx[:n] {
		pick[i] = true
	}
	var out []netUser
	for i, u := range list {
		if pick[i] {
			out = append(out, u)
		}
	}
	byTotal(out)
	return out
}

// uidCache — ленивый кэш uid→имя из /etc/passwd (одно чтение файла).
var (
	uidCacheOnce sync.Once
	uidCache     map[uint32]string
)

func uidName(uid uint32) string {
	uidCacheOnce.Do(func() {
		uidCache = map[uint32]string{}
		b, err := os.ReadFile("/etc/passwd")
		if err != nil {
			return
		}
		for _, ln := range strings.Split(string(b), "\n") {
			f := strings.Split(ln, ":")
			if len(f) >= 3 {
				if u, err := strconv.ParseUint(f[2], 10, 32); err == nil {
					uidCache[uint32(u)] = f[0]
				}
			}
		}
	})
	if n, ok := uidCache[uid]; ok {
		return n
	}
	return strconv.FormatUint(uint64(uid), 10)
}

// enrichProc дочитывает по одному процессу то, что дорого читать для всех:
// командную строку, владельца и общую (shared) память. Всё — из world-readable
// файлов /proc, без CAP_SYS_PTRACE (агент непривилегированный).
func enrichProc(p *procStat) {
	dir := "/proc/" + strconv.Itoa(p.Pid)
	// командная строка: аргументы разделены NUL
	if b, err := readCmdline(dir + "/cmdline"); err == nil && len(b) > 0 {
		cl := strings.TrimRight(string(b), "\x00")
		cl = strings.TrimSpace(strings.ReplaceAll(cl, "\x00", " "))
		// пароли из аргументов (mysql -pXXX, sshpass -p, --password=) маскируются до обрезки
		cl = scrubCmdline(cl)
		if r := []rune(cl); len(r) > procCmdlineMax {
			cl = string(r[:procCmdlineMax]) + "…"
		}
		p.Cmdline = cl
	}
	// общая память (RssShmem) из /proc/pid/status — читаема без ptrace
	if b, err := os.ReadFile(dir + "/status"); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(ln, "RssShmem:") {
				fields := strings.Fields(ln)
				if len(fields) >= 2 {
					if kb, err := strconv.ParseUint(fields[1], 10, 64); err == nil {
						p.Shared = kb * 1024
					}
				}
				break
			}
		}
	}
	// владелец процесса = владелец каталога /proc/pid
	if fi, err := os.Stat(dir); err == nil {
		if st, ok := fi.Sys().(*syscall.Stat_t); ok {
			p.User = uidName(st.Uid)
		}
	}
}

func uptime() int64 {
	b, err := os.ReadFile("/proc/uptime")
	if err != nil {
		return 0
	}
	parts := strings.Fields(string(b))
	if len(parts) == 0 {
		return 0
	}
	v, _ := strconv.ParseFloat(parts[0], 64)
	return int64(v)
}

// Настоящие ФС с данными. vfat/exfat намеренно НЕ включены: это EFI-раздел
// (/boot/efi) и примонтированные флешки — мониторить их смысла нет.
var realFS = map[string]bool{
	"ext2": true, "ext3": true, "ext4": true, "xfs": true, "btrfs": true,
	"zfs": true, "f2fs": true, "reiserfs": true, "jfs": true, "ntfs": true,
}

func disks() []disk {
	host, fstab := readMounts("/proc/1/mountinfo"), readFstab()
	mounts, dead := diskMounts(readMounts("/proc/self/mountinfo"), func(path string) (uint64, error) {
		var meta syscall.Stat_t
		err := syscall.Stat(path, &meta)
		return meta.Dev, err
	})
	var out []disk
	for i, e := range mounts {
		var st syscall.Statfs_t
		if syscall.Statfs(e.mount, &st) != nil || st.Blocks == 0 {
			continue
		}
		d := diskOf(e.mount, &st)
		if d.Total < minDiskBytes {
			continue // мелкая системщина (/boot и т.п.) — пропускаем
		}
		if d.RO = writeState("/", e, host, dead[i], fstab); d.RO != roNone {
			d.Dev, d.FS = e.src, e.fs
		}
		out = append(out, d)
	}
	return out
}

// diskOf - место и inode ФС по statfs. Avail - сколько осталось у обычных процессов: ext4
// держит резерв для root (обычно 5%), и сервисы встают на "95%", а не на 100%. По нему
// панель считает, когда диск заполнится. Inode кончаются отдельно от места: миллионы мелких
// файлов (сессии PHP, кэш) забивают ФС, когда df показывает свободные гигабайты.
func diskOf(mount string, st *syscall.Statfs_t) disk {
	bs := uint64(st.Bsize)
	d := disk{Mount: mount, Total: st.Blocks * bs, Used: (st.Blocks - st.Bfree) * bs, Avail: st.Bavail * bs}
	if st.Files > 0 && st.Ffree <= st.Files {
		d.Inodes, d.InodesUsed = st.Files, st.Files-st.Ffree
	}
	return d
}

// статичные атрибуты хоста — считаем один раз на старте
var hostCPUModel, hostVirt string
var hostIsVM bool

func cpuModel() string {
	f, err := os.Open("/proc/cpuinfo")
	if err != nil {
		return ""
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		if strings.HasPrefix(sc.Text(), "model name") {
			if _, v, ok := strings.Cut(sc.Text(), ":"); ok {
				return strings.TrimSpace(v)
			}
		}
	}
	return ""
}

// detectVirt — VM ли это и какой гипервизор (по hypervisor-флагу + DMI, без утилит).
func detectVirt() (bool, string) {
	isVM := false
	if b, err := os.ReadFile("/proc/cpuinfo"); err == nil && strings.Contains(string(b), "hypervisor") {
		isVM = true
	}
	read := func(p string) string {
		b, _ := os.ReadFile("/sys/class/dmi/id/" + p)
		return strings.TrimSpace(string(b))
	}
	bios := read("bios_vendor")
	c := strings.ToLower(read("sys_vendor") + " " + read("product_name") + " " + bios)
	name := ""
	switch {
	case strings.Contains(c, "microsoft") && strings.Contains(c, "virtual"):
		name = "Hyper-V"
	case strings.Contains(c, "vmware"):
		name = "VMware"
	case strings.Contains(c, "virtualbox"), strings.Contains(c, "innotek"):
		name = "VirtualBox"
	case strings.Contains(c, "xen"):
		name = "Xen"
	case strings.Contains(c, "amazon"), strings.Contains(c, "ec2"):
		name = "Amazon EC2"
	case strings.Contains(c, "google"):
		name = "Google Cloud"
	case strings.Contains(c, "digitalocean"):
		name = "DigitalOcean"
	case strings.Contains(c, "openstack"):
		name = "OpenStack"
	case strings.Contains(c, "kvm"):
		name = "KVM"
	case strings.Contains(c, "qemu"), strings.Contains(bios, "SeaBIOS"):
		name = "QEMU"
	}
	if name != "" {
		isVM = true
	} else if isVM {
		name = "Virtual Machine"
	}
	return isVM, name
}

func osName() string {
	f, err := os.Open("/etc/os-release")
	if err != nil {
		return ""
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		if strings.HasPrefix(sc.Text(), "PRETTY_NAME=") {
			return strings.Trim(strings.TrimPrefix(sc.Text(), "PRETTY_NAME="), `"`)
		}
	}
	return ""
}

type sample struct {
	cpu                  cpuStat
	cores                []cpuStat // per-core счётчики
	rx, tx               uint64
	rdB, wrB, rdIO, wrIO uint64             // накопительные счётчики дискового I/O
	swpin, swpout        uint64             // накопительные счётчики страниц swap in/out
	majflt               uint64             // накопительный счётчик major faults (чтение страниц с диска)
	nifs                 map[string]netCtr  // per-interface счётчики rx/tx
	ddevs                map[string]diskCtr // per-device счётчики диска
	procs                map[int]procSample // снимок процессов (для дельты CPU)
	thr                  uint64             // накопительный счётчик троттлингов
	thrOK                bool               // есть ли счётчик троттлинга (на VM нет)
	oom                  uint64             // накопительный счётчик OOM-киллов (/proc/vmstat oom_kill)
	oomOK                bool               // есть ли счётчик (ядро ≥4.13)
	tcp                  tcpCtr             // TCP, очередь accept и conntrack (накопительные)
	at                   time.Time
}

func snap() sample {
	rx, tx := readNet()
	rdB, wrB, rdIO, wrIO := readDiskIO()
	agg, cores := readCPUAll()
	thr, thrOK := readThrottleCount()
	swpin, swpout, majflt, oom, oomOK := readVmstat()
	return sample{
		cpu: agg, cores: cores, rx: rx, tx: tx,
		rdB: rdB, wrB: wrB, rdIO: rdIO, wrIO: wrIO,
		swpin: swpin, swpout: swpout, majflt: majflt,
		nifs: readNetIfaces(), ddevs: readDiskDevs(), procs: readProcs(),
		thr: thr, thrOK: thrOK, oom: oom, oomOK: oomOK, tcp: readTCP(), at: time.Now(),
	}
}

// collect собирает отчет не дольше срока until: источник, который к нему не ответил, уходит как "не
// узнали" (docker и kube без доступа, как при молчащем демоне), остальные - прошлым ответом (slow.go).
func collect(prev sample, until time.Time) (report, sample) {
	cur := snap()
	// разбивка CPU по дельте jiffies
	var cpuBusy, cUser, cSys, cIo, cIrq float64
	if cur.cpu.total > prev.cpu.total {
		dt := float64(cur.cpu.total - prev.cpu.total)
		p := func(a, b uint64) float64 {
			if a < b {
				return 0
			}
			return float64(a-b) / dt * 100
		}
		cUser = p(cur.cpu.user, prev.cpu.user)
		cSys = p(cur.cpu.system, prev.cpu.system)
		cIo = p(cur.cpu.iowait, prev.cpu.iowait)
		cIrq = p(cur.cpu.irq, prev.cpu.irq)
		cpuBusy = 100 - p(cur.cpu.idle, prev.cpu.idle)
	}
	netRx, netTx := 0.0, 0.0
	dRead, dWrite, dRdIO, dWrIO := 0.0, 0.0, 0.0, 0.0
	swapIn, swapOut := 0.0, 0.0
	var majFlt *float64
	var netIfaces []ifaceRate
	var diskDevs []devRate
	if el := cur.at.Sub(prev.at).Seconds(); el > 0 {
		rate := func(a, b uint64) float64 {
			if a < b {
				return 0 // счётчик сбросился (ребут) — пропускаем
			}
			return float64(a-b) / el
		}
		netRx, netTx = rate(cur.rx, prev.rx), rate(cur.tx, prev.tx)
		dRead, dWrite = rate(cur.rdB, prev.rdB), rate(cur.wrB, prev.wrB)
		dRdIO, dWrIO = rate(cur.rdIO, prev.rdIO), rate(cur.wrIO, prev.wrIO)
		ps := float64(os.Getpagesize())
		swapIn, swapOut = rate(cur.swpin, prev.swpin)*ps, rate(cur.swpout, prev.swpout)*ps
		if prev.majflt > 0 {
			v := round1(rate(cur.majflt, prev.majflt))
			majFlt = &v
		}
		// per-interface rx/tx (байт/сек) + ошибки/дропы (пакетов/сек)
		for name, c := range cur.nifs {
			if p, ok := prev.nifs[name]; ok {
				netIfaces = append(netIfaces, ifaceRate{
					If: name, Rx: rate(c.rx, p.rx), Tx: rate(c.tx, p.tx),
					Errs: rate(c.errs, p.errs), Drops: rate(c.drops, p.drops),
					RxTotal: c.rx, TxTotal: c.tx, Phys: physIface(name),
				})
			}
		}
		sort.Slice(netIfaces, func(i, j int) bool { return netIfaces[i].If < netIfaces[j].If })
		// per-device %util (доля времени занятости) и await (мс/операция)
		elMs := el * 1000
		for name, c := range cur.ddevs {
			p, ok := prev.ddevs[name]
			if !ok {
				continue
			}
			util := 0.0
			if c.ioTicks >= p.ioTicks {
				util = float64(c.ioTicks-p.ioTicks) / elMs * 100
			}
			if util > 100 {
				util = 100 // многоочередные NVMe могут дать >100 — клампим
			}
			await := 0.0
			if di := int64(c.rIOs+c.wIOs) - int64(p.rIOs+p.wIOs); di > 0 {
				if dt := int64(c.rTicks+c.wTicks) - int64(p.rTicks+p.wTicks); dt > 0 {
					await = float64(dt) / float64(di)
				}
			}
			diskDevs = append(diskDevs, devRate{Dev: name, Util: round1(util), Await: round1(await)})
		}
		sort.Slice(diskDevs, func(i, j int) bool { return diskDevs[i].Dev < diskDevs[j].Dev })
		diskTemps(diskDevs, time.Now().Add(diskTempWait))
	}
	// топ процессов: CPU% по дельте тиков, RSS — мгновенный
	topCPU, topMem := topProcs(prev, cur)
	// conntrack + сокеты — мгновенные значения
	ctCount, ctMax := readConntrack()
	sockUsed, sockTCP, sockTW, sockUDP := readSockstat()
	// per-core загрузка (%)
	var corePct []float64
	if n := len(cur.cores); n > 0 && len(prev.cores) == n {
		corePct = make([]float64, n)
		for i := range cur.cores {
			corePct[i] = round1(busyPct(cur.cores[i], prev.cores[i]))
		}
	}
	// частота/температура — мгновенные; nil (JSON null) если датчика нет (VM)
	var freq, temp, throttle *float64
	if v, ok := readFreqMHz(); ok {
		freq = &v
	}
	if v, ok := readTempC(); ok {
		temp = &v
	}
	// троттлинг — дельта накопительного счётчика (событий за интервал); nil если нет счётчика
	if cur.thrOK && prev.thrOK {
		d := 0.0
		if cur.thr >= prev.thr {
			d = float64(cur.thr - prev.thr)
		}
		throttle = &d
	}
	// OOM-киллы — дельта накопительного счётчика за интервал (счётчик сбрасывается
	// при ребуте → берём дельту только если не «уехал» вниз); nil если счётчика нет
	var oomKill *float64
	var oomTotal *uint64
	if cur.oomOK {
		v := cur.oom
		oomTotal = &v
	}
	oomVictim := ""
	if cur.oomOK && prev.oomOK {
		d := 0.0
		if cur.oom >= prev.oom {
			d = float64(cur.oom - prev.oom)
		}
		oomKill = &d
		if d > 0 { // случился килл → пробуем узнать жертву из kmsg (best-effort)
			oomVictim = readOOMVictim()
		}
	}
	// друг от друга не зависят и ждут каждый своего: вместе, а не по очереди
	waitDocker, waitKube := dockerPart.start(collectDocker), kubePart.start(collectKube)
	waitBackup, waitUnits := backupPart.start(findBackup), unitsPart.start(askBackupUnits)
	waitClock := clockPart.start(collectClock)
	waitDisks := disksPart.start(disks)
	mi := meminfo()
	host, _ := os.Hostname()
	memTotal := mi["MemTotal"]
	memUsed := memTotal - mi["MemAvailable"]
	var missed []string         // report.Uncollected
	dk, st := waitDocker(until) // один раз: нужен и для Docker, и для детекта бэкап-сервера
	if st != partFresh {
		was := dk
		if dk = (&dockerInfo{Present: true}); was != nil {
			dk.Version, dk.Compose = was.Version, was.Compose
		}
	}
	bf, st := waitBackup(until)
	bu, ust := waitUnits(until)
	if ust == partGone {
		bu = backupUnits{}
	}
	bi, known := mergeBackup(bf, bu)
	if st == partGone || !known {
		missed = append(missed, "backup")
	}
	cs, st := waitClock(until)
	if st == partGone || !cs.known {
		cs.ci, missed = nil, append(missed, "clock")
	}
	// устаревший список дисков уходит вместе с пометкой: пустой панель до 1.8.222 поняла бы как "разделов
	// больше нет" и закрыла бы прогноз заполнения и алерт диска на сервере бэкапов
	mounted, st := waitDisks(until)
	if st == partGone {
		missed = append(missed, "disks")
	}
	if dk != nil && procFullyVisible() {
		dindScan(dk.Containers, cur.procs, "/proc", "/sys/fs/cgroup", procUptime())
	}
	r := report{
		Hostname: host, OS: osName(), AgentVersion: version, LocalIP: localIP(), Proxy: agentProxy,
		Connect: connectAddr(), ConnectDown: connectDown(), NetProbe: netProbeLatest.Load(),
		CPUModel: hostCPUModel, IsVM: hostIsVM, Virt: hostVirt,
		Uptime: uptime(), CPUPercent: cpuBusy,
		MemUsed: memUsed, MemTotal: memTotal,
		SwapUsed: mi["SwapTotal"] - mi["SwapFree"], SwapTotal: mi["SwapTotal"],
		Load: loadavg(), Disks: mounted, DBEngines: collectDBEngines(),
		NetRx: netRx, NetTx: netTx,
		DiskRead: dRead, DiskWrite: dWrite,
		DiskReadIOPS: dRdIO, DiskWriteIOPS: dWrIO,
		CPUCores: runtime.NumCPU(),
		CPUUser:  cUser, CPUSystem: cSys, CPUIowait: cIo, CPUIrq: cIrq,
		CPUCoresPct: corePct, CPUFreqMHz: freq, CPUTemp: temp, CPUThrottle: throttle,
		OOMKill: oomKill, OOMVictim: oomVictim, OOMTotal: oomTotal,
		MemCached: mi["Buffers"] + mi["Cached"], MemFree: mi["MemFree"],
		SwapIn: swapIn, SwapOut: swapOut, MajFlt: majFlt,
		MemSlab: mi["Slab"], MemDirty: mi["Dirty"], MemWriteback: mi["Writeback"],
		NetIfaces: netIfaces, DiskDevs: diskDevs,
		TopCPU: topCPU, TopMem: topMem,
		ConntrackCount: ctCount, ConntrackMax: ctMax,
		SockUsed: sockUsed, SockTCP: sockTCP, SockTW: sockTW, SockUDP: sockUDP,
		// watchdog: systemd задаёт WATCHDOG_USEC, когда в юните есть WatchdogSec (Type=notify).
		// Нет → юнит старый, systemd не поднимет зависший агент → панель советует переустановку.
		Caps:          map[string]bool{"alert_recheck": true, "alert_recheck_root": rootRecheckReady(), "kmsg": canReadKmsg(), "proc_full": procFullyVisible(), "watchdog": os.Getenv("WATCHDOG_USEC") != ""},
		UpdateError:   lastUpdateErrorText(),
		Docker:        dk,
		Backup:        bi,
		SetupVersions: collectSetupVersions(),
		Clock:         cs.ci,
		DNS:           dnsLatest.Load(),
		Extras:        collectExtras(),
	}
	// kube собираем в переменную: он же нужен для скрейпа сервисов (podIP есть только там)
	if r.Kube, st = waitKube(until); st != partFresh {
		r.Kube = &kubeInfo{Present: true, Flavor: kubeFlavor()}
	}
	now := time.Now()
	keepKubeSections(r.Kube, now)
	dkOK, kubeOK := dockerWhole(dk), kubeWhole(r.Kube)
	r.BackupServer = collectBackupServer(dk)
	if old, stale := keptBackupServer.pick(r.BackupServer, dkOK, now); stale && r.BackupServer == nil {
		r.BackupServer = old
	}
	// группы процессов - после docker и kube: им нужны имена контейнеров и подов
	cn, _ := keptCts.pick(containerNames(dk), dkOK, now)
	pn, _ := keptPods.pick(podNames(r.Kube), kubeOK, now)
	r.CPUGroups = cpuGroups(prev, cur, cn, pn)
	ownTopMem(r.TopMem, cn, pn)
	r.DiskWriters, r.DiskWritersV1 = diskWriters("/sys/fs/cgroup", cn, pn, time.Now())
	r.MemLimits = memLimits("/sys/fs/cgroup", cn, pn, time.Now())
	r.NetUsers = netUsers("/sys/fs/cgroup", "/proc", cn, pn, time.Now())
	r.GPUPCI = gpuOnPCI("/sys/bus/pci/devices", time.Now())
	kube := r.Kube
	waitLLM := llmPart.start(func() []llmInfo { return collectLLM("/proc", cn, pn, time.Now()) })
	waitServices := servicesPart.start(func() []serviceInfo {
		return append(collectServices(dk, kube), collectQdrantServices(dk, kube, cur.procs, "/proc")...)
	})
	if r.LLM, st = waitLLM(until); st == partGone {
		r.LLM, missed = nil, append(missed, "llm")
	}
	found, st := waitServices(until)
	if st == partGone { // прежние, как и диски: пустой список панель поймет как "очередь удалили"
		missed = append(missed, "services")
	}
	r.Uncollected = missed
	if old, stale := keptServices.pick(found, st == partFresh && dkOK && kubeOK, now); stale {
		found = keepServices(found[:len(found):len(found)], old)
	}
	r.Services = found
	r.WebServices = collectWebServices(r.Kube)
	r.DBStats = collectDBStats()
	r.KubeExpiry, r.Flux = collectKubeExpiry()
	if kn, _ := siteKnown.Load().(*map[int]bool); kn != nil {
		r.SiteProbes = collectSiteProbes(*kn)
	}
	r.Links = collectLinks()
	// 2.26: давление, зависшие на диске процессы, дескрипторы и TCP - на каждый отчет (дешево);
	// порты, адреса и обновления ОС - из фоновых замеров
	r.PSI = readPSI()
	r.DState = dstate(cur.procs)
	r.DState.Stuck = dTrack.stuck(cur.procs, readProcFile, cur.at)
	if n, ok := readHungCount(); ok {
		r.DState.Hung, r.DState.HungNew = &n, dTrack.hungGrowth(n, cur.at)
	}
	r.Fds = readFds()
	r.TCP = tcpRate(cur.tcp, prev.tcp, cur.at.Sub(prev.at).Seconds())
	if r.TCP != nil {
		tcp := *r.TCP
		peers, st := peersPart.start(func() tcpPeers {
			top, total := retransPeers(&tcp)
			return tcpPeers{top, total}
		})(until)
		if st == partFresh {
			r.TCP.Peers, r.TCP.PeersTotal = peers.top, peers.total
		}
	}
	r.Listen = listenLatest.Load()
	if ips := ipsLatest.Load(); ips != nil {
		r.IPs = *ips
	}
	r.OSUpd = osUpdLatest.Load()
	if pl := pkgLatest.Load(); pl != nil {
		sum := pl.sum
		r.Pkgs = &sum
	}
	r.PkgEv = pkgEvPeek()
	return r, cur
}

// --- DNS ноды -----------------------------------------------------------------
// Через какие резолверы нода ходит и как быстро они отвечают. Повод - сбой рекурсивных DNS
// Hetzner 08.10.2026: имена резолвились по 5 секунд, k8s не мог скачать образы, а панель об
// этом не знала. Меряем фоном, отчет берет последний снимок: каждый резолвер напрямую раз в
// минуту, системный резолв имени, которого нет в кэше (то, что почувствуют программы), раз в
// 5 минут. Только IPv4: IPv6 в парке не используется, запрос к недоступному v6-резолверу
// выглядел бы поломкой.

type dnsServer struct {
	Addr string `json:"addr"`          // адрес резолвера
	Ms   int    `json:"ms"`            // время ответа, мс; -1 - ответа нет
	Err  string `json:"err,omitempty"` // timeout, refused, servfail...
}

type dnsInfo struct {
	// direct - резолверы прямо в resolv.conf; resolved - за заглушкой systemd-resolved (тогда
	// здесь её настоящие резолверы); local - свой unbound или dnsmasq на 127.0.0.1
	Mode    string      `json:"mode"`
	Servers []dnsServer `json:"servers"`
	// системный резолв случайного имени под доменом панели: в кэше его нет, путь полный
	MissMs  int    `json:"miss_ms"`
	MissErr string `json:"miss_err,omitempty"`
	MissTs  int64  `json:"miss_ts,omitempty"`
	Ts      int64  `json:"ts"`
}

var dnsLatest atomic.Pointer[dnsInfo]

const (
	dnsEvery       = time.Minute
	dnsMissEvery   = 5 * time.Minute
	dnsAskTimeout  = 2 * time.Second
	dnsMissTimeout = 6 * time.Second // glibc ждет резолвер 5 секунд: видно и такие ответы
)

// resolvConfServers - адреса nameserver из файла в формате resolv.conf
func resolvConfServers(path string) []string {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []string
	for _, line := range strings.Split(string(b), "\n") {
		f := strings.Fields(line)
		if len(f) >= 2 && f[0] == "nameserver" {
			out = append(out, f[1])
		}
	}
	return out
}

// dnsServersFrom - режим и IPv4-резолверы, которые на деле отвечают ноде (не больше 4)
func dnsServersFrom(resolvConf, resolvedConf string) (string, []string) {
	ns := resolvConfServers(resolvConf)
	mode := "direct"
	for _, s := range ns {
		if s == "127.0.0.53" {
			mode = "resolved"
			ns = resolvConfServers(resolvedConf)
			break
		}
	}
	var v4 []string
	loop := 0
	for _, s := range ns {
		ip, err := netip.ParseAddr(s)
		if err != nil || !ip.Is4() {
			continue
		}
		if ip.IsLoopback() {
			loop++
		}
		v4 = append(v4, s)
	}
	if mode == "direct" && len(v4) > 0 && loop == len(v4) {
		mode = "local"
	}
	if len(v4) > 4 {
		v4 = v4[:4]
	}
	return mode, v4
}

// dnsMeasure - время ответа на A-запрос; "такого имени нет" тоже ответ
func dnsMeasure(r *net.Resolver, name string, timeout time.Duration) (int, string) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	t0 := time.Now()
	_, err := r.LookupNetIP(ctx, "ip4", name)
	ms := int(time.Since(t0) / time.Millisecond)
	if err == nil {
		return ms, ""
	}
	var de *net.DNSError
	if errors.As(err, &de) && de.IsNotFound {
		return ms, ""
	}
	if ctx.Err() != nil || (de != nil && de.IsTimeout) {
		return -1, "timeout"
	}
	msg := err.Error()
	switch {
	case strings.Contains(msg, "refused"):
		msg = "refused"
	case strings.Contains(msg, "server misbehaving"):
		msg = "servfail"
	}
	if len(msg) > 60 {
		msg = msg[:60]
	}
	return -1, msg
}

// dnsAsk - спросить один резолвер напрямую, мимо кэшей ноды. server - IP или IP:порт.
func dnsAsk(server, name string, timeout time.Duration) (int, string) {
	addr := server
	if _, _, err := net.SplitHostPort(server); err != nil {
		addr = net.JoinHostPort(server, "53")
	}
	r := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
		var d net.Dialer
		return d.DialContext(ctx, network, addr)
	}}
	return dnsMeasure(r, name, timeout)
}

// dnsLoop - фоновый замер DNS ноды; имя для запросов - хост панели (агенту оно нужно и так)
func dnsLoop(panelURL string) {
	host := "example.com"
	if u, err := url.Parse(panelURL); err == nil {
		if h := u.Hostname(); h != "" && net.ParseIP(h) == nil {
			host = h
		}
	}
	missMs, missErr, missTs := 0, "", int64(0)
	var lastMiss time.Time
	for {
		mode, servers := dnsServersFrom("/etc/resolv.conf", "/run/systemd/resolve/resolv.conf")
		info := &dnsInfo{Mode: mode, Ts: time.Now().Unix(), Servers: make([]dnsServer, len(servers))}
		var wg sync.WaitGroup
		for i, s := range servers {
			wg.Add(1)
			go func(i int, s string) {
				defer wg.Done()
				ms, e := dnsAsk(s, host+".", dnsAskTimeout)
				info.Servers[i] = dnsServer{Addr: s, Ms: ms, Err: e}
			}(i, s)
		}
		wg.Wait()
		if time.Since(lastMiss) >= dnsMissEvery {
			lastMiss = time.Now()
			// уникальное имя: такого нет ни в одном кэше, резолвер идет до авторитетных серверов
			name := fmt.Sprintf("kvx-%x.%s.", lastMiss.UnixNano(), host)
			missMs, missErr = dnsMeasure(net.DefaultResolver, name, dnsMissTimeout)
			missTs = lastMiss.Unix()
		}
		info.MissMs, info.MissErr, info.MissTs = missMs, missErr, missTs
		dnsLatest.Store(info)
		time.Sleep(dnsEvery)
	}
}

// collectClock — статус синхронизации времени через timedatectl (read-only, unprivileged).
// Оффсет от демона не читаем: реальный сдвиг меряет панель по clock_unix. Здесь — синхрон/
// демон, чтобы отличить «часы уехали, но демон есть» от «синхронизировать нечем».
func collectClock() clockSeen {
	// только через cmdOut: голый exec.Command отдаёт детям NOTIFY_SOCKET, и systemd-утилиты
	// пишут в него, а он при NotifyAccess=main их отвергает — журнал забивался строками
	// «Got notification message from PID …» (7 штук за цикл: timedatectl + шесть is-active)
	out, known := busAnswer(5*time.Second, "timedatectl", "show")
	if out == "" {
		return clockSeen{known: known} // не systemd/нет timedatectl — блок не шлём
	}
	ci := &clockInfo{}
	for _, ln := range strings.Split(out, "\n") {
		k, v, ok := strings.Cut(ln, "=")
		if !ok {
			continue
		}
		switch strings.TrimSpace(k) {
		case "NTP":
			ci.NTP = v == "yes"
		case "NTPSynchronized":
			ci.Synced = v == "yes"
		}
	}
	// активный демон времени — для диагноза «синхронизировать нечем» (пусто = ни один не жив)
	for _, svc := range []string{"systemd-timesyncd", "chronyd", "chrony", "ntpd", "ntpsec", "openntpd"} {
		a, ok := busAnswer(5*time.Second, "systemctl", "is-active", svc)
		if a == "active" {
			ci.Service, known = svc, true
			break
		}
		known = known && ok
	}
	if !known {
		return clockSeen{}
	}
	return clockSeen{ci, true}
}

// clockSeen - блок часов; known=false - systemd не ответил, и без блока это "не знаем", а не "его нет"
type clockSeen struct {
	ci    *clockInfo
	known bool
}

const reportExtrasDir = "/var/lib/kervax/report.d"

var extraNameRe = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,39}$`)

// collectExtras — блоки хелперов для панели. Только валидный JSON и с потолком размера:
// отчёт уходит и на ноды за DPI, где соединение рвётся по объёму отданного (см. panelTransport).
func collectExtras() map[string]json.RawMessage {
	ents, err := os.ReadDir(reportExtrasDir)
	if err != nil {
		return nil
	}
	out := map[string]json.RawMessage{}
	total := 0
	for _, e := range ents {
		name, ok := strings.CutSuffix(e.Name(), ".json")
		if !ok || !e.Type().IsRegular() || !extraNameRe.MatchString(name) {
			continue
		}
		b, err := os.ReadFile(filepath.Join(reportExtrasDir, e.Name()))
		if err != nil || len(b) == 0 || len(b) > 256<<10 || total+len(b) > 512<<10 || !json.Valid(b) {
			continue
		}
		total += len(b)
		out[name] = json.RawMessage(b)
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// collectSetupVersions — версии установленных setup-скриптов из /var/lib/kervax/versions/*.ver.
// Панель сверяет с текущими (раздаваемыми) и флагует устаревшие helper'ы для ручного re-install.
// Версия — строка «мажор.минор» (0.12). Раньше парсили в int; с точкой Atoi падал бы,
// версия не попадала в отчёт, и панель считала helper устаревшим навсегда. Строку не
// разбираем вовсе: сравнивать — дело панели, агент лишь докладывает, что установлено.
func collectSetupVersions() map[string]string {
	out := map[string]string{}
	ents, err := os.ReadDir("/var/lib/kervax/versions")
	if err != nil {
		return out
	}
	for _, e := range ents {
		name, ok := strings.CutSuffix(e.Name(), ".ver")
		if !ok {
			continue
		}
		if b, err := os.ReadFile("/var/lib/kervax/versions/" + e.Name()); err == nil {
			if v := strings.TrimSpace(string(b)); v != "" && len(v) <= 16 {
				out[name] = v
			}
		}
	}
	return out
}

// canReadKmsg — доступен ли /dev/kmsg (нужен CAP_SYSLOG при dmesg_restrict=1).
// Без него не узнать имя OOM-жертвы. Флаг едет в отчёт → панель подскажет фикс.
func canReadKmsg() bool {
	f, err := os.OpenFile("/dev/kmsg", os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return false
	}
	_ = f.Close()
	return true
}

// procFullyVisible — видит ли непривилегированный агент ЧУЖИЕ процессы. При hidepid на
// /proc (mount -o hidepid=1|2) он видит только свои — и /proc-скан СУБД пропустил бы
// нативно установленные базы других пользователей (в контейнерах видны через docker/kube
// по образам, а нативные — нет). /proc/1 (init) всегда root: если мы, будучи kervax, не
// можем прочитать его comm — hidepid ограничивает нас. Флаг едет в отчёт → панель честно
// предупреждает, что детект СУБД может быть неполным.
func procFullyVisible() bool {
	if os.Geteuid() == 0 {
		return true // root видит всё независимо от hidepid
	}
	_, err := os.ReadFile("/proc/1/comm")
	return err == nil
}

// --- конфиг: url= / token= из файла ---

// где агент читает Docker Engine API. По умолчанию — родной сокет (нужен доступ:
// docker-группа ИЛИ, безопаснее, read-only docker-socket-proxy, отдающий сюда сокет).
// Переопределяется docker_host= в конфиге (напр. tcp://127.0.0.1:2375 у proxy).
var dockerHost = "/var/run/docker.sock"

// путь к kube.json (server/ca/token выделенного SA, см. kube-setup.sh). Читаем на
// чтение под непривилегированным kervax. Переопределяется kube_config= в конфиге.
var kubeConfigPath = "/etc/kervax/kube.json"

// dockerHTTP — http-клиент к Engine API поверх unix-сокета или tcp (для proxy).
// ОДИН транспорт на процесс. Раньше dockerHTTP создавал новый http.Transport на КАЖДЫЙ
// вызов, а collectDocker зовёт его каждые 15с. Транспорт держит пул keep-alive соединений
// к docker-сокету; после выхода из функции он становится недостижим, но его соединение
// висит до сборки мусора — и при частых опросах FD/ESTABLISHED растут неограниченно
// (ловили 4900+ FD и 14 000+ соединений до перезапуска). Общий транспорт возвращает
// соединение в пул через Body.Close() и переиспользует его, поэтому пул не растёт.
// dockerHost читаем в момент дайла (а не кэшируем): он может смениться при чтении конфига.
var dockerTransport = &http.Transport{
	DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		network, addr := "unix", dockerHost
		if strings.HasPrefix(dockerHost, "tcp://") {
			network, addr = "tcp", strings.TrimPrefix(dockerHost, "tcp://")
		}
		return (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, network, addr)
	},
	MaxIdleConns:        4,
	MaxIdleConnsPerHost: 4,
	IdleConnTimeout:     60 * time.Second, // простаивающее соединение закрываем, а не держим вечно
}

// dockerHTTP — клиент с нужным таймаутом поверх ОБЩЕГО транспорта. Сам Client дёшев
// (в отличие от Transport, который держит пул) — его можно создавать на каждый вызов.
func dockerHTTP(timeout time.Duration) *http.Client {
	return &http.Client{Timeout: timeout, Transport: dockerTransport}
}

func dockerGet(cl *http.Client, path string, out any) error {
	resp, err := cl.Get("http://docker" + path)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("docker api %d", resp.StatusCode)
	}
	return json.NewDecoder(resp.Body).Decode(out)
}

// dockerPresent — установлен ли Docker (без прав): сокет существует / dockerd в /proc.
func dockerPresent() bool {
	if strings.HasPrefix(dockerHost, "tcp://") {
		return true // указан proxy — считаем, что докер есть
	}
	if _, err := os.Stat(dockerHost); err == nil {
		return true
	}
	// fallback: ищем dockerd среди процессов (сокет мог быть в другом месте)
	ents, _ := os.ReadDir("/proc")
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		if b, err := os.ReadFile("/proc/" + e.Name() + "/comm"); err == nil {
			if strings.TrimSpace(string(b)) == "dockerd" {
				return true
			}
		}
	}
	return false
}

// Движки, которые НЕЛЬЗЯ надёжно забэкапить копированием файлов на живую: нужен дамп
// (pg_dump/mysqldump/mongodump/BACKUP TABLE) или снапшот средствами самой СУБД.
// Ключ — имя процесса (comm, максимум 15 символов в ядре!), значение — движок для панели.
var dbProcSignatures = map[string]string{
	"qdrant": "Qdrant", "milvus": "Milvus", "weaviate": "Weaviate",
	"postgres": "PostgreSQL", "postmaster": "PostgreSQL",
	"mysqld": "MySQL/MariaDB", "mariadbd": "MySQL/MariaDB",
	"mongod":          "MongoDB",
	"clickhouse-serv": "ClickHouse", // comm обрезан ядром до 15 символов
	"redis-server":    "Redis", "valkey-server": "Valkey",
	"keydb-server": "Redis", "dragonfly": "Redis", // redis-совместимые форки
	"influxd": "InfluxDB", "victoria-metric": "VictoriaMetrics",
	"etcd": "etcd", "cockroach": "CockroachDB",
	"scylla": "ScyllaDB", "arangod": "ArangoDB", "rethinkdb": "RethinkDB",
	"memcached": "Memcached", "surreal": "SurrealDB",
	"sqlservr": "MS SQL Server", "prometheus": "Prometheus", "minio": "MinIO",
	"vault": "HashiCorp Vault", "consul": "Consul",
	"grafana": "Grafana", "grafana-server": "Grafana",
}

// Движки на JVM/BEAM: comm у всех одинаковый (java / beam.smp), различить можно только
// по cmdline. Читаем его ТОЛЬКО для этих двух comm — иначе скан подорожал бы на всю
// таблицу процессов ради горстки движков.
var dbVMComms = map[string]bool{"java": true, "beam.smp": true}
var dbCmdlineSignatures = []struct{ needle, engine string }{
	{"elasticsearch", "Elasticsearch"},
	{"opensearch", "Elasticsearch"},
	{"org.apache.cassandra", "Cassandra"},
	{"org.apache.zookeeper", "ZooKeeper"},
	{"kafka.kafka", "Kafka"}, // иглы ТОЛЬКО в нижнем регистре: cmdline сравниваем lower
	{"neo4j", "Neo4j"},
	{"rabbitmq", "RabbitMQ"},
	{"couchdb", "CouchDB"},
}

// Запасной матч по префиксу: ядро режет comm до 15 символов, и точное имя зависит от
// сборки (clickhouse-server/clickhouse-serv/clickhouse). Проверять на всех вариантах
// нечем, поэтому ловим по началу имени.
// Не база, хотя имя начинается с имени движка: оператор, экспортёр, прокси, утилита
// бэкапа. Ядро режет comm до 15 символов, поэтому ловим и обрубки: clickhouse-oper
// (altinity/clickhouse-operator), postgres-operat, mysqld-exporter. Живой случай -
// k8s-b: оператор на ноде числился ClickHouse'ом, панель предлагала ему дамп,
// а пробный дамп падал на «нет /var/lib/clickhouse/metadata».
var notDBCommMarkers = []string{"-oper", "_oper", "export", "postgrest", "-backup", "-proxy"}

func notDBComm(comm string) bool {
	for _, m := range notDBCommMarkers {
		if strings.Contains(comm, m) {
			return true
		}
	}
	return false
}

var dbProcPrefixes = []struct{ prefix, engine string }{
	{"clickhouse", "ClickHouse"},
	{"mariadb", "MySQL/MariaDB"},
	{"cockroach", "CockroachDB"},
	{"victoria-met", "VictoriaMetrics"},
}

// webService — веб-сервер/прокси на ноде. Sites (домены) наполняются позже: из k8s Ingress
// (read-only kube) и из хостового nginx (root-хелпер `nginx -T` → спул). Детект — тот же
// скан /proc, поэтому ловит и нативные, и в docker, и в подах.
type webService struct {
	Kind   string   `json:"kind"`
	Source string   `json:"source,omitempty"`
	Sites  []string `json:"sites,omitempty"`
}

// веб-серверы/прокси по comm. ingress-nginx ловим префиксом (comm обрезан ядром до 15:
// «nginx-ingress-controller» → «nginx-ingress-c»); его nginx-воркеры отдельным «nginx» не двоим.
var webProcSignatures = map[string]string{
	"nginx": "nginx", "envoy": "Envoy", "haproxy": "HAProxy",
	"caddy": "Caddy", "httpd": "Apache", "apache2": "Apache", "traefik": "Traefik",
}
var webProcPrefixes = []struct{ prefix, kind string }{
	{"nginx-ingress", "ingress-nginx"},
}

// collectWebServices — какие веб-серверы/прокси работают на ноде (по скану /proc).
// kube (может быть nil) даёт домены из Ingress → вешаем их на ingress-контроллер.
func collectWebServices(kube *kubeInfo) []webService {
	seen := map[string]bool{}
	ents, _ := os.ReadDir("/proc")
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		b, err := os.ReadFile("/proc/" + e.Name() + "/comm")
		if err != nil {
			continue
		}
		comm := strings.TrimSpace(string(b))
		matched := false
		for _, p := range webProcPrefixes {
			if strings.HasPrefix(comm, p.prefix) {
				seen[p.kind] = true
				matched = true
				break
			}
		}
		if matched {
			continue
		}
		if k, ok := webProcSignatures[comm]; ok {
			seen[k] = true
		}
	}
	// nginx-воркеры ingress-контроллера не показываем ещё и как отдельный «nginx»
	if seen["ingress-nginx"] {
		delete(seen, "nginx")
	}
	out := make([]webService, 0, len(seen))
	for k := range seen {
		out = append(out, webService{Kind: k})
	}
	// домены из k8s Ingress → на ingress-контроллер (или отдельной записью, если процесс
	// контроллера не пойман, но Ingress'ы в кластере есть)
	if kube != nil && len(kube.ingressHosts) > 0 {
		attached := false
		for i := range out {
			// контроллер маршрутизации кластера: ingress-nginx / Traefik / Envoy (Gateway API)
			if out[i].Kind == "ingress-nginx" || out[i].Kind == "Traefik" || out[i].Kind == "Envoy" {
				out[i].Source = "kubernetes"
				out[i].Sites = kube.ingressHosts
				attached = true
			}
		}
		if !attached {
			out = append(out, webService{Kind: "ingress-nginx", Source: "kubernetes", Sites: kube.ingressHosts})
		}
	}
	// домены хостового/контейнерного nginx/apache: root-хелпер webserver-setup дампит
	// server_name в файл (агент неприв. — сам конфиги не читает), тут только ЧИТАЕМ и мержим
	if hs := hostWebSites(); len(hs) > 0 {
		for i := range out {
			if sites := hs[out[i].Kind]; len(sites) > 0 {
				out[i].Sites = mergeSites(out[i].Sites, sites)
			}
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Kind < out[j].Kind })
	return out
}

// hostWebSites — домены хостового веб-сервера из /var/lib/kervax/web-sites.json (его пишет
// root-хелпер webserver-setup по таймеру). Нет файла/битый → nil, не ломаемся.
// Инвентарь СУБД (базы/размеры/логины/версия). Собирает root-хелпер dbstat-setup:
// агент неприв., `docker exec` ему запрещён агентской проксёй — сам он в базу не сходит.
// Здесь ТОЛЬКО читаем его файл. Паролей в нём нет by design.
type dbEntry struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
}

// Одна датируемая сущность кластера: что это, где лежит и когда истекает.
type kubeExpiry struct {
	Kind    string `json:"kind"`           // cluster-cert | kubeconfig | kubelet-cert | flux-token | secret-cert
	Where   string `json:"where"`          // путь к файлу либо namespace/name
	Expires int64  `json:"expires"`        // unix-время истечения
	Note    string `json:"note,omitempty"` // имя сертификата или поле секрета
	// helper 0.3, только TLS-секреты: короткий отпечаток сертификата (обновленный секрет панель
	// отличает от старого) и указан ли секрет хоть в одном Ingress (nil - прочитать не вышло)
	FP      string `json:"fp,omitempty"`
	Ingress *bool  `json:"ingress,omitempty"`
}

// Состояние ресурса Flux. Нужно ко второй половине той же беды: срок можно
// проспать, а токен — ещё и отозвать, и тогда предупреждать уже не о чем.
type fluxState struct {
	Kind    string `json:"kind"`              // GitRepository | Kustomization | HelmRelease | …
	Where   string `json:"where"`             // namespace/name
	Ready   bool   `json:"ready"`             // условие Ready
	Reason  string `json:"reason,omitempty"`  // GitOperationFailed / BuildFailed / …
	Message string `json:"message,omitempty"` // пояснение из условия
}

// Хелпер kubeexpiry-setup кладёт готовый разбор; агент только читает файл —
// ни ключей, ни токенов он не видит и в кластер не ходит.
func collectKubeExpiry() ([]kubeExpiry, []fluxState) {
	b, err := os.ReadFile("/var/lib/kervax/kube-expiry.json")
	if err != nil {
		return nil, nil
	}
	var doc struct {
		Items []kubeExpiry `json:"items"`
		Flux  []fluxState  `json:"flux"`
	}
	if json.Unmarshal(b, &doc) != nil {
		return nil, nil
	}
	// Пустой (не nil) срез: панель отличает «Flux читался, всё зелено» от
	// «данных о Flux нет» — во втором случае алертить не о чем.
	if doc.Flux == nil {
		doc.Flux = []fluxState{}
	}
	return doc.Items, doc.Flux
}

type dbStat struct {
	Engine    string    `json:"engine"`
	Container string    `json:"container,omitempty"`
	Version   string    `json:"version,omitempty"`
	DBs       []dbEntry `json:"dbs,omitempty"`
	Users     []string  `json:"users,omitempty"`

	// Занятые и доступные слоты подключений. Исчерпание убивает приложение так же
	// надёжно, как упавшая база, но выглядит совсем иначе: в логе приложения
	// «sorry, too many clients already», а на дашборде базы всё зелено. Поля
	// заполняет root-хелпер dbstat-setup; 0/0 = движок их не отдал.
	ConnUsed int `json:"conn_used,omitempty"`
	ConnMax  int `json:"conn_max,omitempty"`
}

func collectDBStats() []dbStat {
	b, err := os.ReadFile("/var/lib/kervax/db-stats.json")
	if err != nil {
		return nil
	}
	var f struct {
		Items []dbStat `json:"items"`
	}
	if json.Unmarshal(b, &f) != nil {
		return nil
	}
	return f.Items
}

func hostWebSites() map[string][]string {
	b, err := os.ReadFile("/var/lib/kervax/web-sites.json")
	if err != nil {
		return nil
	}
	var m map[string][]string
	if json.Unmarshal(b, &m) != nil {
		return nil
	}
	return m
}

// mergeSites — объединяет два списка доменов без дублей, сортирует.
func mergeSites(a, b []string) []string {
	seen := map[string]bool{}
	out := make([]string, 0, len(a)+len(b))
	for _, s := range a {
		if s != "" && !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	for _, s := range b {
		if s != "" && !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	sort.Strings(out)
	return out
}

var dbEngines struct {
	sync.Mutex
	last []string
}

// collectDBEngines — какие СУБД РЕАЛЬНО работают на ноде. Скан /proc ловит все сразу:
// нативно установленные, в docker-контейнерах и в подах kubernetes (их процессы тоже
// видны с хоста). Детект по образам контейнеров такого не даёт: нативные установки мимо,
// а у подов панель вообще не знает образов.
func collectDBEngines() []string {
	seen := map[string]bool{}
	blind := false // командная строка java или beam не прочиталась (readCmdline)
	ents, _ := os.ReadDir("/proc")
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		b, err := os.ReadFile("/proc/" + e.Name() + "/comm")
		if err != nil {
			continue // процесс умер между ReadDir и чтением — норма
		}
		comm := strings.TrimSpace(string(b))
		if notDBComm(comm) {
			continue
		}
		if eng, ok := dbProcSignatures[comm]; ok {
			seen[eng] = true
			continue
		}
		matched := false
		for _, p := range dbProcPrefixes {
			if strings.HasPrefix(comm, p.prefix) {
				seen[p.engine] = true
				matched = true
				break
			}
		}
		if matched || !dbVMComms[comm] {
			continue
		}
		// java/beam.smp — смотрим cmdline (в нём NUL вместо пробелов, для поиска не важно)
		cl, err := readCmdline("/proc/" + e.Name() + "/cmdline")
		if err != nil {
			blind = blind || errors.Is(err, os.ErrDeadlineExceeded)
			continue
		}
		low := strings.ToLower(string(cl))
		for _, sig := range dbCmdlineSignatures {
			if strings.Contains(low, sig.needle) {
				seen[sig.engine] = true
				break
			}
		}
	}
	dbEngines.Lock()
	defer dbEngines.Unlock()
	if blind { // процесс жив, но не отвечает: базы, что были, не пропали
		for _, e := range dbEngines.last {
			seen[e] = true
		}
	}
	out := make([]string, 0, len(seen))
	for k := range seen {
		out = append(out, k)
	}
	sort.Strings(out)
	dbEngines.last = out
	return out
}

// dockerBinary — абсолютный путь к docker (у systemd-юнита PATH может быть пуст,
// поэтому не полагаемся на LookPath).
func dockerBinary() string {
	for _, p := range []string{"/usr/bin/docker", "/usr/local/bin/docker", "/bin/docker"} {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}
	if p, err := exec.LookPath("docker"); err == nil {
		return p
	}
	return ""
}

// childHome - HOME и DOCKER_CONFIG дочерних программ агента. Было HOME=/tmp (родной $HOME под
// ProtectHome=yes скрыт): docker CLI берет плагины из $HOME/.docker/cli-plugins и конфиг из
// $HOME/.docker/config.json, и любой локальный пользователь, положив
// /tmp/.docker/cli-plugins/docker-compose, получал выполнение под kervax на ближайшем
// «docker compose version» (раз в 15 с). Этого каталога нет, а лежит он прямо в «/» (root 0755,
// проходим для всех): создать его может только root, и агенту виден ответ «нет такого», а не
// «нет доступа», от которого docker CLI не читает конфиг и теряет compose. Каталог из
// /var/lib/kervax зависел бы от прав, которые ставят helper'ы. Для docker это пустой конфиг без
// своих плагинов (системные каталоги плагинов - root). Ставить ничего не надо: дыру закрывает
// сам бинарь на любой ноде сразу после самообновления, с PrivateTmp в юните и без него.
// Переменная, а не константа, только ради тестов.
var childHome = "/nonexistent-kervax"

// rootOnlyPath - p и его предки до «/» либо не существуют, либо настоящие каталоги (не
// симлинки) владельца uid без записи для группы и остальных: подложить туда плагин или конфиг
// может только он. Любая другая ошибка (нет доступа, слишком длинное имя) - отказ: что там
// лежит, агент не знает.
func rootOnlyPath(p string, uid uint32) bool {
	if !filepath.IsAbs(p) {
		return false
	}
	for p = filepath.Clean(p); ; p = filepath.Dir(p) {
		var st syscall.Stat_t
		if err := syscall.Lstat(p, &st); err == nil {
			if st.Mode&syscall.S_IFMT != syscall.S_IFDIR || st.Uid != uid || st.Mode&0o022 != 0 {
				return false
			}
		} else if !errors.Is(err, syscall.ENOENT) {
			return false
		}
		if p == "/" {
			return true
		}
	}
}

var childHomeWarn sync.Once

// dockerExec — запуск docker-подкоманды, без демона. HOME и DOCKER_CONFIG - childHome (см. там).
// Если его может подменить не только root, docker CLI не запускаем: версии клиента и compose
// пропадут из отчета, версия сервера все равно придет из API.
func dockerExec(bin string, args ...string) string {
	if bin == "" {
		return ""
	}
	if !rootOnlyPath(childHome, 0) {
		childHomeWarn.Do(func() {
			fmt.Fprintf(os.Stderr, "kervax-agent: %s не прошел проверку (не root, доступен на запись другим или не виден агенту) - docker CLI не запускаю\n", childHome)
		})
		return ""
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Env = cleanEnv() // без NOTIFY_SOCKET, HOME и DOCKER_CONFIG - childHome
	out, err := childOut(cmd)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(out))
}

// dockerCLIVersion — версия клиента docker (без демона): «Docker version 28.5.0, …».
func dockerCLIVersion(bin string) string {
	s := dockerExec(bin, "version", "--format", "{{.Client.Version}}")
	if s != "" {
		return s
	}
	// фолбэк: парсим «Docker version X, build …»
	raw := dockerExec(bin, "--version")
	if i := strings.Index(raw, "version "); i >= 0 {
		rest := raw[i+len("version "):]
		if j := strings.IndexAny(rest, ", "); j >= 0 {
			return rest[:j]
		}
	}
	return ""
}

// collectDocker — read-only снимок Docker: наличие, версии, контейнеры (all, чтобы
// видеть и упавшие). nil = докера нет (секции в панели не будет). Present без Access
// = докер есть, но агент не видит сокет → панель подскажет безопасную настройку.
func collectDocker() *dockerInfo {
	if !dockerPresent() {
		return nil
	}
	bin := dockerBinary()
	// версии — через CLI (без демона), поэтому видны даже без доступа к сокету
	di := &dockerInfo{Present: true, Version: dockerCLIVersion(bin), Compose: dockerExec(bin, "compose", "version", "--short")}
	cl := dockerHTTP(3 * time.Second)
	cl.Transport = untilTransport{cl.Transport, time.Now().Add(dockerBudget)}
	var ver struct {
		Version    string
		APIVersion string `json:"ApiVersion"`
	}
	if err := dockerGet(cl, "/version", &ver); err != nil {
		return di // present, но доступа к сокету нет (версии CLI уже проставлены)
	}
	di.Access = true
	di.APIVersion = ver.APIVersion
	if ver.Version != "" {
		di.Version = ver.Version // серверная версия точнее клиентской
	}

	var raw []struct {
		Id      string
		Names   []string
		Image   string
		ImageID string
		State   string
		Status  string
		Ports   []struct {
			IP          string
			PrivatePort int
			PublicPort  int
			Type        string
		}
	}
	if err := dockerGet(cl, "/containers/json?all=1", &raw); err == nil && raw != nil {
		di.ContainersComplete = true
		for _, c := range raw {
			name := ""
			if len(c.Names) > 0 {
				name = strings.TrimPrefix(c.Names[0], "/")
			}
			dc := dockerContainer{Name: name, Image: c.Image, State: c.State, Status: c.Status, id: c.Id, imageID: c.ImageID}
			if len(c.Id) >= 12 {
				dc.ID = c.Id[:12]
			}
			dc.Ports = dockerPorts(c.Ports)
			if c.State == "running" {
				// кто съел память и CPU - для алертов и кнопки "перезапустить" в разделах
				// "Память" и "CPU"
				dc.Mem = containerMem("/sys/fs/cgroup", c.Id)
				if u, ok := containerCPU("/sys/fs/cgroup", c.Id); ok {
					dc.CPU = cpuRate("c:"+c.Id, u, time.Now())
				}
			}
			// inspect по id: RestartCount (crash-loop), restart-policy (намеренная ли
			// остановка — бэкенд не алертит down у policy=no) и health. Ошибка inspect
			// не критична — секция всё равно уедет: с прежним inspect или с базовой инфой из списка.
			ok := dockerInspect(cl, c.Id, &dc)
			di.Containers = append(di.Containers, inspectKept(c.Id, dc, ok, time.Now()))
		}
		inspectForget(di.Containers)
		imageBuildDates(cl, di.Containers, time.Now())
		dockerUnits(di.Containers, "/proc", "/etc/systemd/system")
	}
	return di
}

// dindScan - docker внутри работающих privileged-контейнеров (dindInfo). Читаются cgroup только
// процессов dockerd и containerd-shim (имена уже в снимке procs) и stat найденного dockerd.
// Процессы dockerd и shim хоста лежат в cgroup docker.service и containerd.service - не контейнер.
func dindScan(cs []dockerContainer, procs map[int]procSample, proc, cgRoot string, uptime float64) {
	need := map[string]int{}
	for i, c := range cs {
		if c.State == "running" && c.Priv && c.id != "" {
			need[c.id] = i
			cs[i].Dind = &dindInfo{}
		}
	}
	if len(need) == 0 {
		return
	}
	dpid := map[int]int{} // контейнер -> pid его dockerd (самый старый, если их несколько)
	for pid, p := range procs {
		shim := strings.HasPrefix(p.comm, "containerd-shim")
		if p.comm != "dockerd" && !shim {
			continue
		}
		b, err := os.ReadFile(proc + "/" + strconv.Itoa(pid) + "/cgroup")
		if err != nil {
			continue
		}
		kind, id := procOwner(string(b))
		i, ok := need[id]
		if kind != "container" || !ok {
			continue
		}
		if shim {
			cs[i].Dind.Run++
		} else if old, ok := dpid[i]; !ok || p.start < procs[old].start {
			dpid[i] = pid
		}
	}
	for id, i := range need {
		d := cs[i].Dind
		pid, ok := dpid[i]
		if !ok {
			d.Run = 0 // shim без dockerd - не docker внутри (containerd сам по себе)
			continue
		}
		d.Dockerd = true
		if b, err := os.ReadFile(proc + "/" + strconv.Itoa(pid) + "/stat"); err == nil {
			if f := statFields(string(b)); len(f) >= 20 {
				var t uint64
				for _, k := range []int{11, 12, 13, 14} { // utime, stime, cutime, cstime
					v, _ := strconv.ParseUint(f[k], 10, 64)
					t += v
				}
				d.CPU = int64(float64(t) / clkTck)
				if st, _ := strconv.ParseUint(f[19], 10, 64); uptime > float64(st)/clkTck {
					d.Up = int64(uptime - float64(st)/clkTck)
				}
			}
		}
		d.Ran = d.Run > 0 || nestedCgroups(cgRoot, id)
	}
}

// statFields - поля /proc/<pid>/stat начиная с state (поле 3): comm в скобках бывает с пробелами
func statFields(s string) []string {
	cl := strings.LastIndexByte(s, ')')
	if cl < 0 || cl+2 >= len(s) {
		return nil
	}
	return strings.Fields(s[cl+2:])
}

// nestedCgroups - в cgroup v2 контейнера есть docker или buildkit: так их называют dockerd и
// BuildKit внутри, runc при выходе контейнера убирает только его собственный каталог
func nestedCgroups(root, id string) bool {
	for _, dir := range []string{root + "/system.slice/docker-" + id + ".scope", root + "/docker/" + id} {
		for _, sub := range []string{"docker", "buildkit"} {
			if fi, err := os.Stat(dir + "/" + sub); err == nil && fi.IsDir() {
				return true
			}
		}
	}
	return false
}

// dockerUnits проставляет юнит systemd контейнерам, которые докер после перезагрузки сам не
// поднимет (работают с restart policy no или on-failure). Такой контейнер часто запускает юнит:
// ExecStart=docker run --rm --name <имя> ..., Restart=always - его поднимет systemd, и подсказка
// "docker update --restart" для него вредная (на --rm докер ее не примет). Признаки по порядку:
// включенный юнит, у которого в ExecStart docker run --name <имя> или docker start <имя>; процесс
// docker run с этим именем в cgroup юнита (ExecStart=/opt/app/run.sh); юнит с именем контейнера.
func dockerUnits(cs []dockerContainer, proc, etc string) {
	need := map[string]int{}
	for i, c := range cs {
		if c.State == "running" && c.Name != "" && (c.Policy == "" || c.Policy == "no" || strings.HasPrefix(c.Policy, "on-failure")) {
			need[c.Name] = i
		}
	}
	if len(need) == 0 {
		return
	}
	set := func(name, unit string, on bool) {
		if i, ok := need[name]; ok && cs[i].Unit == "" {
			cs[i].Unit, cs[i].UnitOn = unit, on
		}
	}
	on := enabledUnits(etc)
	ids := make([]string, 0, len(on))
	for u := range on {
		ids = append(ids, u)
	}
	sort.Strings(ids)
	for _, u := range ids {
		if b, err := os.ReadFile(on[u]); err == nil && len(b) < 1<<16 {
			for _, n := range unitDockerNames(string(b)) {
				set(n, u, true)
			}
		}
	}
	for n, u := range dockerRunUnits(proc) {
		set(n, u, on[u] != "")
	}
	for n := range need {
		u := n + ".service"
		if on[u] != "" {
			set(n, u, true)
		} else if _, err := os.Stat(etc + "/" + u); err == nil {
			set(n, u, false)
		}
	}
}

// enabledUnits - включенные сервисы: ссылки в *.wants и *.requires, юнит -> путь (ReadFile идет
// по ссылке к самому файлу юнита)
func enabledUnits(etc string) map[string]string {
	out := map[string]string{}
	for _, pat := range []string{"/*.wants/*.service", "/*.requires/*.service"} {
		ms, _ := filepath.Glob(etc + pat)
		for _, m := range ms {
			if u := filepath.Base(m); out[u] == "" {
				out[u] = m
			}
		}
	}
	return out
}

// unitDockerNames - имена контейнеров из ExecStart юнита (строки с \ в конце склеены)
func unitDockerNames(unit string) []string {
	var out []string
	for _, ln := range strings.Split(strings.ReplaceAll(unit, "\\n", " "), "\n") {
		k, v, ok := strings.Cut(strings.TrimSpace(ln), "=")
		if !ok || strings.TrimSpace(k) != "ExecStart" {
			continue
		}
		out = append(out, dockerCmdNames(strings.Fields(strings.TrimLeft(strings.TrimSpace(v), "-@:+!")))...)
	}
	return out
}

// у этих глобальных флагов docker значение идет отдельным словом
var dockerGlobalArg = map[string]bool{"-H": true, "--host": true, "-c": true, "--context": true,
	"--config": true, "-l": true, "--log-level": true}

// dockerCmdNames - какие контейнеры запускает команда: docker run --name <имя>, docker start
// <имя>... В том числе внутри sh -c '...; docker run ...'. Остальные команды docker - ничего.
func dockerCmdNames(args []string) []string {
	for i := range args {
		args[i] = strings.Trim(args[i], `'";&|`)
	}
	var out []string
	for i, a := range args {
		if filepath.Base(a) != "docker" {
			continue
		}
		rest := args[i+1:]
		for len(rest) > 0 && strings.HasPrefix(rest[0], "-") {
			if dockerGlobalArg[rest[0]] {
				rest = rest[1:]
			}
			if len(rest) > 0 {
				rest = rest[1:]
			}
		}
		if len(rest) > 0 && rest[0] == "container" {
			rest = rest[1:]
		}
		if len(rest) == 0 {
			continue
		}
		switch rest[0] {
		case "run":
			for j := 1; j < len(rest) && filepath.Base(rest[j]) != "docker"; j++ {
				if rest[j] == "--name" && j+1 < len(rest) {
					out = append(out, rest[j+1])
					break
				}
				if v, ok := strings.CutPrefix(rest[j], "--name="); ok {
					out = append(out, v)
					break
				}
			}
		case "start":
			for j := 1; j < len(rest) && filepath.Base(rest[j]) != "docker"; j++ {
				switch a := rest[j]; {
				case a == "--detach-keys" || a == "--checkpoint" || a == "--checkpoint-dir":
					j++
				case a != "" && !strings.HasPrefix(a, "-"):
					out = append(out, a)
				}
			}
		}
	}
	return out
}

// не юниты контейнера, а то, откуда его запустили руками или по расписанию
var notOwnerUnit = map[string]bool{"cron.service": true, "crond.service": true, "cronie.service": true,
	"anacron.service": true, "atd.service": true, "ssh.service": true, "sshd.service": true,
	"docker.service": true, "containerd.service": true}

// dockerRunUnits - процессы docker run/start (без -d они живут, пока живет контейнер) и юнит, в
// cgroup которого они работают: имя контейнера -> юнит
func dockerRunUnits(proc string) map[string]string {
	out := map[string]string{}
	ents, _ := os.ReadDir(proc)
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		dir := proc + "/" + e.Name()
		if b, err := os.ReadFile(dir + "/comm"); err != nil || strings.TrimSpace(string(b)) != "docker" {
			continue
		}
		b, err := readCmdline(dir + "/cmdline")
		if err != nil {
			continue
		}
		names := dockerCmdNames(strings.Split(strings.TrimRight(string(b), "\x00"), "\x00"))
		if len(names) == 0 {
			continue
		}
		cg, _ := os.ReadFile(dir + "/cgroup")
		if u := cgroupUnit(string(cg)); u != "" {
			for _, n := range names {
				out[n] = u
			}
		}
	}
	return out
}

// cgroupUnit - системный сервис из /proc/<pid>/cgroup ("0::/system.slice/app.service"), без
// пользовательских (user@1000.service/...) и тех, что из notOwnerUnit
func cgroupUnit(cg string) string {
	for _, ln := range strings.Split(cg, "\n") {
		f := strings.SplitN(ln, ":", 3)
		if len(f) != 3 || strings.Contains(f[2], "/user@") {
			continue
		}
		parts := strings.Split(f[2], "/")
		for i := len(parts) - 1; i >= 0; i-- {
			if strings.HasSuffix(parts[i], ".service") {
				if notOwnerUnit[parts[i]] {
					return ""
				}
				return parts[i]
			}
		}
	}
	return ""
}

// hostCaps - capabilities, с которыми из контейнера выходят на хост: монтировать (SYS_ADMIN),
// грузить модули ядра, читать память чужих процессов, обходить права на файлы, eBPF.
var hostCaps = map[string]bool{"ALL": true, "SYS_ADMIN": true, "SYS_MODULE": true, "SYS_PTRACE": true,
	"SYS_RAWIO": true, "DAC_READ_SEARCH": true, "BPF": true}

// hostCapsOf - из --cap-add только опасные, без префикса CAP_ (докер пишет то так, то так)
func hostCapsOf(add []string) []string {
	var out []string
	seen := map[string]bool{}
	for _, c := range add {
		c = strings.TrimPrefix(strings.ToUpper(strings.TrimSpace(c)), "CAP_")
		if hostCaps[c] && !seen[c] {
			seen[c] = true
			out = append(out, c)
		}
	}
	return out
}

// номера битов hostCaps в масках CapEff/CapPrm (linux/capability.h)
var hostCapBits = []struct {
	bit  uint
	name string
}{{2, "DAC_READ_SEARCH"}, {16, "SYS_MODULE"}, {17, "SYS_RAWIO"}, {19, "SYS_PTRACE"}, {21, "SYS_ADMIN"}, {39, "BPF"}}

// parseProcPrivs разбирает /proc/<pid>/status; nil - строк Uid или CapEff нет (процесс ушел)
func parseProcPrivs(status string) *procPrivs {
	var p procPrivs
	var mask uint64
	uidOK, capOK := false, false
	for _, ln := range strings.Split(status, "\n") {
		k, v, ok := strings.Cut(ln, ":")
		if !ok {
			continue
		}
		f := strings.Fields(v)
		switch k {
		case "Uid":
			if len(f) != 4 {
				return nil
			}
			for i, x := range f {
				n, err := strconv.Atoi(x)
				if err != nil {
					return nil
				}
				if i == 0 || n < p.Uid {
					p.Uid = n
				}
			}
			uidOK = true
		case "CapEff", "CapPrm", "CapAmb":
			if len(f) != 1 {
				return nil
			}
			m, err := strconv.ParseUint(f[0], 16, 64)
			if err != nil {
				return nil
			}
			mask |= m
			capOK = capOK || k == "CapEff"
		case "NoNewPrivs":
			p.NNP = len(f) == 1 && f[0] == "1"
		}
	}
	if !uidOK || !capOK {
		return nil
	}
	for _, c := range hostCapBits {
		if mask&(1<<c.bit) != 0 {
			p.Caps = append(p.Caps, c.name)
		}
	}
	return &p
}

// Даты сборки образов меняются, только когда образ обновили, а список образов на сборочных
// нодах большой: спрашиваем его раз в полчаса. Ошибку (старый прокси агента отвечает на
// /images/json 403) тоже помним полчаса, чтобы не сыпать отказами в его лог каждый отчет.
const imageListTTL = 30 * time.Minute

var imageList struct {
	mu      sync.Mutex // отчет и повторная проверка алерта собирают docker одновременно
	at      time.Time
	created map[string]int64
}

// imageBuildDates проставляет контейнерам дату сборки их образа (ImgCreated): по ней панель
// видит прокси и образы приложений, которые годами не пересобирались.
func imageBuildDates(cl *http.Client, cs []dockerContainer, now time.Time) {
	need := false
	for i := range cs {
		if cs[i].imageID != "" {
			need = true
			break
		}
	}
	if !need {
		return
	}
	imageList.mu.Lock()
	defer imageList.mu.Unlock()
	if imageList.at.IsZero() || now.Sub(imageList.at) >= imageListTTL {
		var raw []struct {
			Id      string
			Created int64
		}
		imageList.at, imageList.created = now, nil
		if err := dockerGet(cl, "/images/json", &raw); err == nil {
			imageList.created = make(map[string]int64, len(raw))
			for _, im := range raw {
				imageList.created[im.Id] = im.Created
			}
		}
	}
	for i := range cs {
		cs[i].ImgCreated = imageList.created[cs[i].imageID]
	}
}

// imageVerKeys - переменные окружения образа, в которых только версия
var imageVerKeys = map[string]bool{
	"PHP_VERSION": true, "NODE_VERSION": true, "PYTHON_VERSION": true, "RUBY_VERSION": true, "JAVA_VERSION": true,
	"PG_MAJOR": true, "PG_VERSION": true, "MYSQL_MAJOR": true, "MYSQL_VERSION": true, "MARIADB_VERSION": true,
	"REDIS_VERSION": true, "VALKEY_VERSION": true, "MONGO_VERSION": true, "RABBITMQ_VERSION": true,
	"NGINX_VERSION": true, "HAPROXY_VERSION": true, "CADDY_VERSION": true,
	"BITNAMI_APP_NAME": true, "APP_VERSION": true,
}

// imageVersions - версии из окружения контейнера: только ключи imageVerKeys и только значения,
// похожие на версию (цифры, буквы, . + - _ ~, не длиннее 40)
func imageVersions(env []string) map[string]string {
	var out map[string]string
	for _, kv := range env {
		k, v, ok := strings.Cut(kv, "=")
		if !ok || !imageVerKeys[k] {
			continue
		}
		v = strings.TrimSpace(v)
		bad := strings.IndexFunc(v, func(r rune) bool {
			return !(r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || strings.ContainsRune(".+-_~", r))
		})
		if v == "" || len(v) > 40 || bad >= 0 {
			continue
		}
		if out == nil {
			out = map[string]string{}
		}
		out[k] = v
	}
	return out
}

// containerMem - память контейнера по его cgroup, как в docker stats: использование без
// неактивного файлового кэша (его ядро отдаст само, как только памяти станет мало). Пути:
// cgroup v2 с systemd-драйвером docker, cgroup v2 с cgroupfs, cgroup v1. Файлы cgroup
// читаются без прав, docker stats для этого не нужен (он медленный). 0 - не нашли.
func containerMem(root, id string) uint64 {
	if id == "" || strings.ContainsAny(id, "/.") {
		return 0
	}
	for _, dir := range []string{
		root + "/system.slice/docker-" + id + ".scope",
		root + "/docker/" + id,
	} {
		if cur, ok := readUintFile(dir + "/memory.current"); ok {
			return minusCache(cur, cgroupStat(dir+"/memory.stat", "inactive_file"))
		}
	}
	dir := root + "/memory/docker/" + id
	if use, ok := readUintFile(dir + "/memory.usage_in_bytes"); ok {
		return minusCache(use, cgroupStat(dir+"/memory.stat", "total_inactive_file"))
	}
	return 0
}

func minusCache(use, cache uint64) uint64 {
	if cache < use {
		return use - cache
	}
	return use
}

func readUintFile(path string) (uint64, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	v, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 64)
	return v, err == nil
}

// cgroupStat - значение ключа из memory.stat ("ключ значение" построчно), 0 если нет.
func cgroupStat(path, key string) uint64 {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0
	}
	for _, ln := range strings.Split(string(b), "\n") {
		if f := strings.Fields(ln); len(f) == 2 && f[0] == key {
			v, _ := strconv.ParseUint(f[1], 10, 64)
			return v
		}
	}
	return 0
}

// Последний удачный inspect по id контейнера. Без него сбой одного запроса обнулял счетчик перезапусков и
// restart policy: панель видела пересоздание, а отчетом позже - десятки новых перезапусков сразу.
var inspected = struct {
	sync.Mutex
	m map[string]kept[dockerContainer]
}{m: map[string]kept[dockerContainer]{}}

// inspectKept - контейнер с полями inspect: свежими, а не ответил - прежними, но не дольше staleKeep. Дальше
// уходит только то, что сказал список (поля compose нет - по нему панель и видит, что inspect не прочитан).
func inspectKept(id string, dc dockerContainer, ok bool, now time.Time) dockerContainer {
	inspected.Lock()
	defer inspected.Unlock()
	k := inspected.m[id]
	old, stale := k.pick(dc, ok, now)
	if ok {
		inspected.m[id] = k
	}
	// остановился после того inspect: почему (руками или упал), знает только новый
	if !stale || (dc.State != old.State && dc.State != "running") {
		return dc
	}
	old.Name, old.Image, old.Status, old.Ports, old.Mem, old.CPU = dc.Name, dc.Image, dc.Status, dc.Ports, dc.Mem, dc.CPU
	if old.State != dc.State { // поднялся: код выхода и здоровье были прошлого запуска
		old.State, old.Health, old.Err, old.Exit, old.OOM = dc.State, "", "", nil, false
	}
	return old
}

// inspectForget - контейнеров, которых в списке больше нет, не помним
func inspectForget(cs []dockerContainer) {
	live := make(map[string]bool, len(cs))
	for _, c := range cs {
		live[c.id] = true
	}
	inspected.Lock()
	defer inspected.Unlock()
	for id := range inspected.m {
		if !live[id] {
			delete(inspected.m, id)
		}
	}
}

// dockerInspect дополняет контейнер полями из /containers/{id}/json (RestartCount,
// restart-policy, health). Read-only, разрешён proxy-allowlist'ом. Тихо игнорирует
// ошибку: детект просто деградирует до данных из списка контейнеров.
func dockerInspect(cl *http.Client, id string, dc *dockerContainer) bool {
	if id == "" {
		return false
	}
	var ins struct {
		RestartCount int
		State        struct {
			Health    *struct{ Status string }
			Error     string
			ExitCode  int
			OOMKilled bool
			Pid       int
		}
		HostConfig struct {
			NetworkMode   string
			RestartPolicy struct {
				Name              string
				MaximumRetryCount int
			}
			Privileged bool
			CapAdd     []string
			PidMode    string
			AutoRemove bool
		}
		Mounts []struct {
			Type   string
			Source string
			RW     bool
		}
		NetworkSettings struct {
			Networks map[string]struct{ IPAddress string }
		}
		// метки и окружение контейнера включают метки и ENV образа: в них версия, которую пишут
		// в образ при сборке
		Config struct {
			Labels map[string]string
			Env    []string
		}
	}
	if err := dockerGet(cl, "/containers/"+url.PathEscape(id)+"/json", &ins); err != nil {
		return false
	}
	if v := strings.TrimSpace(ins.Config.Labels["org.opencontainers.image.version"]); len(v) <= 64 {
		dc.ImgVer = v
	}
	dc.Ver = imageVersions(ins.Config.Env)
	lab := func(k string) string {
		v := strings.TrimSpace(ins.Config.Labels["com.docker.compose."+k])
		if len(v) > 512 {
			return ""
		}
		return v
	}
	dc.Compose = &dockerCompose{Project: lab("project"), Service: lab("service"),
		Dir: lab("project.working_dir"), Files: lab("project.config_files")}
	dc.Restarts = ins.RestartCount
	dc.Policy = ins.HostConfig.RestartPolicy.Name
	dc.hostNetwork = ins.HostConfig.NetworkMode == "host"
	dc.MaxRetry = ins.HostConfig.RestartPolicy.MaximumRetryCount
	dc.AutoRm = ins.HostConfig.AutoRemove
	if ins.State.Health != nil {
		dc.Health = ins.State.Health.Status
	}
	// Остановленный: упавший контейнер с restart-policy докер поднимает сам, поэтому лежать долго
	// он может, только если его остановили руками или докер не смог его запустить. Второе видно
	// по State.Error - по нему панель и отличает аварию от остановки руками.
	if dc.State != "running" {
		code := ins.State.ExitCode
		dc.Exit = &code
		if e := strings.TrimSpace(ins.State.Error); e != "" {
			if len(e) > 300 {
				e = e[:300]
			}
			dc.Err = e
		}
		dc.OOM = ins.State.OOMKilled
	}
	// bind-mount'ы = хост-пути, которые кто-то ОСОЗНАННО прокинул в контейнер, т.е. почти
	// наверняка данные. Панель сверит их с покрытием бэкапа. Named volumes в binds не идут: они
	// лежат в /var/lib/docker/volumes и попадают в бэкап по умолчанию; их каталоги на запись -
	// отдельно в vols, это что копировать перед обновлением образа.
	for _, m := range ins.Mounts {
		if m.Type == "bind" && strings.HasPrefix(m.Source, "/") {
			dc.Binds = append(dc.Binds, m.Source)
			if !m.RW {
				dc.RO = append(dc.RO, m.Source)
			}
		} else if m.Type == "volume" && m.RW && strings.HasPrefix(m.Source, "/") {
			dc.Vols = append(dc.Vols, m.Source)
		}
	}
	dc.Priv = ins.HostConfig.Privileged
	dc.Caps = hostCapsOf(ins.HostConfig.CapAdd)
	if len(dc.Caps) > 0 && dc.State == "running" && ins.State.Pid > 0 {
		dc.Proc = parseProcPrivs(readProcFile(ins.State.Pid, "status"))
	}
	dc.PidHost = ins.HostConfig.PidMode == "host"
	// IP контейнера — только для скрейпа прикладных метрик (RabbitMQ и т.п.), в отчёт не уходит
	for _, n := range ins.NetworkSettings.Networks {
		if n.IPAddress != "" {
			dc.ip = n.IPAddress
			break
		}
	}
	return true
}

// dockerActWait - сколько ждать stop и restart: докер отвечает, когда контейнер остановился, а срок на
// остановку (stop_grace_period) у баз и воркеров бывает больше 30 с. Панель ждет команду 90 с.
var dockerActWait = 80 * time.Second // подменяется в тестах

// runDockerCommand исполняет docker-действие из очереди панели ЧЕРЕЗ read-only proxy
// (restart/stop/start или logs) и постит результат обратно. Запускается в отдельной
// горутине — не блокирует цикл отчётов и вотчдог.
func runDockerCommand(panelURL, token string, cmd dockerCommand) {
	cl := dockerHTTP(dockerActWait)
	ok, output := false, ""
	cpath := "/containers/" + url.PathEscape(cmd.Container)
	switch cmd.Action {
	case "restart", "stop", "start":
		resp, err := cl.Post("http://docker"+cpath+"/"+cmd.Action, "", nil)
		if ne := net.Error(nil); errors.As(err, &ne) && ne.Timeout() {
			output = fmt.Sprintf("docker не ответил за %d с: контейнер, скорее всего, еще останавливается (stop_grace_period), "+
				"проверьте его состояние через пару минут", int(cl.Timeout.Seconds()))
		} else if err != nil {
			output = err.Error()
		} else {
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			// 204 — сделано; 304 — уже в нужном состоянии (тоже успех)
			if resp.StatusCode == 204 || resp.StatusCode == 304 {
				ok, output = true, "OK"
			} else {
				output = fmt.Sprintf("docker вернул %d", resp.StatusCode)
			}
		}
	case "logs":
		base := "stdout=1&stderr=1&timestamps=1"
		if cmd.Since > 0 { // логи за N секунд: since НЕ залипает на busy-контейнерах
			output, ok = fetchDockerLogs(cpath, fmt.Sprintf("%s&since=%d", base, time.Now().Unix()-int64(cmd.Since)), 30*time.Second)
		} else {
			tail := cmd.Tail
			if tail <= 0 || tail > 20000 {
				tail = 400
			}
			// tail=N залипает на высоконагруженных контейнерах (баг docker json-file):
			// короткий таймаут, при зависании — фолбэк на since=1ч (since быстрый).
			output, ok = fetchDockerLogs(cpath, fmt.Sprintf("%s&tail=%d", base, tail), 6*time.Second)
			if !ok {
				output, ok = fetchDockerLogs(cpath, fmt.Sprintf("%s&since=%d", base, time.Now().Unix()-3600), 30*time.Second)
			}
		}
	default:
		output = "неизвестное действие"
	}
	postDockerResult(panelURL, token, cmd.ID, ok, output)
}

// fetchDockerLogs тянет логи по готовому query. Возвращает (текст, ok). ok=false —
// ошибка/не-200/таймаут (в т.ч. залипание tail на busy-контейнере) → повод к фолбэку.
func fetchDockerLogs(cpath, query string, timeout time.Duration) (string, bool) {
	resp, err := dockerHTTP(timeout).Get("http://docker" + cpath + "/logs?" + query)
	if err != nil {
		return "", false
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Sprintf("logs %d", resp.StatusCode), false
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 20_000_000)) // кап ~20МБ (для скачивания)
	if err != nil {
		return "", false // таймаут при чтении (залип) → фолбэк
	}
	return demuxDockerLogs(raw), true
}

// demuxDockerLogs убирает 8-байтовые заголовки мультиплекс-фрейминга docker
// (stdout/stderr в одном потоке). TTY-контейнеры отдают сырой поток — тогда как есть.
func demuxDockerLogs(b []byte) string {
	framed := len(b) >= 8 && b[0] <= 2 && b[1] == 0 && b[2] == 0 && b[3] == 0
	if !framed {
		return string(b)
	}
	var out bytes.Buffer
	for len(b) >= 8 {
		size := int(binary.BigEndian.Uint32(b[4:8]))
		b = b[8:]
		if size > len(b) {
			size = len(b)
		}
		out.Write(b[:size])
		b = b[size:]
	}
	return out.String()
}

// commandLoop опрашивает очередь docker-команд ЧАЩЕ, чем идёт отчёт метрик (каждые
// ~3с), чтобы restart/logs исполнялись почти сразу, а не за интервал отчёта (до 15с).
// Тело ответа крошечное (обычно пусто) — на нагрузку панели влияет незначительно.
func commandLoop(panelURL, token string) {
	tr := panelTransport(true)
	cl := &http.Client{Timeout: 10 * time.Second, Transport: tr, CheckRedirect: authenticatedRedirect}
	endpoint := strings.TrimRight(panelURL, "/") + "/api/agent/commands"
	// Соединение переиспользуем (опрос ежесекундный, рукопожатие на каждый — дорого),
	// но принудительно роняем раз в _pollRecycle запросов. Иначе за минуту в одном
	// соединении набегает под 20 КБ одних заголовков — ровно тот счётчик, по которому
	// DPI глушит канал (см. panelTransport). Так на соединение приходится ~9 КБ.
	const pollRecycle = 30
	polls := 0
	for {
		time.Sleep(time.Second) // быстрый опрос → restart/logs почти сразу (~1с)
		if polls++; polls >= pollRecycle {
			polls = 0
			tr.CloseIdleConnections()
		}
		// перед exec самообновления очередь не опрашиваем: команды подождут новый процесс
		if tasks.poll() {
			pollCommands(cl, endpoint, panelURL, token)
			tasks.done()
		}
	}
}

// pollCommands - один опрос очереди. Взятые команды идут через tasks.spawn: exec
// самообновления дождется их результатов.
func pollCommands(cl *http.Client, endpoint, panelURL, token string) {
	req, err := http.NewRequest("GET", endpoint, nil)
	if err != nil {
		return
	}
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := cl.Do(req)
	if err != nil {
		return
	}
	var out struct {
		DockerCommands []dockerCommand `json:"docker_commands"`
		KubeCommands   []kubeCommand   `json:"kube_commands"`
		BackupCommands []backupCommand `json:"backup_commands"`
		// «Проверить сейчас» у сайта, который проверяем изнутри: человек ждёт ответ
		// на кнопке, поэтому задание берём здесь, а не следующим отчётом (до 15 с).
		SiteProbes    []siteProbe        `json:"site_probes"`
		AlertRechecks []alertRecheckTask `json:"alert_rechecks"`
	}
	if resp.StatusCode == 200 {
		_ = json.NewDecoder(resp.Body).Decode(&out)
	}
	resp.Body.Close()
	for _, c := range out.DockerCommands {
		c := c // go 1.21 в go.mod: переменная цикла общая
		tasks.spawn(func() { runDockerCommand(panelURL, token, c) })
	}
	for _, c := range out.KubeCommands {
		c := c
		tasks.spawn(func() { runKubeCommand(panelURL, token, c) })
	}
	for _, c := range out.BackupCommands {
		c := c
		tasks.spawn(func() { runBackupCommand(panelURL, token, c) })
	}
	for _, p := range out.SiteProbes {
		p := p
		tasks.spawn(func() { runManualSiteProbe(panelURL, token, p) })
	}
	for _, t := range out.AlertRechecks {
		t := t
		tasks.spawn(func() { runAlertRecheck(strings.TrimRight(panelURL, "/"), token, t) })
	}
}

// runManualSiteProbe — ручная проверка сайта по кнопке в панели: сразу, мимо
// расписания, и ответ уходит отдельным запросом, не дожидаясь отчёта. Номер задания
// у неё свой (отрицательный), так что плановый результат этого сайта не трогаем.
func runManualSiteProbe(panelURL, token string, p siteProbe) {
	r := probeSite(p)
	body, _ := json.Marshal(map[string]any{"site_probes": []siteProbeResult{r}})
	req, err := http.NewRequest("POST", strings.TrimRight(panelURL, "/")+"/api/agent/site-probe-result", bytes.NewReader(body))
	if err != nil {
		return
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := panelClient(15 * time.Second).Do(req)
	if err != nil {
		// не страшно: панель переотдаст задание отчётом, если ответ так и не дошёл
		fmt.Fprintf(os.Stderr, "kervax-agent: ответ на ручную проверку не отправлен: %v\n", err)
		return
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
}

func postDockerResult(panelURL, token string, id int, ok bool, output string) {
	postCmdResult(panelURL, token, "docker-result", id, ok, output)
}

// Пределы приема сжатого тела у панели (app/gzip_request.py): больше - 413. Лог docker бывает до 20 МБ,
// и такой уходит несжатым, как раньше.
const (
	gzipMin     = 8 << 10
	gzipMaxRaw  = 8 << 20
	gzipMaxBody = 2 << 20
)

// gzipBody - тело ответа панели сжатым: узел за DPI не протолкнет десятки КБ (см. panelTransport)
func gzipBody(body []byte) ([]byte, bool) {
	if len(body) <= gzipMin || len(body) > gzipMaxRaw {
		return body, false
	}
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(body); err != nil || zw.Close() != nil || buf.Len() > gzipMaxBody || buf.Len() >= len(body) {
		return body, false
	}
	return buf.Bytes(), true
}

// postCmdResult - ответ на команду панели: /api/agent/docker-result, kube-result, backup-result
func postCmdResult(panelURL, token, what string, id int, ok bool, output string) {
	body, _ := json.Marshal(map[string]any{"id": id, "ok": ok, "output": output})
	if err := postAgent(panelURL, token, what, body); err != nil {
		fmt.Fprintf(os.Stderr, "kervax-agent: %s не отправлен: %v\n", what, err)
	}
}

func postAgent(panelURL, token, what string, body []byte) error {
	body, gz := gzipBody(body)
	req, err := http.NewRequest("POST", strings.TrimRight(panelURL, "/")+"/api/agent/"+what, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	if gz {
		req.Header.Set("Content-Encoding", "gzip")
	}
	resp, err := panelClient(15 * time.Second).Do(req)
	if err != nil {
		return err
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode >= 300 {
		return fmt.Errorf("панель ответила %d", resp.StatusCode)
	}
	return nil
}

// ============================ Kubernetes ============================
// Агент ходит в kube-api по токену ВЫДЕЛЕННОГО ServiceAccount с узким RBAC
// (kube-setup.sh): read по кластеру + точечный write (rollout restart, delete pod).
// Не cluster-admin — блок-радиус ограничен даже при компрометации панели/агента.

// kubeConf — содержимое kube.json (доступ SA к kube-api).
type kubeConf struct {
	Server string `json:"server"`
	CA     string `json:"ca"` // base64 PEM кластерного CA
	Token  string `json:"token"`
}

// имена k8s (DNS-1123): строго валидируем перед подстановкой в URL команд, чтобы
// панель не смогла заставить агента дёрнуть произвольный ресурс/путь (path-инъекция).
var kubeNameRe = regexp.MustCompile(`^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$`)

func kubeValidName(s string) bool { return kubeNameRe.MatchString(s) }

func fileExists(p string) bool { _, err := os.Stat(p); return err == nil }

// подменяется в тестах
var procRoot = "/proc"

// procRunning — есть ли процесс с таким comm (скан /proc/*/comm) на самом хосте. Процессы из
// контейнеров Docker видны в /proc хоста, но кластера на хосте не делают: стенд k3s в контейнере
// (образ rancher/k3s) на сервере бэкапов превращал его в "Kubernetes без доступа" и звал ставить
// kube-setup и kubeexpiry-setup.
func procRunning(name string) bool {
	ents, _ := os.ReadDir(procRoot)
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		b, err := os.ReadFile(procRoot + "/" + e.Name() + "/comm")
		if err != nil || strings.TrimSpace(string(b)) != name {
			continue
		}
		cg, _ := os.ReadFile(procRoot + "/" + e.Name() + "/cgroup")
		if inDockerCt(string(cg)) {
			continue
		}
		return true
	}
	return false
}

// inDockerCt — процесс внутри контейнера Docker, а не в поде кластера хоста. Под с docker-
// рантаймом лежит в kubepods, и его контейнер ниже ("kubepods.slice/.../docker-<id>.scope"):
// это кластер хоста (kube-apiserver у kubeadm - статический под). Kind и k3d наоборот: сначала
// контейнер Docker, кластер внутри него.
func inDockerCt(cg string) bool {
	for _, ln := range strings.Split(cg, "\n") {
		f := strings.SplitN(ln, ":", 3)
		if len(f) != 3 {
			continue
		}
		segs := strings.Split(strings.Trim(f[2], "/"), "/")
		for i, sg := range segs {
			if strings.HasPrefix(sg, "kubepods") {
				break
			}
			if (strings.HasPrefix(sg, "docker-") && strings.HasSuffix(sg, ".scope")) ||
				(i > 0 && segs[i-1] == "docker" && len(sg) == 64) {
				return true
			}
		}
	}
	return false
}

// kubeFlavor — установлен ли кластер и какой дистрибутив ("" = нет кластера).
func kubeFlavor() string {
	switch {
	case fileExists("/usr/local/bin/k0s") || procRunning("k0s"):
		return "k0s"
	case fileExists("/etc/rancher/k3s/k3s.yaml") || procRunning("k3s") || procRunning("k3s-server"):
		return "k3s"
	case fileExists("/snap/bin/microk8s") || procRunning("microk8s"):
		return "microk8s"
	case procRunning("kube-apiserver") || fileExists("/etc/kubernetes/manifests"):
		return "kubeadm"
	case procRunning("kubelet"):
		return "kubernetes"
	}
	return ""
}

func kubeReadConf() (*kubeConf, error) {
	b, err := os.ReadFile(kubeConfigPath)
	if err != nil {
		return nil, err
	}
	var kc kubeConf
	if err := json.Unmarshal(b, &kc); err != nil {
		return nil, err
	}
	if kc.Server == "" || kc.Token == "" {
		return nil, fmt.Errorf("kube.json неполный")
	}
	return &kc, nil
}

// kubeClient — http-клиент к kube-api с пиннингом кластерного CA (без token в TLS).
// Транспорт для kube-API — ОДИН на процесс, как у docker. collectKube зовётся каждый
// цикл (каждые 15с), а kubeClient раньше создавал новый http.Transport с TLS на КАЖДЫЙ
// вызов — та же утечка keep-alive соединений, что была с docker, только к kube-apiserver
// по TCP+TLS. Кэшируем транспорт; пересобираем лишь при смене CA (на ноде он стабилен
// весь аптайм). Старый при смене закрываем, чтобы его соединения не повисли.
var (
	kubeTrMu sync.Mutex
	kubeTr   *http.Transport
	kubeTrCA string
)

func kubeTransport(caB64 string) *http.Transport {
	kubeTrMu.Lock()
	defer kubeTrMu.Unlock()
	if kubeTr != nil && kubeTrCA == caB64 {
		return kubeTr
	}
	pool := x509.NewCertPool()
	if pem, err := base64.StdEncoding.DecodeString(caB64); err == nil {
		pool.AppendCertsFromPEM(pem)
	}
	if kubeTr != nil {
		kubeTr.CloseIdleConnections() // CA сменился — не держим соединения старого
	}
	kubeTr = &http.Transport{
		TLSClientConfig:     &tls.Config{RootCAs: pool},
		MaxIdleConns:        4,
		MaxIdleConnsPerHost: 4,
		IdleConnTimeout:     60 * time.Second,
	}
	kubeTrCA = caB64
	return kubeTr
}

func kubeClient(kc *kubeConf) *http.Client {
	return &http.Client{Timeout: 8 * time.Second, Transport: kubeTransport(kc.CA), CheckRedirect: authenticatedRedirect}
}

func kubeGet(cl *http.Client, kc *kubeConf, path string, out any) error {
	req, err := http.NewRequest("GET", strings.TrimRight(kc.Server, "/")+path, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+kc.Token)
	resp, err := cl.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return kubeCode(resp.StatusCode)
	}
	return json.NewDecoder(io.LimitReader(resp.Body, 40_000_000)).Decode(out)
}

type kubeCode int

func (c kubeCode) Error() string { return fmt.Sprintf("kube api %d", int(c)) }

// kubeSilent - kube-api не ответил по делу (обрыв, срок, 5xx, 429), и спросить стоит еще раз. 403 и 404 - ответ
func kubeSilent(err error) bool {
	var c kubeCode
	return err != nil && (!errors.As(err, &c) || c >= 500 || c == http.StatusTooManyRequests)
}

// collectKube — read-only снимок кластера. nil = кластера нет (секции не будет).
// Present без Access = кластер есть, но нет kube.json → панель подскажет kube-setup.
func collectKube() *kubeInfo {
	flavor := kubeFlavor()
	if flavor == "" {
		return nil
	}
	ki := &kubeInfo{Present: true, Flavor: flavor}
	kc, err := kubeReadConf()
	if err != nil {
		return ki
	}
	cl := kubeClient(kc)
	until := time.Now().Add(kubeBudget)
	cl.Transport = untilTransport{cl.Transport, until}
	var ver struct {
		GitVersion string `json:"gitVersion"`
	}
	if err := kubeGet(cl, kc, "/version", &ver); err != nil {
		return ki
	}
	ki.Access = true
	ki.Version = ver.GitVersion

	var nodes struct {
		Items []struct {
			Metadata struct {
				Name   string
				Labels map[string]string
			}
			Status struct {
				Conditions []struct{ Type, Status string }
				NodeInfo   struct {
					KubeletVersion string
				}
				Addresses []struct{ Type, Address string }
				Capacity  map[string]string
			}
		}
	}
	if kubeGet(cl, kc, "/api/v1/nodes", &nodes) == nil {
		for _, n := range nodes.Items {
			kn := kubeNode{Name: n.Metadata.Name, Version: n.Status.NodeInfo.KubeletVersion}
			for _, c := range n.Status.Conditions {
				if c.Type == "Ready" {
					kn.Ready = c.Status == "True"
				}
				switch c.Type {
				case "MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable":
					if c.Status == "True" {
						kn.Pressure = append(kn.Pressure, c.Type)
					}
				}
			}
			var roles []string
			for k := range n.Metadata.Labels {
				if strings.HasPrefix(k, "node-role.kubernetes.io/") {
					if r := strings.TrimPrefix(k, "node-role.kubernetes.io/"); r != "" {
						roles = append(roles, r)
					}
				}
			}
			sort.Strings(roles)
			kn.Roles = strings.Join(roles, ",")
			for _, a := range n.Status.Addresses {
				if a.Type == "InternalIP" {
					kn.IP = a.Address
				}
			}
			kn.Cap = quantityUse(n.Status.Capacity["cpu"], n.Status.Capacity["memory"])
			ki.Nodes = append(ki.Nodes, kn)
		}
	}

	var ns struct{ Items []json.RawMessage }
	if kubeGet(cl, kc, "/api/v1/namespaces", &ns) == nil {
		ki.Namespaces = len(ns.Items)
	}

	ki.Workloads = append(ki.Workloads, kubeReplicaWorkloads(cl, kc, "deployments", "Deployment")...)
	ki.Workloads = append(ki.Workloads, kubeReplicaWorkloads(cl, kc, "statefulsets", "StatefulSet")...)
	ki.Workloads = append(ki.Workloads, kubeDaemonsets(cl, kc)...)
	var later kubeLater // разбор падений - последним: логи пода отдает его нода, и мертвая молчит
	ki.Pods, ki.PodsComplete = kubePods(cl, kc, &later)
	// использование подов и нод по metrics-server, если он есть (нет - тихо без него)
	if podUse, nodeUse := kubeMetrics(cl, kc); podUse != nil || nodeUse != nil {
		for i := range ki.Pods {
			if u, ok := podUse[ki.Pods[i].NS+"/"+ki.Pods[i].Name]; ok {
				ki.Pods[i].Use = u
			}
		}
		for i := range ki.Nodes {
			if u, ok := nodeUse[ki.Nodes[i].Name]; ok {
				ki.Nodes[i].Use = u
			}
		}
	}
	jobs, jobsOK := kubeJobList(cl, kc)
	ki.JobsComplete = jobsOK
	ki.CronJobs, ki.CronJobsComplete = kubeCronJobs(cl, kc, jobs, time.Now(), &later)
	ki.FailedJobs = kubeFailedJobs(jobs, time.Now())
	ki.NodePorts, ki.NodePortsComplete = kubeNodePorts(cl, kc)
	ki.Volumes, ki.VolumesComplete = kubeVolumes(cl, kc)
	// домены маршрутов кластера: стандартный Ingress + Gateway API HTTPRoute
	ingHosts, ingRoutes, ingErr := kubeIngressHosts(cl, kc)
	gwHosts, gwRoutes, gwErr := kubeGatewayHosts(cl, kc)
	// 403 на HTTPRoute (права старого kube-setup) - ответ, как и 404: этих маршрутов агент не видел никогда
	ki.RoutesComplete = ingErr == nil && !kubeSilent(gwErr)
	// половина маршрутов - не маршруты: по ней панель назвала бы не те сайты
	if ki.routesRead = !kubeSilent(ingErr) && !kubeSilent(gwErr); ki.routesRead {
		ki.ingressHosts = mergeSites(ingHosts, gwHosts)
		// какие из них ведут на какой сервис: панель называет сайт в алерте 5xx пода
		ki.RouteHosts = routeHostsFinal(ingRoutes, gwRoutes)
	}
	// куда эти домены ведут — для проверки сайтов в обход шлюза (probeSiteCluster)
	kubeRefreshRoutes(cl, kc)
	later.run(kc, until)
	return ki
}

// kubeLater - разбор падений (события пода, хвост лога), отложенный до конца сбора кластера: разделы
// отчета важнее, а лог kube-api берет у ноды пода, и если она умерла, запрос висит до таймаута.
type kubeLater struct {
	jobs []func(cl *http.Client)
	seen map[string]kubeLastMem // разобранные раньше завершения, которые встретил этот сбор
}

const (
	kubeLogBudget = 9 * time.Second // на весь разбор за отчет
	kubeLogWait   = 4 * time.Second // на один запрос: две мертвые ноды за отчет, третья - в следующем
	// столько не повторяем вопрос, который завис: и к ноде, и об этом завершении
	kubeLogRetry = 7 * time.Minute
	// отказ быстрее этого - не зависание (kube-api перезапускается, 429): спросим в следующем отчете
	kubeLogSlow = time.Second
)

func (l *kubeLater) run(kc *kubeConf, until time.Time) {
	if end := time.Now().Add(kubeLogBudget); end.Before(until) {
		until = end
	}
	cl := kubeClient(kc)
	cl.Timeout, cl.Transport = kubeLogWait, untilTransport{cl.Transport, until}
	for _, f := range l.jobs {
		if !time.Now().Before(until) {
			return // не разобранное не запоминается и дождется следующего отчета
		}
		f(cl)
	}
}

// Ноды, чей kubelet не отдал лог, и до какого времени их не спрашивать
var kubeNodeMute = struct {
	sync.Mutex
	until map[string]time.Time
}{until: map[string]time.Time{}}

func kubeNodeMuted(node string) bool {
	kubeNodeMute.Lock()
	defer kubeNodeMute.Unlock()
	t, ok := kubeNodeMute.until[node]
	if ok && !time.Now().Before(t) {
		delete(kubeNodeMute.until, node)
		return false
	}
	return ok
}

// errNodeMuted - нода уже не отдала лог, и до конца kubeLogRetry ее не спрашиваем
var errNodeMuted = errors.New("нода не отдает логи")

// kubeHung - разбор, начатый в st, не получил ответа по делу и завис, а не отказал сразу
func kubeHung(err error, st time.Time) bool {
	return errors.Is(err, errNodeMuted) || kubeSilent(err) && time.Since(st) >= kubeLogSlow
}

// kubeLogTail - хвост лога пода с его ноды. Нода из kubeNodeMute - без запроса; зависла - попадает туда
func kubeLogTail(cl *http.Client, kc *kubeConf, node, path string) (string, error) {
	if node != "" && kubeNodeMuted(node) {
		return "", errNodeMuted
	}
	st := time.Now()
	b, err := kubeText(cl, kc, path)
	// виновата нода, если kube-api сам сказал, что до нее не достучался, или прошел весь срок запроса.
	// Оборванный раньше - это кончился общий срок разбора
	took, code := time.Since(st), kubeCode(0)
	if node != "" && kubeSilent(err) && (took >= kubeLogWait*9/10 || took >= kubeLogSlow && errors.As(err, &code)) {
		kubeNodeMute.Lock()
		kubeNodeMute.until[node] = time.Now().Add(kubeLogRetry)
		kubeNodeMute.Unlock()
	}
	return b, err
}

func kubeText(cl *http.Client, kc *kubeConf, path string) (string, error) {
	req, err := http.NewRequest("GET", strings.TrimRight(kc.Server, "/")+path, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Authorization", "Bearer "+kc.Token)
	resp, err := cl.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", kubeCode(resp.StatusCode)
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
	return string(b), err
}

// route_hosts: на ключ "ns/сервис" первые хосты по алфавиту и их общее число - панели хватает
// двух доменов и честного "+N". Кап на ключи режет namespace целиком: срезанный посередине
// namespace панель приняла бы за полный и назвала бы не те сайты.
const (
	routeHostsMaxKeys  = 300
	routeHostsPerKey   = 3
	routeHostsMaxHostL = 253 // длиннее имя хоста по DNS не бывает
)

// kubeRouteHosts — хосты маршрутов к одному сервису: первые routeHostsPerKey и сколько всего.
type kubeRouteHosts struct {
	H []string `json:"h"`
	N int      `json:"n"`
}

// routeSet — хосты маршрутов по backend-сервису: "ns/сервис" → множество хостов.
type routeSet map[string]map[string]bool

// add — хост маршрута к сервису ns/svc (без пустых, дублей и длиннее DNS-имени). Маршрут без
// хоста (HTTPRoute без hostnames, catch-all Ingress) тоже отмечает сервис - ключом без хостов:
// иначе единственным сервисом namespace панель сочла бы соседний и назвала бы его сайты.
func (m routeSet) add(ns, svc, host string) {
	if ns == "" || svc == "" {
		return
	}
	k := ns + "/" + svc
	if m[k] == nil {
		m[k] = map[string]bool{}
	}
	host = strings.ToLower(strings.TrimSpace(host))
	if host != "" && len(host) <= routeHostsMaxHostL {
		m[k][host] = true
	}
}

// routeHostsFinal — route_hosts для отчета из маршрутов Ingress и Gateway API: детерминированно,
// namespace по алфавиту целиком, пока влезают в кап ключей. Пусто → nil (omitempty).
func routeHostsFinal(parts ...routeSet) map[string]kubeRouteHosts {
	all := routeSet{}
	for _, p := range parts {
		for k, hs := range p {
			ns, svc, _ := strings.Cut(k, "/")
			all.add(ns, svc, "") // сервис без хостов тоже ключ
			for h := range hs {
				all.add(ns, svc, h)
			}
		}
	}
	if len(all) == 0 {
		return nil
	}
	byNS := map[string][]string{}
	for k := range all {
		ns, _, _ := strings.Cut(k, "/")
		byNS[ns] = append(byNS[ns], k)
	}
	nss := make([]string, 0, len(byNS))
	for ns := range byNS {
		nss = append(nss, ns)
	}
	sort.Strings(nss)
	out := map[string]kubeRouteHosts{}
	for _, ns := range nss {
		keys := byNS[ns]
		if len(out)+len(keys) > routeHostsMaxKeys {
			continue // не влез - без него целиком, следующий (меньший) может влезть
		}
		for _, k := range keys {
			hs := make([]string, 0, len(all[k]))
			for h := range all[k] {
				hs = append(hs, h)
			}
			sort.Strings(hs)
			n := len(hs)
			if n > routeHostsPerKey {
				hs = hs[:routeHostsPerKey]
			}
			out[k] = kubeRouteHosts{H: hs, N: n}
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// kubeHTTPRouteList — HTTPRoute (Gateway API): хосты и backend-сервисы, больше ничего.
type kubeHTTPRouteList struct {
	Items []struct {
		Metadata struct {
			Namespace string `json:"namespace"`
		} `json:"metadata"`
		Spec struct {
			Hostnames []string `json:"hostnames"`
			Rules     []struct {
				BackendRefs []struct {
					Group     string `json:"group"`
					Kind      string `json:"kind"`
					Name      string `json:"name"`
					Namespace string `json:"namespace"`
				} `json:"backendRefs"`
			} `json:"rules"`
		} `json:"spec"`
	} `json:"items"`
}

// parseHTTPRouteHosts — домены маршрутов и какие из них ведут на какой сервис ("ns/сервис").
// backendRef без namespace - сервис в namespace маршрута; не Service (другой kind/group) - мимо.
func parseHTTPRouteHosts(d *kubeHTTPRouteList) ([]string, routeSet) {
	var hosts []string
	m := routeSet{}
	for _, it := range d.Items {
		for _, h := range it.Spec.Hostnames {
			if h != "" {
				hosts = append(hosts, h)
			}
		}
		for _, r := range it.Spec.Rules {
			for _, b := range r.BackendRefs {
				if (b.Kind != "" && b.Kind != "Service") || (b.Group != "" && b.Group != "core") {
					continue
				}
				ns := it.Metadata.Namespace
				if b.Namespace != "" {
					ns = b.Namespace
				}
				m.add(ns, b.Name, "") // без hostnames маршрут ловит все хосты шлюза
				for _, h := range it.Spec.Hostnames {
					m.add(ns, b.Name, h)
				}
			}
		}
	}
	return hosts, m
}

// kubeGatewayHosts — домены из Gateway API (HTTPRoute.spec.hostnames): Envoy Gateway/Traefik/
// прочие, где маршруты не в Ingress. Пробуем v1, затем v1beta1. Нет CRD/прав → 404 → пусто.
// Только хосты маршрутов и имена backend-сервисов, без секретов. Требует
// gateway.networking.k8s.io/httproutes (0.14). Второе значение - хосты по сервисам (route_hosts).
// Ошибка 404 - Gateway API в кластере нет.
func kubeGatewayHosts(cl *http.Client, kc *kubeConf) ([]string, routeSet, error) {
	parse := func(path string) ([]string, routeSet, error) {
		var d kubeHTTPRouteList
		if err := kubeGet(cl, kc, path, &d); err != nil {
			return nil, nil, err
		}
		h, r := parseHTTPRouteHosts(&d)
		return h, r, nil
	}
	if h, r, err := parse("/apis/gateway.networking.k8s.io/v1/httproutes"); len(h) > 0 || kubeSilent(err) {
		return h, r, err
	}
	return parse("/apis/gateway.networking.k8s.io/v1beta1/httproutes")
}

// kubeIngressList — Ingress: хосты правил и backend-сервисы, больше ничего.
type kubeIngressList struct {
	Items []struct {
		Metadata struct {
			Namespace string `json:"namespace"`
		} `json:"metadata"`
		Spec struct {
			DefaultBackend *kubeIngressBackend `json:"defaultBackend"`
			Rules          []struct {
				Host string `json:"host"`
				HTTP *struct {
					Paths []struct {
						Backend kubeIngressBackend `json:"backend"`
					} `json:"paths"`
				} `json:"http"`
			} `json:"rules"`
		} `json:"spec"`
	} `json:"items"`
}

type kubeIngressBackend struct {
	Service *struct {
		Name string `json:"name"`
	} `json:"service"`
}

// parseIngressHosts — домены Ingress (по алфавиту, без дублей) и хосты по сервисам ("ns/сервис").
// Сервис backend'а Ingress всегда в namespace самого Ingress. defaultBackend получает все хосты
// правил этого Ingress: туда уходит любой путь, не совпавший с paths. backend.resource
// (не сервис) пропускаем.
func parseIngressHosts(d *kubeIngressList) ([]string, routeSet) {
	seen := map[string]bool{}
	var out []string
	m := routeSet{}
	for _, it := range d.Items {
		ns := it.Metadata.Namespace
		def := it.Spec.DefaultBackend
		if def != nil && def.Service != nil {
			m.add(ns, def.Service.Name, "") // Ingress без правил - catch-all
		}
		for _, r := range it.Spec.Rules {
			if r.Host != "" && !seen[r.Host] {
				seen[r.Host] = true
				out = append(out, r.Host)
			}
			if def != nil && def.Service != nil {
				m.add(ns, def.Service.Name, r.Host)
			}
			if r.HTTP == nil {
				continue
			}
			for _, p := range r.HTTP.Paths {
				if p.Backend.Service != nil {
					m.add(ns, p.Backend.Service.Name, r.Host)
				}
			}
		}
	}
	sort.Strings(out)
	return out, m
}

// kubeIngressHosts — домены из Ingress-ресурсов кластера (spec.rules[].host). Панель
// вешает их на ingress-контроллер (web_services), чтобы видеть, какие сайты он обслуживает.
// Требует networking.k8s.io/ingresses:list (kube-setup v0.13); на старом RBAC вернёт 403 —
// просто отдаём пусто, не ломаемся. Только ХОСТЫ маршрутов и имена сервисов, без
// секретов/TLS-содержимого. Второе значение - хосты по сервисам (route_hosts).
func kubeIngressHosts(cl *http.Client, kc *kubeConf) ([]string, routeSet, error) {
	var d kubeIngressList
	if err := kubeGet(cl, kc, "/apis/networking.k8s.io/v1/ingresses", &d); err != nil {
		return nil, nil, err
	}
	h, r := parseIngressHosts(&d)
	return h, r, nil
}

// kubeCronJobs — расписания заданий кластера (обычно единицы). Панель по ним понимает,
// что дамп СУБД уже настроен, и следит за прогонами. Требует batch/cronjobs:get,list (kube-setup v2);
// на старом RBAC запрос вернёт 403 и мы просто отдадим пусто — не ломаемся.
// Второе значение - список прочитан целиком: без него пустой кластер не отличить от 403.
func kubeCronJobs(cl *http.Client, kc *kubeConf, jobs []kubeJobItem, now time.Time, later *kubeLater) ([]kubeCronJob, bool) {
	var d struct {
		Metadata struct {
			Continue string `json:"continue"`
		} `json:"metadata"`
		Items []struct {
			Metadata struct{ Name, Namespace string }
			Spec     struct {
				Schedule                string
				Suspend                 *bool
				ConcurrencyPolicy       string
				StartingDeadlineSeconds *int64
				FailedJobsHistoryLimit  *int
				JobTemplate             struct {
					Spec struct {
						TTLSecondsAfterFinished *int64
						Template                struct {
							Spec struct {
								Containers []struct{ Image string }
							}
						}
					}
				}
			}
			Status struct {
				Active             []struct{ Name string } `json:"active"`
				LastScheduleTime   string                  `json:"lastScheduleTime"`
				LastSuccessfulTime string                  `json:"lastSuccessfulTime"`
			}
		}
	}
	if kubeGet(cl, kc, "/apis/batch/v1/cronjobs", &d) != nil {
		return nil, false
	}
	evs, done := kubeCronEvents(cl, kc, now)
	byCron := map[string][]kubeJobItem{}
	for _, j := range jobs {
		if o := j.Metadata.OwnerReferences; len(o) > 0 && o[0].Kind == "CronJob" {
			k := j.Metadata.Namespace + "/" + o[0].Name
			byCron[k] = append(byCron[k], j)
		}
	}
	keep := map[string]bool{}
	lookups := 0
	out := make([]kubeCronJob, 0, len(d.Items))
	for _, c := range d.Items {
		cj := kubeCronJob{NS: c.Metadata.Namespace, Name: c.Metadata.Name, Schedule: c.Spec.Schedule}
		key := cj.NS + "/" + cj.Name
		keep[key] = true
		if c.Spec.Suspend != nil {
			cj.Suspend = *c.Spec.Suspend
		}
		if cs := c.Spec.JobTemplate.Spec.Template.Spec.Containers; len(cs) > 0 {
			cj.Image = cs[0].Image
		}
		cj.LastSchedule = unixRFC(c.Status.LastScheduleTime)
		cj.LastSuccess = unixRFC(c.Status.LastSuccessfulTime)
		cj.Active = len(c.Status.Active)
		if cj.Active > 0 {
			cj.ActiveJob = c.Status.Active[0].Name
		}
		if p := c.Spec.ConcurrencyPolicy; p != "" && p != "Allow" {
			cj.Policy = p
		}
		if c.Spec.StartingDeadlineSeconds != nil {
			cj.Deadline = *c.Spec.StartingDeadlineSeconds
		}
		cj.FailKeep = c.Spec.FailedJobsHistoryLimit
		cj.TTL = c.Spec.JobTemplate.Spec.TTLSecondsAfterFinished
		if e, ok := evs[key]; ok {
			cj.Ev = &e
		}
		cj.Last = kubeCronLast(kc, cj, byCron[key], done[key], &lookups, later)
		out = append(out, cj)
	}
	kubeCronForget(keep)
	return out, d.Items != nil && d.Metadata.Continue == ""
}

func unixRFC(s string) int64 {
	if s == "" {
		return 0
	}
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return 0
	}
	return t.Unix()
}

// kubeJobItem - Job из /apis/batch/v1/jobs: и для прогонов CronJob, и для упавших разовых Job
type kubeJobItem struct {
	Metadata struct {
		Name, Namespace   string
		CreationTimestamp string
		OwnerReferences   []struct{ Kind, Name string }
	}
	Status struct {
		StartTime      string
		CompletionTime string
		Active         int
		Succeeded      int
		Conditions     []struct{ Type, Status, Reason, Message, LastTransitionTime string }
	}
}

// kubeJobList - все Job кластера одним запросом (batch/jobs, kube-setup 0.2+); нет прав - nil.
// Второе значение - список прочитан целиком (пустой failed_jobs тогда значит "упавших нет")
func kubeJobList(cl *http.Client, kc *kubeConf) ([]kubeJobItem, bool) {
	var d struct {
		Metadata struct {
			Continue string `json:"continue"`
		} `json:"metadata"`
		Items []kubeJobItem
	}
	if kubeGet(cl, kc, "/apis/batch/v1/jobs", &d) != nil {
		return nil, false
	}
	return d.Items, d.Items != nil && d.Metadata.Continue == ""
}

// cronRunOf - чем кончился Job: ok, failed (с причиной условия Failed) или еще идет
func cronRunOf(j kubeJobItem) kubeCronRun {
	r := kubeCronRun{Job: j.Metadata.Name, St: "running", T: unixRFC(j.Status.StartTime)}
	if r.T == 0 {
		r.T = unixRFC(j.Metadata.CreationTimestamp)
	}
	for _, c := range j.Status.Conditions {
		if c.Status != "True" {
			continue
		}
		switch c.Type {
		case "Complete":
			r.St, r.Done = "ok", unixRFC(j.Status.CompletionTime)
			if r.Done == 0 {
				r.Done = unixRFC(c.LastTransitionTime)
			}
		case "Failed":
			r.St, r.Reason, r.Msg, r.Done = "failed", c.Reason, truncRunes(cleanLogLine(c.Message), 160), unixRFC(c.LastTransitionTime)
		}
	}
	return r
}

// cronLastJob - Job последнего прогона: тот, что создан последним запуском по расписанию
// (<cronjob>-<минуты unix>), или ручной запуск после него. Нет ни того, ни другого - Job
// последнего запуска удален по истории: ok = false, want - как он назывался
func cronLastJob(name string, lastSchedule int64, jobs []kubeJobItem) (j *kubeJobItem, want string, ok bool) {
	if lastSchedule > 0 {
		want = fmt.Sprintf("%s-%d", name, lastSchedule/60)
	}
	for i := range jobs {
		if j == nil || jobs[i].Metadata.CreationTimestamp > j.Metadata.CreationTimestamp ||
			(jobs[i].Metadata.CreationTimestamp == j.Metadata.CreationTimestamp && jobs[i].Metadata.Name > j.Metadata.Name) {
			j = &jobs[i]
		}
	}
	if want == "" {
		return j, "", j != nil
	}
	for i := range jobs {
		if jobs[i].Metadata.Name == want {
			if unixRFC(j.Metadata.CreationTimestamp) > unixRFC(jobs[i].Metadata.CreationTimestamp) {
				return j, want, true // после него запускали руками
			}
			return &jobs[i], want, true
		}
	}
	if j != nil && unixRFC(j.Metadata.CreationTimestamp) > lastSchedule {
		return j, want, true
	}
	return nil, want, false
}

// Упавшие прогоны CronJob, уже разобранные (под, код выхода, строка лога), и значимые события:
// ключ ns/cronjob. Упавший нужен и после того, как Job удален по истории, - тогда в отчет идет
// то, что помним
var (
	kubeCronMu   sync.Mutex
	kubeCronFail = map[string]kubeCronRun{}
	kubeCronEvs  = map[string]kubeCronEv{}
)

// kubeCronForget - CronJob удалили: забываем его прогоны и события
func kubeCronForget(keep map[string]bool) {
	kubeCronMu.Lock()
	defer kubeCronMu.Unlock()
	for k := range kubeCronFail {
		if !keep[k] {
			delete(kubeCronFail, k)
		}
	}
	for k := range kubeCronEvs {
		if !keep[k] {
			delete(kubeCronEvs, k)
		}
	}
}

// kubeCronLookups - сколько упавших прогонов агент разбирает за отчет (поды Job + лог, два
// запроса): разом упавший десяток CronJob добирается в следующих отчетах
const kubeCronLookups = 4

// kubeCronLast - последний прогон CronJob: чем кончился, у упавшего - под, код и строка лога (их
// дописывает later)
func kubeCronLast(kc *kubeConf, cj kubeCronJob, jobs []kubeJobItem, done kubeCronDone, lookups *int, later *kubeLater) *kubeCronRun {
	key := cj.NS + "/" + cj.Name
	kubeCronMu.Lock()
	mem, known := kubeCronFail[key]
	kubeCronMu.Unlock()
	last, want, ok := cronLastJob(cj.Name, cj.LastSchedule, jobs)
	if !ok {
		if want == "" {
			return nil
		}
		if known && mem.Job == want {
			mem.Gone = true
			return &mem
		}
		r := &kubeCronRun{Job: want, T: cj.LastSchedule, Gone: true}
		if done.Job == want {
			r.St = map[string]string{"Complete": "ok", "Failed": "failed"}[done.Cond]
			r.Done = done.T
		}
		return r
	}
	r := cronRunOf(*last)
	if r.St != "failed" {
		return &r
	}
	if known && mem.Job == r.Job {
		if mem.retry.IsZero() || time.Now().Before(mem.retry) {
			return &mem
		}
		r = mem // что узнали раньше, не теряем: лог спросим еще раз
	}
	if *lookups >= kubeCronLookups {
		return &r
	}
	*lookups++
	later.jobs = append(later.jobs, func(cl *http.Client) {
		st := time.Now()
		err := kubeCronPod(cl, kc, cj.NS, &r)
		if r.retry = (time.Time{}); kubeSilent(err) {
			if !kubeHung(err, st) {
				return // отказал сразу - спросим в следующем отчете
			}
			r.retry = time.Now().Add(kubeLogRetry)
		}
		kubeCronMu.Lock()
		kubeCronFail[key] = r
		kubeCronMu.Unlock()
	})
	return &r
}

// kubeCronPod - под упавшего Job: его причина (OOMKilled, ImagePullBackOff, Evicted), код выхода
// и строка из конца лога. Секреты из строки вырезаются: она уходит в отчет и в алерт
func kubeCronPod(cl *http.Client, kc *kubeConf, ns string, r *kubeCronRun) error {
	var d struct{ Items []kubeJobPod }
	path := fmt.Sprintf("/api/v1/namespaces/%s/pods?labelSelector=%s", url.PathEscape(ns), url.QueryEscape("job-name="+r.Job))
	if err := kubeGet(cl, kc, path, &d); err != nil {
		return err
	}
	cname, node := cronPodCause(d.Items, r)
	if cname == "" {
		return nil // контейнер не запускался (образ не скачался): лога нет
	}
	out, err := kubeLogTail(cl, kc, node, fmt.Sprintf("/api/v1/namespaces/%s/pods/%s/log?tailLines=40&container=%s",
		url.PathEscape(ns), url.PathEscape(r.Pod), url.QueryEscape(cname)))
	if err != nil {
		return err
	}
	r.Log = prevLogLine(out)
	return nil
}

type kubeJobPod struct {
	Metadata struct{ Name, CreationTimestamp string }
	Spec     struct{ NodeName string }
	Status   struct {
		Reason            string
		ContainerStatuses []struct {
			Name  string
			State struct {
				Waiting    *struct{ Reason string } `json:"waiting"`
				Terminated *kubeTerm                `json:"terminated"`
			} `json:"state"`
			LastState struct {
				Terminated *kubeTerm `json:"terminated"`
			} `json:"lastState"`
		}
	}
}

// cronPodCause - причина по последнему поду Job (при backoffLimit их несколько, важна последняя
// попытка): Evicted, ImagePullBackOff, OOMKilled, код выхода. Возвращает контейнер, чей лог читать, и ноду пода
func cronPodCause(pods []kubeJobPod, r *kubeCronRun) (string, string) {
	if len(pods) == 0 {
		return "", ""
	}
	best := 0
	for i, p := range pods {
		if p.Metadata.CreationTimestamp > pods[best].Metadata.CreationTimestamp {
			best = i
		}
	}
	p := pods[best]
	r.Pod, r.PR = p.Metadata.Name, p.Status.Reason // Evicted, DeadlineExceeded
	cname := ""
	for _, cs := range p.Status.ContainerStatuses {
		if w := cs.State.Waiting; w != nil && w.Reason != "" && r.PR == "" {
			r.PR = w.Reason // ImagePullBackOff, CreateContainerConfigError
		}
		t := cs.State.Terminated
		if t == nil {
			t = cs.LastState.Terminated
		}
		if t != nil && (r.X == nil || (*r.X == 0 && t.ExitCode != 0)) {
			x := t.ExitCode
			r.X, cname = &x, cs.Name
			if t.Reason != "" && p.Status.Reason == "" {
				r.PR = t.Reason // OOMKilled, Error
			}
		}
	}
	return cname, p.Spec.NodeName
}

// kubeCronDone - из события SawCompletedJob: каким кончился Job, даже если его уже удалили
type kubeCronDone struct {
	Job, Cond string
	T         int64
}

// cronQuiet - обычные события CronJob, ничего не объясняющие: создал, удалил старый, увидел конец
var cronQuiet = map[string]bool{"SuccessfulCreate": true, "SuccessfulDelete": true, "SawCompletedJob": true}

var sawCompletedRe = regexp.MustCompile(`^Saw completed job: ([^\s,]+),? (?:status|condition): (\w+)`)

type kubeCronEvent struct {
	Type, Reason, Message    string
	LastTimestamp, EventTime string
	InvolvedObject           struct{ Kind, Namespace, Name string }
	Metadata                 struct{ CreationTimestamp string }
}

func (e kubeCronEvent) at() int64 {
	if t := unixRFC(e.LastTimestamp); t > 0 {
		return t
	}
	if t, err := time.Parse(time.RFC3339Nano, e.EventTime); err == nil {
		return t.Unix()
	}
	return unixRFC(e.Metadata.CreationTimestamp)
}

// cronEventsOf - разбор событий CronJob (отдельно, чтобы проверить тестом): последнее значимое
// событие и последний увиденный конец Job по каждому ns/cronjob
func cronEventsOf(items []kubeCronEvent) (map[string]kubeCronEv, map[string]kubeCronDone) {
	evs, done := map[string]kubeCronEv{}, map[string]kubeCronDone{}
	for _, e := range items {
		if e.InvolvedObject.Kind != "CronJob" {
			continue
		}
		key, t := e.InvolvedObject.Namespace+"/"+e.InvolvedObject.Name, e.at()
		if e.Reason == "SawCompletedJob" {
			if m := sawCompletedRe.FindStringSubmatch(e.Message); m != nil && t >= done[key].T {
				done[key] = kubeCronDone{Job: m[1], Cond: m[2], T: t}
			}
			continue
		}
		if cronQuiet[e.Reason] {
			continue
		}
		if old, ok := evs[key]; !ok || t >= old.T {
			evs[key] = kubeCronEv{R: e.Reason, M: cleanLogLine(e.Message), T: t, W: e.Type == "Warning"}
		}
	}
	return evs, done
}

// kubeCronEvents - события CronJob кластера одним запросом. Значимые агент помнит дольше часа,
// что их хранит кластер: у ежедневного CronJob иначе к утру причины уже не было бы
func kubeCronEvents(cl *http.Client, kc *kubeConf, now time.Time) (map[string]kubeCronEv, map[string]kubeCronDone) {
	var d struct{ Items []kubeCronEvent }
	if kubeGet(cl, kc, "/api/v1/events?limit=1000&fieldSelector="+url.QueryEscape("involvedObject.kind=CronJob"), &d) != nil {
		d.Items = nil
	}
	evs, done := cronEventsOf(d.Items)
	kubeCronMu.Lock()
	defer kubeCronMu.Unlock()
	for k, e := range evs {
		if old, ok := kubeCronEvs[k]; !ok || e.T >= old.T {
			kubeCronEvs[k] = e
		}
	}
	out := map[string]kubeCronEv{}
	for k, e := range kubeCronEvs {
		if now.Unix()-e.T > 30*86400 {
			delete(kubeCronEvs, k)
			continue
		}
		out[k] = e
	}
	return out, done
}

// Секреты в строке лога: key=value / key: value с ключом-паролем, Bearer, логин:пароль в адресе,
// длинные токены. Строка уходит в отчет и в алерт в чате - пароля там быть не должно
var (
	secretKV    = regexp.MustCompile(`(?i)((?:pass(?:word|wd|phrase)?|pwd|secret(?:[_-]?key)?|token|api[_-]?key|access[_-]?key|private[_-]?key|auth(?:orization)?|credentials?|dsn)\\?["']?\s*(?:=>|[:=])\s*\\?["']?(?:(?:bearer|basic)\s+)?)(?:[^\s"',;&\\]|\\[^\s"'])+`)
	secretBear  = regexp.MustCompile(`(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}`)
	secretURL   = regexp.MustCompile(`(://[^/\s:@"]*):[^/\s"]+@`) // и без логина, и с @ в пароле; не за кавычку строки JSON
	secretToken = regexp.MustCompile(`[A-Za-z0-9+/_=-]{32,}`)
	// у cookie всегда имя=значение: "invalid cookie: name is empty" - текст ошибки
	secretCookie = regexp.MustCompile(`(?i)((?:^|[^a-z0-9_-])(?:set-)?cookie[ \t]*:[ \t]*)[^\s"'=;]+=[^"'\n]*`)
	// в заголовке команды (curl -H "Cookie: X") секрет и без "="
	secretCookieH = regexp.MustCompile(`(?i)([ \t](?:-H|--header)(?:[ \t]+|=)?\\?["']?(?:set-)?cookie[ \t]*:[ \t]*)[^\s"'][^"'\n]*`)
	// -b cookie у curl; без "=" это имя файла
	secretCurlB = regexp.MustCompile(`([ \t](?:-b|--cookie)(?:[ \t]+|=))(?:"[^"\n]*=[^"\n]*"?|'[^'\n]*=[^'\n]*'?|[^\s"'=-][^\s"'=]*=[^\s"']*)`)
	// -u логин:пароль у curl и wget, в пределах одной команды; ; | & в кавычках ее не кончают
	secretCurl  = regexp.MustCompile(`(?i)(?:^|[\s/"'=(;|&])(?:curl|wget)[ \t](?:"[^"\\\n]*"|"[^"\\\n]*(?:\\[^\n][^"\\\n]*)+(?:"|\\?(?m:$))|'[^'\n]*'|[^;|&\n"'])*(?:["'][^;|&\n]*)?`)
	secretCurlU = regexp.MustCompile(`([ \t](?:-u|-U|--user|--proxy-user)(?:[ \t]+|=)?["']?[^\s:"']*:)[^\s"']+`)
	// root:пароль@tcp(db:3306)/shop - адрес базы у драйвера MySQL для Go, схемы :// у него нет
	secretDSN = regexp.MustCompile(`(?i)@(?:tcp|udp|unix)[46]?\(`)

	// адрес с отрезанным концом: "@" после пароля нет. Порт (:5432) - не пароль, если за ним не многоточие
	secretURLCut = regexp.MustCompile(`([a-zA-Z][a-zA-Z0-9+.-]*)?(://[^/\s:@"'\[]*:)([^\s"'@]+)`)
	portLike     = regexp.MustCompile(`^(?:[$%{<*]|port(?:$|[/\s])|\d{1,5}(?:$|[^\w.…]|\.(?:$|[^.])))`)
	// docker://nginx:latest - образ и тег, file://C:/x - путь: пароля там нет
	urlNoPass = regexp.MustCompile(`(?i)^(?:docker.*|oci|containerd|cri-o|podman|image|file)$`)
	// у адреса сайта двоеточие и до пяти цифр - порт, и когда строку обрезали (http://x:8080...)
	urlSite  = regexp.MustCompile(`(?i)^(?:https?|wss?|tcp[46]?|udp[46]?|grpc)$`)
	portHead = regexp.MustCompile(`^\d{1,5}(?:$|[^\w])`)
)

// scrubDSN - пароль от первого ":" слова до "@tcp(": в нем самом бывают и @, и :, и /
func scrubDSN(s string) string {
	var out strings.Builder
	pos := 0
	for _, m := range secretDSN.FindAllStringIndex(s, -1) {
		b := s[pos:m[0]]
		w := strings.LastIndexAny(b, " \t\r\n\"'") + 1
		if c := strings.IndexByte(b[w:], ':'); c >= 0 && w+c < len(b)-1 && !strings.HasSuffix(b, ":***") {
			b = b[:w+c+1] + "***"
		}
		out.WriteString(b + s[m[0]:m[1]])
		pos = m[1]
	}
	return out.String() + s[pos:]
}

func scrubSecrets(s string) string {
	s = scrubLog(s)
	return secretToken.ReplaceAllStringFunc(s, func(m string) string {
		// путь или имя через дефисы - не токен: в токене вперемешку буквы и цифры
		if strings.Count(m, "/") > 2 || !strings.ContainsAny(m, "0123456789") ||
			!strings.ContainsAny(strings.ToLower(m), "abcdefghijklmnopqrstuvwxyz") {
			return m
		}
		return "***"
	})
}

// Пароли в аргументах команд: ключ, за которым идет значение отдельным словом
// (--password X, sshpass -p X, redis-cli -a X), и mysql-овское -pXXXX слитно
var (
	cmdSecretFlags = map[string]bool{
		"--password": true, "--passwd": true, "--pass": true, "--pwd": true, "--requirepass": true,
		"--masterauth": true, "--secret": true, "--token": true, "--api-key": true, "--apikey": true,
		"--auth": true, "--access-key": true, "--secret-key": true, "--private-key": true,
	}
	// -p слитно с паролем: у этих программ -p<что-то> - всегда пароль
	cmdMysqlLike = map[string]bool{
		"mysql": true, "mysqldump": true, "mysqladmin": true, "mysqlimport": true, "mysqlcheck": true,
		"mysqlpump": true, "mysqlshow": true, "mariadb": true, "mariadb-dump": true, "mariadb-admin": true,
		"mariadb-import": true, "mariadb-check": true, "mydumper": true, "myloader": true,
	}
)

// Имя ключа с паролем в аргументах команды: password, db-password, api-key
const logFlagName = `(?:[a-z0-9-]*-)?(?:password|passwd|pass|passphrase|pwd|requirepass|masterauth|secret|token|api-key|apikey|access-key|secret-key)`

// Пароли в аргументах внутри строки журнала (sudo пишет COMMAND=... целиком). У sshpass -p ПАРОЛЬ
// и -pПАРОЛЬ - только среди опций самого sshpass (getopt "+f:d:p:P:heVv"), до команды, которую он
// запускает: у ssh -p2221 - это порт. Значение в кавычках ('a b', "x") маскируется целиком
var (
	logSecretFlag = regexp.MustCompile(`(?i)((?:^|[\s\[("'=\x60])--?` + logFlagName + `\s+)('[^']*'?|"[^"]*"?|[^\s"']+)`)
	// аргументы списком: ['--password', 'X'], ["--password","X"], в том числе внутри строки JSON (\")
	logSecretList1 = regexp.MustCompile(`(?i)('--?` + logFlagName + `\\?'\s*,\s*\\?')([^']+)`)
	logSecretList2 = regexp.MustCompile(`(?i)("--?` + logFlagName + `\\?"\s*,\s*\\?")([^"]+)`)
	// после ключа не значение, а слова ошибки ("flag --token is required"), другой ключ или номер прохода
	// (--pass 1). Список закрытый: что угодно другое считаем паролем
	logNotSecret   = regexp.MustCompile(`(?i)^(?:--[a-z].*|\d{1,2}|(?:is|are|was|were|has|have|had|must|should|may|can|cannot|can't|could|will|would|do|does|did|doesn't|isn't|wasn't|not|or|and|but|to|for|from|with|without|in|on|of|at|by|the|an|as|if|when|because|instead|via|given|provided|specified|required|requires|needs|missing|expected|deprecated|unsupported|option|flag|argument|parameter|value)[.,:;!?)\]]*)$`)
	logFlagOff     = regexp.MustCompile(`(?i)--?(?:no|ask|skip)-[a-z-]*\s+$`) // --no-password: значения у ключа нет
	logSecretShort = regexp.MustCompile(`(\bredis-cli\b[^\n]*?\s-a\s+)[^\s"']+`)
	logMysqlP      = regexp.MustCompile(`(\b(?:mysql\w*|mariadb[\w-]*|mydumper|myloader)\b[^\n]*?\s-p)[^\s"']+`)
	logSshpass     = regexp.MustCompile(`(\bsshpass(?:\s+-[hVve]*[fdP]\s*(?:'[^']*'|"[^"]*"|[^\s"']+)|\s+-[hVve]+)*\s+-[hVve]*p\s*)(?:'[^']*'|"[^"]*"|[^\s"']+)`)
)

// scrubLog - журнал системы без секретов. Правила длинных токенов из scrubSecrets здесь нет:
// в журнале это id контейнеров, юнитов и сессий, а без них журнал теряет смысл
func scrubLog(s string) string {
	list := func(re *regexp.Regexp) {
		s = re.ReplaceAllStringFunc(s, func(m string) string {
			p := re.FindStringSubmatch(m)
			if strings.HasPrefix(p[2], "--") {
				return m // следующий ключ, а не значение
			}
			if strings.HasSuffix(p[2], `\`) {
				return p[1] + `***\`
			}
			return p[1] + "***"
		})
	}
	list(logSecretList1)
	list(logSecretList2)
	s = secretURL.ReplaceAllString(s, "$1:***@")
	s = secretURLCut.ReplaceAllStringFunc(s, func(m string) string {
		p := secretURLCut.FindStringSubmatch(m)
		if portLike.MatchString(p[3]) || urlNoPass.MatchString(p[1]) || urlSite.MatchString(p[1]) && portHead.MatchString(p[3]) {
			return m
		}
		return p[1] + p[2] + "***"
	})
	s = scrubDSN(s)
	s = secretCookie.ReplaceAllString(s, "${1}***")
	s = secretCookieH.ReplaceAllString(s, "${1}***")
	s = secretCurl.ReplaceAllStringFunc(s, func(m string) string {
		return secretCurlB.ReplaceAllString(secretCurlU.ReplaceAllString(m, "${1}***"), "${1}***")
	})
	s = secretBear.ReplaceAllString(s, "$1 ***")
	s = secretKV.ReplaceAllStringFunc(s, func(m string) string {
		p := secretKV.FindStringSubmatch(m)
		if strings.EqualFold(m[len(p[1]):], "loaded") {
			return m // privateKey: loaded from disk
		}
		return p[1] + "***"
	})
	s = logSecretFlag.ReplaceAllStringFunc(s, func(m string) string {
		p := logSecretFlag.FindStringSubmatch(m)
		if logNotSecret.MatchString(p[2]) || logFlagOff.MatchString(p[1]) {
			return m
		}
		// скобка, которая закрывает не значение, а то, в чем стоит ключ: [--password X], (use --password X)
		if n := len(p[2]) - 1; n > 0 && strings.IndexByte("])", p[2][n]) >= 0 && !strings.ContainsAny(p[2], "[(") {
			return p[1] + "***" + p[2][n:]
		}
		return p[1] + "***"
	})
	s = logSecretShort.ReplaceAllString(s, "${1}***")
	s = logSshpass.ReplaceAllString(s, "${1}***")
	return logMysqlP.ReplaceAllString(s, "${1}***")
}

// scrubCmdline - командная строка процесса без паролей: она уходит в панель и в ее базу
func scrubCmdline(cl string) string {
	words := strings.Split(cl, " ")
	prog := ""
	if len(words) > 0 {
		prog = filepath.Base(words[0])
	}
	maskNext := false
	// пароль в кавычках из нескольких слов (bash -c "sshpass -p 'a b' ..."): маскируем до закрывающей
	var quote byte
	// sshpass в любом месте строки (sudo sshpass, timeout 30 sshpass, env A=1 sshpass, bash -c
	// 'sshpass ...'): его опции - до первого слова без '-', дальше его команда (ssh -p2221 - это порт)
	sshOpts, sshArg := false, false
	for i, w := range words {
		if quote != 0 {
			words[i] = "***"
			if strings.IndexByte(w, quote) >= 0 {
				quote = 0
			}
			continue
		}
		if maskNext && w != "" {
			words[i] = "***"
			maskNext = false
			quote = openQuote(w)
			continue
		}
		if sshOpts && w != "" {
			if sshArg { // аргумент -f/-d/-P
				sshArg = false
				continue
			}
			if w == "--" {
				sshOpts = false
				continue
			}
			if len(w) > 1 && w[0] == '-' {
				out, next, pass := sshpassOpt(w)
				if out != w { // пароль слитно: -pПАРОЛЬ, -p'начало пароля
					quote = openQuote(w[len(out)-len("***"):])
				}
				words[i] = out
				maskNext, sshArg = next && pass, next && !pass
				continue
			}
			sshOpts = false
		}
		if !sshOpts && filepath.Base(w[strings.LastIndexAny(w, ";&|('\"")+1:]) == "sshpass" {
			sshOpts, sshArg = true, false
			continue
		}
		lw := strings.ToLower(w)
		switch {
		case cmdSecretFlags[lw]:
			maskNext = true
		case prog == "redis-cli" && w == "-a":
			maskNext = true
		case cmdMysqlLike[prog] && strings.HasPrefix(w, "-p") && len(w) > 2 && !strings.HasPrefix(w, "-port"):
			words[i] = "-p***"
		}
	}
	return scrubSecrets(strings.Join(words, " "))
}

// openQuote - значение начинается кавычкой и в этом слове не закрыто: вернуть кавычку
func openQuote(v string) byte {
	if v == "" || (v[0] != '\'' && v[0] != '"') || (len(v) > 1 && strings.IndexByte(v[1:], v[0]) >= 0) {
		return 0
	}
	return v[0]
}

// sshpassOpt - слово опций sshpass как его разбирает getopt "+f:d:p:P:heVv": флаги можно
// склеить (-vpПАРОЛЬ), у f, d, P и p аргумент слитно или следующим словом. Пароль слитно
// маскируется здесь; next - следующее слово аргумент опции, pass - этот аргумент пароль.
func sshpassOpt(w string) (out string, next, pass bool) {
	for j := 1; j < len(w); j++ {
		switch w[j] {
		case 'p':
			if j+1 < len(w) {
				return w[:j+1] + "***", false, false
			}
			return w, true, true
		case 'f', 'd', 'P':
			return w, j+1 == len(w), false
		}
	}
	return w, false, false
}

// kubeVolumes — постоянные тома (PV). Нужны аудиту бэкапа: том на hostPath/local — это
// обычный каталог на ноде, и его надо либо включить в бэкап, либо осознанно исключить;
// том на nfs/csi живёт вне ноды, и файловый бэкап его не заберёт в принципе.
// Требует "" persistentvolumes:get,list (kube-setup v3); на старом RBAC вернётся 403 —
// отдаём пусто и не ломаемся, как и с cronjobs.
func kubeVolumes(cl *http.Client, kc *kubeConf) ([]kubeVolume, bool) {
	var d struct {
		Items []struct {
			Metadata struct{ Name string }
			Spec     struct {
				Capacity         map[string]string
				StorageClassName string
				HostPath         *struct{ Path string }
				Local            *struct{ Path string }
				NFS              *struct{ Server, Path string } `json:"nfs"`
				CSI              *struct{ Driver string }
				ClaimRef         *struct{ Namespace, Name string }
				NodeAffinity     *struct {
					Required *struct {
						NodeSelectorTerms []struct {
							MatchExpressions []struct {
								Key    string
								Values []string
							}
						}
					}
				}
			}
		}
	}
	if kubeGet(cl, kc, "/api/v1/persistentvolumes", &d) != nil {
		return nil, false
	}
	out := make([]kubeVolume, 0, len(d.Items))
	for _, v := range d.Items {
		kv := kubeVolume{
			Name:     v.Metadata.Name,
			Class:    v.Spec.StorageClassName,
			Capacity: v.Spec.Capacity["storage"],
		}
		if c := v.Spec.ClaimRef; c != nil && c.Name != "" {
			kv.Claim = c.Namespace + "/" + c.Name
		}
		switch {
		case v.Spec.HostPath != nil:
			kv.Kind, kv.Path = "hostPath", v.Spec.HostPath.Path
		case v.Spec.Local != nil:
			kv.Kind, kv.Path = "local", v.Spec.Local.Path
		case v.Spec.NFS != nil:
			kv.Kind = "nfs"
		case v.Spec.CSI != nil:
			kv.Kind = "csi:" + v.Spec.CSI.Driver
		default:
			kv.Kind = "other"
		}
		// к какой ноде привязан том: иначе панель ныла бы на КАЖДОЙ ноде про чужие тома
		if na := v.Spec.NodeAffinity; na != nil && na.Required != nil {
			for _, term := range na.Required.NodeSelectorTerms {
				for _, e := range term.MatchExpressions {
					if e.Key == "kubernetes.io/hostname" && len(e.Values) > 0 {
						kv.Node = e.Values[0]
					}
				}
			}
		}
		out = append(out, kv)
	}
	return out, d.Items != nil
}

// kubeReplicaWorkloads — Deployment/StatefulSet: desired=spec.replicas, ready=status.readyReplicas.
func kubeReplicaWorkloads(cl *http.Client, kc *kubeConf, plural, kind string) []kubeWorkload {
	var d struct {
		Items []struct {
			Metadata struct{ Name, Namespace string }
			Spec     struct{ Replicas *int }
			Status   struct{ ReadyReplicas int }
		}
	}
	if kubeGet(cl, kc, "/apis/apps/v1/"+plural, &d) != nil {
		return nil
	}
	out := make([]kubeWorkload, 0, len(d.Items))
	for _, x := range d.Items {
		desired := 0
		if x.Spec.Replicas != nil {
			desired = *x.Spec.Replicas
		}
		out = append(out, kubeWorkload{
			NS: x.Metadata.Namespace, Kind: kind, Name: x.Metadata.Name,
			Ready: x.Status.ReadyReplicas, Desired: desired,
		})
	}
	return out
}

func kubeDaemonsets(cl *http.Client, kc *kubeConf) []kubeWorkload {
	var d struct {
		Items []struct {
			Metadata struct{ Name, Namespace string }
			Status   struct{ NumberReady, DesiredNumberScheduled int }
		}
	}
	if kubeGet(cl, kc, "/apis/apps/v1/daemonsets", &d) != nil {
		return nil
	}
	out := make([]kubeWorkload, 0, len(d.Items))
	for _, x := range d.Items {
		out = append(out, kubeWorkload{
			NS: x.Metadata.Namespace, Kind: "DaemonSet", Name: x.Metadata.Name,
			Ready: x.Status.NumberReady, Desired: x.Status.DesiredNumberScheduled,
		})
	}
	return out
}

const kubePodCap = 400 // при огромных кластерах шлём все проблемные + добор здоровыми

// credVarLike — переменная относится к доступу в БД (user/password/root/database)?
func credVarLike(n string) bool {
	u := strings.ToUpper(n)
	for _, k := range []string{"USER", "PASSWORD", "PASS", "ROOT", "DATABASE"} {
		if strings.Contains(u, k) {
			return true
		}
	}
	return false
}

// secretVarLike — переменная СЕКРЕТНАЯ (пароль/токен)? plain-значение таких НЕ отдаём.
func secretVarLike(n string) bool {
	u := strings.ToUpper(n)
	for _, k := range []string{"PASS", "PWD", "SECRET", "TOKEN", "KEY"} {
		if strings.Contains(u, k) {
			return true
		}
	}
	return false
}

func kubePods(cl *http.Client, kc *kubeConf, later *kubeLater) ([]kubePod, bool) {
	var d struct {
		Metadata struct {
			Continue string `json:"continue"`
		}
		Items []struct {
			Metadata struct {
				Name, Namespace, UID string
				Labels               map[string]string
				OwnerReferences      []struct{ Kind, Name string }
			}
			Spec struct {
				NodeName   string
				Containers []struct {
					Name      string
					Image     string
					Resources struct {
						Limits map[string]string `json:"limits"`
					} `json:"resources"`
					LivenessProbe  *json.RawMessage `json:"livenessProbe"`
					ReadinessProbe *json.RawMessage `json:"readinessProbe"`
					Env            []struct {
						Name      string `json:"name"`
						Value     string `json:"value"`
						ValueFrom *struct {
							SecretKeyRef *struct {
								Name string `json:"name"`
								Key  string `json:"key"`
							} `json:"secretKeyRef"`
						} `json:"valueFrom"`
					} `json:"env"`
					EnvFrom []struct {
						SecretRef *struct {
							Name string `json:"name"`
						} `json:"secretRef"`
					} `json:"envFrom"`
				}
			}
			Status struct {
				Phase             string
				Reason            string
				PodIP             string
				Conditions        []struct{ Type, Status, Reason, Message string }
				ContainerStatuses []struct {
					Name         string
					Ready        bool
					RestartCount int
					State        map[string]struct{ Reason string }
					LastState    struct {
						Terminated *kubeTerm `json:"terminated"`
					} `json:"lastState"`
				}
			}
		}
	}
	if kubeGet(cl, kc, "/api/v1/pods", &d) != nil {
		return nil, false
	}
	defer kubeLastRotate(later)
	lookups := 0 // событий и логов прошлого запуска за один отчет - не больше kubeLastLookups
	mem := podMem("/sys/fs/cgroup")
	cpu := podCPU("/sys/fs/cgroup")
	now := time.Now()
	out := make([]kubePod, 0, len(d.Items))
	for _, p := range d.Items {
		kp := kubePod{
			NS: p.Metadata.Namespace, Name: p.Metadata.Name,
			Phase: p.Status.Phase, Node: p.Spec.NodeName, Reason: p.Status.Reason,
			uid: p.Metadata.UID,
		}
		_, kp.local = mem[kp.uid]
		if len(kp.uid) >= 8 {
			kp.U = kp.uid[:8]
		}
		if len(p.Metadata.OwnerReferences) > 0 {
			o := p.Metadata.OwnerReferences[0]
			kp.Owner = o.Kind
			kp.ctrl = podCtrl(o.Kind, o.Name, p.Metadata.Labels["pod-template-hash"])
		}
		if m := mem[kp.uid]; m > 0 && p.Status.Phase == "Running" {
			kp.Mem, kp.Ctrl = m, kp.ctrl
		}
		// лимиты и пробы - только у подов контроллеров: у Job и ручных подов другие правила
		switch kp.Owner {
		case "ReplicaSet", "StatefulSet", "DaemonSet":
			probe := false
			for _, c := range p.Spec.Containers {
				if c.Resources.Limits["memory"] == "" {
					kp.NoLim = true
				}
				if c.LivenessProbe != nil || c.ReadinessProbe != nil {
					probe = true
				}
			}
			kp.NoProbe = len(p.Spec.Containers) > 0 && !probe
		}
		// не встает в расписание: планировщик пишет почему ("0/3 nodes are available: ...")
		for _, c := range p.Status.Conditions {
			if c.Type == "PodScheduled" && c.Status == "False" && c.Reason == "Unschedulable" {
				kp.Reason = c.Reason
				kp.Msg = truncRunes(c.Message, 200)
			}
		}
		if u, ok := cpu[kp.uid]; ok && p.Status.Phase == "Running" {
			kp.CPU, kp.Ctrl = cpuRate("p:"+kp.uid, u, now), kp.ctrl
		}
		// образ шлём ТОЛЬКО у подов, похожих на СУБД: в больших кластерах (сотни подов)
		// гонять образ каждого пода в каждом отчёте — лишние килобайты на ровном месте.
		// Точное сопоставление образ→движок и советы остаются на стороне панели.
		for _, c := range p.Spec.Containers {
			if dbImageLike(c.Image) {
				kp.Image = c.Image
				kp.ip = p.Status.PodIP
				// креды: envFrom-секреты + кред-переменные (имя+источник). Пароли plain-
				// значением НЕ тащим (утечка) — только secretKeyRef; у user/database plain ок.
				var cr kubeCred
				for _, ef := range c.EnvFrom {
					if ef.SecretRef != nil && ef.SecretRef.Name != "" {
						cr.EnvFrom = append(cr.EnvFrom, ef.SecretRef.Name)
					}
				}
				for _, e := range c.Env {
					if !credVarLike(e.Name) {
						continue
					}
					ref := kubeEnvRef{Name: e.Name}
					if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && e.ValueFrom.SecretKeyRef.Name != "" {
						ref.Secret = e.ValueFrom.SecretKeyRef.Name
						ref.Key = e.ValueFrom.SecretKeyRef.Key
					} else if e.Value != "" && !secretVarLike(e.Name) &&
						!secretURL.MatchString(e.Value) && !secretKV.MatchString(e.Value) {
						// plain — только НЕсекретные (user/database); DATABASE_URL с паролем в
						// адресе - тоже кред-переменная по имени, но ее значение не отдаем
						ref.Value = e.Value
					} else {
						continue // пароль plain-значением не отдаём; без источника бесполезен
					}
					cr.Env = append(cr.Env, ref)
				}
				if len(cr.EnvFrom) > 0 || len(cr.Env) > 0 {
					kp.Cred = &cr
				}
				break
			}
		}
		ready := len(p.Status.ContainerStatuses) > 0
		var lastT time.Time
		for _, cs := range p.Status.ContainerStatuses {
			kp.Restarts += cs.RestartCount
			if !cs.Ready {
				ready = false
			}
			for _, st := range cs.State { // waiting/terminated несут reason (CrashLoopBackOff…)
				if st.Reason != "" && kp.Reason == "" {
					kp.Reason = st.Reason
				}
			}
			// прошлое завершение того контейнера, что перезапускался последним
			if t := cs.LastState.Terminated; cs.RestartCount > 0 && t != nil {
				ft, _ := time.Parse(time.RFC3339, t.FinishedAt)
				if kp.Last == nil || ft.After(lastT) {
					lastT = ft
					kp.Last = &kubeLast{C: cs.Name, R: t.Reason, X: t.ExitCode, Msg: cleanLogLine(t.Message)}
					if !ft.IsZero() {
						kp.Last.T = ft.Unix()
					}
				}
			}
		}
		if kp.Last != nil {
			for _, c := range p.Spec.Containers {
				if c.Name == kp.Last.C {
					kp.Last.Lim = c.Resources.Limits["memory"]
				}
			}
			kubeLastExtra(kc, &kp, now, &lookups, later)
		}
		kp.Ready = ready && p.Status.Phase == "Running"
		out = append(out, kp)
	}
	complete := d.Items != nil && d.Metadata.Continue == "" && len(out) <= kubePodCap
	if len(out) > kubePodCap {
		out = kubeCapPods(out, kubePodCap)
	}
	return out, complete
}

type kubeTerm struct {
	Reason     string `json:"reason"`
	ExitCode   int    `json:"exitCode"`
	FinishedAt string `json:"finishedAt"`
	Message    string `json:"message"`
}

// kubeLastLookups - сколько новых завершений агент разбирает за один отчет (события + лог
// прошлого запуска, два запроса к kube-api на каждое): кластер, где разом перезапустилось
// полсотни подов, не должен надолго занять агента. Остальные - в следующих отчетах
const kubeLastLookups = 6

// Уже разобранные завершения: ключ uid/контейнер/finishedAt -> что нашли. kubeLater.seen
// собирается текущим сбором и в конце его становится kubeLastSeen, поэтому ушедшие поды забываются. У
// каждого сбора он свой: отчет и повторная проверка алерта читают кластер одновременно.
var (
	kubeLastMu   sync.Mutex
	kubeLastSeen = map[string]kubeLastMem{}
)

// kubeLastMem - что нашли по завершению; retry - kube-api или нода не ответили, спросить не раньше
type kubeLastMem struct {
	kubeLast
	retry time.Time
}

type kubeEvent struct {
	Reason, Message, LastTimestamp, EventTime string
}

// kubeLastExtra дополняет прошлое завершение событиями пода (убит по пробе) и строкой из конца лога
// прошлого запуска. Только для свежих завершений (события в кластере живут час) и один раз на
// каждое: дальше берется из kubeLastSeen. Спрашивает later, когда разделы отчета уже собраны. Сразу
// отказали - пустое не запоминаем и спросим в следующем отчете, зависли - через kubeLogRetry.
func kubeLastExtra(kc *kubeConf, kp *kubePod, now time.Time, lookups *int, later *kubeLater) {
	l := kp.Last
	key := kp.uid + "/" + l.C + "/" + strconv.FormatInt(l.T, 10)
	kubeLastMu.Lock()
	got, ok := kubeLastSeen[key]
	if ok {
		if later.seen == nil {
			later.seen = map[string]kubeLastMem{}
		}
		later.seen[key] = got
	}
	kubeLastMu.Unlock()
	l.Probe, l.PMsg, l.Log = got.Probe, got.PMsg, got.Log
	if ok && (got.retry.IsZero() || now.Before(got.retry)) ||
		l.T == 0 || now.Sub(time.Unix(l.T, 0)) > time.Hour || *lookups >= kubeLastLookups {
		return
	}
	*lookups++
	ns, name, node := kp.NS, kp.Name, kp.Node
	later.jobs = append(later.jobs, func(cl *http.Client) {
		st := time.Now()
		var logErr error
		probe, pmsg, evErr := kubeProbeKill(cl, kc, ns, name, l.C, time.Unix(l.T, 0))
		if evErr == nil {
			l.Probe, l.PMsg = probe, pmsg
		}
		if l.R != "OOMKilled" {
			var line string
			if line, logErr = kubePrevLogLine(cl, kc, node, ns, name, l.C); logErr == nil {
				l.Log = line
			}
		}
		mem := kubeLastMem{kubeLast: kubeLast{Probe: l.Probe, PMsg: l.PMsg, Log: l.Log}}
		if kubeSilent(evErr) || kubeSilent(logErr) {
			if !kubeHung(evErr, st) && !kubeHung(logErr, st) {
				return
			}
			mem.retry = time.Now().Add(kubeLogRetry)
		}
		kubeLastMu.Lock()
		kubeLastSeen[key] = mem
		kubeLastMu.Unlock()
	})
}

// kubeLastRotate - конец разбора подов: завершения подов, которых больше нет, забываем
func kubeLastRotate(later *kubeLater) {
	kubeLastMu.Lock()
	if kubeLastSeen = later.seen; kubeLastSeen == nil {
		kubeLastSeen = map[string]kubeLastMem{}
	}
	kubeLastMu.Unlock()
}

// kubeProbeKill: kubelet убил контейнер по пробе ("Container frr failed liveness probe, will be
// restarted") незадолго до завершения - какая проба и что она ответила последней.
func kubeProbeKill(cl *http.Client, kc *kubeConf, ns, pod, c string, fin time.Time) (string, string, error) {
	var ev struct {
		Items []kubeEvent
	}
	path := fmt.Sprintf("/api/v1/namespaces/%s/events?fieldSelector=%s", url.PathEscape(ns),
		url.QueryEscape("involvedObject.name="+pod))
	if err := kubeGet(cl, kc, path, &ev); err != nil {
		return "", "", err
	}
	probe, msg := probeKillOf(ev.Items, c, fin)
	return probe, msg, nil
}

// probeKillOf - разбор событий пода для kubeProbeKill (отдельно, чтобы проверить тестом)
func probeKillOf(items []kubeEvent, c string, fin time.Time) (string, string) {
	at := func(e kubeEvent) time.Time {
		t, err := time.Parse(time.RFC3339, e.LastTimestamp)
		if err != nil {
			t, _ = time.Parse(time.RFC3339Nano, e.EventTime)
		}
		return t
	}
	probe := ""
	for _, e := range items {
		if e.Reason != "Killing" || !strings.HasPrefix(e.Message, "Container "+c+" failed ") {
			continue
		}
		t := at(e)
		// между приказом и выходом - не дольше срока на остановку (обычно 30 с, бывает больше)
		if !t.IsZero() && (t.Before(fin.Add(-10*time.Minute)) || t.After(fin.Add(5*time.Second))) {
			continue
		}
		for _, k := range []string{"liveness", "startup"} {
			if strings.Contains(e.Message, "failed "+k+" probe") {
				probe = k
			}
		}
	}
	if probe == "" {
		return "", ""
	}
	pre := strings.ToUpper(probe[:1]) + probe[1:] + " probe failed: "
	msg, mt := "", time.Time{}
	for _, e := range items {
		if e.Reason != "Unhealthy" || !strings.HasPrefix(e.Message, pre) {
			continue
		}
		if t := at(e); msg == "" || t.After(mt) {
			msg, mt = strings.TrimSpace(strings.TrimPrefix(e.Message, pre)), t
		}
	}
	return probe, truncRunes(scrubSecrets(msg), 160)
}

// kubePrevLogLine - строка из конца лога прошлого запуска, с которой процесс вышел
func kubePrevLogLine(cl *http.Client, kc *kubeConf, node, ns, pod, c string) (string, error) {
	b, err := kubeLogTail(cl, kc, node, fmt.Sprintf("/api/v1/namespaces/%s/pods/%s/log?previous=true&tailLines=40&container=%s",
		url.PathEscape(ns), url.PathEscape(pod), url.QueryEscape(c)))
	return prevLogLine(b), err
}

var (
	logErrLike   = regexp.MustCompile(`(?i)error|fatal|panic|exception|failed|lost|killed|refused|denied|timeout|timed out|oom|traceback|cannot|unable`)
	logStackLike = regexp.MustCompile(`^(\s|at |goroutine |\S+\.go:\d+|File "|\.\.\. \d+ more|Caused by)`)
)

// prevLogLine - последняя строка, похожая на ошибку (строки стека пропускаем: путь к panic.go
// в стеке Go - не причина), иначе просто последняя
func prevLogLine(s string) string {
	var last string
	lines := strings.Split(s, "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		ln := strings.TrimRight(lines[i], "\r")
		if strings.TrimSpace(ln) == "" {
			continue
		}
		if last == "" {
			last = ln
		}
		if logStackLike.MatchString(ln) {
			continue
		}
		if logErrLike.MatchString(ln) {
			return cleanLogLine(ln)
		}
	}
	return cleanLogLine(last)
}

// cleanLogLine - строка из лога или события для отчета: без управляющих символов и секретов. Секреты - до
// обрезки: у обрезанного адреса с паролем нет "@", и маска его не узнала бы.
func cleanLogLine(s string) string {
	s = strings.Map(func(r rune) rune {
		if r == '\t' {
			return ' '
		}
		if r < 32 {
			return -1
		}
		return r
	}, s)
	return truncRunes(strings.TrimSpace(scrubSecrets(s)), 200)
}

// kubeMetrics - использование подов (ns/имя) и нод по metrics.k8s.io, как kubectl top. Права на
// это у ServiceAccount агента есть с kube-setup 0.1; нет metrics-server - оба nil, без ошибки.
func kubeMetrics(cl *http.Client, kc *kubeConf) (map[string]*kubeUse, map[string]*kubeUse) {
	var pods struct {
		Items []struct {
			Metadata   struct{ Name, Namespace string }
			Timestamp  time.Time
			Containers []struct {
				Usage map[string]string
			}
		}
	}
	var podUse map[string]*kubeUse
	if kubeGet(cl, kc, "/apis/metrics.k8s.io/v1beta1/pods", &pods) == nil {
		podUse = make(map[string]*kubeUse, len(pods.Items))
		for _, it := range pods.Items {
			u := &kubeUse{}
			if !it.Timestamp.IsZero() {
				u.Ts = it.Timestamp.Unix()
			}
			for _, c := range it.Containers {
				if cu := quantityUse(c.Usage["cpu"], c.Usage["memory"]); cu != nil {
					u.CPUm += cu.CPUm
					u.Mem += cu.Mem
				}
			}
			podUse[it.Metadata.Namespace+"/"+it.Metadata.Name] = u
		}
	}
	var nodes struct {
		Items []struct {
			Metadata  struct{ Name string }
			Timestamp time.Time
			Usage     map[string]string
		}
	}
	var nodeUse map[string]*kubeUse
	if kubeGet(cl, kc, "/apis/metrics.k8s.io/v1beta1/nodes", &nodes) == nil {
		nodeUse = make(map[string]*kubeUse, len(nodes.Items))
		for _, it := range nodes.Items {
			if _, ok := parseQuantity(it.Usage["memory"]); !ok {
				continue // missing/invalid memory is not a zero-byte working set
			}
			if u := quantityUse(it.Usage["cpu"], it.Usage["memory"]); u != nil {
				if !it.Timestamp.IsZero() {
					u.Ts = it.Timestamp.Unix()
				}
				nodeUse[it.Metadata.Name] = u
			}
		}
	}
	return podUse, nodeUse
}

// quantityUse - CPU и память из величин Kubernetes; nil, если не разобралось ни то, ни другое.
func quantityUse(cpu, mem string) *kubeUse {
	c, okc := parseQuantity(cpu)
	m, okm := parseQuantity(mem)
	if !okc && !okm {
		return nil
	}
	return &kubeUse{CPUm: uint64(c*1000 + 0.5), Mem: uint64(m + 0.5)}
}

// parseQuantity - величина Kubernetes в обычное число: "250m" -> 0.25, "67258n" -> 0.000067258,
// "43296Ki" -> 44335104, "1k" -> 1000, "1.5Gi", "1e3". Пустое или мусор - false.
func parseQuantity(q string) (float64, bool) {
	q = strings.TrimSpace(q)
	if q == "" {
		return 0, false
	}
	mult := map[string]float64{
		"n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
		"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40, "Pi": 1 << 50, "Ei": 1 << 60,
	}
	for _, suf := range []string{"Ki", "Mi", "Gi", "Ti", "Pi", "Ei", "n", "u", "m", "k", "M", "G", "T", "P", "E"} {
		if strings.HasSuffix(q, suf) {
			v, err := strconv.ParseFloat(strings.TrimSuffix(q, suf), 64)
			if err != nil || v < 0 {
				return 0, false
			}
			return v * mult[suf], true
		}
	}
	v, err := strconv.ParseFloat(q, 64) // в том числе "1e3"
	if err != nil || v < 0 {
		return 0, false
	}
	return v, true
}

// podCtrl - что перезапускать у пода: "deployment/имя", "statefulset/имя", "daemonset/имя".
// Деплоймент владеет подом через ReplicaSet, имя которого - имя деплоймента плюс хэш шаблона
// (тот же, что в метке pod-template-hash). Голый ReplicaSet, Job и прочее - пусто: rollout
// restart там не к чему применить.
func podCtrl(kind, name, hash string) string {
	switch kind {
	case "ReplicaSet":
		if hash != "" && strings.HasSuffix(name, "-"+hash) {
			return "deployment/" + strings.TrimSuffix(name, "-"+hash)
		}
	case "StatefulSet", "DaemonSet":
		return strings.ToLower(kind) + "/" + name
	}
	return ""
}

// podMem - память подов этой ноды по их cgroup: uid -> байты, как в kubectl top
// (использование без неактивного файлового кэша). Раскладки: cgroup v2 с драйвером cgroupfs
// (kubepods/burstable/pod<uid>, так у k0s), с systemd (kubepods.slice/kubepods-burstable.slice/
// kubepods-burstable-pod<uid с _>.slice), cgroup v1 (memory/kubepods/...). Файлы cgroup
// читаются без прав, metrics-server не нужен.
func podMem(root string) map[string]uint64 {
	out := map[string]uint64{}
	for _, base := range []string{root, root + "/memory"} {
		top, err := os.ReadDir(base)
		if err != nil {
			continue
		}
		for _, e := range top {
			if e.IsDir() && strings.HasPrefix(e.Name(), "kubepods") {
				podMemWalk(base+"/"+e.Name(), 0, out)
			}
		}
		if len(out) > 0 {
			break
		}
	}
	return out
}

func podMemWalk(dir string, depth int, out map[string]uint64) {
	ents, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range ents {
		if !e.IsDir() {
			continue
		}
		sub := dir + "/" + e.Name()
		if uid := podUID(e.Name()); uid != "" {
			if cur, ok := readUintFile(sub + "/memory.current"); ok {
				out[uid] = minusCache(cur, cgroupStat(sub+"/memory.stat", "inactive_file"))
			} else if use, ok := readUintFile(sub + "/memory.usage_in_bytes"); ok {
				out[uid] = minusCache(use, cgroupStat(sub+"/memory.stat", "total_inactive_file"))
			}
			continue // внутри пода - контейнеры, их память уже в поде
		}
		if depth < 2 {
			podMemWalk(sub, depth+1, out)
		}
	}
}

// podUID - uid пода из имени его cgroup: "pod<uid>" или "kubepods-burstable-pod<uid с _>.slice".
func podUID(name string) string {
	name = strings.TrimSuffix(name, ".slice")
	i := strings.LastIndex(name, "pod")
	if i < 0 || (i > 0 && name[i-1] != '-') {
		return ""
	}
	uid := strings.ReplaceAll(name[i+3:], "_", "-")
	if len(uid) != 36 || strings.Count(uid, "-") != 4 {
		return ""
	}
	for _, c := range uid {
		if !(c == '-' || (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return ""
		}
	}
	return uid
}

// kubeCapPods - не больше cap подов, сначала те, без которых не увидеть беду: не работают сейчас; Failed
// (выселенные и упавшие Job лежат сотнями); перезапускались или работают на этой ноде (по памяти и CPU
// идут раздел "Память" и алерты); остальные. Отработавший под Job не готов всегда, это не беда: раньше
// такие шли первыми и вытесняли упавший сервис.
func kubeCapPods(pods []kubePod, cap int) []kubePod {
	if len(pods) <= cap {
		return pods
	}
	var by [4][]kubePod
	for _, p := range pods {
		n := 3
		switch {
		case p.Phase == "Failed":
			n = 1
		case p.Phase != "Succeeded" && (!p.Ready || p.Phase != "Running"):
			n = 0
		case p.Restarts > 0 || p.Mem > 0 || p.CPU > 0:
			n = 2
		}
		by[n] = append(by[n], p)
	}
	res := make([]kubePod, 0, len(pods))
	for _, ps := range by {
		res = append(res, ps...)
	}
	return res[:cap]
}

var kubePlural = map[string]string{
	"deployment": "deployments", "statefulset": "statefulsets", "daemonset": "daemonsets",
}

// runKubeCommand исполняет управляющее действие из очереди панели через kube-api.
// Действия — ТОЛЬКО из белого списка, имена валидируются. Запускается в горутине.
func runKubeCommand(panelURL, token string, cmd kubeCommand) {
	kc, err := kubeReadConf()
	if err != nil {
		postKubeResult(panelURL, token, cmd.ID, false, "нет доступа к kube-api (kube.json)")
		return
	}
	if !kubeValidName(cmd.NS) || !kubeValidName(cmd.Name) {
		postKubeResult(panelURL, token, cmd.ID, false, "недопустимое имя/namespace")
		return
	}
	cl := kubeClient(kc)
	ok, output := false, ""
	switch cmd.Action {
	case "rollout_restart":
		plural := kubePlural[strings.ToLower(cmd.Kind)]
		if plural == "" {
			postKubeResult(panelURL, token, cmd.ID, false, "неизвестный kind")
			return
		}
		patch := fmt.Sprintf(`{"spec":{"template":{"metadata":{"annotations":{"kervax.io/restartedAt":%q}}}}}`,
			time.Now().UTC().Format(time.RFC3339))
		ok, output = kubeWrite(cl, kc, "PATCH",
			fmt.Sprintf("/apis/apps/v1/namespaces/%s/%s/%s", url.PathEscape(cmd.NS), plural, url.PathEscape(cmd.Name)),
			patch, "application/strategic-merge-patch+json")
	case "delete_pod":
		ok, output = kubeWrite(cl, kc, "DELETE",
			fmt.Sprintf("/api/v1/namespaces/%s/pods/%s", url.PathEscape(cmd.NS), url.PathEscape(cmd.Name)), "", "")
	case "logs", "logs_prev":
		ok, output = kubePodLogs(cl, kc, cmd)
	default:
		output = "неизвестное действие"
	}
	postKubeResult(panelURL, token, cmd.ID, ok, output)
}

// kubeWrite — PATCH/DELETE к kube-api. 200/201/202 = успех.
func kubeWrite(cl *http.Client, kc *kubeConf, method, path, body, ctype string) (bool, string) {
	var rd io.Reader
	if body != "" {
		rd = strings.NewReader(body)
	}
	req, err := http.NewRequest(method, strings.TrimRight(kc.Server, "/")+path, rd)
	if err != nil {
		return false, err.Error()
	}
	req.Header.Set("Authorization", "Bearer "+kc.Token)
	if ctype != "" {
		req.Header.Set("Content-Type", ctype)
	}
	resp, err := cl.Do(req)
	if err != nil {
		return false, err.Error()
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return true, "OK"
	}
	return false, fmt.Sprintf("kube %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
}

// kubeLogContainer - чей лог читать. У пода из нескольких контейнеров kube-api без имени отвечает
// 400 "a container name must be specified": берем как kubectl (аннотация default-container, иначе
// первый), а для лога прошлого запуска - тот контейнер, что перезапускался последним.
func kubeLogContainer(cl *http.Client, kc *kubeConf, ns, name string, prev bool) string {
	var p struct {
		Metadata struct {
			Annotations map[string]string
		}
		Spec struct {
			Containers []struct{ Name string }
		}
		Status struct {
			ContainerStatuses []struct {
				Name      string
				LastState struct {
					Terminated *kubeTerm `json:"terminated"`
				} `json:"lastState"`
			}
		}
	}
	if kubeGet(cl, kc, fmt.Sprintf("/api/v1/namespaces/%s/pods/%s", url.PathEscape(ns), url.PathEscape(name)), &p) != nil {
		return ""
	}
	if prev {
		best, bt := "", ""
		for _, cs := range p.Status.ContainerStatuses {
			if t := cs.LastState.Terminated; t != nil && (best == "" || t.FinishedAt > bt) {
				best, bt = cs.Name, t.FinishedAt
			}
		}
		if best != "" {
			return best
		}
	}
	if len(p.Spec.Containers) < 2 {
		return ""
	}
	if d := p.Metadata.Annotations["kubectl.kubernetes.io/default-container"]; d != "" {
		return d
	}
	return p.Spec.Containers[0].Name
}

func kubePodLogs(cl *http.Client, kc *kubeConf, cmd kubeCommand) (bool, string) {
	q := "timestamps=true"
	prev := cmd.Action == "logs_prev"
	if prev {
		q += "&previous=true"
	}
	if c := kubeLogContainer(cl, kc, cmd.NS, cmd.Name, prev); c != "" {
		q += "&container=" + url.QueryEscape(c)
	}
	if cmd.Since > 0 {
		q += fmt.Sprintf("&sinceSeconds=%d", cmd.Since)
	} else {
		tail := cmd.Tail
		if tail <= 0 || tail > 20000 {
			tail = 400
		}
		q += fmt.Sprintf("&tailLines=%d", tail)
	}
	path := fmt.Sprintf("/api/v1/namespaces/%s/pods/%s/log?%s",
		url.PathEscape(cmd.NS), url.PathEscape(cmd.Name), q)
	req, err := http.NewRequest("GET", strings.TrimRight(kc.Server, "/")+path, nil)
	if err != nil {
		return false, err.Error()
	}
	req.Header.Set("Authorization", "Bearer "+kc.Token)
	lc := *cl
	lc.Timeout = 30 * time.Second
	resp, err := lc.Do(req)
	if err != nil {
		return false, err.Error()
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
		return false, fmt.Sprintf("logs %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 20_000_000))
	if err != nil {
		return false, "ошибка чтения логов"
	}
	return true, string(raw)
}

func postKubeResult(panelURL, token string, id int, ok bool, output string) {
	postCmdResult(panelURL, token, "kube-result", id, ok, output)
}

// ============================ Backup (restic) ============================
// Статус restic-бэкапа read-only и БЕЗ секретов: метрики node_exporter (rk.prom,
// mode 0775 — читаемы) + `systemctl show/is-*` (доступно непривилегированному юзеру).
// Обфускация клиента сохраняется — панель не видит пароли/URL/сервер назначения.

// cmdOut — запуск команды с таймаутом; возвращает stdout даже при ненулевом rc
// (systemctl is-enabled печатает "disabled" с rc!=0 — это валидный ответ).
// окружение для дочерних процессов: без служебных переменных systemd, HOME и DOCKER_CONFIG -
// childHome, а не общедоступный /tmp (см. childHome)
func cleanEnv() []string {
	out := make([]string, 0, len(os.Environ())+2)
	for _, kv := range os.Environ() {
		if strings.HasPrefix(kv, "NOTIFY_SOCKET=") || strings.HasPrefix(kv, "WATCHDOG_PID=") ||
			strings.HasPrefix(kv, "WATCHDOG_USEC=") || strings.HasPrefix(kv, "HOME=") ||
			strings.HasPrefix(kv, "DOCKER_CONFIG=") {
			continue
		}
		out = append(out, kv)
	}
	return append(out, "HOME="+childHome, "DOCKER_CONFIG="+childHome)
}

func cmdOut(timeout time.Duration, name string, args ...string) string {
	out, _ := cmdRun(timeout, name, args...)
	return out
}

// cmdRun - то же и "не ответила к сроку"
func cmdRun(timeout time.Duration, name string, args ...string) (string, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	// NOTIFY_SOCKET детям НЕ отдаём: часть утилит его подхватывает и пишет в сокет
	// systemd, а тот при NotifyAccess=main их отвергает и засоряет журнал строками
	// «Got notification message from PID …» (десятки в минуту, реальные ошибки в них тонут)
	cmd.Env = cleanEnv()
	out, err := childOut(cmd)
	return strings.TrimSpace(string(out)), err != nil && ctx.Err() != nil
}

func firstLine(s string) string {
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		return strings.TrimSpace(s[:i])
	}
	return strings.TrimSpace(s)
}

// systemctlShow - значение одного свойства юнита. Без --value: его нет в systemd до 230
// (219 на CentOS 7), там вызов падал и значение всегда было пустым
// "" - systemd не ответил: у ответа есть "<свойство>=", даже когда юнита нет
func systemctlShow(unit, prop string) string {
	v, ok := strings.CutPrefix(firstLine(busOut(3*time.Second, "systemctl", "show", unit, "-p", prop)), prop+"=")
	if !ok {
		return ""
	}
	return v
}

// backupFromSystemd — фолбэк, когда prom-метрики нет (ноды со старой ансибл-раскладкой,
// её runner метрик не пишет): время и длительность последнего прогона берём из systemd.
// Человекочитаемые метки (`Sun 2026-07-19 05:05:35 MSK`) НЕ парсим — Go не резолвит такие
// TZ-аббревиатуры. Считаем по МОНОТОННЫМ меткам (мкс от загрузки) + аптайм.
// false - systemd о времени не ответил.
func backupFromSystemd(bi *backupInfo, unit string) bool {
	said := systemctlShow(unit, "ExecMainExitTimestampMonotonic")
	exitMono, err1 := strconv.ParseInt(said, 10, 64)
	if err1 != nil || exitMono <= 0 {
		return said != "" // сервис ещё ни разу не отработал
	}
	up := uptime()
	if up <= 0 {
		return true
	}
	now := time.Now().Unix()
	ts := (now - up) + exitMono/1_000_000
	// защита от бессмыслицы (перевод часов, кривой аптайм): в будущее и в доисторию не верим
	if ts <= 0 || ts > now+60 {
		return true
	}
	bi.LastBackupTs = ts
	bi.TsSource = "systemd"
	startMono, err2 := strconv.ParseInt(systemctlShow(unit, "ExecMainStartTimestampMonotonic"), 10, 64)
	if err2 == nil && startMono > 0 && exitMono > startMono {
		bi.DurationSec = (exitMono - startMono) / 1_000_000
	}
	return true
}

// fullBackupTiming — полная длительность ПОСЛЕДНЕГО запуска сервиса (дампы+restic) и его
// старт. ExecMainStart отражает только restic (после ExecStartPre-дампов), поэтому берём
// границы всего юнита: InactiveExit (юнит вышел из простоя = старт) → InactiveEnter (вернулся
// в простой = полностью завершился). Разница = дампы + restic. Моно-метки + аптайм, как в
// backupFromSystemd (человекочитаемые TZ-метки Go не парсит).
func fullBackupTiming(bi *backupInfo, unit string) {
	exitMono, e1 := strconv.ParseInt(systemctlShow(unit, "InactiveExitTimestampMonotonic"), 10, 64)   // старт запуска
	enterMono, e2 := strconv.ParseInt(systemctlShow(unit, "InactiveEnterTimestampMonotonic"), 10, 64) // конец запуска
	if e1 != nil || e2 != nil || exitMono <= 0 {
		return
	}
	if enterMono > exitMono {
		bi.FullDurationSec = (enterMono - exitMono) / 1_000_000
	}
	up := uptime()
	if up > 0 {
		now := time.Now().Unix()
		st := (now - up) + exitMono/1_000_000
		if st > 0 && st <= now+60 {
			bi.StartedTs = st
		}
	}
}

// metricVal — значение метрики prometheus по имени (берём последнюю совпавшую строку).
func metricVal(content, name string) (float64, bool) {
	var v float64
	found := false
	for _, ln := range strings.Split(content, "\n") {
		if strings.HasPrefix(ln, name+"{") || strings.HasPrefix(ln, name+" ") {
			f := strings.Fields(ln)
			if len(f) >= 2 {
				if x, err := strconv.ParseFloat(f[len(f)-1], 64); err == nil {
					v, found = x, true
				}
			}
		}
	}
	return v, found
}

// readResticMetrics — самый свежий *.prom с restic_last_backup_* (по timestamp).
func readResticMetrics(bi *backupInfo) {
	var best int64 = -1
	for _, d := range resticPromDirs {
		ents, _ := os.ReadDir(d)
		for _, e := range ents {
			if !strings.HasSuffix(e.Name(), ".prom") {
				continue
			}
			b, err := os.ReadFile(filepath.Join(d, e.Name()))
			if err != nil || !strings.Contains(string(b), "restic_last_backup_") {
				continue
			}
			s := string(b)
			ts, ok := metricVal(s, "restic_last_backup_timestamp")
			if !ok || int64(ts) <= best {
				continue
			}
			best = int64(ts)
			bi.MetricPresent = true
			bi.LastBackupTs = int64(ts)
			if suc, ok := metricVal(s, "restic_last_backup_success"); ok {
				iv := int(suc)
				bi.Success = &iv
			}
			if sk, ok := metricVal(s, "restic_last_backup_skipped"); ok {
				bi.Skipped = int(sk)
			}
			if dur, ok := metricVal(s, "restic_last_backup_duration_seconds"); ok {
				bi.DurationSec = int64(dur)
			}
		}
	}
}

// rotationStat — состояние чистки одного репозитория, из restic_server_*.prom.
type rotationStat struct {
	ts      int64
	ok      int
	removed int
	oldest  int64
}

// readResticServerMetrics — метрики СЕРВЕРНОЙ ротации, по клиенту.
//
// Отдельно от readResticMetrics намеренно: там статус бэкапа («снялся ли»), тут статус
// ротации («чистится ли»). Раньше эти файлы не читал никто: агент фильтровал строго
// restic_last_backup_, а node-exporter в них не смотрел — и мёртвая ротация 17 дней
// выглядела зелёной, потому что её просто не измеряли.
func readResticServerMetrics() map[string]rotationStat {
	out := map[string]rotationStat{}
	for _, d := range []string{
		"/var/lib/node_exporter/textfile_collector",
		"/var/lib/prometheus/node-exporter",
	} {
		ents, _ := os.ReadDir(d)
		for _, e := range ents {
			if !strings.HasSuffix(e.Name(), ".prom") {
				continue
			}
			b, err := os.ReadFile(filepath.Join(d, e.Name()))
			if err != nil || !strings.Contains(string(b), "restic_server_") {
				continue
			}
			txt := string(b)
			// имя клиента берём из МЕТКИ, а не из имени файла: имя файла санитизируется,
			// а метка — то же значение, что видит панель в списке репозиториев
			client := labelVal(txt, "client")
			if client == "" {
				continue
			}
			r := rotationStat{ok: -1, removed: -1}
			if v, okv := metricVal(txt, "restic_server_prune_timestamp"); okv {
				r.ts = int64(v)
			}
			if v, okv := metricVal(txt, "restic_server_prune_success"); okv {
				r.ok = int(v)
			}
			if v, okv := metricVal(txt, "restic_server_forget_removed"); okv {
				r.removed = int(v)
			}
			if v, okv := metricVal(txt, "restic_server_oldest_snapshot_timestamp"); okv {
				r.oldest = int64(v)
			}
			out[client] = r
		}
	}
	return out
}

// labelVal — значение метки из первой строки, где она встречается: client="agent".
func labelVal(content, label string) string {
	pfx := label + `="`
	for _, ln := range strings.Split(content, "\n") {
		i := strings.Index(ln, pfx)
		if i < 0 {
			continue
		}
		rest := ln[i+len(pfx):]
		if j := strings.IndexByte(rest, '"'); j >= 0 {
			return rest[:j]
		}
	}
	return ""
}

// dumpStat — включённый дамп СУБД: сколько файлов лежит, сколько места, когда последний.
type dumpStat struct {
	Engine string `json:"engine"`
	// контейнер, чью базу дампим: движков одного типа на ноде бывает несколько,
	// и панель должна показывать состояние каждого отдельно (пусто = нативная установка)
	Container string `json:"container,omitempty"`
	Files     int    `json:"files"`
	SizeBytes int64  `json:"size_bytes"`
	LastTs    int64  `json:"last_ts"`
	Keep      int    `json:"keep"`
	// настройки и статус защиты от переполнения (helper 0.13+)
	MinFreePct  int    `json:"min_free_pct,omitempty"`
	Dir         string `json:"dir,omitempty"`
	Skipped     bool   `json:"skipped,omitempty"` // последний прогон пропущен: мало места
	SkipTs      int64  `json:"skip_ts,omitempty"`
	SkipFreePct int    `json:"skip_free_pct,omitempty"`
	// когда дамп включён (mtime скрипта). Панель по нему даёт grace: сразу после
	// включения «файлов нет» — норма, а не поломка (первый дамп в ближайший бэкап).
	EnabledTs int64 `json:"enabled_ts,omitempty"`
	ErrorTs   int64 `json:"error_ts,omitempty"` // last failed run; cleared after successful publication
	// слова helper'а 0.61+: почему дамп не снялся (memory, frozen, nodb, stopped...), чего в последнем нет
	// (routines, events, dbprops...), почему скрипт слота не обновлен (edited, unsafe...). Незнакомое - как есть
	ErrorWhy string `json:"error_why,omitempty"`
	Warn     string `json:"warn,omitempty"`
	Legacy   string `json:"legacy,omitempty"`
}

// helperText - текст из файла helper'а: без секретов и управляющих знаков, не длиннее n
func helperText(s string, n int) string {
	s = strings.Map(func(r rune) rune {
		if r < 32 || r == 127 {
			return ' '
		}
		return r
	}, truncRunes(s, 4*n))
	return truncRunes(strings.TrimSpace(scrubLog(s)), n)
}

// collectBackup — nil, если следов restic-бэкапа нет (секции в панели не будет).
// false - есть ли бэкап, не узнали.
func collectBackup() (*backupInfo, bool) {
	return mergeBackup(findBackup(), askBackupUnits())
}

// Где искать restic, юниты и метрики. var: тесты подменяют пути
var (
	resticBins     = []string{"/usr/local/lib/.restic/restic", "/usr/bin/restic", "/usr/local/bin/restic"}
	backupUnitDir  = "/etc/systemd/system"
	backupUnitDirs = []string{backupUnitDir, "/usr/lib/systemd/system", "/lib/systemd/system"}
	resticPromDirs = []string{"/var/lib/node_exporter/textfile_collector", "/var/lib/prometheus/node-exporter"}
)

var backupTimers = []string{"systemd-rest.timer", "restic-backup.timer", "restic.timer"}

// backupFound - бэкап по файлам ноды, без единой команды: виден и при зависшем systemd. Есть ли бэкап,
// когда и чем кончился последний прогон (метрика), решается здесь.
type backupFound struct {
	bi                     backupInfo
	restic, timer, service string
	config                 bool
}

func findBackup() backupFound {
	services := []string{"systemd-rest.service", "restic-backup.service", "restic.service"}
	configs := []string{"/etc/systemd-resta.conf", "/etc/systemd-rest.conf", "/etc/restic.env", "/etc/restic-backup.env"}
	var f backupFound
	for _, p := range resticBins {
		if fi, err := os.Stat(p); err == nil && fi.Mode()&0o111 != 0 {
			f.restic = p
			break
		}
	}
	for _, t := range backupTimers {
		if slices.ContainsFunc(backupUnitDirs, func(d string) bool { return fileExists(filepath.Join(d, t)) }) {
			f.timer = t
			break
		}
	}
	for _, s := range services {
		if fileExists(filepath.Join(backupUnitDir, s)) {
			f.service = s
			break
		}
	}
	f.config = slices.ContainsFunc(configs, fileExists)
	readResticMetrics(&f.bi)
	// обогащение конфигом (Фаза 2): его пишет root-таймер (backup-setup.sh) в файл,
	// т.к. агент под NoNewPrivileges не может sudo. Без файла — бэкап виден по статусу,
	// просто без управления.
	if b, err := os.ReadFile(backupConfigFile); err == nil {
		var cfg struct {
			Manageable    bool       `json:"manageable"`
			HelperVersion int        `json:"helper_version"`
			Mode          string     `json:"mode"`
			Schedule      string     `json:"schedule"`
			Includes      []string   `json:"includes"`
			Excludes      []string   `json:"excludes"`
			Missing       []string   `json:"missing"`
			RepoDest      string     `json:"repo_dest"`
			Dumps         []dumpStat `json:"dumps"`
		}
		if json.Unmarshal(b, &cfg) == nil && cfg.Manageable {
			f.bi.Manageable = true
			f.bi.HelperVersion = cfg.HelperVersion
			f.bi.Mode = cfg.Mode
			f.bi.Schedule = cfg.Schedule
			f.bi.Includes = cfg.Includes
			f.bi.Excludes = cfg.Excludes
			f.bi.RepoDest = cfg.RepoDest
			f.bi.Dumps = cfg.Dumps
			for i := range f.bi.Dumps {
				d := &f.bi.Dumps[i]
				d.ErrorWhy, d.Warn, d.Legacy = helperText(d.ErrorWhy, 64), helperText(d.Warn, 64), helperText(d.Legacy, 64)
			}
			for _, p := range cfg.Missing[:min(len(cfg.Missing), 50)] {
				f.bi.Missing = append(f.bi.Missing, helperText(p, 256))
			}
		}
	}
	return f
}

// backupUnits - то, что о бэкапе говорят команды: restic и systemd. Нулевое значение - не ответили
type backupUnits struct {
	version         string
	timer           string // таймер не из файлов backupUnitDirs: его видит только systemd
	known           bool   // есть ли такой таймер, systemd ответил
	enabled, active *bool
	bi              backupInfo // итог и время последнего запуска юнита
	ran             bool       // об итоге и времени systemd ответил
}

// backupRun - последний ответ systemd о запуске юнита. Метрики restic на ноде может не быть, и тогда
// итог и время знает только он: пустые вместо них панель прочла бы как "не упал"
var backupRun struct {
	sync.Mutex
	service string
	bi      backupInfo
}

func keptBackupRun(service string) backupInfo {
	backupRun.Lock()
	defer backupRun.Unlock()
	if backupRun.service != service {
		return backupInfo{}
	}
	return backupRun.bi
}

// каталог есть, только пока systemd работает (sd_booted). var: тесты подменяют путь
var systemdRunDir = "/run/systemd/system"

// fileMissing - пути точно нет; не смогли проверить - false
func fileMissing(p string) bool {
	_, err := os.Stat(p)
	return errors.Is(err, os.ErrNotExist)
}

func askBackupUnits() backupUnits {
	f := findBackup()
	u := backupUnits{timer: f.timer, known: true}
	if f.restic != "" {
		u.version = firstLine(cmdOut(3*time.Second, f.restic, "version"))
	}
	if u.timer == "" {
		for _, t := range backupTimers {
			out, ok := busAnswer(3*time.Second, "systemctl", "list-unit-files", "--no-legend", t)
			if strings.Contains(out, t) {
				u.timer, u.known = t, true
				break
			}
			u.known = u.known && ok
		}
	}
	if u.timer != "" {
		u.enabled = busIs("enabled", "systemctl", "is-enabled", u.timer)
		// ссылку, по которой таймер стартует с системой, видно и без systemd
		if u.enabled == nil && fileExists(filepath.Join(backupUnitDir, "timers.target.wants", u.timer)) {
			on := true
			u.enabled = &on
		}
		u.active = busIs("active", "systemctl", "is-active", u.timer)
	}
	if f.service != "" {
		u.bi.ServiceResult = systemctlShow(f.service, "Result")
		// метрики нет (старая ансибл-раскладка её не пишет) → берём время прогона из systemd,
		// иначе панель показывала бы «—» и не видела протухания у полностью рабочего бэкапа.
		// Без итога время не отдаем: панель прочла бы пустой итог как "не упал"
		if u.bi.ServiceResult != "" {
			u.ran = f.bi.MetricPresent || backupFromSystemd(&u.bi, f.service)
		} else if _, err := exec.LookPath("systemctl"); err != nil || fileMissing(systemdRunDir) {
			u.ran = true // systemd на ноде нет или не запущен (контейнер): спросить некого, и ответа не будет
		}
		// полная длительность (дампы + restic) — всегда из systemd, даже когда время берём из
		// prom-метрики: та знает только restic-фазу, а нам нужно сколько шёл весь запуск
		fullBackupTiming(&u.bi, f.service)
		if u.ran && !f.bi.MetricPresent {
			backupRun.Lock()
			backupRun.service, backupRun.bi = f.service, u.bi
			backupRun.Unlock()
		}
	}
	return u
}

// mergeBackup - блок бэкапа из того, что на диске, и того, что сказал systemd. false - по файлам не видно,
// есть ли бэкап или чем он кончился (нет метрики restic), а systemd молчит.
func mergeBackup(f backupFound, u backupUnits) (*backupInfo, bool) {
	bi := f.bi
	blind := f.service != "" && !bi.MetricPresent && !u.ran
	if blind {
		u.bi = keptBackupRun(f.service)
	}
	timer := f.timer
	if timer == "" {
		timer = u.timer
	}
	bi.ResticFound, bi.ResticVersion, bi.Configured = f.restic != "", u.version, timer != ""
	bi.TimerEnabled, bi.TimerActive = u.enabled, u.active
	bi.ServiceResult, bi.FullDurationSec, bi.StartedTs = u.bi.ServiceResult, u.bi.FullDurationSec, u.bi.StartedTs
	if !bi.MetricPresent && u.bi.TsSource != "" {
		bi.LastBackupTs, bi.DurationSec, bi.TsSource = u.bi.LastBackupTs, u.bi.DurationSec, u.bi.TsSource
	}
	known := !blind && (u.known || bi.Configured || bi.ResticFound && bi.MetricPresent)
	// helper может стоять и БЕЗ файлового бэкапа — тогда единственный признак это его
	// конфиг-файл, где лежат manageable и включённые ЛОКАЛЬНЫЕ дампы (свой таймер).
	// Раньше блок в таком случае не отправлялся вовсе: панель не видела ни helper'а,
	// ни снятых дампов и предлагала поставить то, что уже стоит.
	helperCfg := fileExists(backupConfigFile)
	bi.Present = bi.ResticFound || bi.Configured || f.config || bi.MetricPresent || helperCfg
	if !bi.Present {
		return nil, known
	}
	// Заметки — только про СЛОМАННЫЙ файловый бэкап. Если блок отдаём лишь ради helper'а
	// и локальных дампов, «restic не найден» читалось бы как поломка, хотя файлового
	// бэкапа тут и не планировалось.
	if bi.ResticFound || bi.Configured || f.config || bi.MetricPresent {
		if !bi.ResticFound {
			bi.Notes = append(bi.Notes, "restic бинарь не найден")
		}
		if timer == "" && u.known {
			bi.Notes = append(bi.Notes, "таймер бэкапа не найден")
		}
		if !bi.MetricPresent {
			if bi.TsSource == "systemd" {
				bi.Notes = append(bi.Notes,
					"метрики restic нет (старый runner) — время и длительность взяты из systemd")
			} else {
				bi.Notes = append(bi.Notes, "метрика restic не найдена")
			}
		}
	}
	return &bi, known
}

// Привилегированные бэкап-операции идут ЧЕРЕЗ ФАЙЛЫ, а не sudo: агент под
// NoNewPrivileges не может повышать привилегии. root-таймеры (setup-скрипты) пишут
// stats/config в *-json, а команды агент кладёт в спул backup-req, где их исполняет
// root-процессор (path-unit) и пишет ответ в backup-res. Агент остаётся полностью изолирован.
var backupStatsFile = "/var/lib/kervax/backupserver.json" // var: тесты подменяют путь

var backupConfigFile = "/var/lib/kervax/backup-config.json" // var: тесты подменяют путь
const backupReqDir = "/var/lib/kervax/backup-req"
const backupResDir = "/var/lib/kervax/backup-res"
const bsrvReqDir = "/var/lib/kervax/bsrv-req" // спул бэкап-СЕРВЕРА (провижининг клиентов/tls)
const bsrvResDir = "/var/lib/kervax/bsrv-res"
const tsyncReqDir = "/var/lib/kervax/tsync-req" // спул синхронизации времени (timesync-setup)
const tsyncResDir = "/var/lib/kervax/tsync-res"
const duReqDir = "/var/lib/kervax/du-req" // спул кнопок "Освободить" (diskusage-setup 0.3+)

// спул кнопок "Перезапустить"/"Сбросить" у упавших юнитов systemd (units-setup)
const unitsReqDir = "/var/lib/kervax/units-req"
const unitsResDir = "/var/lib/kervax/units-res"
const duResDir = "/var/lib/kervax/du-res"

// спул резервного сервера бэкапов (mirror-setup): что копировать, забрать сейчас
const mirrorReqDir = "/var/lib/kervax/mirror-req"
const mirrorResDir = "/var/lib/kervax/mirror-res"

// спул автобана сканеров (autoban-setup): режим, разбан, белый список панели
const autobanReqDir = "/var/lib/kervax/autoban-req"
const autobanResDir = "/var/lib/kervax/autoban-res"

// collectBackupServer — nil, если нода не сервер бэкапов. Детект по docker-контейнеру
// rest-server (без прав); per-repo статистику (снапшоты/свежесть/лок) добавляет helper
// (backupserver-setup.sh) — без restic и без паролей.
func collectBackupServer(dk *dockerInfo) *backupServerInfo {
	bs := &backupServerInfo{}
	seenInDocker := false
	if dk != nil && dk.Access {
		for _, c := range dk.Containers {
			if strings.Contains(c.Image, "rest-server") || c.Name == "rest-server" {
				bs.Present = true
				bs.Running = c.State == "running"
				seenInDocker = true
				if i := strings.LastIndex(c.Image, ":"); i >= 0 {
					bs.Version = c.Image[i+1:]
				}
				break
			}
		}
	}
	// per-repo статистику пишет root-таймер (backupserver-setup.sh) в файл — без sudo.
	if b, err := os.ReadFile(backupStatsFile); err == nil {
		var st struct {
			Present       bool       `json:"present"`
			Version       string     `json:"version"`
			HelperVersion int        `json:"helper_version"`
			Running       bool       `json:"running"`
			TLSFront      bool       `json:"tls_front"`
			TLSPort       int        `json:"tls_port"`
			Port          int        `json:"port"`
			DataDir       string     `json:"data_dir"`
			DiskTotal     int64      `json:"disk_total"`
			DiskUsed      int64      `json:"disk_used"`
			DiskFree      int64      `json:"disk_free"`
			Repos         []repoStat `json:"repos"`

			StorageUnavailable bool `json:"storage_unavailable"`
		}
		if json.Unmarshal(b, &st) == nil && st.Present {
			bs.Present = true
			// без docker-прокси агент не видит состояние контейнера — верим helper'у (root).
			// Иначе свежий бэкап-сервер выглядел бы остановленным (ложный алерт).
			if !seenInDocker || st.StorageUnavailable {
				bs.Running = st.Running
			}
			if st.Version != "" && bs.Version == "" {
				bs.Version = st.Version
			}
			bs.HelperVersion = st.HelperVersion
			bs.TLSFront = st.TLSFront
			bs.TLSPort = st.TLSPort
			bs.Port = st.Port
			// ротацию читаем сами: helper её не видит (метрики пишет prune-скрипт),
			// а панели нужна именно связка «репозиторий → жива ли его чистка»
			rot := readResticServerMetrics()
			for i := range st.Repos {
				r, okr := rot[st.Repos[i].Name]
				if !okr {
					st.Repos[i].RotationOK, st.Repos[i].RotationRemoved = -1, -1
					continue
				}
				st.Repos[i].RotationTs = r.ts
				st.Repos[i].RotationOK = r.ok
				st.Repos[i].RotationRemoved = r.removed
				st.Repos[i].OldestSnapshot = r.oldest
			}
			bs.DataDir = st.DataDir
			bs.DiskTotal = st.DiskTotal
			bs.DiskUsed = st.DiskUsed
			bs.DiskFree = st.DiskFree
			bs.Repos = st.Repos
			bs.StorageUnavailable = st.StorageUnavailable
		}
	}
	if !bs.Present {
		return nil
	}
	return bs
}

var backupTimeRe = regexp.MustCompile(`^([01][0-9]|2[0-3]):[0-5][0-9]$`)

// backupPathOK — путь абсолютный, только безопасные символы, без «..» (защита от
// инъекции в helper; helper валидирует повторно).
func backupPathOK(p string) bool {
	if !strings.HasPrefix(p, "/") || strings.Contains(p, "..") {
		return false
	}
	for _, r := range p {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' ||
			r == '/' || r == '.' || r == '_' || r == '-' || r == '+') { // '+' — /lost+found
			return false
		}
	}
	return true
}

// runBackupCommand кладёт валидированный запрос в спул backup-req (root-процессор его
// исполнит через узкий helper и запишет ответ в backup-res). Формат req/res — простые
// строки key=value (легко парсить в bash-процессоре). Агент не повышает привилегии.
func runBackupCommand(panelURL, token string, cmd backupCommand) {
	// валидация ДО записи в спул (процессор/helper валидируют повторно)
	var lines []string
	switch cmd.Action {
	case "set_paths":
		if cmd.Mode != "include" && cmd.Mode != "exclude" {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестный режим")
			return
		}
		if len(cmd.Paths) == 0 {
			postBackupResult(panelURL, token, cmd.ID, false, "пустой список путей")
			return
		}
		lines = []string{"action=set_paths", "mode=" + cmd.Mode}
		for _, p := range cmd.Paths {
			if !backupPathOK(p) {
				postBackupResult(panelURL, token, cmd.ID, false, "недопустимый путь: "+p)
				return
			}
			lines = append(lines, "path="+p)
		}
	case "set_schedule":
		if !backupTimeRe.MatchString(cmd.Schedule) {
			postBackupResult(panelURL, token, cmd.ID, false, "неверное время (нужно HH:MM)")
			return
		}
		lines = []string{"action=set_schedule", "schedule=" + cmd.Schedule}
	case "run_now":
		lines = []string{"action=run_now"}
	case "restic_update":
		lines = []string{"action=restic_update"}
	case "get_creds":
		lines = []string{"action=get_creds"}
	case "deprovision":
		// «удалить настройку»: helper снимает с клиента то, что ставит провижининг
		// (юниты, env, скрипт, restic панели); репозиторий на бэкап-сервере не трогает
		lines = []string{"action=deprovision"}
	case "dump_setup", "dump_remove":
		// движок из белого списка, имя контейнера — только безопасные символы
		// список ДОЛЖЕН совпадать с _DUMP_ENGINE панели и разбором в backup-setup.sh:
		// grafana и neo4j тут отсутствовали, и кнопка «включить дампы» для них
		// отбивалась агентом, хотя и панель, и helper их умеют
		switch cmd.Engine {
		case "pg", "mysql", "mongo", "ch", "redis", "rabbitmq", "k8s", "grafana", "neo4j", "qdrant":
		default:
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестный движок дампа")
			return
		}
		if cmd.Container != "" && !backupNameOK(cmd.Container) {
			postBackupResult(panelURL, token, cmd.ID, false, "недопустимое имя контейнера")
			return
		}
		lines = []string{"action=" + cmd.Action, "engine=" + cmd.Engine, "container=" + cmd.Container}
		// параметры дампа. dir проверяем здесь ЖЁСТКО (уходит в rm/mkdir от root в helper):
		// абсолютный путь, без «..», только безопасные символы. helper валидирует повторно.
		if cmd.Action == "dump_setup" {
			if d := cmd.DumpDir; d != "" {
				if !strings.HasPrefix(d, "/") || strings.Contains(d, "..") || !dumpDirOK(d) {
					postBackupResult(panelURL, token, cmd.ID, false, "недопустимый каталог дампов")
					return
				}
				lines = append(lines, "dump_dir="+d)
			}
			if cmd.DumpKeep > 0 {
				lines = append(lines, "dump_keep="+strconv.Itoa(cmd.DumpKeep))
			}
			// 0 — валидное значение (защита выкл), поэтому шлём всегда, а не при >0
			lines = append(lines, "dump_minfree="+strconv.Itoa(cmd.DumpMinFree))
		}
	case "provision":
		// создать бэкап клиенту с нуля (restic+env+скрипт+timer). Секреты в спуле 0600.
		if !strings.HasPrefix(cmd.RepoURL, "rest:") || cmd.Repopass == "" {
			postBackupResult(panelURL, token, cmd.ID, false, "нет repo_url/repopass")
			return
		}
		// оба значения helper пишет в env, который читают systemd и bash раннера
		if !backupRepoURLRe.MatchString(cmd.RepoURL) {
			postBackupResult(panelURL, token, cmd.ID, false, "недопустимый адрес репозитория")
			return
		}
		if !backupSecretRe.MatchString(cmd.Repopass) {
			postBackupResult(panelURL, token, cmd.ID, false, "недопустимый пароль репозитория")
			return
		}
		if ok, why := backupHostAllowed(cmd.RepoURL); !ok {
			postBackupResult(panelURL, token, cmd.ID, false, why)
			return
		}
		if cmd.Mode != "include" && cmd.Mode != "exclude" {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестный режим")
			return
		}
		if !backupTimeRe.MatchString(cmd.Schedule) || len(cmd.Paths) == 0 {
			postBackupResult(panelURL, token, cmd.ID, false, "нет времени/путей")
			return
		}
		delay := cmd.Delay
		if delay == "" {
			delay = "1h"
		}
		ver := cmd.ResticVersion
		if ver == "" {
			ver = "0.18.1"
		}
		cacert := cmd.CacertB64
		if cacert == "" {
			cacert = "-"
		}
		lines = []string{
			"action=provision", "repo_url=" + cmd.RepoURL, "repopass=" + cmd.Repopass,
			"mode=" + cmd.Mode, "schedule=" + cmd.Schedule, "delay=" + delay,
			"restic_version=" + ver, "cacert_b64=" + cacert,
		}
		for _, p := range cmd.Paths {
			if !backupPathOK(p) {
				postBackupResult(panelURL, token, cmd.ID, false, "недопустимый путь: "+p)
				return
			}
			lines = append(lines, "path="+p)
		}
	case "to_https":
		// перевести бэкап с rest:http на TLS rest-server того же сервера бэкапов. Логин и адрес
		// helper берет из env ноды, панель шлет только порт и сертификат. Проверка по https
		// (restic snapshots) идет до переключения и на медленном канале занимает время
		lines, ok := toHTTPSLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неверный порт или сертификат")
			return
		}
		res, out := spoolInFor(backupReqDir, backupResDir, cmd.ID, lines, "backup-setup", 4*time.Minute)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "deploy_server", "update_image", "provision_client", "provision_new", "deploy_tls_front", "get_cert", "get_client_creds", "allow_tls", "mirror_allow":
		// команды бэкап-СЕРВЕРА → отдельный спул bsrv-req
		lines, ok := backupServerLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неверные параметры провижининга")
			return
		}
		wait := 90 * time.Second
		switch cmd.Action {
		case "deploy_server":
			wait = 11 * time.Minute
		case "deploy_tls_front":
			wait = 4 * time.Minute
		}
		res, out := spoolInFor(bsrvReqDir, bsrvResDir, cmd.ID, lines, "backupserver-setup", wait)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "timesync":
		// синхронизация времени → отдельный спул tsync-req. panel_url отдаём helper'у для
		// HTTP-фолбэка (шаг часов по времени панели, если исходящий NTP закрыт).
		res, out := spoolTimesyncRequest(cmd.ID, []string{"action=sync", "panel_url=" + panelURL})
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "disk_fix":
		// "Освободить" из разбора места: спул du-req, исполняет root-helper diskusage-setup.
		lines, ok := diskFixLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестное действие или параметры")
			return
		}
		// docker builder prune по кэшу в десятки ГБ идет минутами: run ждем дольше
		wait := 2 * time.Minute
		if cmd.Mode == "run" {
			wait = 15 * time.Minute
		}
		res, out := spoolInFor(duReqDir, duResDir, cmd.ID, lines, "diskusage-setup", wait)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "unit_fix":
		// упавший юнит systemd: перезапустить или сбросить отметку. Root-helper units-setup
		// трогает юнит, только если тот упал прямо сейчас; restart oneshot-юнита (certbot и
		// т.п.) идет до конца задания, поэтому ждем дольше обычного.
		lines, ok := unitFixLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестное действие или юнит")
			return
		}
		res, out := spoolInFor(unitsReqDir, unitsResDir, cmd.ID, lines, "units-setup", 6*time.Minute)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "mirror":
		// резервный сервер бэкапов: список того, что копировать, или забрать сейчас. Удалить
		// копию, сменить адрес или ключ уже известного основного панель отсюда не может - это
		// команды root на самом резервном
		lines, ok := mirrorLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неверный список копий")
			return
		}
		res, out := spoolInFor(mirrorReqDir, mirrorResDir, cmd.ID, lines, "mirror-setup", 2*time.Minute)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "autoban":
		// автобан сканеров: режим (on/watch/off), разбан адреса или белый список панели. Забанить
		// панель не может - банит сам helper autoban-setup по логам ноды
		lines, ok := autobanLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестное действие или адрес")
			return
		}
		res, out := spoolInFor(autobanReqDir, autobanResDir, cmd.ID, lines, "autoban-setup", 2*time.Minute)
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	case "unit_journal":
		// журнал юнита, всей системы или ядра - только чтение. Helper units-setup 0.4 отдает
		// текст сжатым в base64 одной строкой; панели - текстом, хвост в пределах ее лимита
		lines, ok := unitJournalLines(cmd)
		if !ok {
			postBackupResult(panelURL, token, cmd.ID, false, "неизвестный юнит")
			return
		}
		res, out := spoolInFor(unitsReqDir, unitsResDir, cmd.ID, lines, "units-setup", 90*time.Second)
		if res {
			text, err := unpackJournal(out)
			if err != nil {
				res, out = false, "journal: "+err.Error()
			} else {
				// в журнале бывают пароли: sudo с командой целиком, строки приложений
				out = tailText(scrubLog(text), journalMaxOut)
			}
		}
		postBackupResult(panelURL, token, cmd.ID, res, out)
		return
	default:
		postBackupResult(panelURL, token, cmd.ID, false, "неизвестное действие")
		return
	}
	ok, output := spoolBackupRequest(cmd.ID, lines)
	postBackupResult(panelURL, token, cmd.ID, ok, output)
}

// backupServerLines валидирует и строит строки запроса для бэкап-сервера.
func backupServerLines(cmd backupCommand) ([]string, bool) {
	switch cmd.Action {
	case "deploy_server":
		// поднять rest-server с нуля; порт валидируем тут же (helper проверит ещё раз)
		if cmd.Port < 1024 || cmd.Port > 65535 {
			return nil, false
		}
		lines := []string{"action=deploy_server", fmt.Sprintf("port=%d", cmd.Port)}
		if cmd.StorageMount != "" {
			if !backupStorageMountOK(cmd.StorageMount) {
				return nil, false
			}
			lines = append(lines, "storage_mount="+cmd.StorageMount)
		}
		return lines, true
	case "update_image":
		// обновить образ rest-server до зашитого в helper — параметров нет
		return []string{"action=update_image"}, true
	case "provision_client", "provision_new":
		if !backupRepoNameOK(cmd.Name) || !backupIPOK(cmd.ClientIP) {
			return nil, false
		}
		// пароль репозитория root на сервере бэкапов пишет в env очистки и каждую ночь выполняет
		// его через source; hpass идет в htpasswd и в адрес репозитория клиента
		if !backupHpassRe.MatchString(cmd.Hpass) || !backupSecretRe.MatchString(cmd.Repopass) {
			return nil, false
		}
		return []string{
			"action=" + cmd.Action, "name=" + cmd.Name, "hpass=" + cmd.Hpass,
			"repopass=" + cmd.Repopass, "client_ip=" + cmd.ClientIP,
			fmt.Sprintf("keep_last=%d", cmd.KeepLast), fmt.Sprintf("keep_daily=%d", cmd.KeepDaily),
			fmt.Sprintf("keep_weekly=%d", cmd.KeepWeekly), fmt.Sprintf("keep_monthly=%d", cmd.KeepMonthly),
		}, true
	case "deploy_tls_front":
		if !backupIPOK(cmd.SanIP) {
			return nil, false
		}
		return []string{"action=deploy_tls_front", "san_ip=" + cmd.SanIP, "san_dns=" + cmd.SanDNS}, true
	case "get_cert":
		return []string{"action=get_cert"}, true
	case "get_client_creds":
		if !backupRepoNameOK(cmd.Name) {
			return nil, false
		}
		return []string{"action=get_client_creds", "name=" + cmd.Name}, true
	case "allow_tls":
		// открыть TLS-порт клиенту, который переходит с http на https
		if !backupIPOK(cmd.ClientIP) {
			return nil, false
		}
		return []string{"action=allow_tls", "client_ip=" + cmd.ClientIP}, true
	case "mirror_allow":
		// резервному можно читать эти репозитории (пустой список - доступ убрать). Ключ только
		// ed25519 одной строкой: он уходит в authorized_keys пользователя только для чтения
		if !backupRepoNameOK(cmd.Name) || len(cmd.Repos) > 500 {
			return nil, false
		}
		lines := []string{"action=mirror_allow", "name=" + cmd.Name}
		if len(cmd.Repos) > 0 {
			if !backupIPOK(cmd.ClientIP) || !mirrorPubKeyOK(cmd.PubKey) {
				return nil, false
			}
			lines = append(lines, "client_ip="+cmd.ClientIP, "pubkey="+cmd.PubKey)
		}
		for _, r := range cmd.Repos {
			if !backupRepoNameOK(r) {
				return nil, false
			}
			lines = append(lines, "repo="+r)
		}
		return lines, true
	}
	return nil, false
}

// mirrorPubKeyOK - ключ резервного: "ssh-ed25519 <68 символов base64>", ничего больше (опции
// authorized_keys или второй ключ в той же строке не пройдут)
func mirrorPubKeyOK(s string) bool {
	b, ok := strings.CutPrefix(s, "ssh-ed25519 ")
	if !ok || len(b) != 68 {
		return false
	}
	for _, r := range b {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '+' || r == '/') {
			return false
		}
	}
	return true
}

// mirrorHostKeyOK - ключ хоста основного сервера, который резервный запомнит: тип и base64
func mirrorHostKeyOK(s string) bool {
	t, b, ok := strings.Cut(s, " ")
	if !ok || len(b) < 20 || len(b) > 2000 {
		return false
	}
	switch t {
	case "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa":
	default:
		return false
	}
	for i, r := range b {
		if r == '=' && i >= len(b)-3 {
			continue
		}
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '+' || r == '/') {
			return false
		}
	}
	return true
}

// mirrorHostOK - адрес основного: IP или имя DNS
func mirrorHostOK(s string) bool {
	if backupIPOK(s) {
		return true
	}
	if s == "" || len(s) > 253 || s[0] == '-' || s[0] == '.' {
		return false
	}
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '.' || r == '-') {
			return false
		}
	}
	return true
}

// mirrorLines - запрос helper'у mirror-setup. Mode set: по строке на основной сервер
// "source=<имя> <адрес> <порт> <тип ключа> <ключ> <репо,репо|->", pull: забрать сейчас
func mirrorLines(cmd backupCommand) ([]string, bool) {
	switch cmd.Mode {
	case "pull":
		return []string{"action=pull"}, true
	case "set":
	default:
		return nil, false
	}
	if len(cmd.Sources) > 200 {
		return nil, false
	}
	lines := []string{"action=set"}
	seen := map[string]bool{}
	for _, src := range cmd.Sources {
		if !backupRepoNameOK(src.Name) || seen[src.Name] || !mirrorHostOK(src.Host) ||
			src.Port < 1 || src.Port > 65535 || !mirrorHostKeyOK(src.HostKey) || len(src.Repos) > 500 {
			return nil, false
		}
		seen[src.Name] = true
		repos := "-"
		for _, r := range src.Repos {
			if !backupRepoNameOK(r) {
				return nil, false
			}
		}
		if len(src.Repos) > 0 {
			repos = strings.Join(src.Repos, ",")
		}
		lines = append(lines, fmt.Sprintf("source=%s %s %d %s %s", src.Name, src.Host, src.Port, src.HostKey, repos))
	}
	return lines, true
}

// toHTTPSLines - запрос helper'у клиента "перейти на https": порт TLS rest-server и его
// сертификат одной строкой base64 (спул режет переводы строк).
func toHTTPSLines(cmd backupCommand) ([]string, bool) {
	if cmd.Port < 1 || cmd.Port > 65535 || cmd.CacertB64 == "" || len(cmd.CacertB64) > 16384 {
		return nil, false
	}
	for _, r := range cmd.CacertB64 {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '+' || r == '/' || r == '=') {
			return nil, false
		}
	}
	return []string{"action=to_https", fmt.Sprintf("port=%d", cmd.Port), "cacert_b64=" + cmd.CacertB64}, true
}

// Секреты и адрес бэкапа уходят в env-файлы, которые читают systemd (EnvironmentFile) и bash
// (source) - на клиенте от bx231, на сервере бэкапов от root. Пропускаем только символы, которые
// ни тот, ни другой не трактуют: кавычка, $ или ; в пароле выполнялись там как команда.
// Те же правила в backup-setup.sh (secret_ok, repo_url_ok) и backupserver-setup.sh (hpass_ok)
var (
	backupSecretRe  = regexp.MustCompile(`^[A-Za-z0-9+/=_.,:@%-]{8,256}$`)
	backupHpassRe   = regexp.MustCompile(`^[A-Za-z0-9._~-]{8,128}$`)
	backupRepoURLRe = regexp.MustCompile(`^rest:https?://([A-Za-z0-9._-]+:[A-Za-z0-9._%+=-]+@)?([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?(/[A-Za-z0-9._-]+)*/?$`)
)

// backupAllowFile - серверы бэкапов, куда нода вообще может слать данные. Пишет root (руками
// или ансиблом), первый провижининг записывает туда свой сервер. Решает helper: агент только
// заранее отказывает с понятной причиной, если файл есть и сервера в нем нет
var backupAllowFile = "/etc/kervax/backup-allow"

func backupHostAllowed(repoURL string) (bool, string) {
	u, err := url.Parse(strings.TrimPrefix(repoURL, "rest:"))
	if err != nil || u.Hostname() == "" {
		return false, "недопустимый адрес репозитория"
	}
	b, err := os.ReadFile(backupAllowFile)
	if err != nil {
		return true, "" // файла нет или он не читается: решит helper
	}
	host := u.Hostname()
	for _, ln := range strings.Split(string(b), "\n") {
		if i := strings.IndexByte(ln, '#'); i >= 0 {
			ln = ln[:i]
		}
		if strings.TrimSpace(ln) == host {
			return true, ""
		}
	}
	return false, "сервер бэкапов " + host + " не в " + backupAllowFile + " на ноде: добавить его можно только от root на самой ноде"
}

// backupNameOK — имя клиента/репо: hostname-безопасные символы.
func backupNameOK(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' ||
			r == '.' || r == '_' || r == '-') {
			return false
		}
	}
	return true
}

// backupRepoNameOK - имя репозитория на сервере бэкапов: это каталог рядом с .htpasswd, так что
// без ".", ".." и без точки или дефиса в начале (как valid_name в backupserver-setup.sh)
func backupRepoNameOK(s string) bool {
	return backupNameOK(s) && len(s) <= 128 && s[0] != '.' && s[0] != '-'
}

// dumpDirOK — абсолютный путь под каталог дампов: только безопасные символы и не системный
// каталог. Путь уходит в mkdir/ротацию/rm от root в helper: /var/lib в роли каталога дампов
// оборачивался chmod 0700 /var/lib и rm -rf /var/lib/mysql. Проверку на «/» и «..» делает
// вызывающий; helper валидирует всё повторно (dump_sys_dir и владельцы каталогов пути).
func dumpDirOK(s string) bool {
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' ||
			r == '.' || r == '_' || r == '-' || r == '/') {
			return false
		}
	}
	return !dumpSysDir(s)
}

// dumpSysDir - системные каталоги, куда дампы не кладем (тот же список в dump_sys_dir helper'а)
func dumpSysDir(s string) bool {
	p := strings.TrimRight(s, "/") + "/"
	switch p {
	case "/", "/var/", "/home/":
		return true
	}
	for _, pre := range []string{
		"/bin/", "/boot/", "/dev/", "/etc/", "/lib", "/proc/", "/root/", "/run/", "/sbin/", "/snap/",
		"/sys/", "/tmp/", "/usr/", "/var/tmp/", "/var/lib/", "/var/log/", "/var/cache/", "/var/spool/",
		"/var/run/", "/var/lock/", "/var/mail/",
	} {
		if strings.HasPrefix(p, pre) {
			return true
		}
	}
	return false
}

// backupIPOK — IPv4/IPv6-подобная строка (helper валидирует повторно).
func backupIPOK(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'f' || r >= 'A' && r <= 'F' || r == '.' || r == ':') {
			return false
		}
	}
	return true
}

// spoolBackupRequest — запрос в спул клиента (backup-req/res).
func spoolBackupRequest(cmdID int, lines []string) (bool, string) {
	return spoolIn(backupReqDir, backupResDir, cmdID, lines, "backup-setup")
}

var backupStorageMountRe = regexp.MustCompile(`^(?:/[A-Za-z0-9._-]+)+$`)

func backupStorageMountOK(mount string) bool {
	return mount == "/" || (len(mount) <= 512 && backupStorageMountRe.MatchString(mount) && filepath.Clean(mount) == mount)
}

// spoolTimesyncRequest — запрос в спул синхронизации времени (tsync-req/res).
func spoolTimesyncRequest(cmdID int, lines []string) (bool, string) {
	return spoolIn(tsyncReqDir, tsyncResDir, cmdID, lines, "timesync-setup")
}

// diskFixActions - что панель может запустить из разбора места. Тот же список знает
// helper; разрешено ли действие на этой ноде, решает он по /etc/kervax/fix.conf.
var diskFixActions = map[string]bool{
	"journal": true, "rotated-logs": true, "apt-cache": true, "dnf-cache": true,
	"coredumps": true, "crash-reports": true, "docker-dangling": true,
	"docker-build-cache": true, "container-log": true,
	// не удаляет, а разбирает раздел ниже 75%, на который helper сам не смотрит
	"analyze": true,
}

// diskMountOK - раздел для разбора: абсолютный путь из букв, цифр и /._- без "..". helper
// еще раз сверит его со списком своих разделов (df), чужой путь там не пройдет.
func diskMountOK(m string) bool {
	if m == "" || m[0] != '/' || len(m) > 256 || strings.Contains(m, "..") || strings.Contains(m, "//") {
		return false
	}
	for _, c := range m {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || strings.ContainsRune("/._-", c)) {
			return false
		}
	}
	return true
}

// diskFixLines - строки запроса в спул du-req. Только известное действие и режим; у лога
// контейнера - имя по белому списку символов, путь к логу helper берет у docker сам.
func diskFixLines(cmd backupCommand) ([]string, bool) {
	if !diskFixActions[cmd.Name] || (cmd.Mode != "preview" && cmd.Mode != "run") {
		return nil, false
	}
	if cmd.Name == "analyze" {
		if cmd.Mode != "run" || !diskMountOK(cmd.Mount) {
			return nil, false
		}
		return []string{"action=analyze", "mode=run", "mount=" + cmd.Mount}, true
	}
	lines := []string{"action=" + cmd.Name, "mode=" + cmd.Mode}
	if cmd.Name == "container-log" {
		c := cmd.Container
		if !backupNameOK(c) || !(c[0] >= 'a' && c[0] <= 'z' || c[0] >= 'A' && c[0] <= 'Z' || c[0] >= '0' && c[0] <= '9') {
			return nil, false
		}
		lines = append(lines, "container="+c)
	}
	return lines, true
}

// unitFixLines - запрос helper'у units-setup: op=restart|reset и имя юнита. Имя проверяется
// здесь и еще раз в helper'е: буквы, цифры, @._:- и \ (так systemd экранирует имена
// mount-юнитов), тип - из тех, что умеют падать.
func unitFixLines(cmd backupCommand) ([]string, bool) {
	if cmd.Mode != "restart" && cmd.Mode != "reset" {
		return nil, false
	}
	u := cmd.Name
	if u == "" || len(u) > 200 || u[0] == '-' {
		return nil, false
	}
	for _, c := range u {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || strings.ContainsRune("@._:-\\", c)) {
			return nil, false
		}
	}
	dot := strings.LastIndex(u, ".")
	if dot <= 0 {
		return nil, false
	}
	switch u[dot+1:] {
	case "service", "socket", "timer", "mount", "automount", "swap", "path":
	default:
		return nil, false
	}
	return []string{"op=" + cmd.Mode, "unit=" + u}, true
}

// autobanLines - запрос helper'у autoban-setup. Mode: on/watch/off - режим; unban - снять бан
// с адреса Name; allow - белый список панели целиком, в Paths строки "сеть подпись". Адреса и
// сети разбираются здесь и еще раз в helper'е, подпись - без управляющих символов, до 40 знаков.
func autobanLines(cmd backupCommand) ([]string, bool) {
	switch cmd.Mode {
	case "on", "watch", "off":
		return []string{"op=mode", "mode=" + cmd.Mode}, true
	case "unban":
		ip := net.ParseIP(cmd.Name)
		if ip == nil {
			return nil, false
		}
		return []string{"op=unban", "ip=" + ip.String()}, true
	case "allow":
		if len(cmd.Paths) > 2000 {
			return nil, false
		}
		lines := []string{"op=allow"}
		for _, p := range cmd.Paths {
			c, label, _ := strings.Cut(strings.TrimSpace(p), " ")
			if _, _, err := net.ParseCIDR(c); err != nil && net.ParseIP(c) == nil {
				return nil, false
			}
			label = strings.Map(func(r rune) rune {
				if r < 0x20 || r == 0x7f || r == '"' || r == '\\' {
					return -1
				}
				return r
			}, strings.TrimSpace(label))
			if rs := []rune(label); len(rs) > 40 {
				label = string(rs[:40])
			}
			lines = append(lines, strings.TrimSpace("net="+c+" "+label))
		}
		return lines, true
	}
	return nil, false
}

// journalMaxOut - сколько текста журнала отдавать панели: она принимает до 100 000 символов
const journalMaxOut = 90_000

// unitJournalLines - запрос helper'у units-setup на чтение журнала. Юнит проверяется так же,
// как для перезапуска; _all - весь журнал, _kernel - ядро. Числа helper еще раз зажимает сам.
func unitJournalLines(cmd backupCommand) ([]string, bool) {
	u := cmd.Name
	if u != "_all" && u != "_kernel" {
		if _, ok := unitFixLines(backupCommand{Mode: "restart", Name: u}); !ok {
			return nil, false
		}
	}
	since := min(max(cmd.Since, 1), 10080)
	n := cmd.Lines
	if n <= 0 {
		n = 300
	}
	n = min(max(n, 10), 1000)
	prio := cmd.Prio
	if prio != "err" && prio != "warning" {
		prio = "info"
	}
	return []string{"op=journal", "unit=" + u, fmt.Sprintf("since=%d", since), fmt.Sprintf("lines=%d", n),
		"prio=" + prio}, true
}

// unpackJournal - base64 от gzip, как его пишет helper, в текст (не больше 4 МБ)
func unpackJournal(s string) (string, error) {
	raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(s))
	if err != nil {
		return "", err
	}
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil {
		return "", err
	}
	defer zr.Close()
	b, err := io.ReadAll(io.LimitReader(zr, 4<<20))
	if err != nil {
		return "", err
	}
	return strings.ToValidUTF8(string(b), "?"), nil
}

// tailText - последние max байт текста с начала строки: в журнале важнее свежее
func tailText(s string, limit int) string {
	if len(s) <= limit {
		return s
	}
	s = s[len(s)-limit:]
	if i := strings.IndexByte(s, '\n'); i >= 0 && i < len(s)-1 {
		s = s[i+1:]
	}
	return strings.ToValidUTF8(s, "")
}

// spoolIn — атомарно кладёт запрос в <reqDir> и ждёт ответ в <resDir>. Файл 0600:
// запросы могут нести секреты (repopass/hpass), процессор их сразу удаляет.
func spoolIn(reqDir, resDir string, cmdID int, lines []string, helper string) (bool, string) {
	return spoolInFor(reqDir, resDir, cmdID, lines, helper, 90*time.Second)
}

// spoolInFor - то же с заданным ожиданием ответа (долгие действия helper'а).
func spoolInFor(reqDir, resDir string, cmdID int, lines []string, helper string, wait time.Duration) (bool, string) {
	// helper читает запрос построчно key=value, и последняя строка с ключом побеждает: перевод
	// строки внутри значения (пароля, адреса) дописал бы в запрос свои ключи, вплоть до action
	for _, ln := range lines {
		if strings.ContainsAny(ln, "\r\n\x00") {
			return false, "недопустимый символ в параметрах запроса"
		}
	}
	reqID := fmt.Sprintf("%d-%d", cmdID, time.Now().UnixNano())
	tmp := filepath.Join(reqDir, reqID+".tmp")
	req := filepath.Join(reqDir, reqID+".req")
	res := filepath.Join(resDir, reqID+".res")
	body := strings.Join(lines, "\n") + "\n"
	if err := os.WriteFile(tmp, []byte(body), 0o600); err != nil {
		// недописанный .tmp не оставляем: helper его не разбирает, а его path-юнит
		// (DirectoryNotEmpty) перезапускался на нем до start-limit, и запросы висели до
		// ручного reset-failed; к тому же в нем могут быть секреты запроса
		os.Remove(tmp)
		return false, "спул недоступен (" + helper + " не установлен?)"
	}
	if err := os.Rename(tmp, req); err != nil { // атомарно → процессор не увидит недописанный
		os.Remove(tmp)
		return false, "не удалось поставить запрос в спул"
	}
	deadline := time.Now().Add(wait)
	for time.Now().Before(deadline) {
		if b, err := os.ReadFile(res); err == nil {
			// res-каталоги бэкапа с backup-setup 0.43 и backupserver-setup 0.36 - 0750: удалить
			// ответ агент там не может, его убирает root через 10 минут. В остальных спулах удаляет
			os.Remove(res)
			ok := false
			out := ""
			for _, ln := range strings.Split(string(b), "\n") {
				if v, found := strings.CutPrefix(ln, "ok="); found {
					ok = strings.TrimSpace(v) == "true"
				} else if v, found := strings.CutPrefix(ln, "output="); found {
					out = strings.TrimSpace(v)
				}
			}
			return ok, out
		}
		time.Sleep(400 * time.Millisecond)
	}
	os.Remove(req)
	return false, "процессор не ответил (таймаут; установлен ли " + helper + "?)"
}

func postBackupResult(panelURL, token string, id int, ok bool, output string) {
	postCmdResult(panelURL, token, "backup-result", id, ok, output)
}

// panelURLOK - панель только по https: токен сервера уходит в каждом запросе, а с ним панель
// присылает и пароли бэкапа. http допустим лишь на самой ноде (стенд на localhost)
func panelURLOK(raw string) error {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" {
		return fmt.Errorf("адрес панели %q не разобрать", raw)
	}
	switch u.Scheme {
	case "https":
		return nil
	case "http":
		h := u.Hostname()
		if strings.EqualFold(h, "localhost") || net.ParseIP(h).IsLoopback() {
			return nil
		}
		return fmt.Errorf("адрес панели %s по http: токен ушел бы открытым текстом, нужен https://", raw)
	}
	return fmt.Errorf("адрес панели %s: нужен https://", raw)
}

func readConfig(path string) (url, token string) {
	f, err := os.Open(path)
	if err != nil {
		fmt.Fprintf(os.Stderr, "kervax-agent: не открыть конфиг %s: %v\n", path, err)
		os.Exit(1)
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		switch strings.TrimSpace(k) {
		case "url":
			url = strings.TrimSpace(v)
		case "token":
			token = strings.TrimSpace(v)
		case "docker_host": // где читать Docker: unix-путь или tcp://host:port
			if h := strings.TrimSpace(v); h != "" {
				dockerHost = h
			}
		case "proxy": // прокси до панели (см. panelProxy)
			panelProxyRaw = strings.TrimSpace(v)
		case "connect": // адрес подключения к панели (см. panelDial)
			panelConnect.Store(parseConnect(v))
		case "kube_config": // путь к kube.json выделенного SA
			if h := strings.TrimSpace(v); h != "" {
				kubeConfigPath = h
			}
		}
	}
	return
}

func send(url, token string, r report) (config, error) {
	// wall-clock ставим прямо перед отправкой (не в collect): так панельный сдвиг = только
	// сетевая задержка, а не «collect занял 2с». Порог алерта её с запасом перекрывает.
	r.ClockUnix = time.Now().Unix()
	r.Draining = tasks.isDraining()
	r.Trial, r.TrialFrom = trialState()
	raw, err := json.Marshal(r)
	if err != nil {
		return config{}, fmt.Errorf("отчет не собрать: %w", err)
	}
	// Тело сжимаем: DPI рубит соединение по счётчику отданных байт (~16-24 КБ,
	// см. panelTransport). Отчёт в 13 КБ ужимается примерно до 2 КБ, самый жирный
	// в парке (96 КБ) — до ~15 КБ, то есть запас остаётся даже там. Панель понимает
	// и несжатое тело, так что при сбое упаковки просто шлём как раньше.
	body, enc := raw, ""
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, werr := zw.Write(raw); werr == nil && zw.Close() == nil {
		body, enc = buf.Bytes(), "gzip"
	}
	endpoint := strings.TrimRight(url, "/") + "/api/agent/report"
	mkReq := func() (*http.Request, error) {
		req, err := http.NewRequest("POST", endpoint, bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		if enc != "" {
			req.Header.Set("Content-Encoding", enc)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		return req, nil
	}
	req, err := mkReq()
	if err != nil {
		return config{}, err
	}
	resp, err := reportClient.Do(req)
	if err != nil {
		// Один ретрай на свежем соединении: разовые обрывы случаются и без DPI.
		if req2, err2 := mkReq(); err2 == nil {
			resp, err = reportClient.Do(req2)
		}
	}
	if err != nil {
		return config{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return config{}, fmt.Errorf("панель ответила %d", resp.StatusCode)
	}
	return readConfigReply(resp.Body)
}

// Настоящий ответ - десятки КБ. Без предела испорченный ответ целиком лег бы в память агента
const configReplyMax = 16 << 20

// readConfigReply - ответ панели на отчет. 200 с чужой страницей (прокси, заглушка провайдера) или
// оборванный - не принятый отчет: иначе агент месяцами слал бы их в пустоту, а страж по результату
// (maxSilence) молчал. Поле незнакомого типа - не повод: панель любой версии отвечает объектом, и
// остальные поля из него берутся.
func readConfigReply(r io.Reader) (config, error) {
	var c config
	err := json.NewDecoder(io.LimitReader(r, configReplyMax)).Decode(&c)
	var te *json.UnmarshalTypeError
	if errors.As(err, &te) && te.Field != "" {
		err = nil
	}
	if err != nil {
		return config{}, fmt.Errorf("ответ панели не разобрать: %w", err)
	}
	return c, nil
}

// sdNotify — уведомление systemd через $NOTIFY_SOCKET (raw, без внешних зависимостей).
// No-op, если сокета нет (юнит не Type=notify) → бинарь безопасно работает и под старым
// юнитом (Type=simple): READY/WATCHDOG просто игнорируются.
// Транспорт для связи с панелью. Два обязательных свойства, оба выстраданы:
//
//  1. HTTP/1.1, без HTTP/2. У h2 соединение мультиплексировано и живёт долго; если
//     путь до панели обрывается молча (правило фаервола, NAT, рестарт прокси), клиент
//     этого не замечает и продолжает писать в мёртвое соединение — каждый запрос ждёт
//     полный таймаут и падает, и так до перезапуска процесса. На HTTP/1.1 Go ловит
//     разрыв сразу и сам повторяет запрос на свежем соединении.
//  2. Отчёты идём БЕЗ keep-alive — соединение на отчёт. У провайдеров с DPI (РФ)
//     соединение убивается по счётчику ОТДАННЫХ вверх байт: замерено на ноде за DPI,
//     до 18 КБ ответ за 0.1 с, с 32 КБ — глухо; три отчёта подряд в одном соединении
//     умирают на втором, те же три в разных проходят все. Причём умирает тихо: запрос
//     уходит, ответ не возвращается никогда, и агент продолжает писать в чёрную дыру.
//     Свежее соединение обнуляет счётчик, а тело вдобавок сжимаем (см. send).
//     Прежний комментарий винил ECMP — это была неверная догадка, замеры её не подтвердили.
var (
	reportTransport = panelTransport(false)
	reportClient    = &http.Client{Timeout: 15 * time.Second, Transport: reportTransport, CheckRedirect: authenticatedRedirect}
)

// Прокси до панели. Нужен ноде, чей адрес режут на пути к панели (IP в списке блокировок
// у провайдера панели): напрямую соединение встает, а ответ панели не доходит. Задается
// proxy= в конфиге (http://логин:пароль@хост:порт, https:// или socks5://), иначе берется
// HTTPS_PROXY/NO_PROXY окружения. Через него идет ВСЕ, что агент шлет в панель: отчеты,
// команды, результаты, манифест и OTA. Логин и пароль не печатаются нигде: в лог и в отчет
// попадает только хост:порт (proxyLabel).
var (
	panelProxyRaw string   // строка proxy= из конфига как есть
	panelProxyURL *url.URL // разобранная; nil - прокси из окружения или без него
)

func panelProxy(req *http.Request) (*url.URL, error) {
	if panelProxyURL != nil {
		return panelProxyURL, nil
	}
	return http.ProxyFromEnvironment(req)
}

// parseProxy проверяет proxy= из конфига. Текст ошибки без самой строки: в ней пароль,
// а ошибка уходит в журнал (url.Parse цитирует вход целиком).
func parseProxy(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, fmt.Errorf("proxy= не разобрать как URL (нужно http://логин:пароль@хост:порт)")
	}
	switch u.Scheme {
	case "http", "https", "socks5":
	default:
		return nil, fmt.Errorf("proxy=: схема %q не поддерживается (http, https, socks5)", u.Scheme)
	}
	if u.Hostname() == "" || (u.Path != "" && u.Path != "/") || u.RawQuery != "" {
		return nil, fmt.Errorf("proxy= должен быть вида %s://хост:порт", u.Scheme)
	}
	return u, nil
}

// proxyLabel - через что агент ходит в панель, без логина и пароля: "хост:порт" или "".
func proxyLabel(panelURL string) string {
	req, err := http.NewRequest("GET", panelURL, nil)
	if err != nil {
		return ""
	}
	u, err := panelProxy(req)
	if err != nil || u == nil {
		return ""
	}
	return u.Host
}

// panelClient - короткий запрос в панель тем же путем, что и отчет (прокси, без keep-alive)
func panelClient(timeout time.Duration) *http.Client {
	return &http.Client{Timeout: timeout, Transport: panelTransport(false), CheckRedirect: authenticatedRedirect}
}

// Authenticated requests can contain private reports or command results.
// Keep both the bearer token and the request body at the configured origin.
func authenticatedRedirect(req *http.Request, via []*http.Request) error {
	first := via[0]
	if first.Header.Get("Authorization") != "" &&
		(req.URL.Scheme != first.URL.Scheme || !strings.EqualFold(req.URL.Host, first.URL.Host)) {
		return http.ErrUseLastResponse
	}
	if len(via) >= 10 {
		return errors.New("stopped after 10 redirects")
	}
	return nil
}

// Штатная остановка. При перезагрузке и выключении systemd шлет агенту SIGTERM раньше, чем
// опускает сеть (юнит After=network-online.target), и агент успевает сказать панели "ухожу на
// перезагрузку": панель не поднимает "не на связи", пока сервер грузится, и алертит, только если
// он не вернулся (backend app/going_down.py). Жесткий reset и kernel panic сюда не доходят -
// для них все как раньше.
func goingDownLoop(panelURL, token string) {
	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
	<-ch
	kind := shutdownKind()
	if err := postGoingDown(panelURL, token, kind); err != nil {
		fmt.Fprintf(os.Stderr, "kervax-agent: панель не узнала об остановке (%s): %v\n", kind, err)
	}
	os.Exit(0)
}

// shutdownKind - почему остановили агента: reboot, poweroff, shutdown (система останавливается,
// цель не видна) или stop (остановили только агента: systemctl stop/restart). Спрашиваем systemd:
// у него в очереди задача reboot.target или poweroff.target. Шина при остановке может уже
// закрываться - тогда хватает состояния stopping, а если systemctl есть, но не ответил вовсе,
// система почти наверняка останавливается.
func shutdownKind() string {
	run := func(args ...string) (string, error) {
		ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
		defer cancel()
		cmd := exec.CommandContext(ctx, "systemctl", args...)
		cmd.Env = cleanEnv()
		out, err := childOut(cmd)
		return string(out), err
	}
	// не под systemd (контейнер, другой init) - спросить некого, считаем остановкой агента
	if _, err := os.Stat("/run/systemd/system"); err != nil {
		return "stop"
	}
	jobs, jerr := run("list-jobs", "--no-legend")
	// is-system-running выходит с ненулевым кодом на всем, кроме running, но состояние печатает
	state, _ := run("is-system-running")
	return kindFromSystemd(jobs, jerr == nil, state)
}

func kindFromSystemd(jobs string, jobsOK bool, state string) string {
	units := map[string]bool{}
	for _, ln := range strings.Split(jobs, "\n") {
		f := strings.Fields(ln)
		if len(f) >= 2 {
			units[f[1]] = true
		}
	}
	switch {
	case units["reboot.target"] || units["kexec.target"] || units["soft-reboot.target"]:
		return "reboot"
	case units["poweroff.target"] || units["halt.target"]:
		return "poweroff"
	case units["shutdown.target"] || strings.TrimSpace(state) == "stopping":
		return "shutdown"
	case !jobsOK && strings.TrimSpace(state) == "":
		return "shutdown"
	}
	return "stop"
}

func postGoingDown(panelURL, token, kind string) error {
	body, _ := json.Marshal(map[string]string{"kind": kind})
	req, err := http.NewRequest("POST", strings.TrimRight(panelURL, "/")+"/api/agent/going-down", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := panelClient(3 * time.Second).Do(req)
	if err != nil {
		return err
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("панель ответила %d", resp.StatusCode)
	}
	return nil
}

func panelTransport(keepAlive bool) *http.Transport {
	return &http.Transport{
		Proxy:                 panelProxy,
		DialContext:           panelDial,
		ForceAttemptHTTP2:     false,
		DisableKeepAlives:     !keepAlive,
		TLSHandshakeTimeout:   10 * time.Second,
		ResponseHeaderTimeout: 12 * time.Second,
		IdleConnTimeout:       60 * time.Second,
	}
}

// ---- Агент 2.56: адрес подключения к панели (GRE до панели) и замер "режут ли по объему" ----

// Адрес подключения к панели - connect= в конфиге, как у curl --resolve: TLS, SNI и проверка
// сертификата остаются на имени панели из url=, а TCP идет на этот адрес. Его пишет helper
// gre-setup, когда туннель до хоста панели поднят и панель через него отвечает: на канале, где
// DPI замораживает соединение после ~16 КБ, голый GRE проходит. Конфиг перечитывается раз в
// connectReread, так что helper ставит и снимает адрес без перезапуска агента. Панель по адресу
// не отвечает - агент идет напрямую, как раньше, и пробует адрес снова через connectRetry.
var (
	panelConnect     atomic.Value // string: адрес из connect=, "" - напрямую
	connectDownUntil atomic.Int64 // unix: до этого момента адрес считаем неотвечающим
	connectWarned    atomic.Bool
)

const (
	connectDialTimeout = 4 * time.Second
	connectRetry       = 2 * time.Minute
	connectReread      = 30 * time.Second
)

func connectAddr() string {
	v, _ := panelConnect.Load().(string)
	return v
}

// connectDown - адрес подключения задан, но сейчас агент ходит мимо него: не ответил
func connectDown() bool {
	return connectAddr() != "" && time.Now().Unix() < connectDownUntil.Load()
}

// parseConnect - адрес из connect=: только IP без порта. Имя резолвилось бы мимо туннеля, а
// порт всегда тот же, что у панели в url=
func parseConnect(raw string) string {
	ip := net.ParseIP(strings.Trim(strings.TrimSpace(raw), "[]"))
	if ip == nil {
		return ""
	}
	return ip.String()
}

// readConnect - только строка connect= из конфига: остальное агент перечитывает лишь при старте
func readConnect(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return connectAddr() // не прочитался - оставляем как было
	}
	defer f.Close()
	out := ""
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		k, v, ok := strings.Cut(strings.TrimSpace(sc.Text()), "=")
		if ok && strings.TrimSpace(k) == "connect" {
			out = parseConnect(v)
		}
	}
	return out
}

// panelDial - соединение до панели. Задан адрес подключения и он не помечен неотвечающим - на
// него, не вышло - как раньше, по имени. Только для самой панели: с proxy= транспорт звонит
// прокси, и адрес подключения тут ни при чем.
func panelDial(ctx context.Context, network, addr string) (net.Conn, error) {
	var d net.Dialer
	if c := connectAddr(); c != "" && addr == dialTarget && time.Now().Unix() >= connectDownUntil.Load() {
		_, port, _ := net.SplitHostPort(addr)
		cd := net.Dialer{Timeout: connectDialTimeout}
		conn, err := cd.DialContext(ctx, network, net.JoinHostPort(c, port))
		if err == nil {
			connectWarned.Store(false)
			return conn, nil
		}
		if ctx.Err() != nil {
			return nil, err // запрос отменили, адрес тут ни при чем
		}
		connectDownUntil.Store(time.Now().Add(connectRetry).Unix())
		if !connectWarned.Swap(true) {
			fmt.Fprintf(os.Stderr, "kervax-agent: панель не отвечает по адресу подключения %s (%v), иду напрямую\n", c, err)
		}
	}
	return d.DialContext(ctx, network, addr)
}

// connectWatch - helper gre-setup поставил или снял connect=: подхватываем без перезапуска
func connectWatch(cfgPath string) {
	for range time.Tick(connectReread) {
		c := readConnect(cfgPath)
		if c == connectAddr() {
			continue
		}
		panelConnect.Store(c)
		connectDownUntil.Store(0)
		connectWarned.Store(false)
		if c != "" {
			fmt.Printf("kervax-agent: в панель по адресу подключения %s\n", c)
		} else {
			fmt.Println("kervax-agent: в панель напрямую")
		}
	}
}

// Замер "режут ли соединение до панели по объему". На канале с DPI, который замораживает TCP
// после ~16 КБ, мелкое проходит, а большой ответ одним соединением не доходит никогда - ни ping,
// ни скорость скачивания с других адресов этого не показывают. Раз в netProbeEvery агент тянет с
// панели кусок netProbeSmall и кусок netProbeBig, каждый своим соединением, и шлет, сколько из последних
// netProbeKeep дошло: панель по этому подсказывает включить GRE до панели (backend app/gre.need).
// Замер идет тем же путем, что и все остальное, - через туннель, если он есть, и показывает, помог
// ли он; сменился путь - прежние замеры не в счет.
type netProbe struct {
	SmallOK int   `json:"small_ok"`
	SmallN  int   `json:"small_n"`
	BigOK   int   `json:"big_ok"`
	BigN    int   `json:"big_n"`
	BigKB   int   `json:"big_kb"`
	At      int64 `json:"at"`
}

const (
	netProbeSmall   = 8 << 10
	netProbeBig     = 100 << 10
	netProbeKeep    = 6
	netProbeEvery   = 30 * time.Minute
	netProbeFirst   = 3 * time.Minute
	netProbeTimeout = 20 * time.Second
)

var netProbeLatest atomic.Pointer[netProbe]

// probeOnce - дошли ли n байт с панели одним соединением за netProbeTimeout
func probeOnce(panelURL, token string, n int) bool {
	req, err := http.NewRequest("GET", fmt.Sprintf("%s/api/agent/probe?n=%d", strings.TrimRight(panelURL, "/"), n), nil)
	if err != nil {
		return false
	}
	req.Header.Set("Authorization", "Bearer "+token)
	// без сжатия: меряем, сколько байт проходит по проводу
	req.Header.Set("Accept-Encoding", "identity")
	resp, err := panelClient(netProbeTimeout).Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return false // старая панель ручки не знает: оба замера "не дошло", подсказки не будет
	}
	got, _ := io.Copy(io.Discard, io.LimitReader(resp.Body, int64(n)+1))
	return got == int64(n)
}

// probeRing - последние netProbeKeep замеров по одному пути (via - адрес подключения или "")
type probeRing struct {
	via        string
	small, big []bool
}

func (p *probeRing) add(via string, small, big bool, at int64) *netProbe {
	if via != p.via {
		p.via, p.small, p.big = via, nil, nil
	}
	keep := func(xs []bool, x bool) []bool {
		xs = append(xs, x)
		if len(xs) > netProbeKeep {
			xs = xs[len(xs)-netProbeKeep:]
		}
		return xs
	}
	p.small, p.big = keep(p.small, small), keep(p.big, big)
	out := &netProbe{SmallN: len(p.small), BigN: len(p.big), BigKB: netProbeBig >> 10, At: at}
	for _, ok := range p.small {
		if ok {
			out.SmallOK++
		}
	}
	for _, ok := range p.big {
		if ok {
			out.BigOK++
		}
	}
	return out
}

func netProbeLoop(panelURL, token string) {
	// не все ноды парка разом после выкладки: разброс по времени старта
	time.Sleep(netProbeFirst + time.Duration(time.Now().UnixNano()%int64(5*time.Minute)))
	var ring probeRing
	for {
		via := connectAddr()
		small := probeOnce(panelURL, token, netProbeSmall)
		big := probeOnce(panelURL, token, netProbeBig)
		netProbeLatest.Store(ring.add(via, small, big, time.Now().Unix()))
		time.Sleep(netProbeEvery)
	}
}

func sdNotify(state string) {
	sock := os.Getenv("NOTIFY_SOCKET")
	if sock == "" {
		return
	}
	name := sock
	if strings.HasPrefix(sock, "@") { // абстрактный сокет: '@' → NUL
		name = "\x00" + sock[1:]
	}
	conn, err := net.DialUnix("unixgram", nil, &net.UnixAddr{Name: name, Net: "unixgram"})
	if err != nil {
		return
	}
	defer conn.Close()
	conn.Write([]byte(state))
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == clockSyncedArg {
		clockSyncedMain() // помощник clockSynced (selfupdate.go)
		return
	}
	checkSwitched()
	cfgPath := "/etc/kervax-agent.conf"
	if len(os.Args) > 1 {
		cfgPath = os.Args[1]
	}
	// первым делом - проба самообновления: пробный процесс узнает, кого заменить, а штатный
	// считает сорвавшуюся пробу (selfupdate.go). И отметка часов этой загрузки для OTA.
	instKey = instanceKey(cfgPath)
	if self, err := selfExe(); err == nil {
		trialOnStart(self, instKey)
	}
	otaNow()
	otaAsked := time.Now()
	url, token := readConfig(cfgPath)
	if url == "" || token == "" {
		fmt.Fprintln(os.Stderr, "kervax-agent: в конфиге нужны url= и token=")
		os.Exit(1)
	}
	if err := panelURLOK(url); err != nil {
		fmt.Fprintln(os.Stderr, "kervax-agent:", err)
		os.Exit(1)
	}
	if panelProxyRaw != "" {
		pu, err := parseProxy(panelProxyRaw)
		if err != nil {
			fmt.Fprintln(os.Stderr, "kervax-agent:", err)
			os.Exit(1)
		}
		panelProxyURL = pu
	}
	agentProxy = proxyLabel(url)
	dialTarget = dialTargetFromURL(url)
	hostCPUModel = cpuModel()
	hostIsVM, hostVirt = detectVirt()
	if agentProxy != "" {
		fmt.Printf("kervax-agent %s → %s через прокси %s\n", version, url, agentProxy)
	} else if c := connectAddr(); c != "" {
		fmt.Printf("kervax-agent %s → %s по адресу подключения %s\n", version, url, c)
	} else {
		fmt.Printf("kervax-agent %s → %s\n", version, url)
	}
	cleanStaleParts()

	interval := 15 * time.Second
	prev := snap()
	time.Sleep(time.Second) // чтобы первый cpu%/сеть были осмысленными

	// Вотчдог цикла: если сбор/отправка зависли дольше maxCycle (наблюдалось на
	// busy-postgres-ноде — I/O-столл под давлением памяти/OOM в collect(), либо
	// Statfs на подвисшем маунте; таймаута у этих syscall'ов нет), агент навсегда
	// замолкал БЕЗ ошибки в логе. Тут выходим → systemd (Restart=always) поднимет
	// свежий процесс. 90с < offline_after (120с) → ложного «оффлайна» не будет.
	// быстрый опрос docker-команд — отдельно от метрик, чтобы restart/logs шли ~3с
	go commandLoop(url, token)
	// SIGTERM при перезагрузке: успеть сказать панели "ухожу", чтобы она не алертила "не на связи"
	go goingDownLoop(url, token)
	// DNS ноды меряем фоном со своим тактом: отчет уходит раз в 15 секунд, столько не нужно
	go dnsLoop(url)
	// обновления ОС раз в час, слушающие порты и адреса раз в 5 минут
	go osUpdLoop()
	go hostScanLoop()
	// пакеты и журнал установок раз в минуту (список перечитывается, только если менялся)
	go pkgLoop()
	// GRE до панели: helper ставит и снимает connect= в конфиге; замер "режут ли по объему"
	go connectWatch(cfgPath)
	go netProbeLoop(url, token)

	const maxCycle = 90 * time.Second
	kick := make(chan struct{}, 1)
	go func() {
		for {
			select {
			case <-kick:
			case <-time.After(maxCycle):
				fmt.Fprintf(os.Stderr,
					"kervax-agent: цикл завис >%s — перезапуск через systemd\n", maxCycle)
				os.Exit(1)
			}
		}
	}()

	// systemd Type=notify: сообщаем «готов». WATCHDOG=1 шлём с КАЖДОЙ итерации цикла — если
	// сбор/отправка зависли (Go-вотчдог однажды не сработал — см. инцидент с зависшим агентом),
	// systemd по WatchdogSec сам гасит и поднимает процесс. NOTIFY_SOCKET нет → no-op.
	sdNotify("READY=1")

	// Третий страж — ПО РЕЗУЛЬТАТУ, а не по «шевелится ли цикл». Тот же инцидент
	// 28.07: агент 11 часов исправно кормил оба вотчдога и держал соединение с панелью,
	// но отчёты до неё не доходили и ошибок в лог не писал; помог только ручной рестарт.
	// Прежние стражи ловят «цикл встал», а такое состояние для них выглядит здоровым.
	// Порог с большим запасом к интервалу отчётов: разовые сетевые сбои переживаем.
	//
	// Проверку держим В ОТДЕЛЬНОЙ ГОРУТИНЕ, а не в теле цикла: если цикл зависнет
	// где-то ВНУТРИ итерации, проверка в его начале просто не выполнится — ровно та
	// слепая зона, которую страж и закрывает (первая версия 1.86 на той ноде так
	// и не сработала: цикл жил, отчёты не доходили, страж ждал своей очереди).
	const maxSilence = 10 * time.Minute
	// время - от старта по монотонным часам: перевод часов на час вперед не "час без отчетов"
	lastOK := &atomic.Int64{}
	lastOK.Store(int64(time.Since(agentStart)))
	go func() {
		for range time.Tick(30 * time.Second) {
			if time.Since(agentStart)-time.Duration(lastOK.Load()) > maxSilence {
				fmt.Fprintf(os.Stderr,
					"kervax-agent: панель не приняла ни одного отчёта за %s — перезапуск через systemd\n",
					maxSilence)
				os.Exit(1)
			}
		}
	}()

	alive := func() { // «кик» Go-вотчдогу (быстрый путь, 90с): цикл жив
		select {
		case kick <- struct{}{}:
		default:
		}
	}
	for {
		sdNotify("WATCHDOG=1") // прогресс цикла для systemd-watchdog (юнит: WatchdogSec)
		alive()
		// слив перед exec самообновления закончен: отчет уже за новым процессом
		r, cur, cfg, err, ok := reportOnce(url, token, prev)
		if !ok {
			time.Sleep(time.Second)
			continue
		}
		prev = cur
		if err != nil {
			fmt.Fprintf(os.Stderr, "kervax-agent: отправка не удалась: %v\n", err)
		} else {
			lastOK.Store(int64(time.Since(agentStart))) // отчёт реально принят панелью
			trialReportOK()                             // проба, что продержалась, становится штатной
			pkgEvDrop(len(r.PkgEv))                     // события журнала дошли - из очереди их
			// пока часы в эту загрузку не подтверждены синхронизацией, раз в 15 минут спрашиваем
			// (selfupdate.go): иначе первый же откат часов синхронизацией сдвинул бы отметку на любую величину
			if !otaConfirmed.Load() && time.Since(otaAsked) > 15*time.Minute {
				otaAsked = time.Now()
				otaNow()
			}
			if cfg.WantPkgs && time.Now().Unix() >= pkgRetryAt.Load() && pkgUploading.CompareAndSwap(false, true) {
				go uploadPkgs(url, token)
			}
			if cfg.Interval > 0 {
				interval = time.Duration(cfg.Interval) * time.Second
			}
			// проба версии, которую панель больше не просит, лежала бы рядом с бинарем вечно
			if !updating.Load() {
				want := ""
				if cfg.Update != nil {
					want = cfg.Update.Version
				}
				dropStaleTrial(want)
			}
			// Панель просит обновиться? Ставим ТОЛЬКО подписанное и более новое.
			// Самообновление работает лишь если вшит пубключ (иначе фича выключена).
			// При успехе процесс заменяется через exec и сюда не возвращается.
			// В ОТДЕЛЬНОЙ горутине: на плохом канале докачка идёт кусками с повторами
			// и легко занимает больше 90с, а вотчдог считает такой цикл зависшим и
			// перезапускает агента — обновление не доходило и до половины. Флаг
			// updating страхует от параллельных попыток на каждом отчёте.
			if updatePubKeyB64 != "" && cfg.Update != nil &&
				cfg.Update.Version != "" && cfg.Update.Version != version &&
				updating.CompareAndSwap(false, true) {
				want := cfg.Update.Version
				prev, _ := rejectedVersion.Load().(string)
				retryAt, _ := updateRetryAt.Load().(time.Time)
				laterFor, _ := updateLaterFor.Load().(string)
				laterAt, _ := updateLaterAt.Load().(time.Time)
				ready, _ := updateLaterReady.Load().(func() bool)
				switch {
				case laterFor == want && time.Now().Before(laterAt) && (ready == nil || !ready()):
					// отказ этой версии с собственной паузой (laterError): ждем ее
					updating.Store(false)
				case prev == want:
					// эту версию мы отвергли ОКОНЧАТЕЛЬНО (подпись, sha, анти-откат) —
					// она сама себя не починит, тянуть её каждый цикл незачем
					updating.Store(false)
				case !retryAt.IsZero() && time.Now().Before(retryAt):
					// прошлая попытка сорвалась по временной причине: ждём паузу,
					// чтобы не долбить панель на каждом отчёте
					updating.Store(false)
				default:
					go func() {
						defer updating.Store(false)
						dlProgress.Store(false)
						uerr := selfUpdate(url, want)
						if uerr == nil {
							return // сюда не возвращаемся: процесс заменён через exec
						}
						fmt.Fprintf(os.Stderr, "kervax-agent: обновление отклонено: %v\n", uerr)
						lastUpdateError.Store(fmt.Sprintf("%s: %v", want, uerr))
						if isPermanent(uerr) {
							rejectedVersion.Store(want)
							return
						}
						var le laterError
						if errors.As(uerr, &le) {
							updateLaterFor.Store(want)
							updateLaterReady.Store(le.ready)
							updateLaterAt.Store(time.Now().Add(le.pause))
							return
						}
						// Временная беда — обрыв, 502, нет места. Повторим: недокачанное
						// сохранено, и следующая попытка продолжит с того же места. Если эта
						// что-то докачала, следующая начинается почти сразу.
						pause := updateRetryPause
						if dlProgress.Load() {
							pause = updateRetryQuick
						}
						updateRetryAt.Store(time.Now().Add(pause))
					}()
				}
			}
			// Локальные проверки сайтов: панель до них не дотягивается, и без этого
			// они висели бы «недоступен» навсегда. Идут в фоне, со своим тактом.
			runSiteProbes(cfg.SiteProbes)
			known := make(map[int]bool, len(cfg.SiteProbes))
			for _, sp := range cfg.SiteProbes {
				known[sp.ID] = true
			}
			siteKnown.Store(&known)
			runLinks(cfg.Links)
			// команды из очереди — в отдельных горутинах (не блокируем цикл/вотчдог)
			for _, c := range cfg.DockerCommands {
				c := c
				tasks.spawn(func() { runDockerCommand(url, token, c) })
			}
			for _, c := range cfg.KubeCommands {
				c := c
				tasks.spawn(func() { runKubeCommand(url, token, c) })
			}
			for _, c := range cfg.BackupCommands {
				c := c
				tasks.spawn(func() { runBackupCommand(url, token, c) })
			}
		}
		tasks.done()
		alive() // пауза между отчетами - не часть зависшего сбора
		time.Sleep(interval)
	}
}

// ---- Агент 2.26: что открыто, давление на ресурсы, сеть, обновления ОС ----

// listenSock - слушающий сокет ноды. Панель сверяет его снаружи: что реально открыто в интернет.
type listenSock struct {
	Proto string `json:"p"`  // tcp, tcp6, udp, udp6
	IP    string `json:"ip"` // адрес привязки: 0.0.0.0, :: или конкретный
	Port  int    `json:"port"`
	User  string `json:"u,omitempty"` // владелец сокета: имя из /etc/passwd или uid
}

// dockerPort - опубликованный порт контейнера (docker -p): какой контейнер стоит за портом хоста
type dockerPort struct {
	IP    string `json:"ip,omitempty"`
	Pub   int    `json:"pub"`
	Priv  int    `json:"priv"`
	Proto string `json:"proto,omitempty"`
}

// dstateInfo - процессы в состоянии D: ждут диск или сеть и не прерываются (подвисший NFS,
// умирающий диск, перегруженное хранилище). Число - снимок одного отчета: под тяжелым чтением в
// D все время кто-то есть, но каждый на миллисекунды. Зависшие (2.40) - отдельно, в Stuck.
type dstateInfo struct {
	N   int          `json:"n"`
	Top []dstateProc `json:"top,omitempty"`
	// 2.40: зависшие, как их видит ядро (hung_task): тот же процесс в D отчет за отчетом и ни
	// одного переключения контекста дольше dstateHungAfter. Пустой список - считали, зависших нет
	Stuck []dstateStuck `json:"stuck"`
	// /proc/sys/kernel/hung_task_detect_count (нет файла - nil) и на сколько он вырос за hungWindow
	Hung    *uint64 `json:"hung,omitempty"`
	HungNew uint64  `json:"hung_new,omitempty"`
}

type dstateProc struct {
	Comm string `json:"c"`
	N    int    `json:"n"`
}

type dstateStuck struct {
	PID   int    `json:"pid"`
	Comm  string `json:"comm"`
	Wchan string `json:"wchan,omitempty"` // где спит в ядре; чужой процесс без ptrace ядро не показывает
	Sec   int64  `json:"sec"`             // сколько висит без переключений
}

// fdInfo - открытые файлы системы против предела ядра (fs.file-max)
type fdInfo struct {
	Used uint64 `json:"used"`
	Max  uint64 `json:"max"`
}

// tcpRates - за секунду: отправлено сегментов и сколько из них ушло повторно (потери на пути),
// переполнения очереди accept (сервис не успевает принимать соединения), дропы conntrack
// (таблица забита - новые соединения теряются), входящие сегменты с ошибкой.
type tcpRates struct {
	Out        float64 `json:"out"`
	Retrans    float64 `json:"retrans"`
	InErrs     float64 `json:"in_errs"`
	ListenOvf  float64 `json:"listen_ovf"`
	ListenDrop float64 `json:"listen_drop"`
	CtDrop     float64 `json:"ct_drop"`
	// повторы SYN: подключения, на которые никто не ответил (торрент-клиент за VPN, мертвый
	// адрес, сканер). Входят в Retrans, но это не потери на пути - панель вычитает их (2.30+)
	SynRetrans float64 `json:"syn_retrans"`
	// 2.32: к кому уходят повторы, когда их много (retransPeers), и прирост повторов по всем
	// соединениям за тот же промежуток - панель считает долю главного получателя
	Peers      []tcpPeer `json:"peers,omitempty"`
	PeersTotal uint64    `json:"peers_total,omitempty"`
}

// tcpCtr - накопительные счетчики для tcpRates
type tcpCtr struct {
	ok, okExt, okCt                bool
	out, retrans, inErrs           uint64
	listenOvf, listenDrop, ctDrops uint64
	synRetrans                     uint64
}

// osUpdates - обновления ОС: нужна ли перезагрузка и с каких пор, ожидающие обновления (и
// сколько из них безопасности), когда последний раз обновлялись списки пакетов и работали
// автообновления. Считается фоном раз в час (apt -s занимает секунды).
type osUpdates struct {
	Reboot     bool     `json:"reboot,omitempty"`
	RebootTs   int64    `json:"reboot_ts,omitempty"`
	RebootPkgs []string `json:"reboot_pkgs,omitempty"`
	Kernel     string   `json:"kernel,omitempty"`
	KernelNew  string   `json:"kernel_new,omitempty"` // в /boot есть ядро новее работающего
	Updates    int      `json:"updates"`              // -1: неизвестно (не apt)
	Security   int      `json:"security"`
	UpdTs      int64    `json:"upd_ts,omitempty"`   // когда посчитаны
	AptTs      int64    `json:"apt_ts,omitempty"`   // последнее успешное apt update
	Unatt      string   `json:"unatt,omitempty"`    // on, off или none (unattended-upgrades нет)
	UnattTs    int64    `json:"unatt_ts,omitempty"` // последний прогон автообновлений
	Esm        bool     `json:"esm,omitempty"`      // Ubuntu Pro: подключен ESM Infra (его репозиторий в apt)
	Ts         int64    `json:"ts"`
}

// esmInfra - подключен ли ESM Infra Ubuntu Pro: pro attach кладет его репозиторий в
// sources.list.d (на 24.04 - deb822 .sources), pro disable убирает. Без подписки файла нет.
func esmInfra() bool {
	return esmInfraIn("/etc/apt/sources.list.d/ubuntu-esm-infra.list", "/etc/apt/sources.list.d/ubuntu-esm-infra.sources")
}

func esmInfraIn(paths ...string) bool {
	for _, p := range paths {
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		for _, l := range strings.Split(string(b), "\n") {
			l = strings.TrimSpace(l)
			if l != "" && !strings.HasPrefix(l, "#") && strings.Contains(l, "esm.ubuntu.com") {
				return true
			}
		}
	}
	return false
}

const maxListen = 150

// procNetAddr разбирает адрес из /proc/net/tcp: "0100007F:0035" или 32 hex-символа IPv6. Ядро
// пишет каждое 32-битное слово в порядке хоста: на x86 и arm64 это little-endian.
func procNetAddr(s string) (net.IP, int, bool) {
	host, portHex, ok := strings.Cut(s, ":")
	if !ok {
		return nil, 0, false
	}
	port, err := strconv.ParseUint(portHex, 16, 16)
	if err != nil {
		return nil, 0, false
	}
	b, err := hex.DecodeString(host)
	if err != nil || (len(b) != 4 && len(b) != 16) {
		return nil, 0, false
	}
	ip := make(net.IP, len(b))
	for i := 0; i+3 < len(b); i += 4 {
		ip[i], ip[i+1], ip[i+2], ip[i+3] = b[i+3], b[i+2], b[i+1], b[i]
	}
	return ip, int(port), true
}

// passwdNames - uid -> имя пользователя из /etc/passwd
func passwdNames() map[string]string {
	m := map[string]string{}
	b, err := os.ReadFile("/etc/passwd")
	if err != nil {
		return m
	}
	for _, line := range strings.Split(string(b), "\n") {
		f := strings.Split(line, ":")
		if len(f) > 2 && f[0] != "" {
			m[f[2]] = f[0]
		}
	}
	return m
}

// parseListen - слушающие сокеты из текста /proc/net/<proto>: TCP в LISTEN (0A), UDP
// несвязанные (07) с нулевым удаленным портом. Только loopback пропускаем: наружу он не виден.
func parseListen(proto, text string, users map[string]string, seen map[string]bool, out []listenSock) []listenSock {
	lines := strings.Split(text, "\n")
	for _, line := range lines[min(1, len(lines)):] {
		fl := strings.Fields(line)
		if len(fl) < 8 {
			continue
		}
		if strings.HasPrefix(proto, "tcp") && fl[3] != "0A" {
			continue
		}
		if strings.HasPrefix(proto, "udp") && (fl[3] != "07" || !strings.HasSuffix(fl[2], ":0000")) {
			continue
		}
		ip, port, ok := procNetAddr(fl[1])
		if !ok || port == 0 || ip.IsLoopback() {
			continue
		}
		key := proto + "|" + ip.String() + "|" + strconv.Itoa(port)
		if seen[key] {
			continue
		}
		seen[key] = true
		u := users[fl[7]]
		if u == "" {
			u = fl[7]
		}
		out = append(out, listenSock{Proto: proto, IP: ip.String(), Port: port, User: u})
		if len(out) >= maxListen {
			break
		}
	}
	return out
}

func collectListen(readFile func(string) ([]byte, error)) []listenSock {
	users := passwdNames()
	seen := map[string]bool{}
	out := []listenSock{}
	for _, proto := range []string{"tcp", "tcp6", "udp", "udp6"} {
		if len(out) >= maxListen {
			break
		}
		b, err := readFile("/proc/net/" + proto)
		if strings.HasSuffix(proto, "6") && errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil || len(b) == 0 {
			return nil
		}
		out = parseListen(proto, string(b), users, seen, out)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Port != out[j].Port {
			return out[i].Port < out[j].Port
		}
		return out[i].Proto+out[i].IP < out[j].Proto+out[j].IP
	})
	return out
}

// dockerPorts - только опубликованные на хосте порты контейнера, без повторов
func dockerPorts(ps []struct {
	IP          string
	PrivatePort int
	PublicPort  int
	Type        string
}) []dockerPort {
	var out []dockerPort
	seen := map[string]bool{}
	for _, p := range ps {
		if p.PublicPort <= 0 {
			continue
		}
		key := p.IP + "|" + strconv.Itoa(p.PublicPort) + "|" + p.Type
		if seen[key] {
			continue
		}
		seen[key] = true
		out = append(out, dockerPort{IP: p.IP, Pub: p.PublicPort, Priv: p.PrivatePort, Proto: p.Type})
	}
	return out
}

var cgnat = net.IPNet{IP: net.IPv4(100, 64, 0, 0), Mask: net.CIDRMask(10, 32)}

// publicIPs - публичные адреса интерфейсов: по ним панель проверяет порты снаружи, IPv6 отдельно
// (у него свой файрвол, и дыры там бывают свои). Частные, CGNAT (меш) и link-local не нужны.
func publicIPs() []string {
	ifs, err := net.Interfaces()
	if err != nil {
		return nil
	}
	var out []string
	for _, ifc := range ifs {
		if ifc.Flags&net.FlagUp == 0 || ifc.Flags&net.FlagLoopback != 0 {
			continue
		}
		addrs, err := ifc.Addrs()
		if err != nil {
			continue
		}
		for _, a := range addrs {
			ipn, ok := a.(*net.IPNet)
			if !ok {
				continue
			}
			ip := ipn.IP
			if !ip.IsGlobalUnicast() || ip.IsPrivate() || cgnat.Contains(ip) {
				continue
			}
			out = append(out, ip.String())
			if len(out) >= 8 {
				return out
			}
		}
	}
	return out
}

// readPSI - давление из /proc/pressure: доля времени, когда задачи ждали CPU, память или диск.
// Ключи вида mem_full_60: some - хоть кто-то ждал, full - ждали все, 10 и 60 - окно в секундах.
func readPSI() map[string]float64 {
	out := map[string]float64{}
	for _, r := range [][2]string{{"cpu", "cpu"}, {"memory", "mem"}, {"io", "io"}} {
		b, err := os.ReadFile("/proc/pressure/" + r[0])
		if err != nil {
			continue
		}
		for _, line := range strings.Split(string(b), "\n") {
			fl := strings.Fields(line)
			if len(fl) < 3 || (fl[0] != "some" && fl[0] != "full") {
				continue
			}
			for _, kv := range fl[1:] {
				k, v, ok := strings.Cut(kv, "=")
				if !ok || (k != "avg10" && k != "avg60") {
					continue
				}
				if x, err := strconv.ParseFloat(v, 64); err == nil {
					out[r[1]+"_"+fl[0]+"_"+strings.TrimPrefix(k, "avg")] = x
				}
			}
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// dstate - процессы в D из того же снимка /proc, что и топ процессов
func dstate(procs map[int]procSample) *dstateInfo {
	by := map[string]int{}
	n := 0
	for _, p := range procs {
		if p.state == "D" {
			n++
			by[p.comm]++
		}
	}
	d := &dstateInfo{N: n, Stuck: []dstateStuck{}}
	for c, k := range by {
		d.Top = append(d.Top, dstateProc{Comm: c, N: k})
	}
	sort.Slice(d.Top, func(i, j int) bool {
		if d.Top[i].N != d.Top[j].N {
			return d.Top[i].N > d.Top[j].N
		}
		return d.Top[i].Comm < d.Top[j].Comm
	})
	if len(d.Top) > 5 {
		d.Top = d.Top[:5]
	}
	return d
}

// Зависший процесс (2.40) - как его видит ядро (hung_task): в D дольше hung_task_timeout_secs
// (по умолчанию 120 с) и за это время ни разу не переключался. Массовый D под тяжелым чтением -
// другое: процессы на миллисекунды ждут страницу с диска и просыпаются, счетчик переключений растет.
const (
	dstateHungAfter = 120 * time.Second
	dstateStuckMax  = 10
	// за сколько смотреть рост hung_task_detect_count: ядро прибавляет его на каждой проверке
	// (раз в hung_task_timeout_secs), пока задача висит
	hungWindow = 10 * time.Minute
)

// dstateSeen - процесс в D, каким его видел прошлый отчет
type dstateSeen struct {
	start uint64    // starttime: тот же pid у нового процесса - другой процесс
	sw    uint64    // voluntary + nonvoluntary переключения контекста
	since time.Time // с какого отчета в D без переключений
}

type hungSample struct {
	at time.Time
	n  uint64
}

// dstateTracker - отсчет зависших между отчетами, в памяти агента. Зовет его только цикл
// отчетов (collect), поэтому без блокировок
type dstateTracker struct {
	seen map[int]dstateSeen
	hung []hungSample
}

var dTrack dstateTracker

// ctxtSwitches - сумма voluntary_ctxt_switches и nonvoluntary_ctxt_switches из /proc/<pid>/status
func ctxtSwitches(status string) (uint64, bool) {
	var sum uint64
	got := 0
	for _, line := range strings.Split(status, "\n") {
		k, v, ok := strings.Cut(line, ":")
		if !ok || (k != "voluntary_ctxt_switches" && k != "nonvoluntary_ctxt_switches") {
			continue
		}
		n, err := strconv.ParseUint(strings.TrimSpace(v), 10, 64)
		if err != nil {
			return 0, false
		}
		sum += n
		got++
	}
	return sum, got == 2
}

// stuck - зависшие среди процессов снимка: тот же pid и starttime в D, что и в прошлом отчете, и
// переключений не прибавилось. status читаем только у процессов в D - их единицы. read отдает
// /proc/<pid>/<name>, в тестах - подставные тексты
func (t *dstateTracker) stuck(procs map[int]procSample, read func(pid int, name string) string, now time.Time) []dstateStuck {
	seen := map[int]dstateSeen{}
	out := []dstateStuck{}
	for pid, p := range procs {
		if p.state != "D" {
			continue
		}
		sw, ok := ctxtSwitches(read(pid, "status"))
		if !ok || sw == 0 {
			continue // процесс ушел, или только что создан и ни разу не спал: ядро такие не судит
		}
		cur := dstateSeen{start: p.start, sw: sw, since: now}
		if was, ok := t.seen[pid]; ok && was.start == p.start && was.sw == sw {
			cur.since = was.since
		}
		seen[pid] = cur
		if d := now.Sub(cur.since); d >= dstateHungAfter {
			w := strings.TrimSpace(read(pid, "wchan"))
			if w == "0" {
				w = "" // процесс другого пользователя: без ptrace ядро вместо символа пишет 0
			}
			out = append(out, dstateStuck{PID: pid, Comm: p.comm, Wchan: w, Sec: int64(d / time.Second)})
		}
	}
	t.seen = seen
	sort.Slice(out, func(i, j int) bool {
		if out[i].Sec != out[j].Sec {
			return out[i].Sec > out[j].Sec
		}
		return out[i].PID < out[j].PID
	})
	if len(out) > dstateStuckMax {
		out = out[:dstateStuckMax]
	}
	return out
}

// hungGrowth - на сколько вырос счетчик hung_task за последние hungWindow. Первый замер после
// запуска агента - точка отсчета: насчитанное ядром до него уже не новость
func (t *dstateTracker) hungGrowth(n uint64, now time.Time) uint64 {
	if k := len(t.hung); k > 0 && n < t.hung[k-1].n {
		t.hung = nil // счетчик сбросили
	}
	t.hung = append(t.hung, hungSample{at: now, n: n})
	// база - последний замер не моложе окна, а если агент работает меньше окна - самый первый
	for len(t.hung) > 1 && now.Sub(t.hung[1].at) >= hungWindow {
		t.hung = t.hung[1:]
	}
	return n - t.hung[0].n
}

func readProcFile(pid int, name string) string {
	b, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/" + name)
	if err != nil {
		return ""
	}
	return string(b)
}

// readHungCount - сколько раз ядро находило зависшие задачи с загрузки (новые ядра)
func readHungCount() (uint64, bool) {
	b, err := os.ReadFile("/proc/sys/kernel/hung_task_detect_count")
	if err != nil {
		return 0, false
	}
	n, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 64)
	return n, err == nil
}

// readFds - /proc/sys/fs/file-nr: "выделено свободно предел"
func readFds() *fdInfo {
	b, err := os.ReadFile("/proc/sys/fs/file-nr")
	if err != nil {
		return nil
	}
	f := strings.Fields(string(b))
	if len(f) < 3 {
		return nil
	}
	alloc, _ := strconv.ParseUint(f[0], 10, 64)
	free, _ := strconv.ParseUint(f[1], 10, 64)
	lim, _ := strconv.ParseUint(f[2], 10, 64)
	if lim == 0 || lim >= 1<<62 {
		return nil // предела по сути нет
	}
	used := alloc
	if free < alloc {
		used = alloc - free
	}
	return &fdInfo{Used: used, Max: lim}
}

// pairCounters - таблица "Заголовок: имена\nЗаголовок: значения" (/proc/net/snmp, netstat)
func pairCounters(text, prefix string) map[string]uint64 {
	m := map[string]uint64{}
	var names []string
	for _, line := range strings.Split(text, "\n") {
		if !strings.HasPrefix(line, prefix+":") {
			continue
		}
		f := strings.Fields(line)[1:]
		if names == nil {
			names = f
			continue
		}
		for i, v := range f {
			if i < len(names) {
				if x, err := strconv.ParseUint(v, 10, 64); err == nil {
					m[names[i]] = x
				}
			}
		}
		names = nil
	}
	return m
}

// conntrackDrops - сумма insert_failed, drop и early_drop по всем CPU (/proc/net/stat/nf_conntrack,
// числа в hex, первая строка - имена колонок)
func conntrackDrops(text string) (uint64, bool) {
	lines := strings.Split(strings.TrimSpace(text), "\n")
	if len(lines) < 2 {
		return 0, false
	}
	names := strings.Fields(lines[0])
	var sum uint64
	for _, line := range lines[1:] {
		for i, v := range strings.Fields(line) {
			if i >= len(names) {
				break
			}
			switch names[i] {
			case "insert_failed", "drop", "early_drop":
				if x, err := strconv.ParseUint(v, 16, 64); err == nil {
					sum += x
				}
			}
		}
	}
	return sum, true
}

func readTCP() tcpCtr {
	var c tcpCtr
	if b, err := os.ReadFile("/proc/net/snmp"); err == nil {
		m := pairCounters(string(b), "Tcp")
		c.out, c.retrans, c.inErrs = m["OutSegs"], m["RetransSegs"], m["InErrs"]
		c.ok = len(m) > 0
	}
	if b, err := os.ReadFile("/proc/net/netstat"); err == nil {
		m := pairCounters(string(b), "TcpExt")
		c.listenOvf, c.listenDrop = m["ListenOverflows"], m["ListenDrops"]
		c.synRetrans = m["TCPSynRetrans"]
		c.okExt = len(m) > 0
	}
	if b, err := os.ReadFile("/proc/net/stat/nf_conntrack"); err == nil {
		c.ctDrops, c.okCt = conntrackDrops(string(b))
	}
	return c
}

func tcpRate(cur, prev tcpCtr, el float64) *tcpRates {
	if !cur.ok || !prev.ok || el <= 0 {
		return nil
	}
	rate := func(a, b uint64) float64 {
		if a < b {
			return 0
		}
		return round1(float64(a-b) / el)
	}
	r := &tcpRates{Out: rate(cur.out, prev.out), Retrans: rate(cur.retrans, prev.retrans),
		InErrs: rate(cur.inErrs, prev.inErrs)}
	if cur.okExt && prev.okExt {
		r.ListenOvf, r.ListenDrop = rate(cur.listenOvf, prev.listenOvf), rate(cur.listenDrop, prev.listenDrop)
		r.SynRetrans = rate(cur.synRetrans, prev.synRetrans)
	}
	if cur.okCt && prev.okCt {
		r.CtDrop = rate(cur.ctDrops, prev.ctDrops)
	}
	return r
}

// verCmp сравнивает версии ядер по числам: 6.8.0-45-generic < 6.8.0-47-generic
func verCmp(a, b string) int {
	num := func(s string) []int {
		var out []int
		cur, in := 0, false
		for _, r := range s {
			if r >= '0' && r <= '9' {
				cur, in = cur*10+int(r-'0'), true
			} else if in {
				out, cur, in = append(out, cur), 0, false
			}
		}
		if in {
			out = append(out, cur)
		}
		return out
	}
	x, y := num(a), num(b)
	for i := 0; i < len(x) && i < len(y); i++ {
		if x[i] != y[i] {
			if x[i] < y[i] {
				return -1
			}
			return 1
		}
	}
	return len(x) - len(y)
}

// parseUpdatesAvailable - текст update-notifier Ubuntu: первое число - сколько обновлений, число
// из строки про безопасность - сколько из них security. Язык системы бывает любым, поэтому
// "security" ищем и по-русски.
func parseUpdatesAvailable(text string) (int, int, bool) {
	upd, sec, found := 0, 0, false
	num := regexp.MustCompile(`\d+`)
	for _, line := range strings.Split(text, "\n") {
		n := num.FindString(line)
		if n == "" {
			continue
		}
		v, _ := strconv.Atoi(n)
		low := strings.ToLower(line)
		if strings.Contains(low, "secur") || strings.Contains(low, "безопасн") {
			sec = v
		} else if !found {
			upd, found = v, true
		}
	}
	return upd, sec, found
}

// aptSimulate - apt-get -s dist-upgrade: строки "Inst" - что обновится, с "-security" - обновления
// безопасности. Без root: симуляция не берет блокировок.
func aptSimulate() (int, int, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, "apt-get", "-s", "-q", "-o", "Debug::NoLocking=true", "dist-upgrade")
	cmd.Env = append(cleanEnv(), "LC_ALL=C")
	cmd.WaitDelay = childLongDelay
	b, err := childOut(cmd)
	if err != nil {
		return 0, 0, false
	}
	upd, sec := 0, 0
	for _, line := range strings.Split(string(b), "\n") {
		if !strings.HasPrefix(line, "Inst ") {
			continue
		}
		upd++
		if strings.Contains(line, "-security") || strings.Contains(line, "Debian-Security") {
			sec++
		}
	}
	return upd, sec, true
}

func mtime(path string) int64 {
	if st, err := os.Stat(path); err == nil {
		return st.ModTime().Unix()
	}
	return 0
}

func collectOSUpdates(now time.Time) *osUpdates {
	u := &osUpdates{Updates: -1, Ts: now.Unix()}
	for _, p := range []string{"/run/reboot-required", "/var/run/reboot-required"} {
		if t := mtime(p); t > 0 {
			u.Reboot, u.RebootTs = true, t
			if b, err := os.ReadFile(p + ".pkgs"); err == nil {
				seen := map[string]bool{}
				for _, l := range strings.Fields(string(b)) {
					if !seen[l] && len(u.RebootPkgs) < 10 {
						seen[l] = true
						u.RebootPkgs = append(u.RebootPkgs, l)
					}
				}
			}
			break
		}
	}
	if b, err := os.ReadFile("/proc/sys/kernel/osrelease"); err == nil {
		u.Kernel = strings.TrimSpace(string(b))
		if ents, err := os.ReadDir("/boot"); err == nil {
			newest := ""
			for _, e := range ents {
				if v, ok := strings.CutPrefix(e.Name(), "vmlinuz-"); ok && v != "" {
					if newest == "" || verCmp(v, newest) > 0 {
						newest = v
					}
				}
			}
			if newest != "" && verCmp(newest, u.Kernel) > 0 {
				u.KernelNew = newest
			}
		}
	}
	if _, err := os.Stat("/usr/bin/apt-get"); err != nil {
		return u // не apt: обновления не считаем
	}
	const notifier = "/var/lib/update-notifier/updates-available"
	if t := mtime(notifier); t > 0 && now.Unix()-t < 3*86400 {
		if b, err := os.ReadFile(notifier); err == nil {
			if upd, sec, ok := parseUpdatesAvailable(string(b)); ok {
				u.Updates, u.Security, u.UpdTs = upd, sec, t
			}
		}
	}
	if u.Updates < 0 {
		if upd, sec, ok := aptSimulate(); ok {
			u.Updates, u.Security, u.UpdTs = upd, sec, now.Unix()
		}
	}
	// Последний apt update - самая свежая из отметок: update-success-stamp ставит хук
	// update-notifier на любой apt update, update-stamp - ежедневный прогон apt.systemd.daily,
	// каталог списков меняется, когда что-то скачалось. Раньше брали только первую: без хука
	// (на сервере нет update-notifier-common) ежедневные apt update не было видно, а у
	// дистрибутива без поддержки списки больше не меняются, и "не обновлялся" висело вечно
	for _, p := range []string{"/var/lib/apt/periodic/update-success-stamp", "/var/lib/apt/periodic/update-stamp", "/var/lib/apt/lists"} {
		if t := mtime(p); t > u.AptTs {
			u.AptTs = t
		}
	}
	u.Esm = esmInfra()
	u.UnattTs = mtime("/var/lib/apt/periodic/unattended-upgrades-stamp")
	if _, err := os.Stat("/usr/bin/unattended-upgrade"); err != nil {
		u.Unatt = "none"
	} else {
		u.Unatt = "off"
		if b, err := os.ReadFile("/etc/apt/apt.conf.d/20auto-upgrades"); err == nil &&
			regexp.MustCompile(`(?m)^\s*APT::Periodic::Unattended-Upgrade\s+"[1-9]`).Match(b) {
			u.Unatt = "on"
		}
	}
	return u
}

var (
	osUpdLatest  atomic.Pointer[osUpdates]
	listenLatest atomic.Pointer[[]listenSock]
	ipsLatest    atomic.Pointer[[]string]
)

// hostScanLoop - слушающие порты и публичные адреса раз в 5 минут: /proc/net/tcp на нагруженном
// сервере - десятки тысяч строк, читать его на каждый отчет дорого, а меняется он редко
func hostScanLoop() {
	time.Sleep(20 * time.Second)
	for {
		l := collectListen(os.ReadFile)
		if l == nil {
			listenLatest.Store(nil)
		} else {
			listenLatest.Store(&l)
		}
		ips := publicIPs()
		ipsLatest.Store(&ips)
		time.Sleep(5 * time.Minute)
	}
}

// osUpdLoop - обновления ОС раз в час: apt -s занимает секунды, а меняется это редко
func osUpdLoop() {
	time.Sleep(30 * time.Second) // не толкаемся с первыми отчетами после старта
	for {
		osUpdLatest.Store(collectOSUpdates(time.Now()))
		time.Sleep(time.Hour)
	}
}

// ============================ Пакеты (агент 2.28) ============================
// Список установленных пакетов и журнал установок: для поиска "где старый openssl" и для
// хронологии "что обновили перед сбоем". Только данные - ни советов, ни алертов.
//
// Список большой (тысяча пакетов - десятки КБ), а за DPI соединение умирает на ~16-24 КБ
// отданного (см. panelTransport). Поэтому в отчете только отпечаток списка. Панель, у которой
// отпечаток другой, просит список (want_pkgs), и агент шлет его кусками, каждый своим
// соединением. Журнал (dpkg.log) уходит в отчетах новыми строками.

type pkgSum struct {
	Mgr string `json:"mgr"`
	N   int    `json:"n"`
	H   string `json:"h"`
	Log bool   `json:"log,omitempty"` // журнал установок читается: события придут в pkg_ev
}

type pkgEv struct {
	T int64  `json:"t"`
	A string `json:"a"` // install | upgrade | remove | purge
	P string `json:"p"`
	O string `json:"o,omitempty"` // версия до
	N string `json:"n,omitempty"` // версия после
}

type pkgList struct {
	sum   pkgSum
	items [][2]string
	stamp int64 // mtime базы пакетов, по которой собран список
}

const (
	dpkgStatusPath = "/var/lib/dpkg/status"
	dpkgLogPath    = "/var/log/dpkg.log"
	apkDBPath      = "/lib/apk/db/installed"
	pkgChunk       = 250  // пакетов в одном куске: ~10 КБ JSON, после gzip пара КБ
	pkgMaxParts    = 80   // больше кусков панель не примет (AgentPackagesIn.parts)
	pkgRetryPause  = 600  // список не дошел - следующая попытка не раньше чем через 10 минут
	pkgEvPerReport = 300  // событий журнала в одном отчете, остальное в следующих
	pkgEvQueueMax  = 3000 // панель долго не принимает - старое выбрасываем
	pkgEvBackfill  = 48 * time.Hour
)

var (
	pkgLatest    atomic.Pointer[pkgList]
	pkgEvMu      sync.Mutex
	pkgEvQueue   []pkgEv
	pkgUploading atomic.Bool
	pkgRetryAt   atomic.Int64
)

// parseDpkgStatus - установленные пакеты из /var/lib/dpkg/status. Пакет нескольких
// архитектур (multiarch) с одинаковой версией - одна строка.
func parseDpkgStatus(b []byte) [][2]string {
	seen := map[[2]string]bool{}
	var out [][2]string
	for _, st := range strings.Split(string(b), "\n\n") {
		var name, ver, status string
		for _, l := range strings.Split(st, "\n") {
			switch {
			case strings.HasPrefix(l, "Package: "):
				name = strings.TrimSpace(l[len("Package: "):])
			case strings.HasPrefix(l, "Version: "):
				ver = strings.TrimSpace(l[len("Version: "):])
			case strings.HasPrefix(l, "Status: "):
				status = strings.TrimSpace(l[len("Status: "):])
			}
		}
		k := [2]string{name, ver}
		if name == "" || ver == "" || !strings.HasSuffix(status, " installed") || seen[k] {
			continue
		}
		seen[k] = true
		out = append(out, k)
	}
	return out
}

// parseApkInstalled - /lib/apk/db/installed: блоки "P:имя", "V:версия".
func parseApkInstalled(b []byte) [][2]string {
	var out [][2]string
	for _, st := range strings.Split(string(b), "\n\n") {
		var name, ver string
		for _, l := range strings.Split(st, "\n") {
			if strings.HasPrefix(l, "P:") {
				name = strings.TrimSpace(l[2:])
			} else if strings.HasPrefix(l, "V:") {
				ver = strings.TrimSpace(l[2:])
			}
		}
		if name != "" && ver != "" {
			out = append(out, [2]string{name, ver})
		}
	}
	return out
}

// parseRpmQa - вывод rpm -qa с форматом "%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}".
func parseRpmQa(b []byte) [][2]string {
	var out [][2]string
	for _, l := range strings.Split(string(b), "\n") {
		name, ver, ok := strings.Cut(strings.TrimSpace(l), "\t")
		if !ok || name == "" || ver == "" || name == "gpg-pubkey" {
			continue
		}
		out = append(out, [2]string{name, strings.TrimPrefix(ver, "0:")})
	}
	return out
}

func pkgHash(items [][2]string) string {
	h := sha256.New()
	for _, it := range items {
		h.Write([]byte(it[0] + "\t" + it[1] + "\n"))
	}
	return hex.EncodeToString(h.Sum(nil))[:16]
}

// rpmDBStamp - время последней правки базы rpm (у новых систем она в sysimage).
func rpmDBStamp() int64 {
	var stamp int64
	for _, p := range []string{"/usr/lib/sysimage/rpm", "/var/lib/rpm"} {
		for _, f := range []string{"", "rpmdb.sqlite", "Packages", "Packages.db"} {
			if t := mtime(filepath.Join(p, f)); t > stamp {
				stamp = t
			}
		}
	}
	return stamp
}

// collectPkgs - список пакетов, если база менялась с прошлого раза.
func collectPkgs(prev *pkgList) *pkgList {
	var mgr string
	var stamp int64
	switch {
	case fileExists(dpkgStatusPath):
		mgr, stamp = "dpkg", mtime(dpkgStatusPath)
	case fileExists(apkDBPath):
		mgr, stamp = "apk", mtime(apkDBPath)
	case fileExists("/usr/bin/rpm") || fileExists("/bin/rpm"):
		mgr, stamp = "rpm", rpmDBStamp()
	default:
		return nil
	}
	if prev != nil && prev.sum.Mgr == mgr && prev.stamp == stamp && stamp != 0 {
		return prev
	}
	var items [][2]string
	switch mgr {
	case "dpkg":
		if b, err := os.ReadFile(dpkgStatusPath); err == nil {
			items = parseDpkgStatus(b)
		}
	case "apk":
		if b, err := os.ReadFile(apkDBPath); err == nil {
			items = parseApkInstalled(b)
		}
	case "rpm":
		ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
		cmd := exec.CommandContext(ctx, "rpm", "-qa", "--qf", "%{NAME}\\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\\n")
		cmd.Env = cleanEnv() // HOME не в /tmp: rpm читает ~/.rpmmacros
		cmd.WaitDelay = childLongDelay
		out, err := childOut(cmd)
		cancel()
		if err == nil {
			items = parseRpmQa(out)
		}
	}
	if len(items) == 0 {
		return prev
	}
	sort.Slice(items, func(i, j int) bool {
		if items[i][0] != items[j][0] {
			return items[i][0] < items[j][0]
		}
		return items[i][1] < items[j][1]
	})
	return &pkgList{
		sum:   pkgSum{Mgr: mgr, N: len(items), H: pkgHash(items), Log: mgr == "dpkg" && fileExists(dpkgLogPath)},
		items: items, stamp: stamp,
	}
}

// parseDpkgLogLine - "2026-10-14 12:03:11 upgrade openssl:amd64 3.0.2-0ubuntu1.15 3.0.2-0ubuntu1.18".
// Время в журнале местное, без зоны.
func parseDpkgLogLine(l string, loc *time.Location) (pkgEv, bool) {
	f := strings.Fields(l)
	if len(f) < 6 {
		return pkgEv{}, false
	}
	switch f[2] {
	case "install", "upgrade", "remove", "purge":
	default:
		return pkgEv{}, false
	}
	t, err := time.ParseInLocation("2006-01-02 15:04:05", f[0]+" "+f[1], loc)
	if err != nil {
		return pkgEv{}, false
	}
	name, _, _ := strings.Cut(f[3], ":")
	o, n := f[4], f[5]
	if o == "<none>" {
		o = ""
	}
	if n == "<none>" {
		n = ""
	}
	return pkgEv{T: t.Unix(), A: f[2], P: name, O: o, N: n}, true
}

// dpkgTail читает журнал с места, где остановились. Ротация (другой inode или файл короче
// прочитанного) - новый файл с начала.
type dpkgTail struct {
	ino uint64
	off int64
}

func (dt *dpkgTail) next(path string, since int64, loc *time.Location) []pkgEv {
	fi, err := os.Stat(path)
	if err != nil {
		return nil
	}
	var ino uint64
	if st, ok := fi.Sys().(*syscall.Stat_t); ok {
		ino = st.Ino
	}
	if ino != dt.ino || fi.Size() < dt.off {
		dt.ino, dt.off = ino, 0
	}
	if fi.Size() == dt.off {
		return nil
	}
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	if _, err := f.Seek(dt.off, io.SeekStart); err != nil {
		return nil
	}
	b, err := io.ReadAll(io.LimitReader(f, 8<<20))
	if err != nil {
		return nil
	}
	// только целые строки: недописанную дочитаем в следующий раз
	end := bytes.LastIndexByte(b, '\n')
	if end < 0 {
		return nil
	}
	dt.off += int64(end + 1)
	var out []pkgEv
	for _, l := range strings.Split(string(b[:end]), "\n") {
		if ev, ok := parseDpkgLogLine(l, loc); ok && ev.T >= since {
			out = append(out, ev)
		}
	}
	return out
}

func pkgEvPush(evs []pkgEv) {
	if len(evs) == 0 {
		return
	}
	pkgEvMu.Lock()
	pkgEvQueue = append(pkgEvQueue, evs...)
	if len(pkgEvQueue) > pkgEvQueueMax {
		pkgEvQueue = pkgEvQueue[len(pkgEvQueue)-pkgEvQueueMax:]
	}
	pkgEvMu.Unlock()
}

func pkgEvPeek() []pkgEv {
	pkgEvMu.Lock()
	defer pkgEvMu.Unlock()
	n := min(len(pkgEvQueue), pkgEvPerReport)
	if n == 0 {
		return nil
	}
	return append([]pkgEv(nil), pkgEvQueue[:n]...)
}

// pkgEvDrop - панель приняла отчет: отправленное убираем из очереди
func pkgEvDrop(n int) {
	pkgEvMu.Lock()
	n = min(n, len(pkgEvQueue))
	pkgEvQueue = pkgEvQueue[n:]
	pkgEvMu.Unlock()
}

// pkgLoop - список пакетов (перечитываем, только если база менялась, и раз в сутки) и новые
// строки журнала раз в минуту. При старте журнал за двое суток: панель отбросит виденное.
func pkgLoop() {
	time.Sleep(40 * time.Second)
	var tail dpkgTail
	since := time.Now().Add(-pkgEvBackfill).Unix()
	var lastFull time.Time
	for {
		pkgCollectMu.Lock()
		prev := pkgLatest.Load()
		if time.Since(lastFull) > 24*time.Hour {
			prev, lastFull = nil, time.Now()
		}
		if pl := collectPkgs(prev); pl != nil {
			pkgLatest.Store(pl)
		}
		pkgCollectMu.Unlock()
		if fileExists(dpkgLogPath) {
			pkgEvPush(tail.next(dpkgLogPath, since, time.Local))
		}
		time.Sleep(time.Minute)
	}
}

// uploadPkgs - список пакетов кусками по просьбе панели. Каждый кусок своим соединением
// (reportClient без keep-alive): за DPI так ни один не упирается в счетчик байт. Сорвалось -
// бросаем, панель попросит снова, но не раньше чем через pkgRetryPause.
func uploadPkgs(panelURL, token string) {
	defer pkgUploading.Store(false)
	pl := pkgLatest.Load()
	if pl == nil {
		return
	}
	// не дошло - пауза, иначе каждый отчет (раз в минуту) начинал бы заново
	pkgRetryAt.Store(time.Now().Unix() + pkgRetryPause)
	items := pl.items
	if len(items) > pkgChunk*pkgMaxParts {
		items = items[:pkgChunk*pkgMaxParts]
	}
	parts := max((len(items)+pkgChunk-1)/pkgChunk, 1)
	endpoint := strings.TrimRight(panelURL, "/") + "/api/agent/packages"
	for i := 0; i < parts; i++ {
		lo, hi := i*pkgChunk, min((i+1)*pkgChunk, len(items))
		raw, _ := json.Marshal(map[string]any{"h": pl.sum.H, "mgr": pl.sum.Mgr, "part": i, "parts": parts,
			"items": items[lo:hi]})
		var buf bytes.Buffer
		zw := gzip.NewWriter(&buf)
		zw.Write(raw)
		zw.Close()
		req, err := http.NewRequest("POST", endpoint, bytes.NewReader(buf.Bytes()))
		if err != nil {
			return
		}
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Content-Encoding", "gzip")
		resp, err := reportClient.Do(req)
		if err != nil {
			fmt.Fprintf(os.Stderr, "kervax-agent: список пакетов не отправлен: %v\n", err)
			return
		}
		io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if resp.StatusCode != 200 {
			fmt.Fprintf(os.Stderr, "kervax-agent: список пакетов: панель ответила %d\n", resp.StatusCode)
			return
		}
	}
	pkgRetryAt.Store(0)
}

// truncRunes обрезает строку до n символов (не байт)
func truncRunes(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "..."
}

// kubeFailedJobs - упавшие за неделю Job, созданные не CronJob'ом (их прогоны панель судит по
// самим CronJob): миграции, разовые задачи. Требует batch/jobs (kube-setup 0.2+).
func kubeFailedJobs(jobs []kubeJobItem, now time.Time) []kubeJob {
	var out []kubeJob
	for _, j := range jobs {
		if len(j.Metadata.OwnerReferences) > 0 && j.Metadata.OwnerReferences[0].Kind == "CronJob" {
			continue
		}
		if j.Status.Succeeded > 0 {
			continue
		}
		for _, c := range j.Status.Conditions {
			if c.Type != "Failed" || c.Status != "True" {
				continue
			}
			t, err := time.Parse(time.RFC3339, c.LastTransitionTime)
			if err != nil || now.Sub(t) > 7*24*time.Hour {
				continue
			}
			out = append(out, kubeJob{NS: j.Metadata.Namespace, Name: j.Metadata.Name, Ts: t.Unix(), Reason: c.Reason})
		}
		if len(out) >= 30 {
			break
		}
	}
	return out
}

// kubeNodePorts - порты сервисов NodePort и LoadBalancer: они открыты на каждой ноде кластера
func kubeNodePorts(cl *http.Client, kc *kubeConf) ([]kubeNodePort, bool) {
	var d struct {
		Items []struct {
			Metadata struct{ Name, Namespace string }
			Spec     struct {
				Type  string
				Ports []struct {
					Port     int
					NodePort int
					Protocol string
				}
			}
		}
	}
	if kubeGet(cl, kc, "/api/v1/services", &d) != nil {
		return nil, false
	}
	var out []kubeNodePort
	for _, s := range d.Items {
		if s.Spec.Type != "NodePort" && s.Spec.Type != "LoadBalancer" {
			continue
		}
		for _, p := range s.Spec.Ports {
			if p.NodePort <= 0 {
				continue
			}
			out = append(out, kubeNodePort{NS: s.Metadata.Namespace, Name: s.Metadata.Name, Type: s.Spec.Type,
				Port: p.Port, NodePort: p.NodePort, Proto: p.Protocol})
		}
		if len(out) >= 100 {
			return out, false
		}
	}
	return out, d.Items != nil
}

// Связь с другими серверами (агент 2.31). Панель присылает адреса host:port, агент раз в
// linkEvery пробует открыть к каждому TCP-соединение linkTries раз и копит до отчета, сколько
// попыток прошло и за сколько. Только установить и сразу закрыть соединение, ни байта данных.
// Адресов не больше linkMax и такт фиксированный: захваченная панель не превратит агентов
// в сканер сети.

const (
	linkEvery   = 30 * time.Second
	linkTries   = 3
	linkTimeout = 3 * time.Second
	linkMax     = 16
	linkPar     = 8
)

type linkTask struct {
	ID   int    `json:"id"`
	Host string `json:"host"`
	Port int    `json:"port"`
}

type linkResult struct {
	ID     int     `json:"id"`
	Sent   int     `json:"sent"`
	OK     int     `json:"ok"`
	RttMs  float64 `json:"rtt_ms"`        // медиана удачных попыток, мс (время TCP-рукопожатия)
	RttMax float64 `json:"rtt_max"`       // худшая удачная попытка
	Err    string  `json:"err,omitempty"` // последняя ошибка, если были неудачи
}

type linkAcc struct {
	sent, ok int
	rtts     []float64
	err      string
}

var (
	linkMu      sync.Mutex
	linkAccs    = map[int]*linkAcc{}
	linkRunAt   = map[int]time.Time{}
	linkProbing atomic.Bool
	linkKnown   atomic.Value // *map[int]bool - адреса из последнего ответа панели
)

func linkValid(t linkTask) bool {
	h := t.Host
	return t.ID > 0 && t.Port > 0 && t.Port < 65536 && h != "" && len(h) <= 253 &&
		!strings.ContainsAny(h, " \t/\\@#?%")
}

// runLinks - созревшие проверки связи в фоне, параллельно (не больше linkPar сразу)
func runLinks(list []linkTask) {
	if len(list) > linkMax {
		list = list[:linkMax]
	}
	known := make(map[int]bool, len(list))
	for _, t := range list {
		known[t.ID] = true
	}
	linkKnown.Store(&known)
	if len(list) == 0 || !linkProbing.CompareAndSwap(false, true) {
		return
	}
	go func() {
		defer linkProbing.Store(false)
		now := time.Now()
		var due []linkTask
		linkMu.Lock()
		for id := range linkRunAt {
			if !known[id] {
				delete(linkRunAt, id)
			}
		}
		for _, t := range list {
			if last, seen := linkRunAt[t.ID]; linkValid(t) && (!seen || now.Sub(last) >= linkEvery) {
				linkRunAt[t.ID] = now
				due = append(due, t)
			}
		}
		linkMu.Unlock()
		sem := make(chan struct{}, linkPar)
		var wg sync.WaitGroup
		for _, t := range due {
			wg.Add(1)
			sem <- struct{}{}
			go func(t linkTask) {
				defer func() { <-sem; wg.Done() }()
				probeLink(t)
			}(t)
		}
		wg.Wait()
	}()
}

func probeLink(t linkTask) {
	addr := net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
	var rtts []float64
	lastErr := ""
	for i := 0; i < linkTries; i++ {
		if i > 0 {
			time.Sleep(200 * time.Millisecond)
		}
		t0 := time.Now()
		c, err := net.DialTimeout("tcp", addr, linkTimeout)
		if err != nil {
			lastErr = shortNetErr(err)
			continue
		}
		rtts = append(rtts, float64(time.Since(t0).Microseconds())/1000)
		c.Close()
	}
	linkMu.Lock()
	defer linkMu.Unlock()
	a := linkAccs[t.ID]
	if a == nil {
		a = &linkAcc{}
		linkAccs[t.ID] = a
	}
	a.sent += linkTries
	a.ok += len(rtts)
	a.rtts = append(a.rtts, rtts...)
	if len(a.rtts) > 120 {
		a.rtts = a.rtts[len(a.rtts)-120:]
	}
	if lastErr != "" {
		a.err = lastErr
	}
}

// shortNetErr - ошибка подключения коротко: панели нужен вид беды, а не стек адресов
func shortNetErr(err error) string {
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		return "timeout"
	}
	s := err.Error()
	for _, k := range []string{"connection refused", "no route to host", "network is unreachable",
		"no such host", "connection reset"} {
		if strings.Contains(s, k) {
			return k
		}
	}
	if len(s) > 120 {
		s = s[:120]
	}
	return s
}

// collectLinks - накопленное с прошлого отчета. Адреса, которые панель больше не присылает,
// забываем, иначе снятая связь жила бы в отчетах вечно.
func collectLinks() []linkResult {
	kn, _ := linkKnown.Load().(*map[int]bool)
	linkMu.Lock()
	defer linkMu.Unlock()
	out := make([]linkResult, 0, len(linkAccs))
	for id, a := range linkAccs {
		delete(linkAccs, id)
		if kn == nil || !(*kn)[id] || a.sent == 0 {
			continue
		}
		r := linkResult{ID: id, Sent: a.sent, OK: a.ok}
		if a.ok < a.sent {
			r.Err = a.err
		}
		if len(a.rtts) > 0 {
			s := append([]float64(nil), a.rtts...)
			sort.Float64s(s)
			r.RttMs = round1(s[len(s)/2])
			r.RttMax = round1(s[len(s)-1])
		}
		out = append(out, r)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// physIface - настоящая сетевая карта (у нее есть устройство в /sys), а не docker0, мост,
// veth или туннель. Трафик за месяц считается только по ним: на VPN-ноде один и тот же пакет
// проходит и через карту, и через туннель, и через мост docker - сумма всех интерфейсов
// показывала бы трафик в два-три раза больше настоящего.
func physIface(name string) bool {
	_, err := os.Stat("/sys/class/net/" + name + "/device")
	return err == nil
}

// Куда уходят повторы TCP (агент 2.32). Доля повторов сама по себе не говорит, что делать:
// 18% бывает и от сломанного канала сервера, и от одной большой выгрузки через плохую сеть
// к одному получателю (сервер при этом в порядке). Когда повторов много, агент смотрит
// ss -ti и складывает прирост повторов каждого соединения с прошлого просмотра по адресам
// получателей. Первый просмотр - только точка отсчета.
const (
	peersMinOut   = 50.0 // сегментов/с: на тихой ноде доля прыгает от пары потерь
	peersMinShare = 0.03 // доля повторов (без SYN), с которой смотрим получателей
	peersEvery    = 25 * time.Second
	peersTop      = 3
)

type tcpPeer struct {
	IP      string `json:"ip"`
	Retrans uint64 `json:"retrans"` // повторов с прошлого просмотра
	Socks   int    `json:"socks"`
	Proc    string `json:"proc,omitempty"`
	Port    int    `json:"port,omitempty"` // локальный порт, если у всех соединений он один
}

type peerAcc struct {
	retrans uint64
	socks   int
	procs   map[string]int
	ports   map[int]bool
}

var (
	peersMu   sync.Mutex
	peersPrev map[string]uint64 // "локальный|удаленный" -> всего повторов соединения
	peersAt   time.Time
)

// retransPeersGate - повторов (без SYN) столько, что стоит посмотреть, к кому они уходят
func retransPeersGate(r *tcpRates) bool {
	return r != nil && r.Out >= peersMinOut && (r.Retrans-r.SynRetrans)/r.Out >= peersMinShare
}

// retransPeers - получатели с наибольшим приростом повторов и сумма прироста по всем
func retransPeers(r *tcpRates) ([]tcpPeer, uint64) {
	if !retransPeersGate(r) {
		return nil, 0
	}
	peersMu.Lock()
	defer peersMu.Unlock()
	now := time.Now()
	if now.Sub(peersAt) < peersEvery {
		return nil, 0
	}
	out := cmdOut(4*time.Second, "ss", "-tinpH", "state", "established")
	if out == "" {
		return nil, 0
	}
	cur := parseSSRetrans(out)
	prev, fresh := peersPrev, now.Sub(peersAt) < 3*time.Minute
	peersPrev, peersAt = cur.totals, now
	if prev == nil || !fresh {
		return nil, 0
	}
	return aggregatePeers(prev, cur)
}

// aggregatePeers - прирост повторов по адресам между двумя просмотрами; соединения, которых
// в прошлый раз не было, не считаем (их повторы могли накопиться когда угодно)
func aggregatePeers(prev map[string]uint64, cur ssRetrans) ([]tcpPeer, uint64) {
	accs := map[string]*peerAcc{}
	var total uint64
	for key, tot := range cur.totals {
		was, seen := prev[key]
		if !seen || tot <= was {
			continue
		}
		d := tot - was
		total += d
		ip, port, proc := cur.peer[key], cur.port[key], cur.proc[key]
		a := accs[ip]
		if a == nil {
			a = &peerAcc{procs: map[string]int{}, ports: map[int]bool{}}
			accs[ip] = a
		}
		a.retrans += d
		a.socks++
		if proc != "" {
			a.procs[proc]++
		}
		a.ports[port] = true
	}
	res := make([]tcpPeer, 0, len(accs))
	for ip, a := range accs {
		p := tcpPeer{IP: ip, Retrans: a.retrans, Socks: a.socks}
		best := 0
		for name, n := range a.procs {
			if n > best || (n == best && name < p.Proc) {
				p.Proc, best = name, n
			}
		}
		if len(a.ports) == 1 {
			for port := range a.ports {
				p.Port = port
			}
		}
		res = append(res, p)
	}
	sort.Slice(res, func(i, j int) bool {
		if res[i].Retrans != res[j].Retrans {
			return res[i].Retrans > res[j].Retrans
		}
		return res[i].IP < res[j].IP
	})
	if len(res) > peersTop {
		res = res[:peersTop]
	}
	return res, total
}

type ssRetrans struct {
	totals map[string]uint64
	peer   map[string]string
	port   map[string]int
	proc   map[string]string
}

// parseSSRetrans разбирает ss -tinpH state established: строка соединения ("0 0 локальный
// удаленный users:((...))"), под ней строка tcp_info с retrans:сейчас/всего (нет поля - повторов
// не было)
func parseSSRetrans(out string) ssRetrans {
	r := ssRetrans{totals: map[string]uint64{}, peer: map[string]string{}, port: map[string]int{},
		proc: map[string]string{}}
	key := ""
	for _, line := range strings.Split(out, "\n") {
		if line == "" {
			continue
		}
		if line[0] != ' ' && line[0] != '\t' {
			f := strings.Fields(line)
			key = ""
			if len(f) < 4 {
				continue
			}
			_, lp := splitHostPort(f[2])
			ph, _ := splitHostPort(f[3])
			if ph == "" {
				continue
			}
			key = f[2] + "|" + f[3]
			r.peer[key], r.port[key], r.totals[key] = ph, lp, 0
			if i := strings.Index(line, `users:(("`); i >= 0 {
				rest := line[i+9:]
				if j := strings.IndexByte(rest, '"'); j > 0 {
					r.proc[key] = rest[:j]
				}
			}
			continue
		}
		if key == "" {
			continue
		}
		if i := strings.Index(line, " retrans:"); i >= 0 {
			v := line[i+9:]
			if j := strings.IndexAny(v, " \t"); j >= 0 {
				v = v[:j]
			}
			if k := strings.IndexByte(v, '/'); k >= 0 {
				if n, err := strconv.ParseUint(v[k+1:], 10, 64); err == nil {
					r.totals[key] = n
				}
			}
		}
	}
	return r
}

// splitHostPort - "1.2.3.4:443", "[2001:db8::1]:443", "[::ffff:1.2.3.4]:443", "*:22" -> адрес
// без скобок и префикса ::ffff:, порт
func splitHostPort(s string) (string, int) {
	i := strings.LastIndexByte(s, ':')
	if i <= 0 {
		return "", 0
	}
	host, port := s[:i], 0
	if n, err := strconv.Atoi(s[i+1:]); err == nil {
		port = n
	}
	host = strings.TrimSuffix(strings.TrimPrefix(host, "["), "]")
	host = strings.TrimPrefix(host, "::ffff:")
	if j := strings.IndexByte(host, '%'); j >= 0 {
		host = host[:j]
	}
	if host == "*" {
		host = ""
	}
	return host, port
}

// --- GPU и LLM (2.36) ---------------------------------------------------------------------------
// Видеокарты NVIDIA на шине PCI. Драйвер, загрузку, процессы и ошибки Xid смотрит helper gpu-setup
// (журнал ядра читает только root), агент лишь говорит, что карты есть: по этому панель понимает,
// что серверу нужен helper, и видит карту, которую драйвер потерял.
type gpuPCI struct {
	Bus string `json:"bus"`           // адрес на шине, 0000:41:00.0
	Dev string `json:"dev"`           // id устройства, 20b5
	Drv string `json:"drv,omitempty"` // привязанный драйвер: nvidia, vfio-pci (отдана в ВМ), nouveau; пусто - никакого
}

func sysStr(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

var gpuPCIState struct {
	last time.Time
	list []gpuPCI
}

// gpuOnPCI - видеокарты и вычислительные карты NVIDIA (класс 0x0300 VGA и 0x0302 3D-контроллер):
// звуковая функция той же карты и NVSwitch в счет не идут. Шина меняется редко - раз в минуту.
func gpuOnPCI(root string, now time.Time) []gpuPCI {
	if !gpuPCIState.last.IsZero() && now.Sub(gpuPCIState.last) < time.Minute {
		return gpuPCIState.list
	}
	gpuPCIState.last = now
	ents, err := os.ReadDir(root)
	if err != nil {
		gpuPCIState.list = nil
		return nil
	}
	var out []gpuPCI
	for _, e := range ents {
		d := root + "/" + e.Name()
		if sysStr(d+"/vendor") != "0x10de" {
			continue
		}
		if cls := sysStr(d + "/class"); !strings.HasPrefix(cls, "0x0300") && !strings.HasPrefix(cls, "0x0302") {
			continue
		}
		g := gpuPCI{Bus: e.Name(), Dev: strings.TrimPrefix(sysStr(d+"/device"), "0x")}
		if l, err := os.Readlink(d + "/driver"); err == nil {
			g.Drv = filepath.Base(l)
		}
		out = append(out, g)
	}
	gpuPCIState.list = out
	return out
}

// LLM-сервисы: vLLM, SGLang, TEI и прокси LiteLLM отдают метрики Prometheus без пароля (/metrics). Агент находит их
// по командной строке процесса, читает /metrics раз в llmEvery и сам считает за последние
// llmWindow: запросы и токены в секунду, перцентили задержек по приросту бакетов гистограмм (как
// histogram_quantile в Prometheus). Панели уходят готовые числа, а не сырые гистограммы.
const (
	llmEvery  = 30 * time.Second
	llmWindow = 5 * time.Minute
	llmMinWin = 50 * time.Second // окно короче - скорости и перцентили не считаем, только очередь
)

type llmInfo struct {
	Engine    string    `json:"engine"`         // vllm | sglang | tei | litellm
	Kind      string    `json:"kind,omitempty"` // container | pod | unit; пусто - просто процесс
	Name      string    `json:"name"`           // имя контейнера, ns/имя пода, юнит или имя процесса
	Model     string    `json:"model,omitempty"`
	Port      int       `json:"port"`
	Up        int64     `json:"up"`                   // сколько живет процесс, секунд: модель грузится минутами
	OK        bool      `json:"ok"`                   // /metrics ответил
	Err       string    `json:"err,omitempty"`        // почему не ответил: refused, timeout, http 401, local, noaddr
	NoMetrics bool      `json:"no_metrics,omitempty"` // SGLang без --enable-metrics: метрик нет вовсе
	Win       int       `json:"win,omitempty"`        // за сколько секунд скорости и перцентили
	Running   *float64  `json:"running,omitempty"`
	Waiting   *float64  `json:"waiting,omitempty"`
	KV        *float64  `json:"kv,omitempty"`         // заполнение KV-кэша, %
	ReqS      *float64  `json:"req_s,omitempty"`      // завершено запросов в секунду
	PromptTPS *float64  `json:"prompt_tps,omitempty"` // токенов промпта в секунду
	GenTPS    *float64  `json:"gen_tps,omitempty"`    // сгенерировано токенов в секунду
	Preempt   *float64  `json:"preempt,omitempty"`    // вытеснено запросов за окно (не хватило KV-кэша)
	Errors    *float64  `json:"errors,omitempty"`     // ошибок за окно: ответы 5xx у vLLM и LiteLLM, отказы у TEI
	Aborted   *float64  `json:"aborted,omitempty"`    // отменено за окно
	TTFT      []float64 `json:"ttft,omitempty"`       // p50, p95, p99 до первого токена, секунды
	TPOT      []float64 `json:"tpot,omitempty"`       // на выходной токен
	E2E       []float64 `json:"e2e,omitempty"`        // весь запрос
}

type llmProc struct {
	engine, host, model string
	port, pid           int
	alt                 []int // куда еще стучаться за /metrics, если port молчит
	noMetrics           bool
}

// llmArg - значение флага командной строки: "--port 8000" и "--port=8000"
func llmArg(args []string, names ...string) string {
	for i, a := range args {
		for _, n := range names {
			if a == n && i+1 < len(args) {
				return args[i+1]
			}
			if strings.HasPrefix(a, n+"=") {
				return a[len(n)+1:]
			}
		}
	}
	return ""
}

func llmHas(args []string, name string) bool {
	for _, a := range args {
		if a == name || strings.HasPrefix(a, name+"=") {
			return true
		}
	}
	return false
}

// llmEngine - LLM-сервис по командной строке и порт его /metrics. Модуль python ищется только
// после -m: "grep vllm.entrypoints" сервисом не считается.
func llmEngine(args []string) (llmProc, bool) {
	var p llmProc
	if len(args) == 0 {
		return p, false
	}
	mod := func(m string) bool {
		for i := 1; i < len(args); i++ {
			if args[i-1] == "-m" && args[i] == m {
				return true
			}
		}
		return false
	}
	serve := -1 // vllm serve <модель>
	for i := 0; i+1 < len(args) && i < 3; i++ {
		if filepath.Base(args[i]) == "vllm" && args[i+1] == "serve" {
			serve = i + 1
			break
		}
	}
	switch {
	case serve >= 0 || mod("vllm.entrypoints.openai.api_server") || mod("vllm.entrypoints.api_server"):
		p.engine, p.port = "vllm", 8000
		p.model = llmArg(args, "--served-model-name", "--model")
		if p.model == "" && serve >= 0 && serve+1 < len(args) && !strings.HasPrefix(args[serve+1], "-") {
			p.model = args[serve+1]
		}
	case mod("sglang.launch_server"):
		p.engine, p.port = "sglang", 30000
		p.model = llmArg(args, "--served-model-name", "--model-path", "--model")
		p.noMetrics = !llmHas(args, "--enable-metrics")
	case filepath.Base(args[0]) == "text-embeddings-router":
		// метрики TEI на своем порту (--prometheus-port, по умолчанию 9000) на всех адресах. TEI 1.9
		// отдельного порта не открывает, /metrics у него на порту API: --port, без него 80 (так
		// задает образ TEI) или 3000 (умолчание самого TEI)
		p.engine, p.port = "tei", 9000
		p.model = llmArg(args, "--model-id")
		if n, err := strconv.Atoi(llmArg(args, "--prometheus-port")); err == nil && n > 0 && n < 65536 {
			p.port = n
		}
		p.alt = []int{80, 3000}
		if n, err := strconv.Atoi(llmArg(args, "--port")); err == nil && n > 0 && n < 65536 {
			p.alt = []int{n}
		}
		return p, true
	case filepath.Base(args[0]) == "litellm" || mod("litellm") ||
		len(args) > 1 && strings.HasPrefix(filepath.Base(args[0]), "python") && filepath.Base(args[1]) == "litellm":
		// прокси LiteLLM: метрики есть, только если в его конфиге callbacks: ["prometheus"]
		p.engine, p.port = "litellm", 4000
		p.model = llmArg(args, "--model")
	default:
		return p, false
	}
	if n, err := strconv.Atoi(llmArg(args, "--port")); err == nil && n > 0 && n < 65536 {
		p.port = n
	}
	p.host = llmArg(args, "--host")
	return p, true
}

var llmMarks = [][]byte{[]byte("vllm"), []byte("sglang"), []byte("text-embeddings-router"), []byte("litellm")}

// llmScan - процессы LLM-сервисов: командные строки всех процессов, разбираются только те, где
// есть имя движка. llmKnown - найденные в прошлый раз по pid (под llmState): модель с зависшего NFS держит
// память процесса занятой, и командная строка не читается, хотя сервис на месте.
var llmKnown = map[int]llmProc{}

func llmScan(proc string) []llmProc {
	ents, err := os.ReadDir(proc)
	if err != nil {
		return nil
	}
	var out []llmProc
	was := llmKnown
	llmKnown = map[int]llmProc{}
	defer func() {
		for _, p := range out {
			llmKnown[p.pid] = p
		}
	}()
	for _, e := range ents {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		b, err := readCmdline(proc + "/" + e.Name() + "/cmdline")
		if p, ok := was[pid]; ok && errors.Is(err, os.ErrDeadlineExceeded) {
			out = append(out, p)
		}
		if err != nil || len(b) == 0 {
			continue
		}
		hit := false
		for _, m := range llmMarks {
			if bytes.Contains(b, m) {
				hit = true
				break
			}
		}
		if !hit {
			continue
		}
		if p, ok := llmEngine(strings.Split(strings.TrimRight(string(b), "\x00"), "\x00")); ok {
			p.pid = pid
			out = append(out, p)
		}
	}
	return out
}

// netnsIP - адрес сетевого пространства процесса (контейнера, пода) из его fib_trie: первый
// локальный /32, кроме 127.0.0.0/8. Так адрес находится без доступа к Docker и Kubernetes.
func netnsIP(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	last := ""
	for _, ln := range strings.Split(string(b), "\n") {
		s := strings.TrimSpace(ln)
		if a, ok := strings.CutPrefix(s, "|-- "); ok {
			last = a
			continue
		}
		if strings.Contains(s, "/32 host LOCAL") && !strings.HasPrefix(last, "127.") && net.ParseIP(last) != nil {
			return last
		}
	}
	return ""
}

// llmAddr - куда стучаться за /metrics: процесс в сети хоста - на 127.0.0.1, в контейнере или поде -
// на адрес его сетевого пространства. Вторым значением - почему некуда.
func llmAddr(proc string, p llmProc, self string) (string, string) {
	h := strings.Trim(p.host, "[]")
	wild := h == "" || h == "0.0.0.0" || h == "::"
	local := h == "localhost" || h == "::1" || strings.HasPrefix(h, "127.")
	if !wild && !local {
		return h, ""
	}
	pd := proc + "/" + strconv.Itoa(p.pid)
	if ino := fileIno(pd + "/net/dev"); ino != "" && ino == self {
		return "127.0.0.1", ""
	}
	if local {
		return "", "local" // слушает только localhost внутри своего контейнера
	}
	if ip := netnsIP(pd + "/net/fib_trie"); ip != "" {
		return ip, ""
	}
	return "", "noaddr"
}

// procAge - сколько живет процесс, секунд (starttime из stat, поле 22)
func procAge(proc string, pid int, up float64) int64 {
	b, err := os.ReadFile(proc + "/" + strconv.Itoa(pid) + "/stat")
	if err != nil || up <= 0 {
		return 0
	}
	s := string(b)
	i := strings.LastIndexByte(s, ')')
	if i < 0 {
		return 0
	}
	f := strings.Fields(s[i+1:])
	if len(f) < 20 {
		return 0
	}
	st, err := strconv.ParseFloat(f[19], 64)
	if err != nil {
		return 0
	}
	if a := up - st/clkTck; a > 0 {
		return int64(a)
	}
	return 0
}

func llmOwner(proc string, pid int, conts, pods map[string]string) (string, string) {
	kind, id := procOwner(procCgroup(pid))
	switch kind {
	case "container":
		if n := conts[id]; n != "" {
			return kind, n
		}
		if len(id) > 12 {
			id = id[:12]
		}
		return kind, id
	case "pod":
		if n := pods[id]; n != "" {
			return kind, n
		}
		if len(id) > 8 {
			id = id[:8]
		}
		return kind, "pod " + id
	case "unit":
		return kind, id
	}
	return "", sysStr(proc + "/" + strconv.Itoa(pid) + "/comm")
}

type promSeries struct {
	labels string
	v      float64
}

type promSet map[string][]promSeries

// promParse - серии метрик с нужными префиксами из текстового формата Prometheus: имя -> серии
func promParse(body []byte, prefixes ...string) promSet {
	out := promSet{}
	for _, ln := range strings.Split(string(body), "\n") {
		if ln == "" || ln[0] == '#' {
			continue
		}
		want := false
		for _, p := range prefixes {
			if strings.HasPrefix(ln, p) {
				want = true
				break
			}
		}
		if !want {
			continue
		}
		var name, labels, rest string
		if i := strings.IndexByte(ln, '{'); i >= 0 {
			j := strings.LastIndexByte(ln, '}')
			if j < i {
				continue
			}
			name, labels, rest = ln[:i], ln[i+1:j], ln[j+1:]
		} else {
			sp := strings.IndexAny(ln, " \t")
			if sp < 0 {
				continue
			}
			name, rest = ln[:sp], ln[sp:]
		}
		f := strings.Fields(rest)
		if len(f) == 0 {
			continue
		}
		v, err := strconv.ParseFloat(f[0], 64)
		if err != nil || math.IsNaN(v) || math.Abs(v) > 1e18 { // Inf не ложится в JSON, и пропал бы весь отчет
			continue
		}
		out[name] = append(out[name], promSeries{labels, v})
	}
	return out
}

// promLabel - значение метки из строки меток серии
func promLabel(labels, key string) string {
	k := key + `="`
	for i := 0; i < len(labels); {
		j := strings.Index(labels[i:], k)
		if j < 0 {
			return ""
		}
		j += i
		if j == 0 || labels[j-1] == ',' || labels[j-1] == ' ' {
			rest := labels[j+len(k):]
			if e := strings.IndexByte(rest, '"'); e >= 0 {
				return rest[:e]
			}
			return ""
		}
		i = j + len(k)
	}
	return ""
}

// sum - сумма по сериям первой из имеющихся метрик (имена меняются от версии к версии движка)
func (m promSet) sum(names ...string) (float64, bool) {
	for _, n := range names {
		if ss, ok := m[n]; ok {
			t := 0.0
			for _, s := range ss {
				t += s.v
			}
			return t, true
		}
	}
	return 0, false
}

func (m promSet) max(names ...string) (float64, bool) {
	for _, n := range names {
		if ss, ok := m[n]; ok && len(ss) > 0 {
			t := ss[0].v
			for _, s := range ss[1:] {
				t = max(t, s.v)
			}
			return t, true
		}
	}
	return 0, false
}

// sumWhere - сумма серий метрики с меткой key=val
func (m promSet) sumWhere(name, key, val string) (float64, bool) {
	ss, ok := m[name]
	if !ok {
		return 0, false
	}
	t := 0.0
	for _, s := range ss {
		if promLabel(s.labels, key) == val {
			t += s.v
		}
	}
	return t, true
}

// label - метка первой серии метрики (имя модели)
func (m promSet) label(name, key string) string {
	for _, s := range m[name] {
		if v := promLabel(s.labels, key); v != "" {
			return v
		}
	}
	return ""
}

// llmHist - гистограмма, сложенная по всем сериям: верхние границы бакетов по возрастанию
// (последняя +Inf) и накопленные счетчики
type llmHist struct {
	le  []float64
	cnt []float64
}

func (m promSet) hist(names ...string) *llmHist {
	for _, n := range names {
		ss, ok := m[n+"_bucket"]
		if !ok {
			continue
		}
		acc := map[float64]float64{}
		for _, s := range ss {
			le, err := strconv.ParseFloat(promLabel(s.labels, "le"), 64)
			if err != nil {
				continue
			}
			acc[le] += s.v
		}
		if len(acc) < 2 {
			continue
		}
		h := &llmHist{}
		for le := range acc {
			h.le = append(h.le, le)
		}
		sort.Float64s(h.le)
		for _, le := range h.le {
			h.cnt = append(h.cnt, acc[le])
		}
		return h
	}
	return nil
}

func round2(x float64) float64 { return float64(int64(x*100+0.5)) / 100 }
func round4(x float64) float64 { return float64(int64(x*10000+0.5)) / 10000 }

// histQuantiles - p50, p95, p99 по приросту гистограммы между двумя замерами: линейно внутри
// бакета, выше последней конечной границы - она сама. nil - запросов за окно не было, бакеты
// сменились или счетчик сброшен.
func histQuantiles(a, b *llmHist) []float64 {
	if a == nil || b == nil || len(a.le) != len(b.le) || len(b.le) < 2 {
		return nil
	}
	d := make([]float64, len(b.le))
	for i := range b.le {
		if a.le[i] != b.le[i] {
			return nil
		}
		d[i] = b.cnt[i] - a.cnt[i]
		if d[i] < 0 {
			return nil
		}
		if i > 0 && d[i] < d[i-1] {
			d[i] = d[i-1] // серии читались не в один момент
		}
	}
	total := d[len(d)-1]
	if total <= 0 {
		return nil
	}
	q := func(p float64) float64 {
		rank := p * total
		lo, below := 0.0, 0.0
		for i, le := range b.le {
			if d[i] >= rank {
				if math.IsInf(le, 1) || d[i] == below {
					if math.IsInf(le, 1) {
						return lo
					}
					return le
				}
				return lo + (le-lo)*(rank-below)/(d[i]-below)
			}
			lo, below = le, d[i]
		}
		return lo
	}
	return []float64{round4(q(0.5)), round4(q(0.95)), round4(q(0.99))}
}

// llmSnap - накопительные счетчики и гистограммы одного замера
type llmSnap struct {
	at   time.Time
	ctr  map[string]float64
	hist map[string]*llmHist
}

type llmGauge struct {
	running, waiting, kv *float64
	model                string
}

func fptr(v float64) *float64 { return &v }

// llmRead - что берется из метрик движка: мгновенные значения и накопительные счетчики
func llmRead(engine string, m promSet) (llmGauge, llmSnap) {
	var g llmGauge
	s := llmSnap{ctr: map[string]float64{}, hist: map[string]*llmHist{}}
	gauge := func(dst **float64, names ...string) {
		if v, ok := m.sum(names...); ok {
			*dst = fptr(v)
		}
	}
	ctr := func(k string, names ...string) {
		if v, ok := m.sum(names...); ok {
			s.ctr[k] = v
		}
	}
	switch engine {
	case "vllm":
		gauge(&g.running, "vllm:num_requests_running")
		gauge(&g.waiting, "vllm:num_requests_waiting")
		if v, ok := m.max("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"); ok {
			g.kv = fptr(round1(v * 100))
		}
		g.model = m.label("vllm:num_requests_running", "model_name")
		ctr("prompt", "vllm:prompt_tokens_total")
		ctr("gen", "vllm:generation_tokens_total")
		ctr("req", "vllm:request_success_total", "vllm:e2e_request_latency_seconds_count")
		ctr("preempt", "vllm:num_preemptions_total")
		if v, ok := m.sumWhere("vllm:request_success_total", "finished_reason", "abort"); ok {
			s.ctr["abort"] = v
		}
		if v, ok := m.sumWhere("http_requests_total", "status", "5xx"); ok {
			s.ctr["err"] = v
		}
		s.hist["ttft"] = m.hist("vllm:time_to_first_token_seconds")
		s.hist["tpot"] = m.hist("vllm:inter_token_latency_seconds", "vllm:time_per_output_token_seconds",
			"vllm:request_time_per_output_token_seconds")
		s.hist["e2e"] = m.hist("vllm:e2e_request_latency_seconds")
	case "sglang":
		gauge(&g.running, "sglang:num_running_reqs")
		gauge(&g.waiting, "sglang:num_queue_reqs")
		if v, ok := m.max("sglang:token_usage"); ok {
			g.kv = fptr(round1(v * 100))
		}
		g.model = m.label("sglang:num_running_reqs", "model_name")
		ctr("prompt", "sglang:prompt_tokens_total")
		ctr("gen", "sglang:generation_tokens_total")
		ctr("req", "sglang:e2e_request_latency_seconds_count", "sglang:num_requests_total")
		s.hist["ttft"] = m.hist("sglang:time_to_first_token_seconds")
		s.hist["tpot"] = m.hist("sglang:inter_token_latency_seconds", "sglang:time_per_output_token_seconds",
			"sglang:request_time_per_output_token_seconds")
		s.hist["e2e"] = m.hist("sglang:e2e_request_latency_seconds")
	case "tei":
		gauge(&g.waiting, "te_queue_size")
		ctr("req", "te_request_success", "te_request_success_total")
		ctr("err", "te_request_failure", "te_request_failure_total")
		ctr("prompt", "te_request_input_length_sum")
		s.hist["e2e"] = m.hist("te_request_duration", "te_embed_duration")
	case "litellm":
		// задержки не считаются: за прокси и чат, и эмбеддинги, их общий p95 ничего не говорит,
		// а сами модели агент видит на их нодах. Свой запрос к /metrics в in-flight тоже есть
		if v, ok := m.sum("litellm_in_flight_requests"); ok {
			g.running = fptr(max(v-1, 0))
		}
		ctr("req", "litellm_proxy_total_requests_metric_total")
		ctr("prompt", "litellm_input_tokens_metric_total")
		ctr("gen", "litellm_output_tokens_metric_total")
		if ss, ok := m["litellm_proxy_total_requests_metric_total"]; ok {
			t := 0.0
			for _, x := range ss {
				if strings.HasPrefix(promLabel(x.labels, "status_code"), "5") {
					t += x.v
				}
			}
			s.ctr["err"] = t
		}
	}
	return g, s
}

// llmReset - счетчик меньше прошлого: процесс перезапустился, окно заново
func llmReset(prev, cur llmSnap) bool {
	for k, v := range cur.ctr {
		if p, ok := prev.ctr[k]; ok && v < p {
			return true
		}
	}
	return false
}

// llmCompute - заполняет сервис по свежему /metrics и истории замеров, возвращает историю
func llmCompute(inf *llmInfo, body []byte, hist []llmSnap, now time.Time) []llmSnap {
	// у LiteLLM /metrics на мегабайты (метки по ключам и клиентам): берутся только нужные имена
	g, s := llmRead(inf.Engine, promParse(body, "vllm:", "sglang:", "te_", "http_requests_total",
		"litellm_in_flight_requests", "litellm_proxy_total_requests_metric_total",
		"litellm_input_tokens_metric_total", "litellm_output_tokens_metric_total"))
	s.at = now
	inf.OK = true
	inf.Running, inf.Waiting, inf.KV = g.running, g.waiting, g.kv
	if g.model != "" {
		inf.Model = truncRunes(g.model, 120)
	}
	if n := len(hist); n > 0 && llmReset(hist[n-1], s) {
		hist = nil
	}
	hist = append(hist, s)
	for len(hist) > 1 && now.Sub(hist[1].at) >= llmWindow {
		hist = hist[1:]
	}
	base := hist[0]
	w := now.Sub(base.at)
	if w < llmMinWin {
		return hist
	}
	sec := w.Seconds()
	inf.Win = int(sec)
	diff := func(k string) (float64, bool) {
		a, ok1 := base.ctr[k]
		b, ok2 := s.ctr[k]
		return b - a, ok1 && ok2
	}
	if d, ok := diff("req"); ok {
		inf.ReqS = fptr(round2(d / sec))
	}
	if d, ok := diff("prompt"); ok {
		inf.PromptTPS = fptr(round1(d / sec))
	}
	if d, ok := diff("gen"); ok {
		inf.GenTPS = fptr(round1(d / sec))
	}
	if d, ok := diff("preempt"); ok {
		inf.Preempt = fptr(d)
	}
	if d, ok := diff("err"); ok {
		inf.Errors = fptr(d)
	}
	if d, ok := diff("abort"); ok {
		inf.Aborted = fptr(d)
	}
	inf.TTFT = histQuantiles(base.hist["ttft"], s.hist["ttft"])
	inf.TPOT = histQuantiles(base.hist["tpot"], s.hist["tpot"])
	inf.E2E = histQuantiles(base.hist["e2e"], s.hist["e2e"])
	return hist
}

// без прокси из окружения агента: адреса локальные
var llmHTTP = &http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}

func llmFetch(u string) ([]byte, string) {
	resp, err := llmHTTP.Get(u)
	if err != nil {
		s := strings.ToLower(err.Error())
		switch {
		case strings.Contains(s, "refused"):
			return nil, "refused"
		case strings.Contains(s, "timeout") || strings.Contains(s, "deadline"):
			return nil, "timeout"
		}
		return nil, "net"
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, "http " + strconv.Itoa(resp.StatusCode)
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return nil, "read"
	}
	return b, ""
}

var llmState = struct {
	sync.Mutex
	last  time.Time
	out   []llmInfo
	snaps map[string][]llmSnap
}{snaps: map[string][]llmSnap{}}

// collectLLM - LLM-сервисы ноды. Один сервис - несколько процессов с той же командной строкой
// (воркеры): ключ - движок, сетевое пространство и порт, берется старший процесс.
func collectLLM(proc string, conts, pods map[string]string, now time.Time) []llmInfo {
	llmState.Lock()
	defer llmState.Unlock()
	if !llmState.last.IsZero() && now.Sub(llmState.last) < llmEvery {
		return llmState.out
	}
	llmState.last = now
	self := fileIno(proc + "/self/net/dev")
	up := procUptime()
	by := map[string]llmProc{}
	for _, p := range llmScan(proc) {
		key := p.engine + "|" + fileIno(proc+"/"+strconv.Itoa(p.pid)+"/net/dev") + "|" + strconv.Itoa(p.port)
		if q, ok := by[key]; !ok || p.pid < q.pid {
			by[key] = p
		}
	}
	keys := make([]string, 0, len(by))
	for k := range by {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]llmInfo, len(keys))
	bodies := make([][]byte, len(keys))
	var wg sync.WaitGroup
	for i, k := range keys {
		p := by[k]
		out[i] = llmInfo{Engine: p.engine, Port: p.port, Model: truncRunes(p.model, 120),
			Up: procAge(proc, p.pid, up), NoMetrics: p.noMetrics}
		out[i].Kind, out[i].Name = llmOwner(proc, p.pid, conts, pods)
		if p.noMetrics {
			continue
		}
		host, why := llmAddr(proc, p, self)
		if host == "" {
			out[i].Err = why
			continue
		}
		// LiteLLM отвечает на /metrics редиректом на /metrics/
		path := "/metrics"
		if p.engine == "litellm" {
			path = "/metrics/"
		}
		wg.Add(1)
		go func(i int, ports []int) {
			defer wg.Done()
			for _, port := range ports {
				bodies[i], out[i].Err = llmFetch("http://" + net.JoinHostPort(host, strconv.Itoa(port)) + path)
				if bodies[i] != nil {
					out[i].Port = port
					return
				}
			}
		}(i, append([]int{p.port}, p.alt...))
	}
	wg.Wait()
	seen := map[string]bool{}
	for i, k := range keys {
		seen[k] = true
		if bodies[i] != nil {
			llmState.snaps[k] = llmCompute(&out[i], bodies[i], llmState.snaps[k], now)
		}
	}
	for k := range llmState.snaps {
		if !seen[k] {
			delete(llmState.snaps, k)
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	llmState.out = out
	return out
}
