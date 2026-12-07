from __future__ import annotations

import pytest

from realread import detect, library, proxy, sites, sso
from realread.config import Config
from realread.policy import HARD_LIMITS, Guard, Limits, QuotaExhausted, effective_limits, host_key


def make_cfg(tmp_path, **kw) -> Config:
    return Config(profile_dir=str(tmp_path / "profile"), library_dir=str(tmp_path / "lib"), chrome_path="x", **kw)


# -- ids ------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("10.1109/CVPR.2016.90", "10.1109/cvpr.2016.90"),
    ("https://doi.org/10.1038/nature14539", "10.1038/nature14539"),
    ("doi:10.1126/science.1127647.", "10.1126/science.1127647"),
    ("https://ieeexplore.ieee.org/document/7780459", "https://ieeexplore.ieee.org/document/7780459"),
])
def test_normalize_id(raw, expected):
    assert library.normalize_id(raw) == expected


def test_key_for_is_path_safe():
    assert "/" not in library.key_for("10.1000/a/../b")
    assert ".." in library.key_for("10.1000/a/../b")  # dots kept, but no separators
    assert library.key_for("10.1000/a/../b") == "10.1000_a_.._b"


# -- detection ------------------------------------------------------------------------
def test_bot_check_titles_and_markers():
    assert detect.is_bot_check("Just a moment...", "")
    assert detect.is_bot_check("请稍候…", "")
    assert detect.is_bot_check("Article", "<script src='https://challenges.cloudflare.com/x'></script>")
    # Cloudflare injects this script into normal pages too: not a check.
    assert not detect.is_bot_check("Article", "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'>")


def test_institution_login_hints():
    assert detect.needs_institution_login("Access through your institution\nPurchase PDF")
    assert detect.needs_institution_login("ALREADY A SUBSCRIBER? SIGN IN AS AN INDIVIDUAL OR VIA YOUR INSTITUTION")
    assert not detect.needs_institution_login("Access provided by University X. Access through your institution")
    assert not detect.needs_institution_login("FULL ACCESS\n... via your institution")
    assert not detect.needs_institution_login("Access by: University X. Access through your institution")
    # RSNA: "full access" inside a sentence is an offer, and its button names the library too.
    assert detect.needs_institution_login("Subscribe for full access. LOGIN THROUGH YOUR LIBRARY/INSTITUTION")
    assert detect.needs_institution_login("Get full access to this article. Access through your organization")
    # A personal-account menu is no sign-in prompt (it shows with institutional access too); an
    # ended session without a prompt is handled by renewing the session, not by wording.
    assert not detect.needs_institution_login("Login / Register\nDownload PDF")


def test_login_page():
    assert detect.is_login_page("https://idp.uni.ac.uk/idp/profile/SAML2", on_publisher=False)
    assert not detect.is_login_page("https://ieeexplore.ieee.org/login", on_publisher=True)


@pytest.mark.parametrize("url,listing", [
    ("https://www.sciencedirect.com/science/article/pii/S0893608014002135", False),
    ("https://ieeexplore.ieee.org/document/7780459", False),
    ("https://link.springer.com/article/10.1007/s11263-015-0816-y", False),
    ("https://pubs.acs.org/jcisd8/article/59/8/3370/863796/Analyzing", False),
    ("https://www.mdpi.com/1424-8220/20/1/1", False),
    ("https://www.sciencedirect.com/search?qs=deep+learning", True),
    ("https://ieeexplore.ieee.org/xpl/tocresult.jsp?isnumber=1&q=x", True),
    ("https://onlinelibrary.wiley.com/toc/14679868/1996/58/1", True),
    ("https://www.nature.com/nature/volumes/", True),
    ("https://www.science.org/", True),
    ("https://link.springer.com/journal/11263", True),
])
def test_listing_urls_refused(url, listing):
    assert detect.is_listing_url(url) is listing


# -- sites ----------------------------------------------------------------------------
def test_site_key_and_proxy_hosts():
    assert sites.site_key("www.sciencedirect.com") == "sciencedirect.com"
    assert sites.site_key("ieeexplore-ieee-org.ezproxy.lib.example.ac.uk") == "ieeexplore.ieee.org"
    assert sites.site_key("example.org") is None


def test_pdf_rules():
    assert sites.pdf_rule_url("https://ieeexplore.ieee.org/document/7780459") == \
        "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=7780459&ref="
    assert sites.pdf_rule_url("https://dl.acm.org/doi/10.1145/2939672.2939785") == \
        "https://dl.acm.org/doi/pdf/10.1145/2939672.2939785"
    assert sites.pdf_rule_url("https://www.science.org/doi/full/10.1126/science.1127647") == \
        "https://www.science.org/doi/pdf/10.1126/science.1127647"
    assert sites.pdf_rule_url("https://example.org/a") is None


# -- proxy ----------------------------------------------------------------------------
def test_proxy_parse_and_rewrite(tmp_path):
    assert proxy.parse_link("https://login.ezproxy.uni.edu/login?url=https://x.org/a") == \
        ("https://login.ezproxy.uni.edu/login?url=", "")
    assert proxy.parse_link("https://www-sciencedirect-com.libproxy.ucl.ac.uk/science/article/pii/S1") == \
        ("", "libproxy.ucl.ac.uk")
    assert proxy.parse_link("https://ieeexplore.ieee.org/document/1") == ("", "")
    cfg = make_cfg(tmp_path, ezproxy_suffix="ezproxy.lib.example.ac.uk")
    assert proxy.rewrite(cfg, "https://pubs.acs-x.org/doi/1?a=b") == \
        "https://pubs-acs--x-org.ezproxy.lib.example.ac.uk/doi/1?a=b"
    assert proxy.detect_from_urls(["https://www-nature-com.ezp.lib.cam.ac.uk/a", "chrome://newtab/"]) == \
        ("", "ezp.lib.cam.ac.uk")


# -- policy ---------------------------------------------------------------------------
def test_config_cannot_loosen_limits(tmp_path):
    cfg = make_cfg(tmp_path, min_interval_s=5, max_per_host_day=1000, max_total_day=50)
    lim, ignored = effective_limits(cfg)
    assert lim.min_interval_s == HARD_LIMITS.min_interval_s
    assert lim.per_host_day == HARD_LIMITS.per_host_day
    assert lim.total_day == 50  # a cap across all publishers can only be added by the config
    assert len(ignored) == 2


def test_host_key():
    assert host_key("www.sciencedirect.com") == "sciencedirect.com"
    assert host_key("pdf.sciencedirectassets.com") == "sciencedirectassets.com"
    assert host_key("www.lib.example.ac.uk") == "example.ac.uk"


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_guard_interval_hourly_and_daily(tmp_path):
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(min_interval_s=20, per_host_hour=3, per_host_day=4, total_day=10,
                                        per_issue_day=1), clock=clock)
    assert g.plan("ieeexplore.ieee.org").ready_at <= clock.t
    g.record_request("ieeexplore.ieee.org")
    p = g.plan("ieeexplore.ieee.org")
    assert 20 <= p.ready_at - clock.t <= 30 and p.reason == "interval"
    # another publisher is independent
    assert g.plan("www.nature.com").ready_at <= clock.t
    for _ in range(2):
        clock.t += 100
        g.record_request("ieeexplore.ieee.org")
    clock.t += 100
    p = g.plan("ieeexplore.ieee.org")
    assert p.reason == "hourly_cap" and p.ready_at > clock.t
    clock.t += 3600
    g.record_request("ieeexplore.ieee.org")
    with pytest.raises(QuotaExhausted):
        g.plan("ieeexplore.ieee.org")
    # quotas survive a new Guard (persisted)
    g2 = Guard(make_cfg(tmp_path), g.limits, clock=clock)
    with pytest.raises(QuotaExhausted):
        g2.plan("ieeexplore.ieee.org")
    clock.t += 86400
    assert g2.plan("ieeexplore.ieee.org").ready_at <= clock.t + 30


