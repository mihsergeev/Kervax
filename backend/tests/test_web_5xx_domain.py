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


# kube.route_hosts (agent 2.79): hosts of Ingress and HTTPRoute by backend service "ns/service"
ROUTES = {"shop-prod/web": ["shop.example.test", "www.shop.example.test"],
          "shop-prod/api": ["api.example.test"],
          "shop-dash-prod/dash-api": ["dash.example.test", "dash-api.example.test", "dash-old.example.test",
                                      "dash-v2.example.test"],
          "ingress-nginx/ingress-nginx-controller": ["wrong.example.test"]}


def _short_kube(where, kube):
    rep = {"kube": kube} if kube is not None else {}
    return srv_short.short("web_5xx", {"value": 5.1, "where_raw": where}, SimpleNamespace(last_report=rep))[1]


def test_pod_takes_hosts_of_its_service_route():
    assert _short_kube(_where("shop-prod/web-7d9f8b6c5d-x2kqz"), {"route_hosts": ROUTES})[0] ==         "web (shop.example.test, www.shop.example.test): 500"


def test_pod_without_own_route_takes_hosts_of_its_namespace():
    # the deployment is not named as its service: every route of the namespace, at most two and "+N"
    assert _short_kube(_where("shop-dash-prod/dash-web-g2"), {"route_hosts": ROUTES})[0] ==         "dash-web-g2 (dash-api.example.test, dash-old.example.test +2): 500"
    # three hosts across two services of one namespace
    assert _short_kube(_where("shop-prod/worker"), {"route_hosts": ROUTES})[0] ==         "worker (api.example.test, shop.example.test +1): 500"


def test_pod_without_routes_keeps_its_namespace():
    for kube in (None, {}, {"route_hosts": None}, {"route_hosts": {}}, {"route_hosts": "junk"},
                 {"route_hosts": {"blog-prod/blog": ["blog.example.test"]}},
                 {"route_hosts": {"shop-prod/web": [], "shop-prod/api": "junk"}}):
        assert _short_kube(_where("shop-prod/web-7d9f8b6c5d-x2kqz"), kube)[0] == "shop-prod/web: 500", kube
    # a report of an old panel or agent: last_report without kube at all, or broken
    assert srv_short.short("web_5xx", {"value": 5.1, "where_raw": _where("shop-prod/web")},
                           SimpleNamespace(last_report={"kube": "junk"}))[1][0] == "shop-prod/web: 500"
    assert srv_short.short("web_5xx", {"value": 5.1, "where_raw": _where("shop-prod/web")},
                           None)[1][0] == "shop-prod/web: 500"


def test_host_breakdown_and_label_domains_go_before_routes():
    label = "shop-prod/web-7d9f8b6c5d-x2kqz"
    where = _where(label, {"pay.example.test": 41}, hosts_by_log={label: {"pay.example.test": 41}})
    assert _short_kube(where, {"route_hosts": ROUTES})[0] == "web (pay.example.test): 500"
    # the pod's own nginx names one site
    assert _short_kube(_where("shop-prod/web-7d9f8b6c5d-x2kqz (own.example.test)"), {"route_hosts": ROUTES})[0] ==         "web (own.example.test): 500"


def test_ingress_controller_does_not_take_routes():
    # its label lists every Ingress host, and route hosts would name sites that do not fail either
    label = "ingress-nginx/ingress-nginx-controller (a.example.test, b.example.test +7)"
    assert _short_kube(_where(label), {"route_hosts": ROUTES})[0] == "ingress-nginx/ingress-nginx-controller: 500"
    # a host log or a container is not a pod: routes are not looked up
    assert _short_kube(_where("web"), {"route_hosts": {"/web": ["x.example.test"]}})[0] == "web: 500"
