package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestBackupServerDeployStorage(t *testing.T) {
	for mount, want := range map[string]bool{
		"": true, "/": true, "/backup": true, "/srv/archive-2": true,
		"relative": false, "/backup/../other": false, "/backup//other": false,
		"/backup\naction=update_image": false, "/backup:$HOME": false,
	} {
		lines, ok := backupServerLines(backupCommand{Action: "deploy_server", Port: 64100, StorageMount: mount})
		if ok != want {
			t.Errorf("mount %q: got ok %v, want %v", mount, ok, want)
		}
		if want && mount != "" && (len(lines) != 3 || lines[2] != "storage_mount="+mount) {
			t.Errorf("mount %q: unexpected spool lines %q", mount, lines)
		}
	}
}

func TestLocalProbeTarget(t *testing.T) {
	for _, p := range []siteProbe{
		{URL: "http://example.com/"},
		{URL: "https://example.com/health", Method: "head"},
		{URL: "https://example.com:443/", Method: "GET"},
		{URL: "http://example.com:80/x"},
	} {
		if err := localProbeTargetOK(p); err != nil {
			t.Fatalf("%+v: %v", p, err)
		}
	}
	for _, p := range []siteProbe{
		{URL: "http://example.com:2375/containers/db/json"},
		{URL: "https://example.com:2019/"},
		{URL: "http://example.com/containers/db/stop", Method: "POST"},
		{URL: "https://example.com/", Method: "PUT"},
		{URL: "ftp://example.com/"},
	} {
		if err := localProbeTargetOK(p); err == nil {
			t.Fatalf("accepted %+v", p)
		}
		if r := probeSite(p); r.Error == "" {
			t.Fatalf("probeSite went on with %+v", p)
		}
	}
}

// localDialer itself refuses any port but 80/443, whatever reaches it
func TestLocalDialerPort(t *testing.T) {
	hit := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hit = true }))
	defer srv.Close()
	port := srv.URL[strings.LastIndex(srv.URL, ":")+1:]
	r := probeSiteLocal(siteProbe{URL: "http://example.com:" + port + "/"})
	if hit || !strings.Contains(r.Error, "80 и 443") {
		t.Fatalf("hit=%v err=%q", hit, r.Error)
	}
	if _, err := probeRequest(siteProbe{Method: "DELETE"}, "http://example.com/"); err == nil {
		t.Fatal("DELETE accepted")
	}
}

func TestScrubCmdline(t *testing.T) {
	cases := map[string]string{
		"mysql -uroot -pfakepass shop":               "mysql -uroot -p*** shop",
		"/usr/bin/mysqldump -h db -pfakepass --all":  "/usr/bin/mysqldump -h db -p*** --all",
		"sshpass -p fakepass ssh host":               "sshpass -p *** ssh host",
		"redis-cli -h 127.0.0.1 -a fakepass ping":    "redis-cli -h 127.0.0.1 -a *** ping",
		"app --password fakepass --port 80":          "app --password *** --port 80",
		"app --password=fakepass":                    "app --password=***",
		"redis-server *:6379 --requirepass fakepass": "redis-server *:6379 --requirepass *** ",
		"psql postgres://u:fakepass@db/x":            "psql postgres://u:***@db/x",
		"ssh -p 2221 host":                           "ssh -p 2221 host",
		"nginx: worker process":                      "nginx: worker process",
		"mysql -h db -P 3306":                        "mysql -h db -P 3306",
	}
	for in, want := range cases {
		if got := scrubCmdline(in); strings.TrimSpace(got) != strings.TrimSpace(want) {
			t.Errorf("%q -> %q, want %q", in, got, want)
		}
	}
}

func TestScrubLog(t *testing.T) {
	id := "3f4e5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f"
	in := "sudo: u : COMMAND=/usr/bin/mysql -uroot -pfakepass db\n" +
		"app[1]: login password=fakepass ok\n" +
		"dockerd: container " + id + " started\n" +
		"x: redis-cli -a fakepass info\n"
	got := scrubLog(in)
	if strings.Contains(got, "fakepass") {
		t.Fatalf("secret left:\n%s", got)
	}
	if !strings.Contains(got, id) {
		t.Fatalf("container id masked:\n%s", got)
	}
}