def test_no_built_in_cap_across_publishers(tmp_path):
    assert HARD_LIMITS.total_day == 0 and effective_limits(make_cfg(tmp_path))[0].total_day == 0
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(0, 1000, 1000, 0, 1000), clock=clock)
    for i in range(300):
        g.record_request(f"p{i}.example.org")
    g.plan("q.example.org")  # 300 papers across publishers in a day: no quota raised
    assert g.usage()["remaining_today"] is None


def test_guard_total_cap(tmp_path):
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(0, 100, 100, 2, 10), clock=clock)
    g.record_request("a.example.org")
    g.record_request("b.example.org")
    with pytest.raises(QuotaExhausted) as e:
        g.plan("c.example.org")
    assert e.value.scope == "all publishers"


def test_guard_slowdown_and_cooldown(tmp_path):
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(20, 100, 100, 100, 10), clock=clock)
    assert g.record_block("www.sciencedirect.com", "answered") == 0  # an answered check: slow down only
    g.record_request("www.sciencedirect.com")
    p = g.plan("www.sciencedirect.com")
    assert p.reason == "slowdown" and p.ready_at - clock.t >= 40
    # Answered checks spread over the day never freeze a publisher ...
    for _ in range(7):
        clock.t += 2 * 3600
        assert g.record_block("www.sciencedirect.com", "answered") == 0
    # ... but three within an hour mean the site keeps asking: a short pause.
    assert g.record_block("www.sciencedirect.com", "answered") == 0
    until = g.record_block("www.sciencedirect.com", "answered")
    assert until - clock.t == 1800
    assert g.plan("www.sciencedirect.com").reason == "cooldown"
    # HTTP 429 cools down at once, and for as long as the site asks
    assert g.record_block("www.nature.com", "rate_limited") - clock.t == 1800
    assert g.record_block("www.acs.org", "rate_limited", retry_after_s=7200) - clock.t == 7200


def test_unanswered_checks_cool_down_for_hours_not_days(tmp_path):
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(20, 100, 100, 100, 10), clock=clock)
    assert g.record_block("iopscience.iop.org", "unanswered") == 0  # the user may just be away
    assert g.record_block("iopscience.iop.org", "unanswered") - clock.t == 1800
    for _ in range(8):
        until = g.record_block("iopscience.iop.org", "unanswered")
    assert until - clock.t == 4 * 3600
    # 429 keeps its longer limit
    for _ in range(9):
        until = g.record_block("www.nature.com", "rate_limited")
    assert until - clock.t == 24 * 3600


def test_guard_burst_pause(tmp_path):
    clock = Clock()
    g = Guard(make_cfg(tmp_path), Limits(1, 100, 100, 100, 10), clock=clock)
    for _ in range(8):
        clock.t += 10
        g.record_request("www.nature.com")
    p = g.plan("www.nature.com")
    assert p.reason == "burst_pause" and p.ready_at - clock.t >= 120


def test_issue_cap(tmp_path):
    g = Guard(make_cfg(tmp_path), Limits(0, 100, 100, 100, 2), clock=Clock())
    assert g.issue_allowed("nature|521|7553")
    g.record_issue("nature|521|7553")
    g.record_issue("nature|521|7553")
    assert not g.issue_allowed("nature|521|7553")
    assert g.issue_allowed("nature|521|7554")


def test_audit_log(tmp_path):
    g = Guard(make_cfg(tmp_path), clock=Clock())
    g.audit(id="10.1/x", host="h", status="ok")
    assert g.audit_tail(5)[-1]["id"] == "10.1/x"


def test_event_consumers_accept_all_events(capsys):
    from realread.cli import _printer
    from realread.jobs import Job, JobManager
    from realread.library import Meta

    events = [
        ("wait", {"host": "h", "secs": 120, "reason": "burst_pause"}),
        ("blocked", {"kind": "bot", "host": "h", "url": "u", "mins": 30, "item": "y"}),
        ("unblocked", {"kind": "bot", "host": "h"}),
        ("result", {"meta": Meta(id="x", status="ok", chars=10, method="html"), "cached": False}),
        ("quota", {"scope": "h", "resets_at": 1_000_000.0}),
        ("cooldown", {"host": "h", "until": 1_000_000.0}),
        ("proxy_skipped", {"host": "h"}),
        ("stopped", {"why": "cancelled"}),
    ]
    emit = _printer(verbose=True)
    manager = JobManager()
    job = manager.jobs["j"] = Job(id="j", ids=["x", "y"])
    for name, data in events:
        emit(name, **data)
        manager.on_event(name, **data)
    out = capsys.readouterr().out
    assert "h" in out and "[ok] x" in out
    manager.on_event("blocked", kind="login", host="h", url="u", mins=1, item="y")
    s = manager.summary(job)
    assert s["state"] == "waiting_for_user" and "action_required" in s


# -- sso ------------------------------------------------------------------------------
IDP = "https://idp.example.ac.uk/shibboleth"


def test_idp_from_publisher_sso_links():
    assert sso.idp_from_url(
        "https://www.tandfonline.com/action/ssostart?idp=https%3A%2F%2Fidp.example.ac.uk%2Fshibboleth"
        "&redirectUri=%2Fdoi%2Ffull%2F10.1080%2F1&federationId=http%3A%2F%2Fukfederation.org.uk"
    ) == (IDP, "http://ukfederation.org.uk")
    assert sso.idp_from_url(
        "https://auth.elsevier.com/ShibAuth/institutionLogin?entityID=https%3A%2F%2Fidp.example.ac.uk%2Fshibboleth"
        "&appReturnURL=https%3A%2F%2Fwww.sciencedirect.com%2Fx") == (IDP, "")
    assert sso.idp_from_url("https://ieeexplore.ieee.org/servlet/wayf.jsp?entityId=https://idp.example.ac.uk/"
                            "shibboleth&url=https%3A%2F%2Fieeexplore.ieee.org%2FXplore%2Fhome.jsp") == (IDP, "")
    assert sso.idp_from_url("https://example.org/?idp=1") == ("", "")


