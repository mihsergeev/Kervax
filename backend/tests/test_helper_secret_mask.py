"""Секреты в текстах helper'ов cron, logerr, queues и workers (12.2026): команды кронов, строки
ошибок из логов, ошибки упавших задач, строки логов и ошибки запуска воркеров уходили на панель с
неполной маской - Bearer-токен после "Authorization: ***", пароль в адресе, -a у redis-cli, ключи
AWS, токены GitHub и прочее. Их видят все, кому виден сервер, они идут в алерты и Telegram.

Одна маска (блок "secret mask") одинаково во всех четырех helper'ах, гоняется по-настоящему в mawk,
gawk и busybox awk на синтетических строках; те же правила на панели (app/secret_masks.py) для
отчетов старых helper'ов - через настоящий POST /api/agent/report. Отдельно - обычные строки не
меняются."""
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.secret_masks import clean_helper_report, cron_key_form, mask_secrets, same_mask

AGENT = Path(__file__).resolve().parents[2] / "agent"
HELPERS = ("cron-setup.sh", "logerr-setup.sh", "queues-setup.sh", "workers-setup.sh")
BASH = shutil.which("bash")
NEED_SH = pytest.mark.skipif(sys.platform != "linux" or not BASH or "system32" in BASH.lower(),
                             reason="нужны Linux, bash и GNU coreutils")

S = "s3cr3t-example"
JWT = ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxIn0", "c2lnbmF0dXJlLWV4YW1wbGU"))
GH = "ghp" "_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
TG = "123456789:" "AA" "HdqTcvCH1vGWJxfSeofSAs0K5PALDsaw2"
# токен без известного формата: его прячет только правило по месту (ключ, флаг, схема)
OPQ = "Opq7xT2v" "R9kLm4Wn"
# секреты, которых не должно остаться нигде (без коротких: "pass word" и "abc123def" - части строк)
LEAKS = (S, JWT.split(".")[2], GH[4:], TG.split(":")[1], "IOSFODNN7EXAMPLE", "MIIEowIBAAKCAQEA", "dXNlcjpwYXNzd29yZA",
         "abcDEF123456", "p%40ss-example", "wJalrXUtnFEMI")

