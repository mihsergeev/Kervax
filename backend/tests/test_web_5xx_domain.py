"""The short 5xx alert names the failing site, not only the log or container."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import alert_what, collector, srv_short
from app.models import WebErrorSample
from tests.test_web_upstream import _panel


def _short(where):
    return srv_short.short("web_5xx", {"value": 5.1, "where_raw": where}, SimpleNamespace(last_report={}))


def _where(label, hosts=None, **extra):
    return {"logs": [[label, 41]], "codes": {"500": 41}, "paths": {"/api/ui/advertisers": 30},
            "hosts": hosts or {}, "ups": {}, **extra}


@pytest.mark.parametrize(("label", "line"), [
    # one site behind the container
    ("web (ads.example.test)", "web (ads.example.test): 500"),
    # several sites: at most two and "+N", as in the log label
    ("nginx (form.shop.example, mobile.shop.example +2)", "nginx (form.shop.example, mobile.shop.example +2): 500"),
    # a Kubernetes pod with one site keeps it
    ("shop/web-7d9f8b6c5d-x2kqz (shop.example)", "web (shop.example): 500"),
    # a log without a vhost stays as before
    ("web", "web: 500"),
    ("access.log", "access.log: 500"),
    # the label is the domain list itself: nothing is repeated
    ("form.shop.example, mobile.shop.example +2", "form.shop.example, mobile.shop.example +2: 500"),
    # ingress controller: its label lists every Ingress host, not the failing ones; the pod keeps its namespace
    ("ingress-nginx/ingress-nginx-controller (a.example.test, b.example.test +7)",
     "ingress-nginx/ingress-nginx-controller: 500"),
    # a Kubernetes pod without domains keeps its namespace: a bare "web" names nothing in a cluster
    ("shop-prod/web-7d9f8b6c5d-x2kqz", "shop-prod/web: 500"),
    ("shop-dash-prod/dash-web-g2", "shop-dash-prod/dash-web-g2: 500"),
    # a file path is not a pod
    ("/var/log/nginx/access.log", "access.log: 500"),
])
def test_log_line_names_the_site(label, line):
    what, facts = _short(_where(label))
    assert what == "5.1% запросов с ошибкой 5xx"
    assert facts == [line, "Чаще всего: /api/ui/advertisers"]


def test_per_host_errors_name_the_failing_site_first():
    # shared log split by $host: the site with the most 5xx goes first, at most two plus "+N"
    hosts = {"a.shop.example": 2, "b.shop.example": 30, "c.shop.example": 5, "d.shop.example": 4}
    label = "nginx (a.shop.example, b.shop.example +2)"
    where = _where(label, hosts, hosts_by_log={label: hosts})
    assert _short(where)[1][0] == "nginx (b.shop.example, c.shop.example +2): 500"
    one = _where("nginx (a.shop.example, b.shop.example +2)", {"b.shop.example": 41})
    assert _short(one)[1][0] == "nginx (b.shop.example): 500"
    # a host log without a container name: the failing sites replace the configured list
    flat = _where("a.shop.example, b.shop.example +2", {"c.shop.example": 41})
    assert _short(flat)[1][0] == "c.shop.example: 500"
    # the same host breakdown names sites even behind an ingress controller
    ing = _where("ingress-nginx/ingress-nginx-controller (a.example.test, b.example.test +7)", {"b.example.test": 41})
    assert _short(ing)[1][0] == "ingress-nginx-controller (b.example.test): 500"


def test_hosts_of_another_log_are_not_attached():
    where = _where("web (ads.example.test)", {"shop.example": 40})
    where["logs"] = [["web (ads.example.test)", 41], ["shop (shop.example)", 40]]
    where["hosts_by_log"] = {"web (ads.example.test)": {}, "shop (shop.example)": {"shop.example": 40}}
    assert _short(where)[1][0] == "web (ads.example.test): 500"
    del where["hosts_by_log"]  # without the per-log split the shared total cannot be trusted
    assert _short(where)[1][0] == "web (ads.example.test): 500"


async def test_error_window_keeps_hosts_per_log(tmp_path):
    engine, factory = await _panel(tmp_path, "hosts.db")
    now = datetime.now(timezone.utc)
    async with factory() as session:
        for minute, (label, hosts) in enumerate([
                ("nginx (a.shop.example, b.shop.example +2)", [{"h": "b.shop.example", "n": 3}]),
                ("nginx (a.shop.example, b.shop.example +2)", [{"h": "b.shop.example", "n": 2},
                                                               {"h": "a.shop.example", "n": 1}]),
                ("web (ads.example.test)", None)]):
            ts = now - timedelta(minutes=minute)
            session.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=3, rpm=100,
                                       log="docker:" + label.split()[0], label=label, codes={"500": 3},
                                       paths=[{"p": "/api", "n": 3}], hosts=hosts))
        await session.commit()
        where = await collector.web_error_where(session, 1, now)
    assert where["hosts_by_log"] == {"nginx (a.shop.example, b.shop.example +2)":
                                     {"b.shop.example": 5, "a.shop.example": 1},
                                     "web (ads.example.test)": {}}
    assert _short(where)[1][0] == "nginx (b.shop.example, a.shop.example): 500"
    await engine.dispose()


@pytest.mark.parametrize(("site", "what"), [
    ("web (ads.example.test) - 41", "ошибки 5xx на web (ads.example.test)"),
    ("nginx (form.shop.example, mobile.shop.example +2) - 41, web - 3",
     "ошибки 5xx на nginx (form.shop.example, mobile.shop.example +2)"),
    ("form.shop.example, mobile.shop.example +2 - 41", "ошибки 5xx на form.shop.example, mobile.shop.example +2"),
    ("web - 41", "ошибки 5xx на web"),
    # the full text names a pod by namespace and workload
    ("shop-prod/web-7d9f8b6c5d-x2kqz - 41, shop-dash-prod/dash-web-g2 - 3",
     "ошибки 5xx на shop-prod/web-7d9f8b6c5d-x2kqz"),
])
def test_history_names_the_site(site, what):
    body = (f"5.10% запросов за 15 минут закончились ошибкой 5xx (41 из 800). Больше всего: {site}. "
            "Коды: 500 - 41. Чаще всего падает: /api/ui/advertisers - 30")
    assert alert_what._web5xx(body, []) == [(what, "5.10% запросов, чаще /api/ui/advertisers")]


# kube.route_hosts (agent 2.79): hosts of Ingress and HTTPRoute by backend service "ns/service",
# the first hosts alphabetically and how many there are
ROUTES = {"shop-prod/web": {"h": ["shop.example.test", "www.shop.example.test"], "n": 2},
          "shop-prod/api": {"h": ["api.example.test"], "n": 1},
          "shop-dash-prod/dash-api": {"h": ["dash-api.example.test", "dash-old.example.test", "dash-v2.example.test"],
                                      "n": 7},
          "blog-prod/blog": {"h": ["blog.example.test", "a.blog.example.test", "b.blog.example.test"], "n": 41},
          "kube-system/rancher-dashboard": {"h": ["rancher.example.test"], "n": 1},
          "ingress-nginx/ingress-nginx-controller": {"h": ["wrong.example.test"], "n": 1}}


def _short_kube(where, kube):
    rep = {"kube": kube} if kube is not None else {}
    return srv_short.short("web_5xx", {"value": 5.1, "where_raw": where}, SimpleNamespace(last_report=rep))[1]


def _line(label, kube=None):
    return _short_kube(_where(label), {"route_hosts": ROUTES} if kube is None else kube)[0]


def test_pod_takes_hosts_of_its_service_route():
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz") == "web (shop.example.test, www.shop.example.test): 500"
    # "+N" counts every host of the route, not only the ones the agent sent
    assert _line("blog-prod/blog-7d9f8b6c5d-x2kqz") == "blog (blog.example.test, a.blog.example.test +39): 500"


def test_pod_takes_hosts_of_the_only_service_of_its_namespace():
    # the deployment is not named as its service, but the namespace has one routed service only
    assert _line("shop-dash-prod/dash-web-g2") == "dash-web-g2 (dash-api.example.test, dash-old.example.test +5): 500"


def test_two_services_in_a_namespace_are_ambiguous():
    # shop-prod routes to web and api: a worker or "frontend" against "frontend-svc" names no site
    assert _line("shop-prod/worker-7d9f8b6c5d-x2kqz") == "shop-prod/worker: 500"
    routes = {"shop-prod/frontend-svc": {"h": ["shop.example.test"], "n": 1},
              "shop-prod/api": {"h": ["api.example.test"], "n": 1}}
    assert _line("shop-prod/frontend-7d9f8b6c5d-x2kqz", {"route_hosts": routes}) == "shop-prod/frontend: 500"


def test_routing_controller_does_not_take_hosts_of_its_namespace():
    # rke2 puts its ingress controller next to the dashboard route in kube-system
    assert _line("kube-system/rke2-ingress-nginx-controller-x2kqz") == "kube-system/rke2-ingress-nginx-controller: 500"
    assert _line("envoy-gateway-system/envoy-default-eg-5a1b2c3d-7d9f8b6c5d-x2kqz",
                 {"route_hosts": {"envoy-gateway-system/eg-admin": {"h": ["eg.example.test"], "n": 1}}}) == \
        "envoy-gateway-system/envoy-default-eg-5a1b2c3d: 500"
    # its label lists every Ingress host, and route hosts would name sites that do not fail either
    label = "ingress-nginx/ingress-nginx-controller (a.example.test, b.example.test +7)"
    assert _line(label) == "ingress-nginx/ingress-nginx-controller: 500"


def test_pod_without_routes_keeps_its_namespace():
    for kube in (None, {}, {"route_hosts": None}, {"route_hosts": {}}, {"route_hosts": "junk"},
                 {"route_hosts": {"blog-prod/blog": {"h": ["blog.example.test"], "n": 1}}},
                 {"route_hosts": {"shop-prod/web": {"h": [], "n": 0}}},
                 {"route_hosts": {"shop-prod/web": ["shop.example.test"]}}):
        assert _short_kube(_where("shop-prod/web-7d9f8b6c5d-x2kqz"), kube)[0] == "shop-prod/web: 500", kube
    # a report of an old panel or agent: last_report without kube at all, or broken
    where = {"value": 5.1, "where_raw": _where("shop-prod/web")}
    assert srv_short.short("web_5xx", where, SimpleNamespace(last_report={"kube": "junk"}))[1][0] == "shop-prod/web: 500"
    assert srv_short.short("web_5xx", where, None)[1][0] == "shop-prod/web: 500"


@pytest.mark.parametrize(("entry", "line"), [
    # only strings that look like a host
    ({"h": [{"a": 1}, 5, None, "", "not a host", "-bad.example.test", "x" * 250 + ".test", "shop.example.test"], "n": 8},
     "web (shop.example.test +7): 500"),
    ({"h": [{"a": 1}, 5], "n": 2}, "shop-prod/web: 500"),
    ({"h": "shop.example.test", "n": 1}, "shop-prod/web: 500"),
    # a wildcard host is a host
    ({"h": ["*.shop.example.test"], "n": 1}, "web (*.shop.example.test): 500"),
    # a broken count falls back to the hosts sent
    ({"h": ["a.example.test", "b.example.test", "c.example.test"], "n": "9"}, "web (a.example.test, b.example.test +1): 500"),
    ({"h": ["a.example.test", "b.example.test", "c.example.test"], "n": True}, "web (a.example.test, b.example.test +1): 500"),
    ({"h": ["a.example.test", "b.example.test", "c.example.test"], "n": 1}, "web (a.example.test, b.example.test +1): 500"),
])
def test_route_entry_junk_is_not_shown(entry, line):
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": {"shop-prod/web": entry}}) == line


def test_host_breakdown_and_label_domains_go_before_routes():
    label = "shop-prod/web-7d9f8b6c5d-x2kqz"
    where = _where(label, {"pay.example.test": 41}, hosts_by_log={label: {"pay.example.test": 41}})
    assert _short_kube(where, {"route_hosts": ROUTES})[0] == "web (pay.example.test): 500"
    # the pod's own nginx names one site
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz (own.example.test)") == "web (own.example.test): 500"


def test_a_log_that_is_not_a_pod_does_not_take_routes():
    assert _line("web", {"route_hosts": {"/web": {"h": ["x.example.test"], "n": 1}}}) == "web: 500"


def test_catch_all_route_of_the_pod_names_no_neighbour():
    # HTTPRoute without hostnames or an Ingress rule without host: the agent marks the service with
    # an empty key, so api is not the only routed service of the namespace any more
    routes = {"shop-prod/web": {"h": [], "n": 0}, "shop-prod/api": {"h": ["api.example.test"], "n": 1}}
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": routes}) == "shop-prod/web: 500"
    assert _line("shop-prod/worker-7d9f8b6c5d-x2kqz", {"route_hosts": routes}) == "shop-prod/worker: 500"
    # its own empty key is the only key of the namespace: still no sites
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": {"shop-prod/web": {"h": [], "n": 0}}}) == \
        "shop-prod/web: 500"


@pytest.mark.parametrize("pod", [
    "istio-system/istio-ingressgateway-7d9f8b6c5d-x2kqz",
    "istio-system/public-ingressgateway-7d9f8b6c5d-x2kqz",
    "ingress/nginx-ingresscontroller-x2kqz",
    "apisix/apisix-7d9f8b6c5d-x2kqz",
    "ambassador/ambassador-7d9f8b6c5d-x2kqz",
    "openshift-ingress/router-default-7d9f8b6c5d-x2kqz",
    "edge/edge-router-7d9f8b6c5d-x2kqz",
    "traefik/traefik-x2kqz",
])
def test_routing_controllers_by_name(pod):
    ns, _, name = pod.partition("/")
    routes = {f"{ns}/dashboard": {"h": ["dash.example.test"], "n": 1}}
    line = _line(pod, {"route_hosts": routes})
    assert line.startswith(f"{ns}/") and "dash.example.test" not in line


def test_route_host_count_is_capped():
    entry = {"h": ["a.example.test", "b.example.test", "c.example.test"], "n": 10 ** 12}
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": {"shop-prod/web": entry}}) == \
        "web (a.example.test, b.example.test +9997): 500"


# The full text (alert history, "what was noisy") names the same sites as the short alert


def _full(where, routes=ROUTES):
    return collector.web_where_text(where, routes)


def test_full_text_names_route_sites_of_the_pod():
    txt = _full(_where("shop-prod/web-7d9f8b6c5d-x2kqz"))
    assert txt.startswith(". Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test) - 41."), txt
    # "+N" and the only routed service of the namespace, as in the short alert
    assert "blog-prod/blog-7d9f8b6c5d-x2kqz (blog.example.test, a.blog.example.test +39) - 41" in \
        _full(_where("blog-prod/blog-7d9f8b6c5d-x2kqz"))
    assert "shop-dash-prod/dash-web-g2 (dash-api.example.test, dash-old.example.test +5) - 41" in \
        _full(_where("shop-dash-prod/dash-web-g2"))
    # the history noise report keeps the sites with the pod
    body = "5.10% запросов за 15 минут закончились ошибкой 5xx (41 из 800)" + txt
    assert alert_what._web5xx(body, [])[0][0] == \
        "ошибки 5xx на shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test)"


def test_full_text_takes_route_sites_for_each_log():
    where = _where("shop-prod/web-7d9f8b6c5d-x2kqz")
    where["logs"] = [["shop-prod/web-7d9f8b6c5d-x2kqz", 41], ["shop-prod/worker-7d9f8b6c5d-x2kqz", 3],
                     ["blog-prod/blog-7d9f8b6c5d-x2kqz", 2]]
    txt = _full(where)
    assert ("Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test) - 41, "
            "shop-prod/worker-7d9f8b6c5d-x2kqz - 3 и ещё 1 лог(а).") in txt, txt


@pytest.mark.parametrize("label", [
    "shop-prod/worker-7d9f8b6c5d-x2kqz",  # two routed services in the namespace
    "kube-system/rke2-ingress-nginx-controller-x2kqz",  # a routing controller
    "ingress-nginx/ingress-nginx-controller (a.example.test, b.example.test +7)",
    "shop-prod/web-7d9f8b6c5d-x2kqz (own.example.test)",  # its own nginx names its site
    "web", "access.log", "/var/log/nginx/access.log", "nginx (form.shop.example, mobile.shop.example +2)",
])
def test_full_text_adds_no_route_sites_where_the_short_alert_does_not(label):
    assert _full(_where(label)) == collector.web_where_text(_where(label))
    assert f"Больше всего: {collector._where_label(label)} - 41." in _full(_where(label))


def test_full_text_route_sites_come_after_the_host_breakdown():
    label = "shop-prod/web-7d9f8b6c5d-x2kqz"
    where = _where(label, {"pay.example.test": 41}, hosts_by_log={label: {"pay.example.test": 41}})
    txt = _full(where)
    # the failing site is named by the host split line, the routes of the service are not added
    assert "Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz - 41. По доменам: pay.example.test - 41." in txt, txt
    assert "shop.example.test" not in txt


@pytest.mark.parametrize("routes", [None, {}, "junk", {"shop-prod/web": {"h": [], "n": 0}},
                                    {"shop-prod/web": ["shop.example.test"]}])
def test_full_text_without_usable_routes_stays_as_before(routes):
    where = _where("shop-prod/web-7d9f8b6c5d-x2kqz")
    assert _full(where, routes) == collector.web_where_text(where)
    assert "Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz - 41." in _full(where, routes)


@pytest.mark.parametrize("label", [
    "shop-prod/web-7d9f8b6c5d-x2kqz", "blog-prod/blog-7d9f8b6c5d-x2kqz", "shop-dash-prod/dash-web-g2",
    "shop-prod/worker-7d9f8b6c5d-x2kqz", "kube-system/rke2-ingress-nginx-controller-x2kqz", "web",
    "shop-prod/web-7d9f8b6c5d-x2kqz (own.example.test)",
])
def test_short_and_full_text_name_the_same_route_sites(label):
    where = _where(label)
    sites = srv_short.route_sites(label, srv_short.log_hosts(where, label), ROUTES)
    short = _line(label)
    full = _full(where)
    if sites:
        assert f"({sites})" in short and f"({sites}) - 41" in full
    else:
        assert "shop.example.test" not in short + full and "dash-api" not in short + full


async def test_sent_alert_history_names_route_sites(tmp_path, monkeypatch):
    """The whole send path: the report of the node carries kube.route_hosts, the chat and the
    history text name the same sites of the failing pod."""
    from app.alerts import full_text
    from app.config import Settings
    from app.models import Server, ServerMetric

    engine, factory = await _panel(tmp_path, "routes.db")
    now = datetime.now(timezone.utc)
    label = "shop-prod/web-7d9f8b6c5d-x2kqz"
    async with factory() as s:
        s.add(Server(name="k8s-a", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report={"cpu_percent": 20, "kube": {"route_hosts": ROUTES}},
                     cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0, web_5xx_alert_percent=0.05))
        await s.commit()
        for m in range(15):
            ts = now - timedelta(minutes=m)
            s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=20, web_rpm=1000, web_5xx=40))
            s.add(WebErrorSample(server_id=1, ts=ts, src_ts=1000 + m, e5=40, rpm=1000, log="k8s:" + label,
                                 label=label, codes={"500": 40}, paths=[{"p": "/api", "n": 40}]))
        await s.commit()
    sent: list = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    await engine.dispose()
    msg = [m for m in sent if "5xx" in str(m)]
    assert len(msg) == 1, sent
    assert "web (shop.example.test, www.shop.example.test): 500" in str(msg[0]), msg[0]
    assert "Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test) - 600." \
        in full_text(msg[0]), full_text(msg[0])


def test_huge_route_host_list_is_read_from_its_head_only(monkeypatch):
    # the agent sends at most three hosts, a report of up to 8 MB could send a million
    calls = []
    real = srv_short._HOST

    class Counting:
        def fullmatch(self, s):
            calls.append(s)
            return real.fullmatch(s)

    monkeypatch.setattr(srv_short, "_HOST", Counting())
    junk = {"shop-prod/web": {"h": ["not a host"] * 1_000_000 + ["shop.example.test"], "n": 2}}
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": junk}) == "shop-prod/web: 500"
    assert len(calls) <= 16 * 2  # route_sites and _web_log both look at the entry
    calls.clear()
    head = {"shop-prod/web": {"h": ["shop.example.test"] + ["b.example.test"] * 1_000_000, "n": 1_000_001}}
    assert _line("shop-prod/web-7d9f8b6c5d-x2kqz", {"route_hosts": head}) == \
        "web (shop.example.test, b.example.test +9997): 500"
    assert len(calls) <= 16 * 2


def _closed_body(n: int, old: bool = False) -> str:
    from app import settings_store, web_upstream
    acc: dict = {}
    web_upstream.add(acc, [{"u": "192.0.2.10:8000", "k": "closed", "n": n, "c": "app-backend-1"}])
    where = collector.web_where_text({"logs": [["app-frontend", 41]], "codes": {"502": 41}, "hosts": {},
                                      "paths": {"/api/v1/form": 41}, "ups": acc})
    if old:  # alert history before 1.8.201: the reason had a comma
        where = where.replace("закрыл соединение без ответа", "закрыл соединение, не ответив")
    return settings_store.SERVER_ALERT_KINDS["web_5xx"][1].format(value="5.10", errs=41, total=800, where=where)


@pytest.mark.parametrize("old", [False, True])
def test_noise_line_keeps_the_whole_closed_reason_and_its_count(old):
    reason = "закрыл соединение, не ответив" if old else "закрыл соединение без ответа"
    body = _closed_body(41, old)
    assert f"Почему: app-backend-1:8000 {reason} - 41" in body, body
    # 41 of 41 errors: the cause explains the window, the whole reason is kept
    assert alert_what._web5xx(body, []) == [
        ("ошибки 5xx на app-frontend", f"5.10% запросов, чаще /api/v1/form, app-backend-1:8000 {reason}")]
    # a minority observation keeps its count
    minor = _closed_body(2, old)
    assert alert_what._web5xx(minor, [])[0][1] == \
        f"5.10% запросов, чаще /api/v1/form, в журнале nginx: 2 - app-backend-1:8000 {reason}"