def test_wayfless_links_match_observed_publisher_formats():
    ieee = sso.wayfless_url("https://ieeexplore.ieee.org/document/7780459", IDP)
    assert ieee == ("https://ieeexplore.ieee.org/servlet/wayf.jsp?entityId=https://idp.example.ac.uk/shibboleth"
                    "&url=https%3A%2F%2Fieeexplore.ieee.org%2Fdocument%2F7780459")
    sd = sso.wayfless_url("https://www.sciencedirect.com/science/article/pii/S0893608014002135", IDP)
    assert sd.startswith("https://auth.elsevier.com/ShibAuth/institutionLogin?entityID=https%3A%2F%2Fidp.example")
    assert sso.idp_from_url(sd) == (IDP, "")
    tf = sso.wayfless_url("https://www.tandfonline.com/doi/full/10.1080/01621459.2017.1285773", IDP,
                          "http://ukfederation.org.uk")
    assert tf.startswith("https://www.tandfonline.com/action/ssostart?idp=")
    assert "redirectUri=%2Fdoi%2Ffull%2F10.1080%2F01621459.2017.1285773" in tf
    sp = sso.wayfless_url("https://link.springer.com/article/10.1007/x", IDP)
    assert sp == ("https://fsso.springer.com/saml/login?idp=https%3A%2F%2Fidp.example.ac.uk%2Fshibboleth"
                  "&targetUrl=https%3A%2F%2Flink.springer.com%2Farticle%2F10.1007%2Fx")
    assert sso.idp_from_url(sp) == (IDP, "")
    nat = sso.wayfless_url("https://www.nature.com/articles/nature14539", IDP)
    assert nat.startswith("https://sp.nature.com/saml/login?idp=https%3A%2F%2Fidp.example")
    assert nat.endswith("&targetUrl=https%3A%2F%2Fwww.nature.com%2Farticles%2Fnature14539")
    assert sso.wayfless_url("https://example.org/article/1", IDP) is None


def test_openathens_and_rsna_links():
    from urllib.parse import parse_qs, urlparse
    art = "https://iopscience.iop.org/article/10.1088/1361-6560/ae0efc"
    iop = urlparse(sso.wayfless_url(art, IDP))
    assert iop.netloc == "connect.openathens.net" and iop.path.startswith("/iop.com/") and iop.path.endswith("/login")
    assert parse_qs(iop.query) == {"entity": [IDP], "target": [art]}
    spie = urlparse(sso.wayfless_url("https://www.spiedigitallibrary.org/conference-proceedings-of-spie/1/x.full", IDP))
    assert spie.path.startswith("/spie.org/")
    assert "/action/ssostart?idp=" in sso.wayfless_url("https://pubs.rsna.org/doi/10.1148/x", IDP)


def test_institution_rejected_only_on_short_pages():
    page = "Institutional Login Your organization (https://idp.example/shibboleth) has not been recognized."
    assert detect.institution_rejected(page)
    assert not detect.institution_rejected(page + " text" * 1000)
    assert not detect.institution_rejected("Institutional Login Find your institution")


def test_spie_is_a_known_publisher_read_by_the_generic_extractor():
    from realread.sites import BODY_SELECTORS, site_key
    key = site_key("www.spiedigitallibrary.org")
    assert key and BODY_SELECTORS[key] == []


def test_renewal_is_remembered_until_the_next_re_sign_in_may_run(tmp_path):
    from realread.config import Config
    from realread.policy import AUTO_SIGN_IN_SPACING_S, Guard, Limits
    now = [100_000.0]
    guard = Guard(Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "l")),
                  Limits(), clock=lambda: now[0])
    assert not guard.renewed_recently("pubs.example.org")
    guard.record_renewal("pubs.example.org")
    now[0] += AUTO_SIGN_IN_SPACING_S - 1
    assert guard.renewed_recently("www.example.org")  # the same publisher
    now[0] += 2
    assert not guard.renewed_recently("pubs.example.org")


def test_read_is_repeated_when_the_page_redirected_meanwhile():
    import asyncio

    from playwright.async_api import Error as PlaywrightError

    from realread import fetcher

    class FakePage:
        async def wait_for_load_state(self, *a, **k):
            pass

    calls = []

    async def read():
        calls.append(1)
        if len(calls) == 1:
            raise PlaywrightError("Page.evaluate: Execution context was destroyed, most likely because of a navigation")
        return "text"

    async def other():
        raise PlaywrightError("Target closed")

    fetcher.POLL_S, poll = 0.01, fetcher.POLL_S
    try:
        assert asyncio.run(fetcher._settled_read(FakePage(), fetcher.Control(), read)) == "text" and len(calls) == 2
        with pytest.raises(PlaywrightError):
            asyncio.run(fetcher._settled_read(FakePage(), fetcher.Control(), other))
    finally:
        fetcher.POLL_S = poll


def test_auto_sign_in_is_spaced_not_rationed(tmp_path):
    from realread.policy import AUTO_SIGN_IN_SPACING_S, AUTO_SIGN_INS_PER_DAY
    now = [100_000.0]
    host = "ieeexplore.ieee.org"
    g = Guard(make_cfg(tmp_path), clock=lambda: now[0])
    for _ in range(5):  # more than the old limit of 3 a day
        assert g.auto_sign_in_allowed(host)
        g.record_auto_sign_in(host)
        assert not g.auto_sign_in_allowed(host)
        assert g.auto_sign_in_resets_at(host) == now[0] + AUTO_SIGN_IN_SPACING_S
        now[0] += AUTO_SIGN_IN_SPACING_S
    assert AUTO_SIGN_IN_SPACING_S * AUTO_SIGN_INS_PER_DAY <= 86400  # the ceiling only stops a failing loop


# -- generic institution access -------------------------------------------------------
def test_proxy_templates(tmp_path):
    url = "https://www.sciencedirect.com/science/article/pii/S1?via=x&y=1"
    enc = "https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS1%3Fvia%3Dx%26y%3D1"
    assert proxy.expand("http://proxy.lib.example.ac.uk/login?url=$@", url) == \
        "http://proxy.lib.example.ac.uk/login?url=" + url
    assert proxy.expand("http://zorac.aub.aau.dk/login?qurl=$@", url) == "http://zorac.aub.aau.dk/login?qurl=" + enc
    assert proxy.expand(proxy.openathens_template("kcl.ac.uk"), url) == \
        "https://go.openathens.net/redirector/kcl.ac.uk?url=" + enc
    # the template wins over the older EZproxy fields
    cfg = make_cfg(tmp_path, proxy_template="https://p.uni.edu/login?url=$@", ezproxy_suffix="ezp.uni.edu")
    assert proxy.rewrite(cfg, url) == "https://p.uni.edu/login?url=" + url
    assert proxy.proxy_host(cfg) == "p.uni.edu" and proxy.proxied(cfg)
    assert not proxy.proxied(make_cfg(tmp_path))


def test_proxy_not_configured_page(tmp_path):
    cfg = make_cfg(tmp_path, proxy_template="https://p.uni.edu/login?url=$@")
    needhost = ("To allow https://www.example-publisher.com to be used, the following line must be added "
                "to the ezproxy.cfg file: Host www.example-publisher.com")
    assert proxy.not_configured_page("https://p.uni.edu/login?url=https://x", needhost, cfg)
    # the same words on a publisher page are not the proxy's error page
    assert not proxy.not_configured_page("https://www.example-publisher.com/a", needhost, cfg)
    assert not proxy.not_configured_page("https://p.uni.edu/login", "Please sign in", cfg)
    assert not proxy.not_configured_page("https://p.uni.edu/x", needhost, make_cfg(tmp_path))


MDQ_SAMPLE = [
    {"title": "University of Exampleton", "entityID": "https://idp.example.ac.uk/shibboleth",
     "domain": "example.ac.uk", "registrationAuthority": ["http://ukfederation.org.uk"], "type": "idp",
     "hidden": "false"},
    {"title": "University of Exampleton - Test", "entityID": "https://t.example.ac.uk/idp", "domain": "example.ac.uk",
     "type": "idp", "hidden": "false"},
    {"title": "Exampleton hidden", "entityID": "https://h.example.ac.uk/idp", "type": "idp", "hidden": "true"},
]
PROXY_SAMPLE = [
    {"name": "University of Exampleton", "url": "http://proxy.lib.example.ac.uk/login?url=$@", "country": "UK"},
    {"name": "Exampleton Business School Library", "url": "https://ezp.sbs.example/login?url=$@", "country": "UK"},
    {"name": "Harvard University", "url": "http://ezp-prod1.hul.harvard.edu/login?url=$@", "country": "US"},
]