func TestBackupSecrets(t *testing.T) {
	for _, s := range []string{"fakepass", "fake-token-example", "AbC123+/=_.,:@%-x"} {
		if !backupSecretRe.MatchString(s) {
			t.Fatalf("rejected %q", s)
		}
	}
	for _, s := range []string{"", "short", `fake"pass`, "fake$pass1", "fake;pass1", "fake pass1", "~fakepass", "fake`pass`", `fake\pass1`, "fakepass\nx=y"} {
		if backupSecretRe.MatchString(s) {
			t.Fatalf("accepted %q", s)
		}
	}
	for _, u := range []string{
		"rest:http://node-a:fakepass@203.0.113.7:64100/node-a",
		"rest:https://node-a:fakepass@backup.example.com:64101/node-a/",
		"rest:https://node-a:fakepass@[2001:db8::7]:64101/node-a",
	} {
		if !backupRepoURLRe.MatchString(u) {
			t.Fatalf("rejected %q", u)
		}
	}
	for _, u := range []string{
		"rest:http://node-a:fake$pass@203.0.113.7:64100/node-a",
		"rest:http://203.0.113.7:64100/a;id",
		"rest:http://203.0.113.7:64100/a b",
		"sftp:203.0.113.7:/a",
		`rest:http://203.0.113.7:64100/a"`,
	} {
		if backupRepoURLRe.MatchString(u) {
			t.Fatalf("accepted %q", u)
		}
	}
}

func TestProvisionClientLines(t *testing.T) {
	good := backupCommand{Action: "provision_client", Name: "node-a", Hpass: "fake-token-example",
		Repopass: "fakepass", ClientIP: "203.0.113.5"}
	invalid := []func(*backupCommand){
		func(c *backupCommand) { c.Repopass = `a";touch /root/x;"` },
		func(c *backupCommand) { c.Repopass = "" },
		func(c *backupCommand) { c.Hpass = "fake:pass1" },
		func(c *backupCommand) { c.Hpass = "short" },
		func(c *backupCommand) { c.Name = ".." },
		func(c *backupCommand) { c.Name = ".htpasswd" },
		func(c *backupCommand) { c.Name = "-x" },
	}
	for _, action := range []string{"provision_client", "provision_new"} {
		good.Action = action
		if lines, ok := backupServerLines(good); !ok || lines[0] != "action="+action {
			t.Fatalf("wrong spool action for %s: %v", action, lines)
		}
		for _, mut := range invalid {
			c := good
			mut(&c)
			if _, ok := backupServerLines(c); ok {
				t.Fatalf("accepted %+v", c)
			}
		}
	}
	if _, ok := backupServerLines(backupCommand{Action: "get_client_creds", Name: "."}); ok {
		t.Fatal("get_client_creds accepted .")
	}
}

func TestBackupHostAllowed(t *testing.T) {
	old := backupAllowFile
	defer func() { backupAllowFile = old }()
	backupAllowFile = filepath.Join(t.TempDir(), "backup-allow")
	u := "rest:https://node-a:fakepass@203.0.113.7:64101/node-a"
	if ok, _ := backupHostAllowed(u); !ok {
		t.Fatal("no file - the helper decides")
	}
	os.WriteFile(backupAllowFile, []byte("# servers\n198.51.100.2\n203.0.113.7  # main\n"), 0o644)
	if ok, why := backupHostAllowed(u); !ok {
		t.Fatalf("listed host refused: %s", why)
	}
	if ok, why := backupHostAllowed("rest:https://node-a:fakepass@[2001:db8::7]:64101/node-a"); ok || !strings.Contains(why, "2001:db8::7") {
		t.Fatalf("unlisted host: %v %q", ok, why)
	}
}