MASKED = [
    (f"psql postgres://app:{S}@db.example.test:5432/app", "psql postgres://app:***@db.example.test:5432/app"),
    (f"redis-cli -u redis://:{S}@192.0.2.10:6379 ping", "redis-cli -u redis://:***@192.0.2.10:6379 ping"),
    (f"celery -b amqp://guest:{S}@mq.example.test// worker", "celery -b amqp://guest:***@mq.example.test// worker"),
    ("MONGO=mongodb+srv://u:p%40ss-example@cluster.example.test/db", "MONGO=mongodb+srv://u:***@cluster.example.test/db"),
    (f"curl -s https://api.example.test/v1?token={S}&page=2", "curl -s https://api.example.test/v1?token=***&page=2"),
    (f"wget https://x.example.test/f?Api%5FKey={S}", "wget https://x.example.test/f?Api%5FKey=***"),
    ("GET /cb?X-Amz-Signature=abc123def&X-Amz-Credential=EXAMPLE%2F2026 HTTP/1.1",
     "GET /cb?X-Amz-Signature=***&X-Amz-Credential=*** HTTP/1.1"),
    (f"GET /oauth?access_token={S}#frag", "GET /oauth?access_token=***#frag"),
    (f"DB_PASSWORD={S} /srv/app/bin/sync.sh", "DB_PASSWORD=*** /srv/app/bin/sync.sh"),
    (f"export API_SECRET={S}; /usr/local/bin/job", "export API_SECRET=***; /usr/local/bin/job"),
    (f"GITHUB_TOKEN={S} STRIPE_KEY={S} ./deploy.sh", "GITHUB_TOKEN=*** STRIPE_KEY=*** ./deploy.sh"),
    (f"PGPASSWORD={S} pg_dump -h 192.0.2.5 app > /var/backups/app.sql",
     "PGPASSWORD=*** pg_dump -h 192.0.2.5 app > /var/backups/app.sql"),
    (f"mysqldump -uroot -p{S} app | gzip > /var/backups/app.sql.gz", "mysqldump -uroot -p*** app | gzip > /var/backups/app.sql.gz"),
    (f"/usr/bin/mysql --password={S} -e 'select 1'", "/usr/bin/mysql --password=*** -e 'select 1'"),
    (f"mariadb --password {S} app", "mariadb --password *** app"),
    ("mysql -h db.example.test -P 3306 -p'pass word' app", "mysql -h db.example.test -P 3306 -p*** app"),
    (f"redis-cli -h 192.0.2.7 -a {S} --no-auth-warning ping", "redis-cli -h 192.0.2.7 -a *** --no-auth-warning ping"),
    (f"valkey-cli --pass {S} info", "valkey-cli --pass *** info"),
    (f"redis-server --requirepass {S} --port 6379", "redis-server --requirepass *** --port 6379"),
    (f"curl -u " f"admin:{S} https://x.example.test/api", "curl -u " "admin:*** https://x.example.test/api"),
    (f'curl -fsS -u ' f'"backup:{S}" -T /var/backups/a.tgz https://dav.example.test/',
     'curl -fsS -u ' '"backup:***" -T /var/backups/a.tgz https://dav.example.test/'),
    ("curl -H 'Authorization: " "Bearer abcDEF123456' https://x.example.test",
     "curl -H 'Authorization: " "Bearer ***' https://x.example.test"),
    ('curl --header "Authorization: ' 'Basic dXNlcjpwYXNzd29yZA==" https://x.example.test',
     'curl --header "Authorization: ' 'Basic ***" https://x.example.test'),
    (f"wget --header='Authorization: token {S}' https://x.example.test", "wget --header='Authorization: token ***' https://x.example.test"),
    (f"Authorization: " f"Bearer {JWT}", "Authorization: " "Bearer ***"),
    (f"token expired: {JWT}", "token expired: eyJ***"),
    ("aws s3 cp x s3://b --region eu-1 key AKIAIOSFODNN7EXAMPLE", "aws s3 cp x s3://b --region eu-1 key AKIA***"),
    ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "aws_secret_access_key = ***"),
    ("key -----BEGIN RSA " "PRIVATE KEY----- MIIEowIBAAKCAQEAexample -----END RSA " "PRIVATE KEY----- end",
     "key -----BEGIN RSA " "PRIVATE KEY-----*** end"),
    (f"git clone https://{GH}@git.example.test/x.git", "git clone https://ghp" "_***@git.example.test/x.git"),
    ("push github_pat_11ABCDEFG0123456789_abcdefghijklmnop", "push github_pat_***"),
    ("PRIVATE-TOKEN glpat" "-AbCdEfGhIjKlMnOpQrSt", "PRIVATE-TOKEN glpat" "-***"),
    ("slack xox" "b-1234567890-abcdefghij", "slack xox" "b-***"),
    ("OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwx", "OPENAI_API_KEY=***"),
    ("stripe sk_" "live_abcdefghijklmnop1234", "stripe sk_" "live_***"),
    ("panel kvx_abcdefghijklmnop1234", "panel kvx_***"),
    (f"bot {TG}", "bot 123456789:***"),
    (f"POST https://api.telegram.org/bot{TG}/sendMessage", "POST https://api.telegram.org/bot123456789:***/sendMessage"),
    ('{"user":"app","password":"' + S + '","host":"db.example.test"}', '{"user":"app","password":"***","host":"db.example.test"}'),
    ('{\\"password\\":\\"' + S + '\\"}', '{\\"password\\":\\"***\\"}'),
    (f"sshpass -p {S} ssh -p 2221 deploy@192.0.2.9 uptime", "sshpass -p *** ssh -p 2221 deploy@192.0.2.9 uptime"),
    (f"rake db:migrate password: {S}", "rake db:migrate password: ***"),
    (f"'password' => '{S}',", "'password' => '***',"),
    (f"app --api-key {S} --verbose", "app --api-key *** --verbose"),
    (f"client_secret={S}&grant_type=client_credentials", "client_secret=***&grant_type=client_credentials"),
    (f"Exception: connect failed, dsn=mysql:host=db;user=app;password={S}", "Exception: connect failed, dsn=***;user=app;password=***"),
    (f"X-Api-Key: {S}", "X-Api-Key: ***"),
    (f"redis.exceptions.AuthenticationError: invalid password, REDIS_URL=redis://default:{S}@192.0.2.8:6379/0",
     "redis.exceptions.AuthenticationError: invalid password, REDIS_URL=redis://default:***@192.0.2.8:6379/0"),
    ("export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE; aws s3 sync /srv s3://bucket",
     "export AWS_ACCESS_KEY_ID=AKIA***; aws s3 sync /srv s3://bucket"),
    (f"worker failed: Mail::send(): SMTP auth=on user=mailer@example.test password={S} host=smtp.example.test",
     "worker failed: Mail::send(): SMTP auth=on user=mailer@example.test password=*** host=smtp.example.test"),
    # passphrase, имя с цифрой, SECRETS=, флаг с одним дефисом, таб вместо пробела
    (f"BORG_PASSPHRASE={S} borg create ::x /srv", "BORG_PASSPHRASE=*** borg create ::x /srv"),
    (f"gpg --batch --passphrase {S} -d /b/a.gpg", "gpg --batch --passphrase *** -d /b/a.gpg"),
    (f"duplicity --passphrase={S} /srv file:///b", "duplicity --passphrase=*** /srv file:///b"),
    (f"DB_PASSWORD2={S} PASSWORD1={S} SECRETS={S} ./run.sh", "DB_PASSWORD2=*** PASSWORD1=*** SECRETS=*** ./run.sh"),
    (f"consul kv get -token {S} app/x", "consul kv get -token *** app/x"),
    (f"keytool -list -storepass {S} -keystore /etc/k.jks", "keytool -list -storepass *** -keystore /etc/k.jks"),
    (f"mysqladmin --password\t{S} status", "mysqladmin --password *** status"),
    # пароль во флаге клиента
    (f"mongodump -u app -p {S} --db app", "mongodump -u app -p *** --db app"),
    (f"docker login -u ci -p {S} registry.example.test", "docker login -u ci -p *** registry.example.test"),
    (f"zip -P {S} -r /b/a.zip /srv", "zip -P *** -r /b/a.zip /srv"),
    (f"7z a -p{S} /b/a.7z /srv", "7z a -p*** /b/a.7z /srv"),
    (f"openssl enc -aes-256-cbc -pass pass:{S} -in a -out b", "openssl enc -aes-256-cbc -pass pass:*** -in a -out b"),
    (f"openssl rsa -passin pass:{S} -in k.pem && openssl enc -k {S} -in a",
     "openssl rsa -passin pass:*** -in k.pem && openssl enc -k *** -in a"),
    (f"smbclient //fs.example.test/b -U " f"backup%{S} -c ls", "smbclient //fs.example.test/b -U " "backup%*** -c ls"),
    (f"lftp -u " f"backup,{S} sftp://192.0.2.9", "lftp -u " "backup,*** sftp://192.0.2.9"),
    (f"ldapsearch -x -D cn=admin,dc=example,dc=test -w {S} -b dc=example,dc=test",
     "ldapsearch -x -D cn=admin,dc=example,dc=test -w *** -b dc=example,dc=test"),
    (f"htpasswd -bc /etc/nginx/.htpasswd admin {S}", "htpasswd -bc /etc/nginx/.htpasswd admin ***"),
    (f"htpasswd -nbB admin {S}", "htpasswd -nbB admin ***"),
    # вебхуки, cookie
    ("curl -X POST https://hooks.slack" ".com/services/T0000EXAMPLE/B0000EXAMPLE/abcdEXAMPLE1234 -d @m.json",
     "curl -X POST https://hooks.slack" ".com/services/*** -d @m.json"),
    ("POST https://discord" ".com/api/webhooks/123456789012345678/abcdEXAMPLEtoken failed: 429",
     "POST https://discord" ".com/api/webhooks/*** failed: 429"),
    (f"curl -H 'Cookie: session={S}; theme=dark' https://x.example.test", "curl -H 'Cookie: ***' https://x.example.test"),
    (f"Set-Cookie: sid={S}; Path=/; HttpOnly", "Set-Cookie: ***"),
    (f'curl -H "Cookie: {S}" https://x.example.test', 'curl -H "Cookie: ***" https://x.example.test'),
    (f"curl --header='cookie:{S}' https://x.example.test", "curl --header='cookie:***' https://x.example.test"),
    (f'sh -c "curl -H \\"Cookie: {S}\\" https://x.example.test"', 'sh -c "curl -H \\"Cookie: ***" https://x.example.test"'),
    (f'curl -b "a=1; sid={S}" https://x.example.test; date', "curl -b *** https://x.example.test; date"),
    (f"sh -c \"curl --cookie='a=1; sid={S}' https://x.example.test; date\"",
     'sh -c "curl --cookie=*** https://x.example.test; date"'),
    (f'curl -d "a\\"b;c" --cookie sid={S} -s x.example.test', 'curl -d "a\\"b;c" --cookie *** -s x.example.test'),
    # остаток cookie от прежней маски: она кончала команду на ; внутри кавычек
    (f'curl -b ***; a=1; sid={S}" https://x.example.test', "curl -b *** https://x.example.test"),
    (f"curl --cookie=***; sid={S}' https://x.example.test", "curl --cookie=*** https://x.example.test"),
    (f"minio: privateKey: {S} rejected", "minio: privateKey: *** rejected"),
    (f"curl -b 'sid={S}' https://x.example.test", "curl -b *** https://x.example.test"),
    # след маски старых helper'ов: она брала в значение одно слово ("Bearer", начало строки в кавычках)
    ("curl -H 'Authorization: " f"*** {OPQ}' https://x.example.test", "curl -H 'Authorization: " "*** ***' https://x.example.test"),
    ('DB_PASSWORD=*** sec0nd-part" /srv/job.sh', 'DB_PASSWORD=***" /srv/job.sh'),
    ('error {"password": *** sec0nd-part"}', 'error {"password": ***"}'),
    # после заголовка Authorization все следующее слово - учетные данные, после "token:" - похожее на токен
    ("curl -H 'Authorization: " "*** deadbeefcafebabe' https://x.example.test",
     "curl -H 'Authorization: " "*** ***' https://x.example.test"),
    ("Proxy-Authorization: " "*** abc.def.ghi-jklmnop", "Proxy-Authorization: " "*** ***"),
    ("access_token: " "*** abc/def/ghi/jklmnopqrstu rejected", "access_token: " "*** *** rejected"),
    ("token: " f"*** {OPQ}", "token: " "*** ***"),
    ("token: abc expired", "token: *** expired"),
    # остаток значения в кавычках после флага, значение после "=>" (старая маска взяла ">")
    ('mysqldump -uroot -p*** sec0nd-part" app', 'mysqldump -uroot -p***" app'),
    (f"password =*** '{S}' ok", "password =*** ok"),
    (f'"password" =*** "{S}"', '"password" =***'),
    (f'mongodb://app:{S}"q@db.example.test/app', "mongodb://app:***@db.example.test/app"),
    (f"ldapsearch -x -H ldap://192.0.2.4 -w{S} -b dc=example,dc=test",
     "ldapsearch -x -H ldap://192.0.2.4 -w*** -b dc=example,dc=test"),
    (f'openssl enc -aes-256-cbc -pass pass:"{S} two" -in a.tar -out a.enc',
     "openssl enc -aes-256-cbc -pass pass:*** -in a.tar -out a.enc"),
    (f'openssl enc -aes-256-cbc -pass "pass:{S} two" -in a.tar -out a.enc',
     'openssl enc -aes-256-cbc -pass "pass:***" -in a.tar -out a.enc'),
    (f"openssl enc -aes-256-cbc -pass 'pass:{S} two' -in a.tar -out a.enc",
     "openssl enc -aes-256-cbc -pass 'pass:***' -in a.tar -out a.enc"),
    # vault login <токен>, echo <пароль> | sudo -S, response= у Digest, auth: похожее на токен
    (f"vault login {S} && vault kv get secret/app", "vault login *** && vault kv get secret/app"),
    (f"/usr/local/bin/vault login -no-print {OPQ}", "/usr/local/bin/vault login -no-print ***"),
    (f"vault login -method=userpass username=bob password={S}", "vault login -method=userpass username=bob password=***"),
    (f"vault login -method=token token={S}", "vault login -method=token token=***"),
    (f"echo {S} | sudo -S apt-get -y upgrade", "echo *** | sudo -S apt-get -y upgrade"),
    (f'echo "{S} two" | sudo -S -u postgres psql -c vacuum', "echo *** | sudo -S -u postgres psql -c vacuum"),
    (f"echo -n '{S}' |sudo -u root -k -S id", "echo -n *** |sudo -u root -k -S id"),
    (f"echo {S} | sudo --stdin systemctl restart app", "echo *** | sudo --stdin systemctl restart app"),
    (f"printf '%s\\n' '{S}' | sudo -S id", "printf *** | sudo -S id"),
    (f'echo "{S} with space" | sudo -S id', "echo *** | sudo -S id"),
    (f"echo -e {S} two words |sudo -k -S true", "echo -e *** |sudo -k -S true"),
    ("echo -n -e | sudo -S id", "echo -n *** | sudo -S id"),
    (f"printf {S} |sudo -k -S true; date", "printf *** |sudo -k -S true; date"),
    (f"/usr/bin/printf '{S}\\n' | sudo -u root -S id", "/usr/bin/printf *** | sudo -u root -S id"),
    (f"sudo -S id <<< '{S}'", "sudo -S id <<< ***"),
    (f"sudo -k -S -u app ls /srv <<<{S} && echo ok", "sudo -k -S -u app ls /srv <<<*** && echo ok"),
    (f'sudo --stdin true <<< "{S} two"; date', "sudo --stdin true <<< ***; date"),
    (f"cd /srv && sudo -S -u app ./run.sh <<<'{S}'x | tee /tmp/log", "cd /srv && sudo -S -u app ./run.sh <<<*** | tee /tmp/log"),
    # | ; & в кавычках не обрывают пароль, here-string - вся до ; | & или конца строки
    (f'echo "{S}|b" | sudo -S id', "echo *** | sudo -S id"),
    (f"printf '%s' '{S};b' | sudo -S id; date", "printf *** | sudo -S id; date"),
    (f"echo '{S}&b' x |sudo -k -S true && date", "echo *** |sudo -k -S true && date"),
    (f"sudo -u app -S id <<< {S} b", "sudo -u app -S id <<< ***"),
    (f'sudo -S id <<< "{S}|b" | tee /tmp/log', "sudo -S id <<< *** | tee /tmp/log"),
    (f"sudo -S id <<< {S} two ; date", "sudo -S id <<< *** ; date"),
    (f"sudo -S id <<< '{S} b", "sudo -S id <<< ***"),
    ('curl -s -H \'Authorization: Digest username="bob", realm="api", nonce="n1", uri="/x", '
     'response="a1b2c3d4e5f6a7b8"\' https://api.example.test/x',
     'curl -s -H \'Authorization: Digest username="bob", realm="api", nonce="n1", uri="/x", '
     'response="***"\' https://api.example.test/x'),
    ("Authorization: Digest username=bob, realm=api, response=a1b2c3d4e5f6a7b8, opaque=x",
     "Authorization: Digest username=bob, realm=api, response=***, opaque=x"),
    (f"auth: {OPQ}", "auth: ***"),
    (f"proxy_auth: {S}2", "proxy_auth: ***"),
    (f"auth={S}", "auth=***"),
    # адрес базы у драйвера MySQL для Go: в пароле бывают @, : и /
    (f"dial root:{S}@tcp(mysql:3306)/shop: i/o timeout", "dial root:***@tcp(mysql:3306)/shop: i/o timeout"),
    (f'open "app:{S}@/:x@unix(/run/mysqld/mysqld.sock)/shop"', 'open "app:***@unix(/run/mysqld/mysqld.sock)/shop"'),
    (f"primary a:{S}@tcp(db1:3306)/x replica b:{S}@tcp6([::1]:3306)/x",
     "primary a:***@tcp(db1:3306)/x replica b:***@tcp6([::1]:3306)/x"),
    (f"open mysql://root:{S}@tcp(db:3306)/x", "open mysql://root:***@tcp(db:3306)/x"),
    (f"minio: secretKey: {S} rejected", "minio: secretKey: *** rejected"),
    (f"config &{{Host:s3 SecretKey:{S} Region:eu}}", "config &{Host:s3 SecretKey:*** Region:eu}"),
    (f"accessKey: {S} privateKey: {S}", "accessKey: *** privateKey: ***"),
]
# ложные срабатывания: пути, имена, числа, обычные ошибки - как есть
KEPT = [
    "/usr/bin/php /var/www/artisan schedule:run >> /dev/null 2>&1",
    "cd /srv/app && flock -n /tmp/sync.lock ./bin/sync --verbose",
    "rsync -a /var/lib/mysql/ /backup/mysql/",
    "docker exec -u 1000:1000 app php artisan queue:work",
    "sudo -u www-data php /var/www/cron.php",
    "tar -czpf /backup/etc.tar.gz /etc",
    "cp -a /srv/a /srv/b && ls -a /srv",
    "ssh -p 2221 deploy@192.0.2.9 uptime",
    'FATAL:  password authentication failed for user "app"',
    "no user/password was provided for basic authentication",
    "Basic Authentication required",
    "PWD=/home/app",
    "max_tokens=1000 temperature=0.2",
    "MYSQL_PASSWORD_FILE=/run/secrets/db_password",
    "token_type=Bearer expires_in=3600",
    "KeyError: 'user_id'",
    "ERROR 1045 (28000): Access denied for user 'app'@'192.0.2.4' (using password: YES)",
    "queue: default, attempts: 3",
    "https://example.test/search?q=password+reset&page=2",
    "App\\Jobs\\SendMail failed: Connection refused",
    "2026-12-21T10:00:00.123456Z worker started",
    "php -d memory_limit=-1 /var/www/artisan queue:work redis --sleep=3 --tries=3",
    "/usr/bin/curl -fsS https://hc.example.test/ping/3f2a9c",
    "redis-cli -h 192.0.2.7 -n 2 llen queue:default",
    "mysql -h db.example.test -P 3306 app -e 'show processlist'",
    "openvpn --config /etc/openvpn/a.conf --secret /etc/openvpn/ta.key",
    "docker login --password-stdin -u ci registry.example.test",
    "psql --no-password -h 192.0.2.5 app",
    "git push ssh://git@git.example.test:2221/app.git main",
    "http://192.0.2.4:8080/health returned 503",
    "Traceback (most recent call last): sk-learn model failed",
    "sidekiq: retrying job HardWorker jid=0a1b2c3d4e5f6a7b8c9d0e1f",
    "[error] 12#12: *5 connect() failed (111: Connection refused) while connecting to upstream",
    "Redis::CommandError: WRONGPASS invalid username-password pair or user is disabled.",
    "Error: connect ECONNREFUSED 192.0.2.8:5432",
    "SQLSTATE[HY000] [2002] Connection refused (Connection: mysql, SQL: select * from jobs)",
    "/usr/local/bin/backup.sh --config /etc/backup.conf --keep 7 2>&1 | logger -t backup",
    "App\\\\Jobs\\\\ProcessPodcast has been attempted too many times or run too long",
    "gpg --batch --passphrase-file /etc/backup/pass -d /b/a.gpg",
    "zip -r /b/a.zip /srv -x '*.log'",
    "7z x -o/tmp/out /b/a.7z",
    "openssl enc -d -aes-256-cbc -pass env:BACKUP_KEY -in a -out b",
    "openssl s_client -connect 192.0.2.4:443 -servername x.example.test",
    "ldapsearch -x -H ldap://192.0.2.4 -b dc=example,dc=test",
    "htpasswd -D /etc/nginx/.htpasswd olduser",
    "mongosh --port 27017 --eval 'db.stats()'",
    "lftp -e 'mirror /a /b; quit' sftp://192.0.2.9",
    "curl -b /tmp/cookies.txt -c /tmp/cookies.txt https://x.example.test",
    "smbclient -L //fs.example.test -N",
    "session cookies: 3",
    "prompt_tokens=120 completion_tokens=80",
    "hooks.slack.com is unreachable",
    # уже скрытое: слово после него - команда, а не хвост секрета
    "PGPASSWORD=*** pg_dump -h 192.0.2.5 app2026",
    "TOKEN=*** python3.11 /srv/app/main.py",
    'echo "DB_PASSWORD=*** done"',
    # флаги без значения и где лежит пароль
    "ansible-playbook --ask-pass site.yml",
    "ansible-playbook --ask-become-pass -i hosts site.yml",
    "mysql --skip-password app",
    "openssl enc -k env:ENC_KEY -in a.tar",
    "ldapsearch -x -W -D cn=admin,dc=example,dc=test",
    # vault без токена в строке, echo в sudo без -S, response= не в Digest, auth: не токен
    "vault login -method=oidc role=admin",
    "vault login",
    "vault status -address=https://vault.example.test",
    "echo hello | sudo tee /etc/motd",
    "printf '%s\\n' line | sudo tee -a /etc/hosts",
    "sudo tee /etc/app.conf <<< 'debug=1'",
    "cat <<< hello | sudo -S true",
    "sudo -S true; cat <<< hello",
    'echo "a|b" | sudo tee /etc/motd',
    'echo "x | sudo -S id"',
    "sudo tee /etc/app.conf <<< 'a b' | cat",
    "echo 3 | sudo sysctl -w vm.drop_caches=3",
    'level=info msg="request done" response="ok" status=200',
    "upstream response=502 in 0.3s",
    "auth: failed for user bob from 192.0.2.7",
    "auth: none",
    "smtp auth: login",
    "auth: /etc/app/htpasswd",
    "invalid cookie: name is empty",
    "tls: privateKey: loaded from disk",
    'curl -b ***; X=2 /srv/job.sh "a b"',
    "failed to parse cookie: unexpected end of input at line 3",
    "user: bob logged in from 192.0.2.7",
    "chown user:group /srv/app",
    "listen tcp(0.0.0.0:80): address already in use",
    "dial app@tcp(db:3306)/shop: connection refused",
    "token count: 512, limit: 4096",
    "curl https://api.example.test:8443/v1/users returned 502",
    "curl: (7) Failed to connect to 192.0.2.7 port 8443: Connection refused",
    "secretKeyRef: name db-credentials not found",
]


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _block(src):
    m = re.search(r"^# >>> secret mask.*?^# <<< secret mask$", src, re.S | re.M)
    return m.group(0) if m else ""