def test_institution_lookup_merges_sources():
    from realread import institutions

    found = institutions.combine("exampleton", MDQ_SAMPLE, PROXY_SAMPLE)
    assert [i.name for i in found] == ["University of Exampleton", "Exampleton Business School Library"]
    uni = found[0]
    assert uni.entity_id == "https://idp.example.ac.uk/shibboleth"
    assert uni.federation == "http://ukfederation.org.uk"
    assert uni.proxy_template == "http://proxy.lib.example.ac.uk/login?url=$@"
    assert not found[1].entity_id
    assert institutions.combine("univ exampl", [], PROXY_SAMPLE)[0].name == "University of Exampleton"
    assert institutions.combine("nowhere", [], PROXY_SAMPLE) == []


def test_libproxy_cache(tmp_path, monkeypatch):
    from realread import institutions

    calls = []
    monkeypatch.setattr(institutions, "_cache_file", lambda: tmp_path / "db.json")
    monkeypatch.setattr(institutions, "_get_json", lambda url, timeout=20: calls.append(url) or PROXY_SAMPLE + [
        {"name": "No placeholder", "url": "https://x.example/"}])
    assert len(institutions.libproxy_entries()) == 3
    assert len(institutions.libproxy_entries()) == 3 and len(calls) == 1  # second call served from the cache

    def offline(url, timeout=20):
        raise OSError("offline")

    monkeypatch.setattr(institutions, "_get_json", offline)
    assert len(institutions.libproxy_entries(refresh=True)) == 3  # stale copy when offline


def test_browser_proxy_args(tmp_path):
    from realread.browser import chrome_args

    assert not any(a.startswith("--proxy") for a in chrome_args(make_cfg(tmp_path)))
    args = chrome_args(make_cfg(tmp_path, browser_proxy="socks5://127.0.0.1:1080"))
    assert "--proxy-server=socks5://127.0.0.1:1080" in args
    args = chrome_args(make_cfg(tmp_path, browser_proxy="http://p:8080", browser_proxy_pac="https://uni.edu/proxy.pac"))
    assert "--proxy-pac-url=https://uni.edu/proxy.pac" in args and not any(a.startswith("--proxy-server") for a in args)


def test_choose_institution_flow(tmp_path, monkeypatch, capsys):
    from realread import cli, institutions

    monkeypatch.setattr(institutions, "search", lambda q, refresh=False: institutions.combine(q, MDQ_SAMPLE, PROXY_SAMPLE))
    monkeypatch.setattr(institutions, "openathens_available", lambda domain, timeout=15: False)
    cfg = make_cfg(tmp_path, ezproxy_suffix="old.example")
    assert cli._choose_institution(cfg, "exampleton", pick=1, interactive=False)
    assert cfg.institution == "University of Exampleton"
    assert cfg.idp_entity_id == "https://idp.example.ac.uk/shibboleth"
    assert not proxy.proxied(cfg)  # direct is the default
    assert cli._choose_institution(cfg, "exampleton", pick=1, use="proxy", interactive=False)
    assert cfg.proxy_template == "http://proxy.lib.example.ac.uk/login?url=$@"
    with pytest.raises(SystemExit):
        cli._choose_institution(cfg, "exampleton", pick=1, use="openathens", interactive=False)
    assert not cli._choose_institution(cfg, "nowhere", interactive=False)
    assert "libproxy-db" in capsys.readouterr().out


def test_pdf_bot_page_detection():
    from realread.extract import _is_bot_page
    assert _is_bot_page(b'<!DOCTYPE html><html><head><title>Just a moment...</title></head><body></body></html>')
    assert not _is_bot_page(b"<html><head><title>Article</title></head><body>no pdf here</body></html>")


def test_search_skips_front_matter_and_chars_match_stored_text(tmp_path):
    cfg = make_cfg(tmp_path)
    meta = library.Meta(id="10.1/x", status="ok", title="Region Proposal Networks", method="html")
    library.save(cfg, meta, text="Intro.\n\nWe propose Region Proposal Networks here.")
    hits = library.search(cfg, "region proposal")
    assert len(hits) == 1 and "We propose" in hits[0]["snippet"]
    assert meta.chars == len(library.load_text(cfg, "10.1/x"))
    assert library.load_meta(cfg, "10.1/x").chars == meta.chars


def test_wiley_access_denied_from_data_layer():
    url = "https://onlinelibrary.wiley.com/doi/10.1002/sim.1047"
    closed = '{"doi":"10.1002/sim.1047","access":"no","type":"article"},"group":{"access":"no","type":"issue"}'
    open_ = '{"doi":"10.1002/sim.1186","access":"yes","type":"article"},"group":{"access":"no","type":"issue"}'
    assert sites.access_denied(url, closed)
    assert not sites.access_denied(url, open_)  # the issue entry does not count
    assert not sites.access_denied("https://www.nature.com/articles/x", closed)


def test_same_article_across_publisher_redirects():
    from realread.fetcher import same_article

    assert same_article("https://www.sciencedirect.com/science/article/pii/S0925231206000385?via%3Dihub",
                        "https://linkinghub.elsevier.com/retrieve/pii/S0925231206000385")
    assert same_article("https://onlinelibrary.wiley.com/doi/full/10.1002/sim.1186",
                        "https://onlinelibrary.wiley.com/doi/10.1002/sim.1186")
    assert same_article("https://ieeexplore.ieee.org/document/7780459/", "https://ieeexplore.ieee.org/document/7780459")
    assert not same_article("https://onlinelibrary.wiley.com/doi/10.1002/sim.1047",
                            "https://onlinelibrary.wiley.com/doi/10.1002/sim.1186")
    assert not same_article("https://idp.example.ac.uk/", "https://idp.example.ac.uk/")
    # SPIE: a DOI visit that stops at its redirect address, and the article page the sign-in returns to.
    spie = ("https://www.spiedigitallibrary.org/conference-proceedings-of-spie/5093/1/Spectral-oversampling-in-"
            "hyperspectral-imagery/10.1117/12.488936.full")
    assert same_article(spie, "https://www.spiedigitallibrary.org/redirect/proceedings/proceeding?doi=10.1117/12.488936")
    assert same_article(spie, "https://doi.org/10.1117/12.488936")
    assert not same_article(spie, "https://www.spiedigitallibrary.org/redirect/proceedings/proceeding?doi=10.1117/12.4")
    # A sign-in address that carries the article in another parameter is not the article.
    assert not same_article("https://idp.example.ac.uk/login?target=https%3A%2F%2Fx.org%2Fx%3Fdoi%3D10.1117%2F12.488936",
                            spie)


def test_unavailable_pages():
    assert detect.is_unavailable("IEEE Xplore", "IEEE Xplore is undergoing scheduled maintenance. We'll be back soon.")
    assert detect.is_unavailable("", "", 503)
    assert not detect.is_unavailable("Deep learning | Nature", "Access through your institution", 200)
    article = "Predictive maintenance. " + "Machines under maintenance are temporarily unavailable. " * 100
    assert not detect.is_unavailable("A survey of predictive maintenance", article, 200)


# -- sign-in and access reporting -----------------------------------------------------------------------