func TestDumpDirSystem(t *testing.T) {
	for _, d := range []string{"/backup", "/data/dumps", "/mnt/backup", "/home/app/dumps", "/srv", "/opt/dumps", "/var/backups"} {
		if !dumpDirOK(d) {
			t.Fatalf("rejected %s", d)
		}
	}
	for _, d := range []string{"/", "/var", "/var/lib", "/var/lib/", "/var/lib/mysql", "/etc", "/usr/local", "/tmp",
		"/root", "/home", "/lib65/kervax", "/boot", "/var/log/x", "/run/x", "/proc", "/a b", "/a;b"} {
		if dumpDirOK(d) {
			t.Fatalf("accepted %s", d)
		}
	}
}

func TestManifestFresh(t *testing.T) {
	now := time.Date(2026, 10, 24, 12, 0, 0, 0, time.UTC)
	m := manifest{Version: "2.52", ReleasedAt: "2026-10-20T09:15:00.123456+00:00"}
	if err := manifestFresh(m, now); err != nil {
		t.Fatal(err)
	}
	for _, ra := range []string{"", "yesterday", "2026-05-01T00:00:00+00:00", "2026-10-30T00:00:00+00:00"} {
		m.ReleasedAt = ra
		if manifestFresh(m, now) == nil {
			t.Fatalf("accepted released_at %q", ra)
		}
	}
}

func TestPanelURL(t *testing.T) {
	for _, u := range []string{"https://panel.example.com", "https://panel.example.com:8443/", "http://127.0.0.1:8000", "http://localhost:8000"} {
		if err := panelURLOK(u); err != nil {
			t.Fatalf("%s: %v", u, err)
		}
	}
	for _, u := range []string{"http://panel.example.com", "http://127.panel.example.com", "http://203.0.113.9:8000", "ftp://panel.example.com", "panel.example.com"} {
		if panelURLOK(u) == nil {
			t.Fatalf("accepted %s", u)
		}
	}
}

// a newline inside a value would add keys of its own to the request (the last one wins)
func TestSpoolRejectsNewlines(t *testing.T) {
	dir := t.TempDir()
	ok, out := spoolInFor(dir, dir, 1, []string{"action=provision", "repopass=fakepass\naction=deprovision"}, "test", time.Second)
	if ok || !strings.Contains(out, "недопустимый символ") {
		t.Fatalf("%v %q", ok, out)
	}
	if ents, _ := os.ReadDir(dir); len(ents) != 0 {
		t.Fatalf("a request was written: %v", ents)
	}
}

// Пароль без логина в адресе (redis://:пароль@) и слитный пароль sshpass -pПАРОЛЬ
func TestScrubPasswordWithoutUserAndAttachedSshpass(t *testing.T) {
	for in, scrub := range map[string]func(string) string{
		"celery worker -b redis://:fakepass@redis:6379/0":  scrubCmdline,
		"sshpass -pfakepass ssh -p 2221 host":              scrubCmdline,
		"/usr/bin/sshpass -pfakepass rsync -a x host:/y":   scrubCmdline,
		"app: connect redis://:fakepass@cache:6379 failed": scrubSecrets,
		"sudo: u : COMMAND=/usr/bin/sshpass -pfakepass ssh host\n" +
			"worker: broker redis://:fakepass@cache:6379/1 lost": scrubLog,
	} {
		if got := scrub(in); strings.Contains(got, "fakepass") {
			t.Errorf("%q -> %q", in, got)
		}
	}
	if got := scrubCmdline("sshpass -pfakepass ssh host"); got != "sshpass -p*** ssh host" {
		t.Errorf("got %q", got)
	}
	if got := scrubSecrets("redis://:fakepass@cache:6379"); got != "redis://:***@cache:6379" {
		t.Errorf("got %q", got)
	}
}