def _heredoc(src, tag):
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    return m.group(1) if m else ""


def _awks():
    out = []
    for name in ("mawk", "gawk", "busybox"):
        out.append(pytest.param(name, marks=pytest.mark.skipif(not shutil.which(name), reason=f"нет {name}")))
    return out


def _shim(tmp_path, awk):
    """Каталог, где awk - нужная реализация: helper зовет просто awk."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    f = d / "awk"
    if awk == "busybox":
        f.write_text(f"#!/bin/sh\nexec {shutil.which('busybox')} awk \"$@\"\n")
        f.chmod(0o755)
    else:
        f.symlink_to(shutil.which(awk))
    return {"PATH": f"{d}:{os.environ['PATH']}", "LC_ALL": "C"}


def _bash(code, env, cwd=None):
    return subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=60, cwd=cwd,
                          env={**os.environ, **env}, stdin=subprocess.DEVNULL)


def test_one_mask_in_all_four_helpers():
    blocks = {n: _block(_src(n)) for n in HELPERS}
    assert all(blocks.values()), [n for n, b in blocks.items() if not b]
    assert len(set(blocks.values())) == 1, "блок маски в helper'ах разошелся"
    b = blocks["cron-setup.sh"]
    # блок живет внутри '...' оболочки: апострофа в нем быть не может; mawk 1.3.3 не знает {n}
    assert "'" not in b and not re.search(r"\{[0-9]", b)
    # старой маски (только key=value) больше нет, у workers маска и в самом отчете
    for n in HELPERS:
        src = _src(n)
        assert "function cmask" not in src and 'match(m, /[=:][ ]*/)' not in src, n
    w = _src("workers-setup.sh")
    assert "SUP_AWK=$MASK_AWK'" in w and "json=$(awk -F'\\t' \"$MASK_AWK\"'" in w
    assert 'e(substr(mask($10), 1, 200))' in w and 'e(mask($11))' in w
    # python и node демона больше не маскируют сами: их маска оставляла "Authorization: *** <токен>"
    assert "const SECRET" not in w and "SECRET = re.compile" not in w and '(p.get("spawnerr") or "")[:2000]' in w
    assert 'lsm[$2] = mask($4)' in _src("logerr-setup.sh")
    assert "e(mask(a[3]))" in _src("queues-setup.sh")


def test_mask_names_are_not_taken_by_the_helpers():
    """Блок включается в awk-программы helper'ов: его функции и глобальные имена там больше нигде не
    заняты (у cron есть массив mk - функция mk уронила бы всю программу)."""
    b = _block(_src("cron-setup.sh"))
    names = set(re.findall(r"^function (\w+)\(", b, re.M)) | set(re.findall(r"\b([A-Z][A-Z0-9]*)(?:\[|\s*=[^=~])", b))
    assert {"mask", "msub", "mkv", "MKE", "MKV", "TR"} <= names
    for n in HELPERS:
        rest = _src(n).replace(b, "")
        code = "\n".join(x for x in rest.splitlines() if not x.lstrip().startswith("#"))
        used = {x for x in names - {"mask"} if re.search(r"(?<![\w$.-])%s(?!\w)" % x, code)}
        assert not used, (n, used)


@pytest.mark.parametrize("name,ver", [("cron-setup.sh", "0.11"), ("logerr-setup.sh", "0.8"),
                                      ("queues-setup.sh", "0.19"), ("workers-setup.sh", "0.17")])
def test_versions_raised(name, ver):
    src = _src(name)
    assert re.search(r"^KERVAX_SETUP_VERSION=%s\b" % re.escape(ver), src, re.M)
    assert f"# {ver}: " in src


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_awk_mask_vectors(tmp_path, awk):
    """Маска helper'а: секреты скрыты, обычные строки целы, второй проход ничего не меняет."""
    prog = tmp_path / "m.awk"
    prog.write_text(_block(_src("cron-setup.sh")) + "\n{ print mask($0) }\n")
    env = _shim(tmp_path, awk)
    lines = [a for a, _ in MASKED] + KEPT
    (tmp_path / "in").write_text("\n".join(lines) + "\n")
    r = _bash(f"awk -f {prog} {tmp_path}/in > {tmp_path}/out && awk -f {prog} {tmp_path}/out", env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    got = (tmp_path / "out").read_text().split("\n")[:-1]
    want = [b for _, b in MASKED] + KEPT
    bad = [(a, w, g) for a, w, g in zip(lines, want, got) if w != g]
    assert not bad and len(got) == len(want), bad
    assert r.stdout.split("\n")[:-1] == got, "второй проход изменил строку"


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_awk_mask_cuts_after_masking(tmp_path, awk):
    """Секрет за 300 байтами: сначала маска, потом обрезка; управляющие символы - пробелы."""
    prog = tmp_path / "m.awk"
    prog.write_text(_block(_src("logerr-setup.sh")) + "\n{ print mask($0) }\n")
    key = "-----BEGIN OPENSSH " "PRIVATE KEY----- " + "QUJD" * 200 + " -----END OPENSSH " "PRIVATE KEY-----"
    line = f"ERROR\tconfig: {key} url=postgres://app:{S}@192.0.2.5/app"
    (tmp_path / "in").write_text(line + "\n")
    r = _bash(f"awk -f {prog} {tmp_path}/in", _shim(tmp_path, awk))
    out = r.stdout.rstrip("\n")
    assert out == "ERROR config: -----BEGIN OPENSSH " "PRIVATE KEY-----*** url=postgres://app:***@192.0.2.5/app", out
    assert len(out.encode()) <= 300


def test_panel_mask_vectors():
    for a, w in MASKED:
        assert mask_secrets(a) == w, a
        assert mask_secrets(w) == w, w
    for k in KEPT:
        assert mask_secrets(k) == k, k
    assert mask_secrets("") == "" and mask_secrets(None) is None and mask_secrets(5) == 5



# ---- след маски старых helper'ов: она брала в значение ключа одно слово ----

_OLD_KEY = re.compile(r"""(pass(word|wd)?|secret|token|api[_-]?key|authorization)["']?[ ]*[=:][ ]*[^ ]+""")


def _old_mask(s, cut=300):
    """mask() до 12.2026 (cron 0.8, logerr 0.5, queues 0.14): после имени - одно слово."""
    s, out = s[:600], ""
    while m := _OLD_KEY.search(s.lower()):
        seg = s[m.start():m.end()]
        out += s[:m.start()] + seg[:re.search(r"[=:][ ]*", seg).end()] + "***"
        s = s[m.end():]
    s = re.sub(r"[\x00-\x1f\x7f]", " ", out + s).strip(" ")
    return s[:cut]


def _old_cmask(s):
    """cmask() cron 0.8: та же маска плюс user:pass@, mysql -p, -u user:pass, Bearer и Basic."""
    s = _old_mask(s, None)
    s = re.sub(r"://([^/:@ ]+):[^@/ ]+@", r"://\1:***@", s)
    if re.search("mysql|mariadb", s):
        s = re.sub(r" -p[^ ]+", " -p***", s)
    s = re.sub(r" (-u|--user) ([^ :]+):[^ ]+", r" \1 \2:***", s)
    return re.sub(r"""(Bearer|Basic) [^ "']+""", r"\1 ***", s)[:300]


def _old_worker(s):
    """Маска python и node демона в workers-setup до 0.14."""
    return re.sub(r"""(?i)(pass(word|wd)?|secret|token|api[_-]?key|authorization)(["']?\s*[=:]\s*)\S+""", r"\1\3***", s)


OLD_LINES = [
    "curl -H 'Authorization: " f"Bearer {OPQ}' https://x.example.test",
    'curl -H "Authorization: ' f'Bearer {OPQ}" https://x.example.test',
    "Authorization: " f"Basic {OPQ}==",
    f"wget --header='Authorization: token {OPQ}' https://x.example.test",
    f'DB_PASSWORD="{S} sec0nd-part" /srv/job.sh',
    f'password: "{S} sec0nd-part" host',
    f'error {{"password": "{S} sec0nd-part"}}',
    f'mysqldump -uroot -p"{S} sec0nd-part" app',
    f"$db = ['password' => '{S}'];",
    'curl -H "Authorization: ' 'Bearer abc/def/ghi/jklmnopqrstu" https://x.example.test',
]
OLD_LEAKS = (OPQ, S, "sec0nd-part", "jklmnopqrstu")


def _old_texts():
    out = []
    for line in OLD_LINES:
        for old in (_old_mask(line), _old_cmask(line), _old_worker(line)):
            if old not in out:
                out.append(old)
    # старая маска на самом деле оставляла токен
    assert [sum(x in o for o in out) for x in OLD_LEAKS] == [4, 2, 5, 1]
    return out


def test_panel_masks_what_old_helpers_left():
    for old in _old_texts():
        got = mask_secrets(old)
        assert not any(x in got for x in OLD_LEAKS), (old, got)
        assert mask_secrets(got) == got, got


def test_old_and_new_mask_give_one_cron_key():
    """Ключ задачи (app/cron_watch.py): команда 0.8 (старая маска, потом панель) и 0.9 (новая
    маска) в одном виде совпадают; same_mask поверх маски ничего не меняет при повторе. Вид ключа
    любого вектора (cron_key_form) при повторе и под маской тот же: here-string - до ; | &, а
    same_mask убирает ; после ***, так что одного same_mask поверх маски для этого мало."""
    raws = [x for x in OLD_LINES if "error {" not in x] + [
        'curl -fsS -H "Authorization: ' f'Bearer {OPQ}" https://hc.example.test/x',
        f"mysqldump --user=root --password='{S}' app", f"wget -q 'https://x.example.test/a?token={S}&x=1' -O-",
        f'{{"password": "{S}"}}', f"redis-cli -a {S} ping", "/usr/bin/php /var/www/artisan schedule:run >> /dev/null 2>&1"]
    for raw in raws:
        old, new = same_mask(mask_secrets(_old_cmask(raw))), same_mask(mask_secrets(raw))
        assert old == new, (raw, old, new)
        assert same_mask(mask_secrets(old)) == old and same_mask(old) == old
        assert not any(x in old for x in OLD_LEAKS), old
    for x in [a for a, _ in MASKED] + KEPT:
        k = cron_key_form(x)
        assert cron_key_form(k) == k and cron_key_form(mask_secrets(k)) == k, (x, k)


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_awk_mask_masks_what_old_helpers_left(tmp_path, awk):
    """Строка logerr.state от 0.5 и текст в отчете старого helper'а через новую маску."""
    prog = tmp_path / "m.awk"
    prog.write_text(_block(_src("logerr-setup.sh")) + "\n{ print mask($0) }\n")
    old = _old_texts()
    (tmp_path / "in").write_text("\n".join(old) + "\n")
    r = _bash(f"awk -f {prog} {tmp_path}/in", _shim(tmp_path, awk))
    assert r.returncode == 0 and r.stderr == "", r.stderr
    got = r.stdout.split("\n")[:-1]
    assert len(got) == len(old) and got == [mask_secrets(x) for x in old], list(zip(old, got))
    assert not any(x in r.stdout for x in OLD_LEAKS), r.stdout


# ---- обрезка длинной строки: слово на краю уходит целиком ----

def _straddling(limit):
    """Строка, где приватный ключ съедает почти всю длину, а токен GitHub разрезан на limit:
    после маски ключа хвост попадает в видимое начало."""
    head = "ERROR config: -----BEGIN OPENSSH " "PRIVATE KEY----- "
    tail = " -----END OPENSSH " "PRIVATE KEY----- "
    body = "QUJD" * ((limit - 15 - len(head) - len(tail) - 20) // 4)
    base = head + body + tail
    pad = "a" * (limit - 15 - len(base) - 1) + " "
    line = base + pad + GH + " end"
    assert line.index(GH) == limit - 15
    return line, "ERROR config: -----BEGIN OPENSSH " "PRIVATE KEY-----*** " + pad.strip()


def test_panel_mask_drops_the_word_cut_at_its_limit():
    line, want = _straddling(600)
    assert mask_secrets(line) == want
    # одно слово без пробела: до последнего знака, без знаков - *** (не пустая строка и не кусок)
    assert mask_secrets("x" * 700) == "***" and mask_secrets("a\tb") == "a b"
    assert mask_secrets("ERROR:" + GH[:4] + "x" * 700) == "ERROR:" + GH[:4]


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_awk_mask_drops_the_word_cut_at_2000(tmp_path, awk):
    prog = tmp_path / "m.awk"
    prog.write_text(_block(_src("queues-setup.sh")) + "\n{ print mask($0) }\n")
    line, want = _straddling(2000)
    (tmp_path / "in").write_text(line + "\n" + "x" * 2100 + "\n" + "ERROR:" + GH[:4] + "x" * 2100 + "\n")
    r = _bash(f"awk -f {prog} {tmp_path}/in", _shim(tmp_path, awk))
    assert r.returncode == 0 and r.stdout.split("\n")[:3] == [want, "***", "ERROR:" + GH[:4]], r.stdout


# ---- злая нода: прием не разбирает лишнего ----

def test_clean_helper_report_caps_the_lists_and_the_time():
    """Маской не больше 500 строк с текстом и 100 000 символов на блок: у лишних текст стирается,
    сами строки остаются - упавший воркер за пределом все равно даст алерт. Бюджет у каждого блока
    свой: длинные строки логов не стирают тексты воркеров. Худшая строка (одни "eyj") - за
    миллисекунды: прием отчета синхронный."""
    worst = "eyj" * 667
    t = time.perf_counter()
    assert mask_secrets(worst) == "***"  # одно слово длиннее предела без знаков - целиком ***
    assert mask_secrets(worst[:600]) == worst[:600]
    one = time.perf_counter() - t
    rep = {"extras": {"logerr": {"sources": [{"last": "eyj" * 199} for _ in range(4000)]},
                      "workers": {"daemons": [{"progs": [{"log": "eyj" * 199, "desc": "eyj" * 199} for _ in range(3)]}
                                              for _ in range(2000)]},
                      "cron": {"jobs": [{"cmd": "eyj" * 199} for _ in range(10)]}}}
    t = time.perf_counter()
    clean_helper_report(rep)
    took = time.perf_counter() - t
    ex = rep["extras"]
    progs = [p for d in ex["workers"]["daemons"] for p in d["progs"]]
    assert len(ex["logerr"]["sources"]) == 4000 and len(ex["workers"]["daemons"]) == 2000 and len(progs) == 6000
    # у каждого блока 100 000 символов: тексты, пока они не кончились, дальше пустые, строки на месте
    assert all(j["cmd"] for j in ex["cron"]["jobs"])
    assert sum(bool(x["last"]) for x in ex["logerr"]["sources"]) == 100_000 // 597
    assert sum(bool(p["log"]) + bool(p["desc"]) for p in progs) == 100_000 // 597
    assert all(p["log"] and p["desc"] for p in progs[:83]) and not any(p["log"] or p["desc"] for p in progs[84:])
    assert one < 0.1 and took < 2, (one, took)


def test_clean_helper_report_keeps_every_item():
    """30 демонов по 20 программ: все на месте, тексты первых 500 программ - через маску, у
    остальных стерты; у другого блока свой счет."""
    rep = {"extras": {"workers": {"daemons": [{"name": f"d{d}", "progs": [
        {"name": f"p{i}", "log": f"FATAL password={S}", "desc": ""} for i in range(20)]} for d in range(30)]},
        "cron": {"jobs": [{"cmd": f"PGPASSWORD={S} pg_dump app"}, {"cmd": ""}, {"cmd": None}]}}}
    clean_helper_report(rep)
    ds = rep["extras"]["workers"]["daemons"]
    progs = [p for d in ds for p in d["progs"]]
    assert [d["name"] for d in ds] == [f"d{d}" for d in range(30)] and len(progs) == 600
    assert [p["log"] for p in progs] == ["FATAL password=***"] * 500 + [""] * 100
    assert rep["extras"]["cron"]["jobs"] == [{"cmd": "PGPASSWORD=*** pg_dump app"}, {"cmd": ""}, {"cmd": None}]
    assert S not in json.dumps(rep)


# ---- helper'ы целиком: настоящий awk каждого на синтетических данных ----

def _cut(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i) + len(end)]


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_cron_helper_report_has_no_secrets(tmp_path, awk):
    body = _heredoc(_src("cron-setup.sh"), "HELPER_EOF")
    code = _cut(body, "AWKFN='", '> "$TMPD/head" || exit 0')
    cmd1 = f"curl -fsS -H 'Authorization: " f"Bearer abcDEF123456' https://hc.example.test/ping?token={S}"
    cmd2 = f"PGPASSWORD={S} pg_dump -h 192.0.2.5 app | gzip > /var/backups/app.sql.gz"
    cmd3 = f"redis-cli -a {S} bgsave"
    cmd4 = "/usr/bin/php /var/www/artisan schedule:run >> /dev/null 2>&1"
    (tmp_path / "rows").write_text(
        "M\t100\tcron\thost\t1\n"
        f"T\t100\t/etc/crontab\troot\t* * * * *\t\t{cmd1}\n"
        f"T\t100\t/etc/cron.d/backup\troot\t0 3 * * *\t\t{cmd2}\n"
        f"T\t100\t/etc/crontab\troot\t* * * * *\t\t{cmd4}\n")
    # копия, которой нет в crontab (ps), и запуск по журналу хоста
    (tmp_path / "tree").write_text(f"J\t100\t4242\t30\t1\t2\t{cmd3}\n")
    (tmp_path / "j").write_text(f"1766311200.000000 node CRON[4242]: (root) CMD ({cmd3})\n-- cursor: s=abc\n")
    (tmp_path / "cache.in").write_text("")
    env = {**_shim(tmp_path, awk), "TMPD": str(tmp_path), "CACHE": str(tmp_path / "cache.in")}
    r = _bash("NOW=1766311260; JRAN=1; JRESET=0; JCAP=0; JFAST=0; JMAX=1000; MAX_RUN=5\n" + code, env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    jobs = (tmp_path / "jobs").read_text()
    # split("\n"), не splitlines(): тот режет и по \034 (SUBSEP перед JSON задачи)
    cmds = [json.loads(x.split("\034")[-1])["cmd"] for x in jobs.split("\n") if x]
    assert sorted(cmds) == sorted([
        "curl -fsS -H 'Authorization: " "Bearer ***' https://hc.example.test/ping?token=***",
        "PGPASSWORD=*** pg_dump -h 192.0.2.5 app | gzip > /var/backups/app.sql.gz",
        "redis-cli -a *** bgsave", cmd4]), cmds
    for f in ("jobs", "head", "cache"):
        text = (tmp_path / f).read_text()
        assert not any(x in text for x in LEAKS), (f, text)


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_logerr_helper_example_line_has_no_secrets(tmp_path, awk):
    body = _heredoc(_src("logerr-setup.sh"), "HELPER_EOF")
    code = _cut(body, "AWKFN='", '> "$TMPD/head" || exit 0')
    log = tmp_path / "c.log"
    line = {"log": f"ERROR connect failed: postgres://app:{S}@192.0.2.5/app Authorization: " f"Bearer {JWT}\n",
            "stream": "stderr", "time": "2026-12-21T10:00:00Z"}
    log.write_text(json.dumps(line, separators=(",", ":")) + "\n")
    ino = os.stat(log).st_ino
    # прошлый прогон (0.5) оставил в состоянии пример с Bearer-токеном: он маскируется заново
    (tmp_path / "statefile").write_text(f"O\t{log}\t{ino}\t0\n"
                                        f"L\tcontainer old|old\t1766311000\tAuthorization: *** {GH}\n")
    (tmp_path / "src").write_text(f"{log}\tcontainer app\tapp\n/nonexistent/o.log\tcontainer old\told\n")
    (tmp_path / "stat").write_text(f"{ino}\t{log.stat().st_size}\t{log}\n0\t0\t/nonexistent/o.log\n")
    env = {**_shim(tmp_path, awk), "TMPD": str(tmp_path), "STATE": str(tmp_path / "statefile")}
    r = _bash("NOW=1766311260; CAP=1048576; BUDGET=8388608\n" + code, env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    rows = (tmp_path / "rows").read_text()
    last = json.loads(rows.strip().split("\t")[-1])["last"]
    assert last == "ERROR connect failed: postgres://app:***@192.0.2.5/app Authorization: " "Bearer ***", last
    state = (tmp_path / "state").read_text()
    assert "Authorization: *** ghp" "_***" in state
    assert not any(x in rows + state for x in LEAKS), rows + state


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_queues_helper_failed_error_has_no_secrets(tmp_path, awk):
    body = _heredoc(_src("queues-setup.sh"), "HELPER_EOF")
    awkfn = re.search(r"^AWKFN='.*?^'$", body, re.S | re.M).group(0)
    failjs = re.search(r"^FAILJS=\"\$AWKFN\"'.*?^'$", body, re.S | re.M).group(0)
    run = _cut(body, "json=$(sort -t$'\\t'", "END { flush(); printf \"%s\", b }')")
    us = "\037"
    key = us.join(["container app-redis", "sidekiq", "0", ""])
    (tmp_path / "rows").write_text("container app-redis\tsidekiq\t0\t\tmailers\t5\t0\t1\t\n")
    err = (f"Redis::CannotConnectError: Error connecting to Redis on redis://:{S}@192.0.2.8:6379 "
           f"(Errno::ECONNREFUSED) token={S}")
    (tmp_path / "frows").write_text(f"T\t{key}\t3\t10\t86400\nJ\t{key}\tmailers\tMailJob\t3\n"
                                    f"E\t{key}\tmailers\tMailJob\t{err}\n")
    env = {**_shim(tmp_path, awk), "TMPD": str(tmp_path)}
    r = _bash(f"MAX_Q=60; US=$'\\037'\n{awkfn}\n{failjs}\n{run}\nprintf '%s' \"[$json]\"\n", env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    b = json.loads(r.stdout)[0]
    assert b["failed"]["err"] == ("Redis::CannotConnectError: Error connecting to Redis on redis://:***@192.0.2.8:6379 "
                                  "(Errno::ECONNREFUSED) token=***"), b
    assert b["failed"]["err_job"] == "MailJob" and b["queues"][0]["name"] == "mailers"
    assert S not in r.stdout


@NEED_SH
@pytest.mark.parametrize("awk", _awks())
def test_workers_helper_log_and_error_have_no_secrets(tmp_path, awk):
    body = _heredoc(_src("workers-setup.sh"), "HELPER_EOF")
    mask_awk = re.search(r"^MASK_AWK='.*?^'$", body, re.S | re.M).group(0)
    sup = re.search(r"^SUP_AWK=\$MASK_AWK'.*?^'$", body, re.S | re.M).group(0)
    tail = re.search(r"^SUP_TAIL=\$SUP_AWK'.*?'$", body, re.S | re.M).group(0)
    run = _cut(body, "json=$(awk -F'\\t' \"$MASK_AWK\"'", "END { flush(); printf \"%s\", b }' \"$TMPD/rows2\")")
    # tailProcessStderrLog: последняя строка лога, как ее отдает supervisord по XML-RPC
    (tmp_path / "x").write_text(
        "<?xml version='1.0'?><methodResponse><params><param><value><array><data><value><string>"
        f"starting\nERROR redis-cli -a {S} ping: NOAUTH, url=amqp://guest:{S}@mq.example.test//\n"
        "</string></value><value><int>100</int></value></data></array></value></param></params></methodResponse>")
    env = {**_shim(tmp_path, awk), "TMPD": str(tmp_path)}
    r = _bash(f"{mask_awk}\n{sup}\n{tail}\nawk \"$SUP_TAIL\" \"$TMPD/x\"\n", env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert r.stdout == "ERROR redis-cli -a *** ping: NOAUTH, url=amqp://guest:***@mq.example.test//\n", r.stdout
    # строка от python или node демона (они прятали только key=value) и ошибка запуска - маска в отчете
    row = ["id1", "container app", "supervisor", "queue-listen", "FATAL", "1766311000", "1766311260", "0", "1",
           f"spawn error: Bearer {JWT}", f"Authorization: *** {GH} PGPASSWORD={S}", "1766311000", "2", "3", "0"]
    (tmp_path / "rows2").write_text("\t".join(row) + "\n")
    r = _bash(f"{mask_awk}\n{run}\nprintf '%s' \"[$json]\"\n", env)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    p = json.loads(r.stdout)[0]["progs"][0]
    assert p["desc"] == "spawn error: Bearer ***" and p["log"] == "Authorization: *** ghp" "_*** PGPASSWORD=***", p
    assert p["name"] == "queue-listen" and not any(x in r.stdout for x in LEAKS)


# ---- панель: отчет старого helper'а с секретами через настоящий POST /api/agent/report ----

def _old_helper_blocks(ts=1766311260):
    return {
        "cron": {"v": 1, "ts": ts, "journal": True, "disc24": 0, "daemons": [],
                 "jobs": [{"where": "host", "kind": "cron", "user": "root", "sched": "* * * * *", "src": "/etc/crontab",
                           "cmd": f"curl -fsS -H 'Authorization: *** {JWT}' https://hc.example.test/?token={S}",
                           "last": 0, "runs": -1, "max": 0, "done": 0, "n": 0, "run": []},
                          {"where": "host", "kind": "cron", "user": "root", "sched": "0 3 * * *", "src": "/etc/crontab",
                           "cmd": "/usr/local/bin/backup.sh --keep 7", "last": 0, "runs": -1, "max": 0, "done": 0,
                           "n": 0, "run": []}]},
        "logerr": {"v": 1, "ts": ts, "logs": 1, "read": 10, "skipped": 0,
                   "sources": [{"where": "container app", "container": "app", "h1": 1, "d1": 1, "lines1": 9, "span": 600,
                                "hb": [0, 0, 0, 0, 0, 1], "last_ts": 1766311200,
                                "last": f"ERROR connect postgres://app:{S}@192.0.2.5/app"}]},
        "queues": {"v": 1, "ts": ts, "skipped": [],
                   "brokers": [{"system": "sidekiq", "where": "container app-redis", "db": 0, "ns": "", "total": 1,
                                "queues": [{"name": "mailers", "ready": 5}],
                                "failed": {"h1": 1, "d1": 2, "span": 86400, "top": [], "err_q": "mailers",
                                           "err_job": "MailJob", "err": f"AuthError redis-cli -a {S} {GH}"}}]},
        "workers": {"v": 1, "ts": ts, "skipped": [],
                    "daemons": [{"kind": "supervisor", "where": "container app",
                                 "progs": [{"name": "queue-listen", "state": "FATAL", "since": 1766311000, "up": 0,
                                            "pid": 0, "exit": 1, "r15": 0, "r60": 0, "p60": 0,
                                            "desc": f"spawn error: AKIAIOSFODNN7EXAMPLE {TG}",
                                            "log": f"Authorization: Basic dXNlcjpwYXNzd29yZA== mysql -p{S}"}]}]},
    }


def test_clean_helper_report_masks_the_four_blocks_only():
    rep = {"extras": {**_old_helper_blocks(), "other": {"note": f"password={S}"}}, "hostname": "app-a"}
    clean_helper_report(rep)
    ex = rep["extras"]
    assert ex["cron"]["jobs"][0]["cmd"] == "curl -fsS -H 'Authorization: *** eyJ***' https://hc.example.test/?token=***"
    assert ex["cron"]["jobs"][1]["cmd"] == "/usr/local/bin/backup.sh --keep 7"
    assert ex["logerr"]["sources"][0]["last"] == "ERROR connect postgres://app:***@192.0.2.5/app"
    assert ex["queues"]["brokers"][0]["failed"]["err"] == "AuthError redis-cli -a *** ghp" "_***"
    p = ex["workers"]["daemons"][0]["progs"][0]
    assert p["desc"] == "spawn error: AKIA*** 123456789:***" and p["log"] == "Authorization: Basic *** mysql -p***"
    # чужие блоки и поля не трогаются; кривые блоки не роняют прием
    assert ex["other"]["note"] == f"password={S}" and p["name"] == "queue-listen"
    for bad in ({}, {"extras": None}, {"extras": {"cron": [], "logerr": {"sources": "x"}, "queues": {"brokers": [None]},
                                                  "workers": {"daemons": [{"progs": None}]}}}):
        clean_helper_report(bad)


async def test_agent_report_keeps_no_helper_secrets(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "app-a"}, headers=auth_headers)
    sid, h = r.json()["server"]["id"], {"Authorization": f"Bearer {r.json()['token']}"}
    body = {"hostname": "app-a", "agent_version": "2.60", "cpu_percent": 3, "mem_used": 1, "mem_total": 2,
            "clock_unix": int(time.time()), "disks": [], "extras": _old_helper_blocks(int(time.time()))}
    raw = json.dumps(body).encode()
    assert all(x.encode() in raw for x in (S, JWT, GH, "AKIAIOSFODNN7EXAMPLE", TG))
    r = await client.post("/api/agent/report", content=gzip.compress(raw),
                          headers={**h, "Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert r.status_code == 200, r.text
    from app.models import Server
    async with client._transport.app.state.session_factory() as session:
        stored = json.dumps((await session.get(Server, sid)).last_report)
    assert not any(x in stored for x in LEAKS), stored
    assert "redis-cli -a ***" in stored and "postgres://app:***@192.0.2.5/app" in stored
    # и в выдаче API: список, карточка с разделами кронов, логов, очередей и воркеров
    for url in ("/api/servers", f"/api/servers/{sid}"):
        r = await client.get(url, headers=auth_headers)
        assert r.status_code == 200, r.text
        assert not any(x in r.text for x in LEAKS), url
    srv = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()
    assert srv["last_report"]["extras"]["cron"]["jobs"][1]["cmd"] == "/usr/local/bin/backup.sh --keep 7"
    assert srv["last_report"]["extras"]["workers"]["daemons"][0]["progs"][0]["name"] == "queue-listen"