def test_resolve_url_distinguishes_missing_from_unreachable(monkeypatch):
    import io
    import urllib.error

    from realread import fetcher

    def missing(*a, **k):
        raise urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", missing)
    assert fetcher.resolve_url("10.1000/none") is None

    def unreachable(*a, **k):
        raise OSError("no network")

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", unreachable)
    assert fetcher.resolve_url("10.1000/x") == "https://doi.org/10.1000/x"
    assert fetcher.resolve_url("arxiv:2106.10053") is None
    assert fetcher.resolve_url("https://a.example/p") == "https://a.example/p"


def test_elsevier_redirect_host_shares_the_publisher_quota():
    from realread.policy import host_key

    assert host_key("linkinghub.elsevier.com") == host_key("www.sciencedirect.com")


def test_page_wording_helpers():
    from realread import detect

    assert detect.clean_title("PET Image Reconstruction | IEEE Journals & Maga…") == "PET Image Reconstruction"
    assert detect.clean_title("A | B") == "A | B"
    assert detect.says_open_access("This is an open\n access article under CC BY")
    assert not detect.says_open_access("Our journal offers open access options")
    assert detect.says_open_access("This article is an open access article distributed under the terms and conditions "
                                   "of the Creative Commons Attribution (CC BY) license")  # MDPI
    assert detect.is_doi_not_found("https://doi.org/10.1/x", "Error: DOI Not Found")
    assert not detect.is_doi_not_found("https://a.example/x", "Error: DOI Not Found")
    assert detect.is_home_page("https://iopscience.iop.org/")
    assert not detect.is_home_page("https://iopscience.iop.org/article/1")


def test_job_status_lists_what_is_still_queued_and_names_the_page():
    from realread.jobs import Job, JobManager
    from realread.library import Meta

    manager = JobManager()
    job = manager.jobs["j"] = Job(id="j", ids=["10.1000/a", "10.1000/b"])
    manager.control.where["10.1000/b"] = "iop.org"
    manager.control.plans["iop.org"] = (9_999_999_999.0, "hourly_cap")
    manager.on_event("result", meta=Meta(id="10.1000/a", status="ok"), cached=False)
    queued = manager.summary(job)["queued"]
    assert queued["count"] == 1 and queued["next"] == ["10.1000/b"]
    assert queued["publishers"]["iop.org"]["papers"] == 1 and queued["publishers"]["iop.org"]["why"] == "hourly_cap"
    manager.on_event("blocked", kind="bot", host="iop.org", url="https://iop.org/x", mins=30, item="10.1000/b")
    assert "a bot check (not a sign-in)" in manager.summary(job)["action_required"]
    manager.on_event("cooldown", host="iop.org", until=1_800_000_000)
    assert "until 20" in job.notes[-1]


def test_close_chrome_quits_again_when_chrome_restarts_for_an_update(monkeypatch, tmp_path):
    import asyncio

    from realread import browser
    from realread.config import Config

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    # Up; the first quit brings it down, then Chrome restarts itself; the second quit is final.
    states = iter([True, False, True, True, False])
    quits = []

    async def quit_once(_cfg):
        quits.append(1)

    monkeypatch.setattr(browser, "_quit_once", quit_once)
    monkeypatch.setattr(browser, "chrome_running", lambda _cfg: next(states, False))
    assert asyncio.run(browser.close_chrome(cfg, settle_s=1.2))
    assert len(quits) == 2


def test_fetches_running_ignores_dead_processes(tmp_path):
    import os

    from realread import browser
    from realread.config import Config

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    folder = browser._in_use_dir(cfg)
    folder.mkdir(parents=True)
    (folder / f"{os.getpid()}-a").touch()
    (folder / "99999999-b").touch()
    assert browser.fetches_running(cfg) == [os.getpid()]
    assert not (folder / "99999999-b").exists()


def test_job_tracks_several_publishers_waiting_for_the_user():
    from realread.jobs import Job, JobManager
    from realread.library import Meta

    manager = JobManager()
    job = manager.jobs["j"] = Job(id="j", ids=["10.1000/a", "10.1000/b"])
    manager.on_event("blocked", kind="bot", host="a.example", url="https://a.example/x", mins=30, item="10.1000/a")
    manager.on_event("blocked", kind="login", host="b.example", url="https://idp.example/x", mins=30, item="10.1000/b")
    text = manager.summary(job)["action_required"]
    assert "a.example shows a bot check" in text and "b.example (now at idp.example) shows a sign-in page" in text
    manager.on_event("unblocked", kind="bot", host="a.example")
    assert manager.state(job) == "waiting_for_user"
    manager.on_event("result", meta=Meta(id="10.1000/b", status="needs_login"), cached=False)
    assert manager.state(job) == "running" and "action_required" not in manager.summary(job)


def test_a_check_on_one_publisher_only_concerns_the_jobs_with_papers_there():
    from realread.jobs import Job, JobManager

    manager = JobManager()
    waiting = manager.jobs["w"] = Job(id="w", ids=["10.1000/a", "10.1000/c"])
    other = manager.jobs["o"] = Job(id="o", ids=["10.1000/b"])
    manager.control.where.update({"10.1000/a": "wiley.com", "10.1000/c": "wiley.com", "10.1000/b": "ieee.org"})
    manager.on_event("blocked", kind="bot", host="onlinelibrary.wiley.com", url="https://onlinelibrary.wiley.com/x",
                     mins=30, item="10.1000/a")
    assert manager.state(waiting) == "waiting_for_user"
    assert manager.state(other) == "running" and "action_required" not in manager.summary(other)
    assert manager.summary(other)["shared_with_jobs"] == 1


def test_a_note_about_one_publisher_goes_only_to_the_jobs_with_papers_there():
    from realread.jobs import Job, JobManager

    manager = JobManager()
    acs = manager.jobs["a"] = Job(id="a", ids=["10.1000/a"])
    ieee = manager.jobs["i"] = Job(id="i", ids=["10.1000/b"])
    manager.control.where.update({"10.1000/a": "acs.org", "10.1000/b": "ieee.org"})
    manager.on_event("auto_sign_in_done", host="pubs.acs.org", ok=True)
    assert acs.notes and not ieee.notes
    manager.on_event("quota", scope="all publishers", resets_at=1_800_000_000)
    assert "daily limit" in ieee.notes[-1] and "daily limit" in acs.notes[-1]


def test_a_publisher_ready_now_says_it_waits_for_the_paper_open_now():
    from realread.jobs import IN_LINE, Job, JobManager

    manager = JobManager()
    open_job = manager.jobs["o"] = Job(id="o", ids=["10.1000/a"])
    queued = manager.jobs["q"] = Job(id="q", ids=["10.1000/b"])
    manager.control.where.update({"10.1000/a": "acs.org", "10.1000/b": "mdpi.com"})
    manager.control.plans["mdpi.com"] = (0.0, "")
    manager.control.reading = "10.1000/a"
    out = manager.summary(queued)
    assert out["next_request_in_s"] == 0 and out["waiting_reason"] == IN_LINE
    assert out["queued"]["publishers"]["mdpi.com"]["why"] == IN_LINE
    assert manager.summary(open_job).get("waiting_reason", "") != IN_LINE
    manager.control.reading = ""
    assert manager.summary(queued)["waiting_reason"] == ""


def test_check_address_in_a_normal_page_is_not_a_bot_check():
    from realread import detect

    script = "<script src='https://x.example/a?refurl=https://validate.perfdrive.com/'></script>"
    article = "<html><body>" + script + "<p>" + "Sentence of the article. " * 400 + "</p></body></html>"
    assert not detect.is_bot_check("A paper", article)
    assert detect.is_bot_check("A paper", "<html><body>" + script + "<p>Please verify.</p></body></html>")
    assert detect.is_bot_check("Just a moment...", article)