// Кред-переменная СУБД-пода с паролем в значении (DATABASE_URL, *_PWD) уходит без значения
func TestKubeCredPlainValueWithoutSecrets(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		env := []map[string]string{
			{"name": "POSTGRES_USER", "value": "app"},
			{"name": "DATABASE_URL", "value": "postgres://app:fakepass@127.0.0.1:5432/app"},
			{"name": "MYSQL_ROOT_PWD", "value": "fakepass"},
		}
		json.NewEncoder(w).Encode(map[string]any{"items": []any{map[string]any{
			"metadata": map[string]any{"name": "db-0", "namespace": "sample"},
			"spec":     map[string]any{"containers": []any{map[string]any{"name": "db", "image": "postgres:17", "env": env}}},
			"status":   map[string]any{"phase": "Running"},
		}}})
	}))
	defer srv.Close()
	pods, _ := kubePods(srv.Client(), &kubeConf{Server: srv.URL}, &kubeLater{})
	if len(pods) != 1 || pods[0].Cred == nil {
		t.Fatalf("pods %+v", pods)
	}
	b, _ := json.Marshal(pods[0].Cred)
	if strings.Contains(string(b), "fakepass") || !strings.Contains(string(b), `"value":"app"`) {
		t.Fatalf("cred %s", b)
	}
}

// Опции sshpass - только до его команды: -p2221 у ssh и -pav у rsync - не пароль
func TestScrubSshpassOptionsOnly(t *testing.T) {
	for in, want := range map[string]string{
		"sshpass -f /etc/pw ssh -p2221 host":       "sshpass -f /etc/pw ssh -p2221 host",
		"sshpass -f /etc/pw ssh -p 2221 host":      "sshpass -f /etc/pw ssh -p 2221 host",
		"sshpass -e rsync -pav src host:/dst":      "sshpass -e rsync -pav src host:/dst",
		"sshpass -pfakepass scp -P 2221 a host:b":  "sshpass -p*** scp -P 2221 a host:b",
		"sshpass -v -p fakepass ssh -p2221 host":   "sshpass -v -p *** ssh -p2221 host",
		"sshpass -vpfakepass ssh host":             "sshpass -vp*** ssh host",
		"sshpass -P assword: -p fakepass ssh host": "sshpass -P assword: -p *** ssh host",
	} {
		if got := scrubCmdline(in); got != want {
			t.Errorf("cmdline %q -> %q, want %q", in, got, want)
		}
		log := "sudo: u : COMMAND=/usr/bin/" + in
		if got, want := scrubLog(log), "sudo: u : COMMAND=/usr/bin/"+want; got != want {
			t.Errorf("log %q -> %q, want %q", log, got, want)
		}
	}
}

// Пароль с @ маскируется целиком; адреса без пароля не трогаются
func TestScrubURLPasswordWithAt(t *testing.T) {
	for in, want := range map[string]string{
		"redis://:p@ss@cache:6379":        "redis://:***@cache:6379",
		"amqp://guest:fake@pw@mq:5672/vh": "amqp://guest:***@mq:5672/vh",
		"redis://cache:6379/0":            "redis://cache:6379/0",
		"ssh://git@host:22/repo":          "ssh://git@host:22/repo",
		"http://host:8080/a@b":            "http://host:8080/a@b",
		"http://[::1]:8080/x":             "http://[::1]:8080/x",
	} {
		if got := scrubLog(in); got != want {
			t.Errorf("%q -> %q, want %q", in, got, want)
		}
	}
}

