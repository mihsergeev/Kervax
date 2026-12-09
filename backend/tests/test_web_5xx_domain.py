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