def test_open_sources_and_openalex_only_take_the_published_version(monkeypatch):
    import json

    from realread import direct
    assert direct.is_open_source("https://arxiv.org/abs/2106.10053")
    assert direct.is_open_source("https://hal.science/x/file/paper.pdf")
    assert not direct.is_open_source("https://www.sciencedirect.com/science/article/pii/X.pdf")
    assert not direct.is_open_source("https://www.tandfonline.com/doi/full/10.1/x")

    def answer(locations):
        body = json.dumps({"best_oa_location": locations[0] if locations else None, "oa_locations": locations}).encode()
        monkeypatch.setattr(direct, "_get", lambda url: (200, body, url, 0.0))

    answer([{"pdf_url": "https://repo.example/a.pdf", "version": "acceptedVersion"}])
    assert direct.published_copy("10.1/x") is None
    answer([{"pdf_url": "https://repo.example/a.pdf", "version": "acceptedVersion"},
            {"pdf_url": "https://pub.example/a.pdf", "version": "publishedVersion"}])
    assert direct.published_copy("10.1/x") == "https://pub.example/a.pdf"
    answer([])
    assert direct.published_copy("10.1/x") is None


def test_university_session_date_comes_from_the_one_cookie(tmp_path):
    import sqlite3
    from datetime import UTC, datetime

    cfg = Config(profile_dir=str(tmp_path), library_dir=str(tmp_path / "l"))
    assert sso.university_session_until(cfg) is None
    (tmp_path / "Default").mkdir()
    con = sqlite3.connect(tmp_path / "Default" / "Cookies")
    con.execute("create table cookies (host_key text, name text, is_persistent int, expires_utc int)")
    micros = int((datetime(2027, 1, 29, tzinfo=UTC) - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds() * 1e6)
    con.execute("insert into cookies values ('.login.microsoftonline.com', 'other', 1, ?)", (micros * 2,))
    con.commit()
    assert sso.university_session_until(cfg) is None
    con.execute("insert into cookies values ('.login.microsoftonline.com', 'ESTSAUTHPERSISTENT', 1, ?)", (micros,))
    con.commit()
    con.close()
    assert sso.university_session_until(cfg).date().isoformat() == "2027-01-29"


def test_nothing_about_an_institution_is_built_in():
    """A user's institution lives only in their own config file, written by `realread institution`."""
    from realread.config import Config
    cfg = Config(profile_dir="p", library_dir="l")
    assert cfg.institution == "" and cfg.idp_entity_id == "" and cfg.idp_federation == ""



def test_short_request_is_not_stuck_behind_a_long_one(tmp_path, monkeypatch):
    import asyncio
    from collections import deque

    from realread import fetcher
    from realread.policy import Limits

    opened = []

    async def fake_fetch(cfg, ctx, guard, item_id, source, emit, control):
        fetcher._count_request(guard, control, item_id, "www.example-pub.org")
        opened.append(item_id.rsplit("/", 1)[-1])
        if item_id.endswith("a1"):  # the second agent's request arrives while the first paper is open
            control.incoming.append((["https://www.example-pub.org/b1", "https://www.example-pub.org/b2"], False))
        return fetcher.Meta(id=item_id, status="ok", source_url=source)

    monkeypatch.setattr(fetcher, "fetch_item", fake_fetch)
    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    guard = fetcher.Guard(cfg, Limits(min_interval_s=0.2, per_host_hour=100, per_host_day=100, total_day=100,
                                      per_issue_day=10))
    control = fetcher.Control(open_ended=True, incoming=deque())
    ids = [f"https://www.example-pub.org/a{i}" for i in range(1, 7)]
    asyncio.run(asyncio.wait_for(fetcher.run_batch(cfg, None, ids, guard=guard, control=control), 60))
    assert opened.index("b2") < opened.index("a6"), opened
    assert sorted(opened) == sorted([f"a{i}" for i in range(1, 7)] + ["b1", "b2"])


def test_a_failed_doi_lookup_costs_only_that_paper(tmp_path, monkeypatch):
    import asyncio
    import http.client

    from realread import fetcher

    def broken(*a, **k):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", broken)
    assert fetcher.resolve_url("10.1000/example") == "https://doi.org/10.1000/example"

    def unexpected(item_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(fetcher, "resolve_url", unexpected)
    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    results = asyncio.run(fetcher.run_batch(cfg, None, ["10.1000/example"], guard=fetcher.Guard(cfg)))
    assert [m.status for m in results] == ["deferred"]


def test_quota_deferred_papers_are_reported_to_the_job(tmp_path, monkeypatch):
    import asyncio

    from realread import fetcher
    from realread.policy import Limits

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    guard = fetcher.Guard(cfg, Limits(min_interval_s=0.01, per_host_hour=1, per_host_day=1, total_day=100,
                                      per_issue_day=1))
    guard.record_request("www.example-pub.org")
    seen = []
    asyncio.run(fetcher.run_batch(cfg, None, ["https://www.example-pub.org/a"], guard=guard,
                                  emit=lambda e, **d: seen.append(d["meta"].status) if e == "result" else None))
    assert seen == ["deferred"]


def test_arxiv_follows_its_own_published_rules(tmp_path):
    clock = [1_000_000.0]
    g = Guard(make_cfg(tmp_path), clock=lambda: clock[0])
    rule = g.host_limits("arxiv.org")
    assert (rule.min_interval_s, rule.per_host_hour, rule.per_host_day, rule.burst_pause) == (15.0, 0, 0, False)
    for _ in range(300):  # more than the default hourly and daily caps, with no burst pause
        plan = g.plan("arxiv.org")
        clock[0] = max(clock[0], plan.ready_at)
        assert g.claim("arxiv.org").claimed
    assert clock[0] - 1_000_000.0 < 300 * 15 * 1.5 + 1
    assert g.host_limits("www.sciencedirect.com").per_host_day == HARD_LIMITS.per_host_day


def test_a_stricter_config_still_applies_to_a_site_with_its_own_rules(tmp_path):
    g = Guard(make_cfg(tmp_path, min_interval_s=30, max_per_host_day=50))
    rule = g.host_limits("export.arxiv.org")
    assert (rule.min_interval_s, rule.per_host_day, rule.per_host_hour) == (30, 50, 0)


def _claim_for_a_while(library_dir: str, out: str) -> None:
    import json
    import time as _time

    cfg = Config(profile_dir=library_dir + "-p", library_dir=library_dir, chrome_path="x")
    g = Guard(cfg, Limits(min_interval_s=0.2, per_host_hour=10_000, per_host_day=10_000, total_day=0,
                          per_issue_day=10))
    got = []
    end = _time.time() + 3
    while _time.time() < end:
        if g.claim("www.example-pub.org").claimed:
            got.append(_time.time())
        _time.sleep(0.005)
    with open(out, "w") as f:
        json.dump(got, f)


def test_processes_never_open_the_same_publisher_at_once(tmp_path):
    import json
    import multiprocessing

    lib = str(tmp_path / "lib")
    Guard(Config(profile_dir=str(tmp_path / "p"), library_dir=lib, chrome_path="x"))  # creates the library
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_claim_for_a_while, args=(lib, str(tmp_path / f"{i}.json"))) for i in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    claims = sum(len(json.loads((tmp_path / f"{i}.json").read_text())) for i in range(6))
    times = sorted(json.loads((tmp_path / "lib" / ".realread-state.json").read_text())["hosts"]["example-pub.org"]["times"])
    assert len(times) == claims >= 5
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert min(gaps) >= 0.2, gaps


def test_body_sections_tell_an_article_from_an_abstract():
    from realread.extract import body_sections

    para = "A sentence about the work, long enough to fill a section of a paper. " * 30
    article = "\n\n".join(f"## {h}\n\n{para}" for h in
                          ("1. Introduction", "2. Methods", "3. Experiments and results", "4. Discussions"))
    assert body_sections(article) == ["introduction", "methods", "results", "discussion"]
    structured_abstract = "\n".join(f"**{h}:** {para[:300]}" for h in ("Background", "Methods", "Results", "Conclusions"))
    assert body_sections(structured_abstract + "\n## References\n" + "Ref. " * 2000) == []
    assert body_sections("## Abstract\n" + para + "\n## Keywords\nx\n## References\n" + para) == []


def test_read_fulltext_names_the_stored_file_and_its_hash(tmp_path, monkeypatch):
    import hashlib

    from realread import server
    from realread.library import Meta

    cfg = make_cfg(tmp_path)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    library.save(cfg, Meta(id="10.1000/x", status="ok", method="html", extra={"full_text_evidence": "e"}),
                 text="Body text.")
    out = server.read_fulltext("10.1000/X")
    path = cfg.library / library.key_for("10.1000/x") / "fulltext.md"
    assert out["text_path"] == str(path) and out["pdf_path"] is None
    assert out["text_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert out["full_text_evidence"] == "e" and path.read_text()[: out["total_chars"]] == out["text"]


def test_read_fulltext_gives_an_outline_and_reads_one_section(tmp_path, monkeypatch):
    from realread import server
    from realread.library import Meta

    cfg = make_cfg(tmp_path)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    text = ("# A Made-up Paper\n\n## Introduction\nWhy.\n\n## Methods\nHow.\n\n### Setup\nRig.\n\n"
            "## Results\nWhat.\n")
    library.save(cfg, Meta(id="10.1000/s", status="ok", method="html"), text=text)
    first = server.read_fulltext("10.1000/s")
    stored = library.load_text(cfg, "10.1000/s")
    assert [h["heading"] for h in first["outline"]] == ["A Made-up Paper", "Introduction", "Methods", "Setup",
                                                        "Results"]
    assert all(stored[h["offset"]:].lstrip("#").strip().startswith(h["heading"]) for h in first["outline"])
    part = server.read_fulltext("10.1000/s", section="method")
    assert part["text"] == "## Methods\nHow.\n\n### Setup\nRig.\n\n" and part["next_offset"] is None
    assert "outline" not in part and part["section_end"] == stored.index("## Results")
    small = server.read_fulltext("10.1000/s", section="METHODS", max_chars=1000)
    assert small["text"].startswith("## Methods")
    missing = server.read_fulltext("10.1000/s", section="appendix")
    assert "error" in missing and "text" not in missing and len(missing["outline"]) == 5


def test_outline_guessed_from_pdf_text_stops_at_the_references():
    text = ("<!-- page 1 -->\nA Made-up Paper\nAbstract\nWe did x.\n1. Introduction\nWhy we did x.\n"
            "2 Method\n2.1. Setup\nThe rig.\nIII. RESULTS\nB. Ablation\nIt works.\nReferences\n"
            "1. A. Author, Some title. 2020.\n")
    heads = library.outline(text)
    assert [(h["heading"], h["level"]) for h in heads] == [
        ("Abstract", 1), ("1. Introduction", 1), ("2 Method", 1), ("2.1. Setup", 2), ("III. RESULTS", 1),
        ("B. Ablation", 2), ("References", 1)]
    start, end = library.section_span(text, heads, "method")
    assert text[start:end] == "2 Method\n2.1. Setup\nThe rig.\n"


def test_outline_guessed_from_pdf_text_skips_what_only_looks_like_a_heading():
    text = ("<!-- page 1 -->\nA MADE-UP JOURNAL\nA Made-up Paper\n"
            "A. Author is with the Department of Made-up Studies, Nowhere University.\n"
            "B. Writer, C. Person, and D. Other are with the Made-up Institute.\n"
            "1\nINTRODUCTION\nWe study a made-up problem with a long enough line of prose here.\n"
            "2 is a data fidelity term that keeps the solution close to the measurements.\n"
            "A MADE-UP JOURNAL\n2\nTHE PROPOSED MODEL\nThe model is described in this long prose line.\n"
            "2.1\nNetwork Design\nThe network is described in this long prose line as well.\n"
            "1. Some details may remain in the residual, which can be re-\nused later on.\n"
            "3. Training. We train the network with a long line of prose that follows.\n"
            "A MADE-UP JOURNAL\n5\nTABLE 2\nMethod\nPSNR\nSSIM\nBaseline\n30.1\n"
            "16 low-rank factors were enough for every case we tried in this study.\n"
            "3\nEXPERIMENTS\nWe ran the experiments described in this long prose line.\n"
            "1. https://example.org/data\nREFERENCES\n1. A. Author, Some title. 2020.\n")
    heads = library.outline(text)
    assert [(h["heading"], h["level"]) for h in heads] == [
        ("1 INTRODUCTION", 1), ("2 THE PROPOSED MODEL", 1), ("2.1 Network Design", 2), ("3. Training", 1),
        ("3 EXPERIMENTS", 1), ("REFERENCES", 1)]
    assert text[heads[1]["offset"]:].startswith("2\nTHE PROPOSED MODEL")
    start, end = library.section_span(text, heads, "proposed")
    assert "1. Some details" in text[start:end] and text[end:].startswith("3. Training")


def test_a_section_of_a_pdf_text_says_its_end_is_a_guess(tmp_path, monkeypatch):
    from realread import server
    from realread.library import Meta

    cfg = make_cfg(tmp_path)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    text = ("<!-- page 1 -->\nAbstract\nWe did x in a made-up way.\nIntroduction\nWhy we did x.\n"
            "Methods\nHow we did x.\nResults\nWhat we found.\n")
    library.save(cfg, Meta(id="10.1000/p", status="ok", method="pdf"), text=text)
    part = server.read_fulltext("10.1000/p", section="method")
    assert part["text"].startswith("Methods") and part["next_offset"] is None
    assert f"offset={part['section_end']}" in part["section_note"]
    library.save(cfg, Meta(id="10.1000/h", status="ok", method="html"),
                 text="## Introduction\nWhy.\n\n## Methods\nHow.\n\n## Results\nWhat.\n")
    assert "section_note" not in server.read_fulltext("10.1000/h", section="method")


def test_a_subscription_paper_costs_its_publisher_one_request(tmp_path, monkeypatch):
    import asyncio
    import json

    from realread import direct, fetcher

    monkeypatch.setattr(direct, "published_copy", lambda doi: None)  # OpenAlex knows no free copy

    async def browser(cfg, ctx, guard, item_id, source, emit, control):
        fetcher._count_request(guard, control, item_id, "www.sciencedirect.com")
        return fetcher.Meta(id=item_id, status="ok", source_url=source)

    monkeypatch.setattr(fetcher, "fetch_one", browser)
    async def no_browser():
        return None

    cfg = make_cfg(tmp_path, direct_open_access=True)
    results = asyncio.run(fetcher.run_batch(cfg, no_browser, ["https://www.sciencedirect.com/science/article/pii/X1"],
                                            guard=fetcher.Guard(cfg)))
    assert [m.status for m in results] == ["ok"], results
    state = json.loads((cfg.library / ".realread-state.json").read_text())
    assert len(state["hosts"]["sciencedirect.com"]["times"]) == 1


def test_focus_goes_back_only_when_chrome_took_it(monkeypatch, tmp_path):
    from realread import browser
    from realread.config import Config

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "l"),
                 chrome_path="/Apps/Google Chrome.app/Contents/MacOS/Google Chrome")
    restored = []
    monkeypatch.setattr(browser.subprocess, "run", lambda args, **kw: restored.append(args[-1]))
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)

    monkeypatch.setattr(browser, "frontmost_app", lambda: (2, "Google Chrome"))
    browser._give_focus_back(cfg, (1, "Notes"), settle_s=1)
    assert len(restored) == 1 and "unix id is 1" in restored[0]

    restored.clear()
    monkeypatch.setattr(browser, "frontmost_app", lambda: (3, "Mail"))  # the user moved on themselves
    browser._give_focus_back(cfg, (1, "Notes"), settle_s=0.01)
    assert restored == []