// Безобидное длинное значение кред-переменной (имя пользователя) отдается как есть
func TestKubeCredLongPlainValueKept(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		env := []map[string]string{
			{"name": "POSTGRES_USER", "value": "svc_reporting_readonly_user_2024a"},
			{"name": "DATABASE_URL", "value": "postgres://app@db:5432/app"},
		}
		json.NewEncoder(w).Encode(map[string]any{"items": []any{map[string]any{
			"metadata": map[string]any{"name": "db-0", "namespace": "sample"},
			"spec":     map[string]any{"containers": []any{map[string]any{"name": "db", "image": "postgres:17", "env": env}}},
			"status":   map[string]any{"phase": "Running"},
		}}})
	}))
	defer srv.Close()
	pods, _ := kubePods(srv.Client(), &kubeConf{Server: srv.URL}, &kubeLater{})
	if len(pods) != 1 || pods[0].Cred == nil {
		t.Fatalf("pods %+v", pods)
	}
	b, _ := json.Marshal(pods[0].Cred)
	if !strings.Contains(string(b), "svc_reporting_readonly_user_2024a") || !strings.Contains(string(b), "postgres://app@db:5432/app") {
		t.Fatalf("cred %s", b)
	}
}

// sshpass не первым словом (sudo, timeout, env, bash -c) и пароль в кавычках
func TestScrubSshpassAnywhereAndQuoted(t *testing.T) {
	for in, want := range map[string]string{
		"sudo sshpass -pfakepw ssh -p2221 host":              "sudo sshpass -p*** ssh -p2221 host",
		"timeout 30 sshpass -p fakepw ssh -p 2221 host":      "timeout 30 sshpass -p *** ssh -p 2221 host",
		"env A=1 /usr/bin/sshpass -pfakepw scp -P 2221 a b":  "env A=1 /usr/bin/sshpass -p*** scp -P 2221 a b",
		"bash -c sshpass -pfakepw ssh host":                  "bash -c sshpass -p*** ssh host",
		"sh -c true;sshpass -pfakepw ssh host":               "sh -c true;sshpass -p*** ssh host",
		"bash -c sshpass -p 'fake pw' ssh -p2221 host":       "bash -c sshpass -p *** *** ssh -p2221 host",
		"bash -c sshpass -p'fake pw x' ssh host":             "bash -c sshpass -p*** *** *** ssh host",
		"bash -c sshpass -f /etc/pw rsync -pav src host:dst": "bash -c sshpass -f /etc/pw rsync -pav src host:dst",
	} {
		if got := scrubCmdline(in); got != want {
			t.Errorf("cmdline %q -> %q, want %q", in, got, want)
		}
	}
	for in, want := range map[string]string{
		`COMMAND=/usr/bin/sshpass -p 'fake pw' ssh host`:          `COMMAND=/usr/bin/sshpass -p *** ssh host`,
		`COMMAND=/usr/bin/sshpass -p "fakepw" ssh host`:           `COMMAND=/usr/bin/sshpass -p *** ssh host`,
		`COMMAND=/usr/bin/sshpass -p'fakepw' ssh -p2221 host`:     `COMMAND=/usr/bin/sshpass -p*** ssh -p2221 host`,
		`COMMAND=/usr/bin/sshpass -P 'Pass word:' -p "fake pw" x`: `COMMAND=/usr/bin/sshpass -P 'Pass word:' -p *** x`,
	} {
		if got := scrubLog(in); got != want {
			t.Errorf("log %q -> %q, want %q", in, got, want)
		}
	}
}

// Маска адреса не выходит за кавычку строки JSON; пароль с @ по-прежнему целиком
func TestScrubURLStaysInsideJSONString(t *testing.T) {
	for in, want := range map[string]string{
		`{"url":"http://h:80","by":"@ops"}`:                `{"url":"http://h:80","by":"@ops"}`,
		`{"url":"redis://:fakepw@cache:6379","by":"@ops"}`: `{"url":"redis://:***@cache:6379","by":"@ops"}`,
		"redis://:p@ss@cache:6379":                         "redis://:***@cache:6379",
		"amqp://guest:fake@pw@mq:5672/vh":                  "amqp://guest:***@mq:5672/vh",
	} {
		if got := scrubSecrets(in); got != want {
			t.Errorf("%q -> %q, want %q", in, got, want)
		}
	}
}