def _started_chrome(monkeypatch, tmp_path, pages, front=(1, "Terminal"), first=("t0",)):
    import json

    from realread import browser
    from realread.config import Config

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="/x/Google Chrome")
    monkeypatch.setattr(browser, "_browser_id", lambda _cfg: "ws://browser/1")
    monkeypatch.setattr(browser, "_pages", lambda _cfg: pages)
    monkeypatch.setattr(browser, "frontmost_app", lambda: front)
    cfg.library.mkdir(parents=True)
    browser._started_file(cfg).write_text(json.dumps({"browser": "ws://browser/1", "pid": 42, "pages": list(first)}))
    return browser, cfg


def test_chrome_realread_started_closes_when_only_its_first_tabs_are_left(monkeypatch, tmp_path):
    import asyncio

    browser, cfg = _started_chrome(monkeypatch, tmp_path, [{"id": "t0", "url": "https://restored.example/"},
                                                           {"id": "t9", "url": "about:blank"}])
    closed = []

    async def close_chrome(_cfg):
        closed.append(1)
        return True

    monkeypatch.setattr(browser, "close_chrome", close_chrome)
    assert asyncio.run(browser.close_if_done(cfg))
    assert closed and not browser._started_file(cfg).exists()


def test_chrome_stays_open_for_a_tab_left_for_the_user(monkeypatch, tmp_path):
    browser, cfg = _started_chrome(monkeypatch, tmp_path, [{"id": "t0", "url": "about:blank"},
                                                           {"id": "t5", "url": "https://pub.example/check"}])
    assert browser._why_keep_open(cfg) == "a tab is open for the user"