// Те же строки, что у маски панели и helper'ов (backend/tests/test_helper_secret_mask.py)
func TestScrubLogMoreForms(t *testing.T) {
	for in, want := range map[string]string{
		`dial root:S3cret@tcp(mysql:3306)/shop: i/o timeout`:   `dial root:***@tcp(mysql:3306)/shop: i/o timeout`,
		`open "app:S3@/:x@unix(/run/mysqld/mysqld.sock)/shop"`: `open "app:***@unix(/run/mysqld/mysqld.sock)/shop"`,
		`a:S3cret@tcp(db1:3306)/x b:S3cret@tcp6([::1]:3306)/x`: `a:***@tcp(db1:3306)/x b:***@tcp6([::1]:3306)/x`,
		`minio: secretKey: S3cret rejected`:                    `minio: secretKey: *** rejected`,
		`config &{Host:s3 SecretKey:S3cret Region:eu}`:         `config &{Host:s3 SecretKey:*** Region:eu}`,
		`body {\"password\":\"S3cret\",\"user\":\"bob\"}`:      `body {\"password\":\"***\",\"user\":\"bob\"}`,
		`'password' => 'S3cret', 'host' => 'db'`:               `'password' => '***', 'host' => 'db'`,
		`run curl -H "Cookie: S3cret" https://x.example.test`:  `run curl -H "Cookie: ***" https://x.example.test`,
		`run curl -b sid=S3cret https://x.example.test`:        `run curl -b *** https://x.example.test`,
		`run curl --cookie="a=S3cret; b=2" -s x.example.test`:  `run curl --cookie=*** -s x.example.test`,
		`run curl -d "a\"b;c" --cookie sid=S3cret -s x`:        `run curl -d "a\"b;c" --cookie *** -s x`,
		`run curl -b /tmp/jar.txt https://x.example.test`:      "",
		`Cookie: session=S3cret; theme=dark`:                   `Cookie: ***`,
		`minio: privateKey: S3cret rejected`:                   `minio: privateKey: *** rejected`,
		// обычные строки целы
		`tls: privateKey: loaded from disk`:                        "",
		`invalid cookie: name is empty`:                            "",
		`user: bob logged in from 192.0.2.7`:                       "",
		`chown user:group /srv/app`:                                "",
		`listen tcp(0.0.0.0:80): address already in use`:           "",
		`dial app@tcp(db:3306)/shop: connection refused`:           "",
		`token count: 512, limit: 4096`:                            "",
		`curl https://api.example.test:8443/v1/users returned 502`: "",
		`curl: (7) Failed to connect to 192.0.2.7 port 8443`:       "",
		`curl failed; docker run -u 1000:1000 app`:                 "",
		`secretKeyRef: name db-credentials not found`:              "",
		"Set-Cookie: a=1\nnext line":                               "Set-Cookie: ***\nnext line",
	} {
		if want == "" {
			want = in
		}
		if got := scrubLog(in); got != want || scrubLog(got) != got {
			t.Errorf("%s\n got %s\nwant %s", in, got, want)
		}
	}
}

// Злая строка в 64 КБ не должна занять агент: журнал узла пишет кто угодно
func TestScrubLogLongLine(t *testing.T) {
	for _, unit := range []string{"a:", "@tcp(", "a:b@tcp(", "cookie: a", "cookie:a=", "curl ", `curl \";`, `curl "\";`, "secretkey", "password=>", `\`, "://a:"} {
		s := strings.Repeat(unit, 64<<10/len(unit))
		st := time.Now()
		scrubSecrets(s + "@tcp(")
		if d := time.Since(st); d > 20*time.Second { // обычно десятки мс, с -race на занятой машине - секунды
			t.Errorf("%q: %s", unit, d)
		} else {
			t.Logf("%q: %s", unit, d)
		}
	}
}

func TestScrubLogCurlPassword(t *testing.T) {
	in := `curl -fsS -u admin:S3cret https://x.example.test:8443`
	want := `curl -fsS -u admin:*** https://x.example.test:8443`
	if got := scrubLog(in); got != want {
		t.Errorf("got %s, want %s", got, want)
	}
}