def test_chrome_stays_open_while_the_user_is_in_it(monkeypatch, tmp_path):
    browser, cfg = _started_chrome(monkeypatch, tmp_path, [{"id": "t0", "url": "about:blank"}],
                                   front=(7, "Google Chrome"))
    assert browser._why_keep_open(cfg) == ""  # the user's everyday Chrome, not RealRead's
    monkeypatch.setattr(browser, "frontmost_app", lambda: (42, "Google Chrome"))
    assert browser._why_keep_open(cfg) == "the user is in Chrome"


def test_chrome_stays_open_while_another_fetch_uses_it(monkeypatch, tmp_path):
    import os

    browser, cfg = _started_chrome(monkeypatch, tmp_path, [{"id": "t0", "url": "about:blank"}])
    folder = browser._in_use_dir(cfg)
    folder.mkdir(parents=True)
    (folder / f"{os.getpid()}-a").touch()
    assert browser._why_keep_open(cfg) == "a fetch is using it"


def test_chrome_not_started_by_realread_is_never_closed(monkeypatch, tmp_path):
    browser, cfg = _started_chrome(monkeypatch, tmp_path, [{"id": "t0", "url": "about:blank"}])
    monkeypatch.setattr(browser, "_browser_id", lambda _cfg: "ws://browser/2")  # a later start, e.g. by the user
    assert browser._why_keep_open(cfg) == "not started by RealRead"
    browser._started_file(cfg).unlink()
    assert browser._why_keep_open(cfg) == "not started by RealRead"


def test_mcp_worker_closes_chrome_after_idle_and_reopens_for_new_papers(monkeypatch, tmp_path):
    import asyncio
    from contextlib import asynccontextmanager

    from realread import jobs as jobs_module
    from realread.config import Config
    from realread.library import Meta

    cfg = Config(profile_dir=str(tmp_path / "p"), library_dir=str(tmp_path / "lib"), chrome_path="x")
    batches, closes = [], []

    @asynccontextmanager
    async def ctx(_cfg):
        yield None

    async def batch(_cfg, _ctx, _ids, emit, control):
        while control.incoming:
            ids, _refresh = control.incoming.popleft()
            batches.append(ids)
            for i in ids:
                emit("result", meta=Meta(id=i, status="ok"))

    async def close_if_done(_cfg):
        closes.append(1)
        return True

    monkeypatch.setattr(jobs_module, "lazy_context", ctx)
    monkeypatch.setattr(jobs_module, "run_batch", batch)
    monkeypatch.setattr(jobs_module, "started_by_realread", lambda _cfg: not closes)
    monkeypatch.setattr(jobs_module, "close_if_done", close_if_done)
    monkeypatch.setattr(jobs_module, "IDLE_CLOSE_S", 0.3)

    async def scenario():
        manager = jobs_module.JobManager()
        first = manager.start(cfg, ["10.1/a"])
        await asyncio.sleep(0.1)
        assert first.state == "finished" and not closes  # idle: Chrome still open for more papers
        second = manager.start(cfg, ["10.1/b"])  # arrives during the idle wait: taken at once
        await asyncio.sleep(0.1)
        assert second.state == "finished" and not closes
        await asyncio.wait_for(manager.worker, 2)
        assert closes == [1]
        assert batches == [["10.1/a"], ["10.1/b"]]

    asyncio.run(scenario())


def test_optica_no_access_notice_counts_as_a_sign_in_prompt():
    from realread import detect

    body = "Applied Optics\nNot Accessible\nYour library or personal\naccount may give you access\nLOGIN"
    assert detect.needs_institution_login(body)
    assert not detect.needs_institution_login("Applied Optics\nFull Text\nIntroduction ...")


def test_optica_full_text_page_and_same_article():
    from realread.fetcher import same_article
    from realread.sites import full_text_page, site_key

    assert site_key("opg.optica.org") == "opg.optica.org"
    full = "https://opg.optica.org/ao/fulltext.cfm?uri=ao-45-10-2360"
    assert full_text_page("https://opg.optica.org/ao/abstract.cfm?uri=ao-45-10-2360") == full
    assert full_text_page("https://opg.optica.org/abstract.cfm?URI=ao-45-10-2360") == full
    assert full_text_page(full) is None
    assert full_text_page("https://www.sciencedirect.com/abstract.cfm?uri=ao-1-2-3") is None
    assert same_article("https://opg.optica.org/abstract.cfm?URI=ao-45-10-2360", full)
    assert not same_article("https://opg.optica.org/ao/abstract.cfm?uri=ao-41-12-2191", full)
    assert same_article("https://x.org/doi/10.1/a", "https://x.org/doi/full/10.1/a")  # unchanged elsewhere
