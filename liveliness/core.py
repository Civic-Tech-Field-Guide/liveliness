"""
Is a civic tech project still alive?

Given what a project publishes, its website, code repository, feeds and social
accounts, this works out how recently anything moved and turns that into a
score from 0 to 100 with a line-by-line account of how it got there.

The score is only ever as good as what a project puts in public, so the whole
of the reasoning is returned alongside it. A number without its reasons cannot
be checked or improved on, and the projects being scored deserve both.

    from liveliness import Project, score_project

    result = score_project(Project(
        name="liveliness",
        website="https://github.com/Civic-Tech-Field-Guide/liveliness",
        repo="https://github.com/Civic-Tech-Field-Guide/liveliness",
    ))
    print(result["score"], result["activity_status"])
    print(result["breakdown"])

Two optional environment variables raise the ceiling on what can be checked:
GITHUB_TOKEN (60 API calls an hour becomes 5,000) and YOUTUBE_API_KEY (without
it, a YouTube channel is checked for reachability but not for its last upload).
"""

import json
from html import unescape as html_unescape
import os
import re
import socket
import threading
import time
import zlib
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from html.parser import HTMLParser as _HTMLParser
from urllib.parse import urljoin, parse_qs, parse_qsl, urlencode, urlparse, urlsplit, unquote

import requests
import tldextract

try:
    import feedparser
except ImportError:
    raise ImportError(
        "feedparser is required. Without it every feed check returns nothing, "
        "so a project that posts weekly scores as though it has no blog at all, "
        "and that is a fact about the install being reported as a fact about "
        "the project. Install it with: pip install feedparser"
    )

GITHUB_TOKEN    = os.environ.get("GITHUB_TOKEN", "")
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
CURRENT_YEAR    = str(datetime.now().year)


# Progress reporting. A library that prints is a library that has decided what
# your terminal is for, so this does nothing until a caller asks for it.
_logger = None


def set_logger(fn):
    """Call fn(str) for each step as a project is scored. None turns it off."""
    global _logger
    _logger = fn


def _log(*args, **kwargs):
    if _logger is not None:
        _logger(" ".join(str(a) for a in args))


# ── HTTP session ──────────────────────────────────────────────────────────────

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "civictech.guide timeliness-checker/1.0 (+https://civictech.guide)"})

# Project URLs come from public submissions — cap how much of any body we
# download so one hostile/broken site can't hang or OOM the run.
MAX_FETCH_BYTES  = 1_000_000
FETCH_DEADLINE_S = 20


class _LimitedResponse:
    """Snapshot of a response with the body capped at MAX_FETCH_BYTES."""

    def __init__(self, r, body):
        self.status_code = r.status_code
        self.headers     = r.headers
        self.url         = r.url
        self.content     = body
        self._encoding   = r.encoding or "utf-8"

    @property
    def text(self):
        return self.content.decode(self._encoding, errors="replace")


_PAGE_CACHE = {}
# Where each cached page's request ended up, after redirects, for a page that
# answered 200. The last resorts read it to know where a homepage moved.
_PAGE_FINAL = {}
# The text of each rendered page's <footer> (or role=contentinfo) elements, for
# a page whose footer only exists once its JavaScript runs.
_RENDERED_FOOTER = {}


def get_page_cached(url):
    """
    (html, headers) for a URL, fetched at most once per record.

    The homepage is now read twice — once for social links, once for the dates
    the page states about itself — and neither is worth a second download.
    Cleared per record by compute_liveliness so a 200-record batch does not hold
    200 pages of up to MAX_FETCH_BYTES each.
    """
    if url in _PAGE_CACHE:
        return _PAGE_CACHE[url]
    try:
        r = get_limited(url)
        if r.url and r.status_code == 200:
            _PAGE_FINAL[url] = r.url
        val = (r.text, dict(r.headers)) if r.status_code == 200 else (None, None)
    except Exception:
        val = (None, None)
    _PAGE_CACHE[url] = val
    return val


# Hosts that give each customer a subdomain but that the Public Suffix List
# does not list (checked against tldextract's snapshot, 2026-11). Each tenant
# is its own site, so alice.substack.com and bob.substack.com are two owners.
_SHARED_HOSTING = ("wordpress.com", "squarespace.com", "substack.com", "medium.com")


# The Public Suffix List as tldextract bundles it, read from the package and
# never fetched, with its private section, which already treats hosts such as
# github.io, netlify.app and blogspot.com as public suffixes.
_PSL = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True,
                             extra_suffixes=list(_SHARED_HOSTING))


def _registrable(host):
    """The part of a host its owner registered: x.org, x.co.uk, x.gov.br, x.github.io."""
    host = (host or "").lower().rstrip(".")
    parts = _PSL(host)
    if parts.domain and parts.suffix:
        return parts.domain + "." + parts.suffix
    return host


def _page_titles(html):
    """The <title>, og:title and og:site_name of a page."""
    head = (html or "")[:200_000]
    found = [html_unescape(t).strip() for t in re.findall(r"<title[^>]*>([\s\S]*?)</title>", head, re.I)]
    found += [v for v in (meta_content(head, "og:title"), meta_content(head, "og:site_name")) if v]
    return found


# Where a lapsed domain goes: a registrar's parking page or a marketplace
# listing it for sale.
_PARKING_HOSTS = ("sedo.com", "sedoparking.com", "dan.com", "afternic.com", "hugedomains.com",
                  "godaddy.com", "parkingcrew.net", "bodis.com", "above.com", "undeveloped.com",
                  "domainmarket.com", "buydomains.com", "porkbun.com", "namecheap.com",
                  "parklogic.com", "uniregistry.com", "atom.com", "squadhelp.com")
# Only wording about selling or parking the domain itself. "For sale" or "make
# an offer" alone is what a shop says, and "this domain" alone is what a
# license line says ("all content on this domain is CC-BY").
_PARKED_TEXT = re.compile(
    r"this domain (?:name )?(?:is|may be) for sale|domain (?:name )?(?:is |may be )?for sale|"
    r"buy this domain|inquire about this domain|domain (?:is )?parked|parked free|"
    r"domain has expired|renew (?:this|your) domain", re.I)


PARKED_MAX_WORDS = 150   # visible words; a parking page has fewer


def _looks_parked(listed, new, html=None, text=None):
    """
    True when a move lands on a parking or for-sale page: a known parking
    host, or a short page with the wording. `html` is the page the move
    landed on; without it, the cached homepage the listed address served.
    """
    host = _site_host(new)
    if any(host == h or host.endswith("." + h) for h in _PARKING_HOSTS):
        return True
    if html is None:
        html = (_PAGE_CACHE.get(listed) or (None, None))[0] or ""
    # A parking page is a few lines. A real homepage that says "tickets for
    # sale" somewhere is not one, so the wording counts only on a short page.
    visible = text if text is not None else readable_page(html[:200_000], text_cap=200_000)["text"]
    if len(visible.split()) >= PARKED_MAX_WORDS:
        return False
    # The title and og: names are in the head, outside the visible text.
    titles = " ".join(_page_titles(html))
    return bool(_PARKED_TEXT.search(titles + " " + visible))


def trusted_move(listed, new, check_parked=True, start=None):
    """
    True when `new` is the listed site under another address rather than
    somebody else's site.

    The same host, with or without www and on either scheme, is the same
    site. A move from the front page of the apex or www host into one of its
    own subdomains is the organization redirecting into its own site. Nothing
    else is trusted: not a move up to a parent host (civiclab.uni.edu to
    www.uni.edu), which is the parent's site; not a move to a sibling or
    deeper subdomain; and not a move to another registered domain, however the
    page there is titled, since a funder's or a parent's page can carry the
    project's name. A move that lands on a parking or for-sale page is never
    trusted (check_parked), on the same site or off it.

    `start` is where the move began, when that is not the listed address
    itself, as for a sitemap address that redirected; a sitemap redirect
    passes check_parked=False and checks the sitemap it landed on itself.
    """
    sh, nh = _site_host(start or listed), _site_host(new)
    # The parked check reads the page the move landed on: the cached homepage
    # fetch followed the redirect, so its text is the landed page's.
    if check_parked and _looks_parked(listed, new):
        return False
    if sh == nh:
        return True
    # Down from the apex only when the apex is a registered domain someone
    # owns: medium.com or github.io is a host for many owners, and a move to
    # one of its subdomains is a move to someone else's site.
    return (sh == _registrable(sh) and bool(_PSL(sh).domain)
            and nh.endswith("." + sh) and _path_prefix(listed) == "")


# A path segment that is an error page in its own right, whole: /404,
# /not-found.html, /error. Not /error-reporting or /404-campaign.
_ERROR_SEGMENT = re.compile(r"^(?:error|404|410|not-found|page-not-found|notfound)(?:\.(?:html?|php))?$", re.I)


def _removed_page(url, final):
    """
    True when a deep listed page now sends visitors somewhere that says it is
    gone: up its own path (/projects/foo to /projects/ or /), to a front page,
    or to an error page. A move to a different path is a real move.
    """
    if _path_prefix(url) == "":
        return False
    listed = (urlparse(url).path or "").rstrip("/").lower()
    landed = (urlparse(final).path or "").rstrip("/").lower()
    if _path_prefix(final) == "" or listed.startswith(landed + "/"):
        return True
    return any(_ERROR_SEGMENT.match(seg) for seg in landed.split("/") if seg)


# ── A retired product's address pointed at its shutdown notice ────────────────
#
# An organization that retires a product often keeps the old address alive by
# pointing it at a notice ("X has moved", "X has been sunset"). The notice loads
# fine and carries a fresh publish date. It often sits on a busy site, whose
# news page, feed and social accounts are the organization's, not the
# product's. Read as the product's page, all of that scores a retired product
# as lively. The scorer recognizes the notice by its address, counts nothing
# dated on it, and queues it for a reading, where a person approves any
# Inactive. No keyword list on its own is trusted to rule.

# The ending word has to open or close the segment (widget-sunset,
# farewell_widget), never sit inside it, where it is a subject
# (government-shutdown-tracker) or a caption (2024-sunset-photos).
_SUNSET_WORDS = (r"(?:sunsets?|sunsetted|sunsetting|shut[-_]?down|discontinued|"
                 r"discontinuation|end[-_]of[-_]life)")
_EXT = r"(?:\.[a-z0-9]{1,5})?"
# A notice slug may carry a date before the product or a year or notice word
# after the ending word: 2024-widget-sunset, widget-sunset-2024.
_BEFORE = r"(?:\d{4}(?:[-_]\d{2}){0,2}[-_])?"
_AFTER = r"(?:[-_](?:\d{4}(?:[-_]\d{2}){0,2}|notice|announcement))*"
_SUNSET_AT_END = re.compile(r"^" + _BEFORE + r"(?P<rest>.+?)[-_]" + _SUNSET_WORDS + _AFTER + _EXT + r"$", re.I)
# At the start of a segment the bare words are usually a subject: a place
# (sunset-district), a tracker (shutdown-tracker), a party (farewell-party).
# Only the forms that can only mean an ending count there, farewell-to-widget
# among them; end-of-life-care and discontinued-medications are subjects.
_SUNSET_START_WORDS = r"(?:sunsetted|sunsetting|farewell[-_]to)"
_SUNSET_AT_START = re.compile(r"^" + _BEFORE + _SUNSET_START_WORDS + r"[-_](?P<rest>.+?)" + _AFTER + _EXT + r"$", re.I)
# Words that make a shutdown a planned outage rather than an ending, anywhere
# in the landed path.
_DOWNTIME = re.compile(r"(?:^|[-_/])(?:maintenance|planned|scheduled|outage|downtime|"
                       r"weekend|tonight|temporary|lapse|appropriations|furlough)(?=[-_/.]|$)", re.I)
# A government shutdown names itself beside the word, in the same segment
# (government-shutdown, federal-shutdown); /government/news/ is a section.
_GOV_SHUTDOWN = re.compile(r"(?:government|federal)[-_]shut[-_]?down", re.I)
# Things that come out every year, so a dated one is that year's edition.
_RECURRING = {"report", "annualreport", "survey", "agenda", "conference", "summit",
              "review", "plan", "budget", "strategy", "index", "census", "festival",
              "summary"}
# Function words dropped before the product is compared: farewell-to-the-widget.
_FILLER = {"to", "the", "our", "of", "for", "and", "a", "an"}
_INDEX_FILE = re.compile(r"^(?:index|default|home)(?:\.[a-z0-9]{1,5})?$", re.I)
# A year, optionally a month and day (2024-05-, 2024-05-01-), or a school or
# fiscal year (2024-25-).
_DATE_PREFIX = re.compile(r"^(\d{4})(?:[-_](?:0[1-9]|1[0-2])(?:[-_](?:0[1-9]|[12]\d|3[01]))?"
                          r"|[-_](\d{2}))?[-_]")


def _is_year(text):
    """A four-digit number a listing could date from: 1990 to next year."""
    return text.isdigit() and 1990 <= int(text) <= datetime.now().year + 1


def _is_recurring(seg):
    """True when a slug's last word, singular or plural, names something that
    comes out every year (2024-report, 2024-impact-reports)."""
    words = [w for w in re.split(r"[^a-z0-9]+", _WEB_EXT.sub("", _strip_date(seg).lower())) if w]
    last = words[-1] if words else ""
    return (last in _RECURRING or (last.endswith("s") and last[:-1] in _RECURRING)
            or (last.endswith("es") and last[:-2] in _RECURRING)
            or (last.endswith("ies") and last[:-3] + "y" in _RECURRING))


def _strip_date(seg):
    """A leading date taken off a slug (2024-widget), but not a number in a name (2090-agenda)."""
    m = _DATE_PREFIX.match(seg)
    if not m or not _is_year(m.group(1)):
        return seg
    # A two-digit tail is a school year only when it is the next year
    # (2024-25); 2024-30-under-30 keeps its 30.
    if m.group(2) and int(m.group(2)) != (int(m.group(1)) + 1) % 100:
        return seg[len(m.group(1)) + 1:]
    return seg[m.end():]
# Subjects that put "shutdown" at the end of a live page's address.
_SHUTDOWN_SUBJECTS = {"internet", "mobile", "socialmedia", "network", "government",
                      "tracker", "map", "data"}
_SHUTDOWN_WORD = re.compile(r"[-_]shut[-_]?down" + _AFTER + _EXT + r"$", re.I)
# Section pages that hold many things, so a listing there is not the site's
# own front page: /news/, /tools/, /projects/.
_SECTIONS = {"news", "blog", "tools", "tool", "projects", "project", "programs",
             "program", "programmes", "services", "service", "pages", "page", "data",
             "internet", "team", "people", "staff", "work", "ourwork", "apps",
             "resources", "events",
             "initiatives", "products", "solutions"}
# Slugs too generic to name a product: a page about, or an id.
_GENERIC_PRODUCTS = {"about", "home", "news", "blog", "data", "internet", "page", "pages",
                     "project", "projects", "tool", "tools", "app", "apps", "index",
                     "service", "services", "program", "programs", "site",
                     "overview", "features", "docs", "documentation", "pricing",
                     "dashboard", "login", "signin", "getstarted", "faq", "contact",
                     "team", "people", "staff", "help", "support", "download", "downloads",
                     "aboutus", "contactus", "whoweare", "ourwork", "work"}


_WEB_EXT = re.compile(r"\.(?:html?|php|aspx?|jsp|cfm|pdf)$", re.I)


def _compact(seg, drop_filler=True):
    seg = _WEB_EXT.sub("", unquote(seg).lower())
    return "".join(w for w in re.split(r"[^a-z0-9]+", seg)
                   if w and not (drop_filler and w in _FILLER))


# Locales as BCP 47 tags (RFC 5646), the form browsers, CMSs and sitemaps use
# in an address. A bare language counts when it is ISO 639-1
# (_LANGUAGE_CODES). A tag with a script or region counts only when it is a
# locale the Unicode CLDR knows, so a real language and a real region that
# happen to spell a word (to-do, my-id, is-it) stay names. The table is CLDR
# 49's available locales plus its likely subtags, so the default regions it
# leaves implicit (pt-br, it-it, en-us) are in; scripts/cldr_locales.py
# regenerates it.
_CLDR_LOCALES = frozenset("""
aa-et aa-latn aa-latn-et ab-cyrl ab-cyrl-ge ab-ge ae-avst ae-avst-ir ae-ir af-latn
af-latn-za af-na af-za ak-gh ak-latn ak-latn-gh am-et am-ethi am-ethi-et an-es
an-latn an-latn-es ar-ae ar-arab ar-arab-eg ar-bh ar-dj ar-dz ar-eg ar-eh ar-er
ar-il ar-iq ar-jo ar-km ar-kw ar-lb ar-ly ar-ma ar-mr ar-om ar-ps ar-qa ar-sa ar-sd
ar-so ar-ss ar-sy ar-td ar-tn ar-ye as-beng as-beng-in as-in av-cyrl av-cyrl-ru
av-ru ay-bo ay-latn ay-latn-bo az-arab az-arab-az az-arab-iq az-arab-ir az-az
az-cyrl az-cyrl-az az-cyrl-ru az-iq az-ir az-latn az-latn-az az-ru ba-cyrl
ba-cyrl-ru ba-ru be-by be-cyrl be-cyrl-by be-tarask bg-bg bg-cyrl bg-cyrl-bg bi-latn
bi-latn-vu bi-vu bm-latn bm-latn-ml bm-ml bn-bd bn-beng bn-beng-bd bn-in bo-cn bo-in
bo-tibt bo-tibt-cn br-fr br-latn br-latn-fr bs-ba bs-cyrl bs-cyrl-ba bs-latn
bs-latn-ba ca-ad ca-es ca-es-valencia ca-fr ca-it ca-latn ca-latn-es ce-cyrl
ce-cyrl-ru ce-ru ch-gu ch-latn ch-latn-gu co-fr co-latn co-latn-fr cr-ca cr-cans
cr-cans-ca cs-cz cs-latn cs-latn-cz cu-bg cu-cyrl cu-cyrl-ru cu-glag cu-glag-bg
cu-glag-ru cu-ru cv-cyrl cv-cyrl-ru cv-ru cy-gb cy-latn cy-latn-gb da-dk da-gl
da-latn da-latn-dk de-at de-be de-ch de-de de-it de-latn de-latn-de de-li de-lu
dv-mv dv-thaa dv-thaa-mv dz-bt dz-tibt dz-tibt-bt ee-gh ee-latn ee-latn-gh ee-tg
el-cy el-gr el-grek el-grek-gr el-polyton en-001 en-150 en-ae en-ag en-ai en-as
en-at en-au en-bb en-be en-bi en-bm en-bs en-bw en-bz en-ca en-cc en-ch en-ck en-cm
en-cx en-cy en-cz en-de en-dg en-dk en-dm en-ee en-er en-es en-fi en-fj en-fk en-fm
en-fr en-gb en-gd en-ge en-gg en-gh en-gi en-gm en-gs en-gu en-gy en-hk en-hu en-id
en-ie en-il en-im en-in en-io en-it en-je en-jm en-jp en-ke en-ki en-kn en-ky
en-latn en-latn-us en-lc en-lr en-ls en-lt en-lv en-mg en-mh en-mo en-mp en-ms en-mt
en-mu en-mv en-mw en-my en-na en-nf en-ng en-nl en-no en-nr en-nu en-nz en-pg en-ph
en-pk en-pl en-pn en-pr en-pt en-pw en-ro en-rw en-sb en-sc en-sd en-se en-sg en-sh
en-shaw en-shaw-gb en-shaw-us en-si en-sk en-sl en-ss en-sx en-sz en-tc en-tk en-to
en-tt en-tv en-tz en-ua en-ug en-um en-us en-vc en-vg en-vi en-vu en-ws en-za en-zm
en-zw eo-001 eo-latn eo-latn-001 es-419 es-ar es-bo es-br es-bz es-cl es-co es-cr
es-cu es-do es-ea es-ec es-es es-gq es-gt es-hn es-ic es-latn es-latn-es es-mx es-ni
es-pa es-pe es-ph es-pr es-py es-sv es-us es-uy es-ve et-ee et-latn et-latn-ee eu-es
eu-latn eu-latn-es fa-af fa-arab fa-arab-ir fa-ir ff-adlm ff-adlm-bf ff-adlm-cm
ff-adlm-gh ff-adlm-gm ff-adlm-gn ff-adlm-gw ff-adlm-lr ff-adlm-mr ff-adlm-ne
ff-adlm-ng ff-adlm-sl ff-adlm-sn ff-bf ff-cm ff-gh ff-gm ff-gn ff-gw ff-latn
ff-latn-bf ff-latn-cm ff-latn-gh ff-latn-gm ff-latn-gn ff-latn-gw ff-latn-lr
ff-latn-mr ff-latn-ne ff-latn-ng ff-latn-sl ff-latn-sn ff-lr ff-mr ff-ne ff-ng ff-sl
ff-sn fi-fi fi-latn fi-latn-fi fj-fj fj-latn fj-latn-fj fo-dk fo-fo fo-latn
fo-latn-fo fr-be fr-bf fr-bi fr-bj fr-bl fr-ca fr-cd fr-cf fr-cg fr-ch fr-ci fr-cm
fr-dj fr-dz fr-fr fr-ga fr-gf fr-gn fr-gp fr-gq fr-ht fr-km fr-latn fr-latn-fr fr-lu
fr-ma fr-mc fr-mf fr-mg fr-ml fr-mq fr-mr fr-mu fr-nc fr-ne fr-pf fr-pm fr-re fr-rw
fr-sc fr-sn fr-sy fr-td fr-tg fr-tn fr-vu fr-wf fr-yt fy-latn fy-latn-nl fy-nl ga-gb
ga-ie ga-latn ga-latn-ie gd-gb gd-latn gd-latn-gb gl-es gl-latn gl-latn-es gn-latn
gn-latn-py gn-py gu-gujr gu-gujr-in gu-in gv-im gv-latn gv-latn-im ha-arab
ha-arab-cm ha-arab-ng ha-arab-sd ha-cm ha-gh ha-latn ha-latn-ng ha-ne ha-ng ha-sd
he-hebr he-hebr-il he-il hi-deva hi-deva-in hi-in hi-latn hi-latn-in ho-latn
ho-latn-pg ho-pg hr-ba hr-hr hr-latn hr-latn-hr ht-ht ht-latn ht-latn-ht hu-hu
hu-latn hu-latn-hu hy-am hy-armn hy-armn-am hz-latn hz-latn-na hz-na ia-001 ia-latn
ia-latn-001 id-id id-latn id-latn-id ie-ee ie-latn ie-latn-ee ig-latn ig-latn-ng
ig-ng ii-cn ii-yiii ii-yiii-cn ik-latn ik-latn-us ik-us in-id in-latn in-latn-id
io-001 io-latn io-latn-001 is-is is-latn is-latn-is it-ch it-it it-latn it-latn-it
it-sm it-va iu-ca iu-cans iu-cans-ca iw-hebr iw-hebr-il iw-il ja-jp ja-jpan
ja-jpan-jp ji-hebr ji-hebr-ua ji-ua jv-id jv-latn jv-latn-id jw-id jw-latn
jw-latn-id ka-ge ka-geor ka-geor-ge kg-cd kg-latn kg-latn-cd ki-ke ki-latn
ki-latn-ke kj-latn kj-latn-na kj-na kk-af kk-arab kk-arab-af kk-arab-cn kk-arab-ir
kk-arab-kz kk-arab-mn kk-cn kk-cyrl kk-cyrl-kz kk-ir kk-kz kk-mn kl-gl kl-latn
kl-latn-gl km-kh km-khmr km-khmr-kh kn-in kn-knda kn-knda-in ko-cn ko-kore
ko-kore-kr ko-kp ko-kr kr-latn kr-latn-ng kr-ng ks-arab ks-arab-in ks-deva
ks-deva-in ks-in ku-am ku-arab ku-arab-iq ku-arab-ir ku-arab-lb ku-arab-tr ku-az
ku-cyrl ku-cyrl-am ku-cyrl-az ku-cyrl-ge ku-cyrl-tm ku-cyrl-tr ku-ge ku-iq ku-ir
ku-latn ku-latn-iq ku-latn-sy ku-latn-tr ku-lb ku-sy ku-tm ku-tr ku-yezi ku-yezi-ge
ku-yezi-tr kv-cyrl kv-cyrl-ru kv-ru kw-gb kw-latn kw-latn-gb ky-arab ky-arab-cn
ky-arab-kg ky-cn ky-cyrl ky-cyrl-kg ky-kg ky-latn ky-latn-kg ky-latn-tr ky-tr
la-latn la-latn-va la-va lb-latn lb-latn-lu lb-lu lg-latn lg-latn-ug lg-ug li-latn
li-latn-nl li-nl ln-ao ln-cd ln-cf ln-cg ln-latn ln-latn-cd lo-la lo-laoo lo-laoo-la
lt-latn lt-latn-lt lt-lt lu-cd lu-latn lu-latn-cd lv-latn lv-latn-lv lv-lv mg-latn
mg-latn-mg mg-mg mh-latn mh-latn-mh mh-mh mi-latn mi-latn-nz mi-nz mk-cyrl
mk-cyrl-mk mk-mk ml-in ml-mlym ml-mlym-in mn-cn mn-cyrl mn-cyrl-mn mn-mn mn-mong
mn-mong-cn mn-mong-mn mo-latn mo-latn-ro mo-ro mr-deva mr-deva-in mr-in ms-arab
ms-arab-cc ms-arab-my ms-bn ms-cc ms-id ms-latn ms-latn-my ms-my ms-sg mt-latn
mt-latn-mt mt-mt my-mm my-mymr my-mymr-mm na-latn na-latn-nr na-nr nb-latn
nb-latn-no nb-no nb-sj nd-latn nd-latn-zw nd-zw ne-deva ne-deva-np ne-in ne-np
ng-latn ng-latn-na ng-na nl-aw nl-be nl-bq nl-cw nl-latn nl-latn-nl nl-nl nl-sr
nl-sx nn-latn nn-latn-no nn-no no-latn no-latn-no no-no nr-latn nr-latn-za nr-za
nv-latn nv-latn-us nv-us ny-latn ny-latn-mw ny-mw oc-es oc-fr oc-latn oc-latn-fr
oj-ca oj-cans oj-cans-ca om-et om-ke om-latn om-latn-et or-in or-orya or-orya-in
os-cyrl os-cyrl-ge os-ge os-ru pa-arab pa-arab-in pa-arab-pk pa-guru pa-guru-in
pa-in pa-pk pi-deva pi-deva-gb pi-deva-in pi-gb pi-in pi-latn pi-latn-gb pi-lk pi-mm
pi-mymr pi-mymr-gb pi-mymr-mm pi-sinh pi-sinh-gb pi-sinh-lk pi-th pi-thai pi-thai-gb
pi-thai-th pl-latn pl-latn-pl pl-pl ps-af ps-arab ps-arab-af ps-pk pt-ao pt-br pt-ch
pt-cv pt-gq pt-gw pt-latn pt-latn-br pt-lu pt-mo pt-mz pt-pt pt-st pt-tl qu-bo qu-ec
qu-latn qu-latn-pe qu-pe rm-ch rm-latn rm-latn-ch rn-bi rn-latn rn-latn-bi ro-latn
ro-latn-ro ro-md ro-ro ru-by ru-cyrl ru-cyrl-ru ru-kg ru-kz ru-md ru-ru ru-ua
rw-latn rw-latn-rw rw-rw sa-deva sa-deva-in sa-in sc-it sc-latn sc-latn-it sd-arab
sd-arab-pk sd-deva sd-deva-in sd-deva-pk sd-in sd-khoj sd-khoj-in sd-khoj-pk sd-pk
sd-sind sd-sind-in sd-sind-pk se-fi se-latn se-latn-no se-no se-se sg-cf sg-latn
sg-latn-cf si-lk si-sinh si-sinh-lk sk-latn sk-latn-sk sk-sk sl-latn sl-latn-si
sl-si sm-latn sm-latn-ws sm-ws sn-latn sn-latn-zw sn-zw so-dj so-et so-ke so-latn
so-latn-so so-so sq-al sq-latn sq-latn-al sq-mk sq-xk sr-ba sr-cyrl sr-cyrl-ba
sr-cyrl-me sr-cyrl-rs sr-cyrl-xk sr-latn sr-latn-ba sr-latn-me sr-latn-ro sr-latn-rs
sr-latn-tr sr-latn-xk sr-me sr-ro sr-rs sr-tr sr-xk ss-latn ss-latn-za ss-za st-latn
st-latn-za st-ls st-za su-id su-latn su-latn-id sv-ax sv-fi sv-latn sv-latn-se sv-se
sw-cd sw-ke sw-latn sw-latn-tz sw-tz sw-ug ta-in ta-lk ta-my ta-sg ta-taml
ta-taml-in te-in te-telu te-telu-in tg-arab tg-arab-pk tg-arab-tj tg-cyrl tg-cyrl-tj
tg-pk tg-tj th-th th-thai th-thai-th ti-er ti-et ti-ethi ti-ethi-et tk-latn
tk-latn-tm tk-tm tl-latn tl-latn-ph tl-ph tn-bw tn-latn tn-latn-za tn-za to-latn
to-latn-to to-to tr-cy tr-latn tr-latn-tr tr-tr ts-latn ts-latn-za ts-za tt-cyrl
tt-cyrl-ru tt-ru ty-latn ty-latn-pf ty-pf ug-arab ug-arab-cn ug-cn ug-cyrl
ug-cyrl-cn ug-cyrl-kz ug-cyrl-mn ug-kz ug-mn uk-cyrl uk-cyrl-ua uk-ua ur-arab
ur-arab-pk ur-in ur-pk uz-af uz-arab uz-arab-af uz-arab-uz uz-cn uz-cyrl uz-cyrl-cn
uz-cyrl-uz uz-latn uz-latn-uz uz-uz ve-latn ve-latn-za ve-za vi-latn vi-latn-vn
vi-vn vo-001 vo-latn vo-latn-001 wa-be wa-latn wa-latn-be wo-latn wo-latn-sn wo-sn
xh-latn xh-latn-za xh-za yi-hebr yi-hebr-ua yi-ua yo-bj yo-latn yo-latn-ng yo-ng
za-cn za-latn za-latn-cn zh-au zh-bn zh-bopo zh-bopo-cn zh-bopo-tw zh-cn zh-gb zh-gf
zh-hanb zh-hanb-cn zh-hanb-tw zh-hans zh-hans-cn zh-hans-hk zh-hans-mo zh-hans-my
zh-hans-sg zh-hant zh-hant-au zh-hant-bn zh-hant-cn zh-hant-gb zh-hant-gf zh-hant-hk
zh-hant-id zh-hant-mo zh-hant-my zh-hant-pa zh-hant-pf zh-hant-ph zh-hant-sr
zh-hant-th zh-hant-tw zh-hant-us zh-hant-vn zh-hk zh-id zh-mo zh-my zh-pa zh-pf
zh-ph zh-sg zh-sr zh-th zh-tw zh-us zh-vn zu-latn zu-latn-za zu-za
""".split())
# ISO 3166-1 regions as the IANA Language Subtag Registry lists them for
# BCP 47 (File-Date 2026-11-18), private-use codes left out.
_ISO_REGIONS = frozenset("""
ac ad ae af ag ai al am ao aq ar as at au aw ax az ba bb bd be bf bg bh bi bj bl bm
bn bo bq br bs bt bv bw by bz ca cc cd cf cg ch ci ck cl cm cn co cp cq cr cu cv cw
cx cy cz de dg dj dk dm do dz ea ec ee eg eh er es et eu ez fi fj fk fm fo fr ga gb
gd ge gf gg gh gi gl gm gn gp gq gr gs gt gu gw gy hk hm hn hr ht hu ic id ie il im
in io iq ir is it je jm jo jp ke kg kh ki km kn kp kr kw ky kz la lb lc li lk lr ls
lt lu lv ly ma mc md me mf mg mh mk ml mm mn mo mp mq mr ms mt mu mv mw mx my mz na
nc ne nf ng ni nl no np nr nu nz om pa pe pf pg ph pk pl pm pn pr ps pt pw py qa re
ro rs ru rw sa sb sc sd se sg sh si sj sk sl sm sn so sr ss st sv sx sy sz ta tc td
tf tg th tj tk tl tm tn to tr tt tv tw tz ua ug um un us uy uz va vc ve vg vi vn vu
wf ws ye yt za zm zw
""".split())
# Languages official, nationally or regionally, in five or more countries in
# CLDR 49's territory data
# (English, Arabic, Spanish, French and the like), counted once per country. Sites pair these with any
# country (en-sa, es-us), so such a pair counts even where CLDR has no locale
# for it. A language official in one country (Tongan, Burmese) does not get
# that, so to-do and my-id stay names. scripts/cldr_locales.py regenerates it.
_INTERNATIONAL = frozenset("ar de en es fr it nl pt ru zh".split())
# Codes sites use that CLDR spells differently: the region codes ISO 3166
# reserves for the United Kingdom and the European Union, la for Latin
# America (CLDR 419), ww and int for worldwide (CLDR 001), and the old
# Microsoft names for simplified and traditional Chinese.
_LOCALE_ALIASES = {"uk": "gb", "eu": "150", "la": "419", "ww": "001", "int": "001",
                   "chs": "hans", "cht": "hant"}
# UN M.49 area codes CLDR uses as regions (001 world, 150 Europe, 419 Latin
# America and the like), taken from the CLDR table so pt-2030 stays a name.
_CLDR_AREAS = frozenset(t.split("-")[-1] for t in _CLDR_LOCALES if t.split("-")[-1].isdigit())
# Business regions sites put after a language for a group of markets (en-emea,
# en-apac, es-latam). No standard has codes for them, so they are named here.
_MARKET_REGIONS = {"emea", "apac", "ap", "latam", "row", "mena", "dach", "nordics"}


def _is_locale_segment(seg):
    """
    True when a path segment is a locale: a bare ISO 639-1 language (en), or a
    BCP 47 tag CLDR knows (pt-br, zh-hant, es-419, sr-latn-rs, en-uk by alias).
    ar-vr and to-do are not, so they stay product names.
    """
    parts = re.split(r"[-_]", (seg or "").lower())
    if not parts or not re.fullmatch(r"[a-z]{2}", parts[0]):
        return False
    if len(parts) == 1:
        return parts[0] in _LANGUAGE_CODES
    if "-".join(parts) in _CLDR_LOCALES:
        return True          # lo-la is Lao in Laos before la is Latin America
    if len(parts) == 2:
        lang, region = parts
        region = _LOCALE_ALIASES.get(region, region)
        # A widely used language with any real region, market or CLDR area
        # code (en-sa, fr-int, es-ww, en-emea).
        if lang in _INTERNATIONAL and (region in _ISO_REGIONS or region in _MARKET_REGIONS
                                       or region in _CLDR_AREAS):
            return True
        # Country first, then the language, where CLDR has that language in
        # that country (ca-en for en-ca, be-fr, ch-de; not is-it).
        if parts[1] + "-" + parts[0] in _CLDR_LOCALES:
            return True
        # English after any country is the common case on its own (uk-en,
        # tr-en, kr-en); other languages need CLDR's pair, so is-it stays a
        # name.
        if parts[1] == "en" and (parts[0] in _ISO_REGIONS or parts[0] in _LOCALE_ALIASES):
            return True
    parts = [parts[0]] + [_LOCALE_ALIASES.get(x, x) for x in parts[1:]]
    return "-".join(parts) in _CLDR_LOCALES


# Query keys that name the page itself on common publishing systems
# (WordPress ?p= and ?page_id=, Drupal ?q=node/12, ?lang= with a locale). Anything else
# in a query (session ids, tokens, a subscriber's email, campaign tags) says
# who arrived and how, and is never published.
_PAGE_KEYS = {"p", "page_id", "post", "post_id", "q", "lang", "hl", "locale"}
# Keys kept only with a numeric value. A bare ?id= is left out on purpose:
# mailing and redirect systems put a contact's number there too.
_NUMERIC_KEYS = {"p", "page_id", "post", "post_id"}


def _notice_address(url):
    """
    A notice's address for publishing: its fragment goes, and of its query
    only the keys that name the page (_PAGE_KEYS) stay, as sent.
    """
    if not url:
        return url
    # urlsplit leaves a last segment's ;parameter in the path, where the
    # filter below keeps one that names the page and drops ;key=value.
    p = urlsplit(url)
    # The query's pairs are filtered as they stand, never decoded and encoded
    # again (RFC 3986 section 6.2.2): a server may treat %20 and + or a bare
    # key and key= differently, and the address has to keep reaching the page.
    def keep(pair):
        key, _, value = pair.partition("=")
        key = unquote(key)       # keys are case-sensitive: ?P= is not WordPress's ?p=
        if key not in _PAGE_KEYS:
            return False
        if key == "q":
            return re.fullmatch(r"node/\d+", unquote(value)) is not None   # Drupal
        if key in ("lang", "hl", "locale"):
            return _is_locale_segment(unquote(value))
        return key not in _NUMERIC_KEYS or value.isdigit()
    # Both separators RFC 3986 sites use between pairs, so a ;sid= rides along
    # with nothing.
    separator = ";" if ";" in p.query and "&" not in p.query else "&"
    # A query with any & is split on & alone, so a ; inside a value stays
    # part of it as the server read it.
    pairs = [pair for pair in (p.query.split("&") if "&" in p.query else p.query.split(";"))
             if pair and keep(pair)]
    # Path parameters (;jsessionid=) say who arrived, never which page.
    path = re.sub(r";[A-Za-z_][\w.-]*=[^/;]*", "", p.path)
    # A user name or password before the host is never published.
    netloc = p.netloc.rsplit("@", 1)[-1]
    return p._replace(netloc=netloc, path=path, query=separator.join(pairs),
                      fragment="").geturl()


def sunset_landing(url, final, name=None):
    """
    The landed path when the listed page now redirects to a different page
    whose address reads as this product's shutdown notice, or None.

    The landed segment has to be the listed product's name with an ending word
    at one end of it. The product's name is the listed path's last specific
    segment, or its parent when the last one is generic, skipping a file name such as index.html, a language code such as
    /en/, and a generic page such as /about/ or /app/. A front page, alone or
    in one language, takes it from its registered domain (widget.org) or from
    `name`, and from each label of its subdomain (civic.widget.org gives
    civic and widget). A short section such as /ai/ names nothing. This stands in for trusted_move(), which it
    deliberately does not ask: an organization that retires a product often
    announces it from a renamed domain (foundation.mozilla.org to
    www.mozillafoundation.org).

    A match decides nothing on its own. score_project() stops counting the
    notice's dates as the product's and queues the page for a reading. The
    scorer sees only the path of the redirect a plain fetch followed, so it
    misses a notice that a browser render, a meta refresh or a script reaches
    (a site behind a bot wall among them), one served with an error status,
    one named only in a query string or fragment, and one that splits the
    product and the ending word across two segments (/widget/sunset/).
    """
    if not final or final == url or is_archive_host(final):
        return None
    landed = urlparse(final).path or ""
    listed_path = urlparse(url).path or ""
    if landed.rstrip("/").lower() == listed_path.rstrip("/").lower() and \
            _registrable(urlparse(final).hostname) == _registrable(urlparse(url).hostname):
        return None   # the listing itself is the notice: nothing moved
    listed_segs = [seg for seg in listed_path.split("/") if seg]
    # A locale is a bare language code or one with a real region or script
    # (/en/, /pt-br/, /zh-hant/): my-data and it-help are product names.
    named = [seg for seg in listed_segs
             if not _INDEX_FILE.match(seg)
             and not ((len(listed_segs) > 1 or len(seg) > 2) and _is_locale_segment(seg))]

    def usable(p):
        return len(p) >= 3 and not p.isdigit() and p not in _GENERIC_PRODUCTS

    products = set()
    # The last segment names the product. Its parent counts only when the last
    # segment is generic (/widget/app): /team/alice is Alice, not the team.
    product_seg = ""
    path_product = ""
    version = ""
    for idx in range(len(named) - 1, -1, -1):
        seg = named[idx]
        if _compact(seg, drop_filler=False) in _SECTIONS:
            if any((usable(_compact(x)) or usable(_compact(x, drop_filler=False)))
                   and _compact(x, drop_filler=False) not in _SECTIONS
                   for x in named[:idx]):
                continue   # /widget/resources/ names the widget above it
            break          # a listed section page (/resources/) names no product
        if re.fullmatch(r"v\d+(?:\.\d+)*", seg, re.I):
            version = _compact(seg)
            continue   # a version (/widget/v1) names the product above it
        p = _compact(_strip_date(unquote(seg)))
        whole = _compact(_strip_date(unquote(seg)), drop_filler=False)
        # "our" in front of a section word is still the section (our-tools);
        # "a" or "the" makes a name (a-team).
        ours = re.match(r"our[-_]", seg, re.I) and (p in _GENERIC_PRODUCTS or p in _SECTIONS)
        # A generic page behind an article (/widget/the-team/) is still the
        # generic page when a product sits above it; only a top segment
        # (/a-team/) is a name.
        above = any(usable(_compact(_strip_date(unquote(x)))) for x in named[:idx])
        if not usable(p) and not ours and usable(whole) \
                and not (p in _GENERIC_PRODUCTS and above):
            p = whole          # a name made of filler words: to-do
        if usable(p):
            products.update({p, whole} if usable(whole) else {p})
            if version:
                products.add(p + version)
            product_seg = seg
            path_product = p
            break
        if p not in _GENERIC_PRODUCTS and not seg.isdigit():
            break      # a number (/2024/, a page) is skipped like a generic page
    # A front page, alone, in one language, or its about page (/en/about/).
    # A section page (/news/, /blog/) counts too when the notice is another
    # organization's: a retired product's own news page sent to its parent's
    # notice. On the same site it is the organization's section, not the
    # product.
    # Another site: a different host, www aside. A product's own subdomain
    # (widget.bigorg.org) sent to its parent's notice counts.
    def _site(u):
        h = (urlparse(u).hostname or "").lower()
        return h[4:] if h.startswith("www.") else h
    other_org = _site(final) != _site(url)
    front_page = all(_is_locale_segment(seg)
                     or (_compact(seg) in _GENERIC_PRODUCTS
                         and (other_org or _compact(seg) not in _SECTIONS))
                     for seg in named)
    if not products and front_page:
        # A listed front page, alone or in one language (/en/):
        # the product is the site's own name, read from its registered domain
        # (widget.org) or from the listing's name, with and without an acronym
        # in parentheses ("European Digital DemocracY network (EDDY)").
        host = (urlparse(url).hostname or "").lower()
        label = (_registrable(host).split(".") or [""])[0]
        # Both the subdomain (widget.bigorg.org) and the registered domain
        # (widget.org behind civic.widget.org) can name the product, so both
        # count; a generic or short subdomain (docs., my., en.) names nothing.
        sub = host[: -len(_registrable(host))].rstrip(".")
        sub = sub[4:] if sub.startswith("www.") else ("" if sub == "www" else sub)
        # Every label of the subdomain is tried, past generic and locale ones
        # (widget.en.bigorg.org).
        skip = ("beta", "staging", "app", "dev", "test", "demo", "www2", "my", "go", "m")
        sub_labels = [l for l in (sub.split(".") if sub else [])
                      if l not in skip and not _is_locale_segment(l)]
        title = name or ""
        outside = re.sub(r"\([^)]*\)", " ", title)
        inside = " ".join(re.findall(r"\(([^)]*)\)", title))
        for p in [_compact(l) for l in sub_labels] + [_compact(label)]:
            if usable(p):
                products.add(p)
        # A listing name is a weaker tie than an address, so a short common
        # word ("Care", "Vote") names nothing; an acronym in parentheses does.
        for p in (_compact(title), _compact(outside)):
            if usable(p) and len(p) >= 5:
                products.add(p)
        if usable(_compact(inside)):
            products.add(_compact(inside))
    if not products:
        return None
    segs = [unquote(seg).replace(" ", "-") for seg in landed.split("/")]
    for i, seg in enumerate(segs):
        if not seg:
            continue
        # A slug can carry an ending word at both ends (farewell-widget-
        # discontinued): the rest is compared with the other one trimmed too.
        def rest_names_product(m):
            rest = m.group("rest")
            # A dated item only matches a notice that names its own year: the
            # 2023 report is not the 2024 report, nor a "report" with no year.
            listed_year = re.match(r"(\d{4})[-_]", product_seg)
            # A four-digit prefix is a year only in the range a listing can
            # date from (2030-agenda and 1000-cities are names).
            if listed_year and not _is_year(listed_year.group(1)):
                listed_year = None
            # The notice's own segment, or a year folder right above it
            # (/news/2024/widget-sunset/).
            # A full date at the front of the slug (2025-01-15-widget-sunset) is
            # when the notice came out, like a /2025/01/ folder, so only a year
            # earlier than the item's rules a match out.
            listed_years = {listed_year.group(1)} if listed_year else set()
            school = re.match(r"(\d{4})[-_](\d{2})[-_]", product_seg)
            if school and int(school.group(2)) == (int(school.group(1)) + 1) % 100:
                listed_years.add(str(int(school.group(1)) + 1))
            dated = re.match(r"(\d{4})[-_](?:0[1-9]|1[0-2])[-_]", seg)
            body = seg[dated.end():] if dated else seg
            landed_years = [y for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", body) if _is_year(y)]
            # A school or fiscal year (2024-25) covers both years.
            for a, b in re.findall(r"(?<!\d)(\d{4})[-_](\d{2})(?!\d)", body):
                if _is_year(a) and int(b) == (int(a) + 1) % 100:
                    landed_years.append(str(int(a) + 1))
            # A year the slug names rules on its own. When to publish the
            # notice only bounds it: the 2023 report's notice can come out in
            # 2024 and still be about the 2023 report.
            slug_names_year = bool(landed_years)
            if dated and listed_year and _is_year(dated.group(1)) and not slug_names_year \
                    and int(dated.group(1)) <= max(int(y) for y in listed_years):
                landed_years.append(dated.group(1))
            # and a /YYYY/ or /YYYY/MM/(DD/) permalink above it.
            # A /YYYY/MM/ permalink is when the notice came out, which can be
            # later than the item's year but never earlier.
            folders = [x for x in segs[:i]
                       if re.fullmatch(r"\d{4}", x) and _is_year(x)] if listed_year else []
            if any(x in listed_years for x in folders):
                if not slug_names_year:
                    landed_years.extend(x for x in folders if x in listed_years)
            elif any(int(x) > max(int(y) for y in listed_years) for x in folders):
                # Filed after the item's year: a series ended after its last
                # edition (/2025/report-sunset/ for the 2024 report).
                if not slug_names_year:
                    landed_years.append(listed_year.group(1))
            elif any(int(x) < int(listed_year.group(1)) for x in folders):
                # Published before the item existed, unless the item comes
                # round every year and the notice names it: a 2024 conference
                # can be called off in 2023.
                if not (slug_names_year and _is_recurring(product_seg)):
                    return False
            if listed_year and landed_years and not listed_years & set(landed_years):
                return False
            # An undated notice fits a dated listing unless the rest of its
            # name is something that comes out every year (2024-report, 2024-impact-report).
            if listed_year and not landed_years and _is_recurring(product_seg):
                return False
            # A subject word before "shutdown" is the page's topic, unless it
            # is the listed product's own name and the page sits under a
            # section such as /news/ (/map sent to /news/map-shutdown/).
            under_section = any(x and not _is_language_root("/" + x) for x in segs[:i])
            if _compact(rest) in _SHUTDOWN_SUBJECTS and _SHUTDOWN_WORD.search(seg) \
                    and not (_compact(rest) == path_product and under_section):
                return False
            trimmed = re.sub(r"^(?:" + _SUNSET_WORDS + r"|farewell(?:[-_]to)?)[-_]|[-_]"
                             + _SUNSET_WORDS + r"$", "",
                             rest, flags=re.I)
            # Compared with and without filler words: farewell-to-the-widget
            # is widget, and to-do stays todo.
            # The leading date the pattern took off goes back on too, for a
            # name that starts with a number (2090-agenda).
            # The listed side reads its date with _strip_date, which keeps a
            # number that is part of the name (2024-30-under-30 keeps its 30),
            # so the notice's slug is read the same way too.
            with_date = m.string[:m.end("rest")]
            return any(_compact(x, f) in products
                       for x in (rest, trimmed, with_date, _strip_date(with_date))
                       for f in (True, False))
        m = next((m for m in (_SUNSET_AT_END.match(seg), _SUNSET_AT_START.match(seg))
                  if m and rest_names_product(m)), None)
        if not m:
            continue
        # A downtime word anywhere in the path outside the product's name marks
        # an outage (/maintenance/widget-shutdown/). A section such as
        # /planned-giving/ blocks a real notice too, a miss accepted for it.
        around = "/".join([x for x in segs[:i] if not _is_language_root("/" + x)]
                          + [seg.replace(m.group("rest"), "")]
                          + [x for x in segs[i + 1:] if not _is_language_root("/" + x)])
        # _DOWNTIME covers a funding lapse too (/lapse-in-appropriations/).
        if _DOWNTIME.search(around) or _GOV_SHUTDOWN.search(seg):
            continue
        # A match under a people section is a person leaving, not a product.
        if any(
                _compact(x) in ("team", "people", "staff") for x in listed_segs[:-1]):
            continue
        return landed
    return None


def landed_url(url, check_parked=True):
    """
    Where the listed page's own request ended up, or url itself. Only an
    http(s) address that is not an archive, and is the same organization's
    site (trusted_move), counts as where the site moved. A caller that has
    already ruled out a parked landing passes check_parked=False.
    """
    final = _PAGE_FINAL.get(url)
    if not final or not final.lower().startswith(("http://", "https://")) or is_archive_host(final):
        return url
    if not trusted_move(url, final, check_parked=check_parked):
        return url
    # A deep page that now goes up its own path, to a front page or to an
    # error page was removed. Where it lands is the organization's, not the
    # listing's, so it dates nothing here.
    if _removed_page(url, final):
        return url
    return final


# The timed name lookups (host_resolves with a timeout) run on at most
# LOOKUP_WORKERS daemon threads at once.
LOOKUP_WORKERS = 4
# A slot, taken before a lookup thread starts and given back when the lookup
# ends, however it ends. With every slot held by a hung lookup, the answer is
# "unknown" at once rather than a place in a queue. The threads are daemons,
# so a lookup still hanging cannot hold up the end of a run.
_LOOKUP_SLOTS = threading.BoundedSemaphore(LOOKUP_WORKERS)


def request_caps(remaining, cap):
    """
    The timeout for one get_limited call that must finish within `remaining`
    seconds: a quarter of it, at most `cap`. requests applies its timeout to
    the connection, to the response headers and to each chunk, and the body
    loop checks its deadline only between chunks, so the worst case is three
    timeouts plus the body deadline, which body_deadline() gives.

    The stop is approximate: requests applies the timeout to each redirect hop
    afresh, so a request that follows redirects can run over by about one
    timeout per extra hop.
    """
    return min(cap, max(remaining, 0) / 4)


def get_within(url, deadline, cap, timeout=None, **kw):
    """
    get_limited, with its timeouts fitted to the time left before `deadline`
    (a time.monotonic() value), each at most `cap`. Without a deadline both
    are `cap`. A caller that already worked out the timeout passes it.
    Raises like get_limited.
    """
    if deadline is None:
        return get_limited(url, timeout=timeout or cap, deadline_s=cap, **kw)
    remaining = deadline - time.monotonic()
    if timeout is None:
        timeout = request_caps(remaining, cap)
    return get_limited(url, timeout=timeout, deadline_s=body_deadline(remaining, timeout), **kw)


def body_deadline(remaining, timeout):
    """The body deadline that, with three timeouts, fits in `remaining`: at least half a second."""
    return max(remaining - 3 * timeout, 0.5)


def get_limited(url, timeout=10, headers=None, deadline_s=None, max_bytes=None):
    """GET that stops reading at MAX_FETCH_BYTES (or max_bytes) or
    FETCH_DEADLINE_S of wall-clock time, whichever comes first. Raises like
    requests.get.
    A server dripping bytes too slowly to ever fill a chunk can still hold
    the read open — the per-record SIGALRM budget is the backstop there."""
    limit = FETCH_DEADLINE_S if deadline_s is None else min(deadline_s, FETCH_DEADLINE_S)
    r = SESSION.get(url, timeout=timeout, allow_redirects=True, stream=True,
                    headers=headers)
    cap = max_bytes or MAX_FETCH_BYTES
    start, size, chunks = time.monotonic(), 0, []
    try:
        for chunk in r.iter_content(chunk_size=8192):
            chunks.append(chunk)
            size += len(chunk)
            if size >= cap or time.monotonic() - start > limit:
                break
    finally:
        r.close()
    return _LimitedResponse(r, b"".join(chunks))


# ── URL classification ────────────────────────────────────────────────────────

# Domains that are definitely not a project homepage
_ARTICLE_DOMAINS = {
    "techcrunch.com", "theverge.com", "wired.com", "bloomberg.com",
    "reuters.com", "theguardian.com", "nytimes.com", "washingtonpost.com",
    "forbes.com", "businessinsider.com", "politico.com", "npr.org",
    "bbc.com", "bbc.co.uk", "apnews.com", "axios.com", "vice.com",
    "fastcompany.com", "engadget.com", "gizmodo.com", "arstechnica.com",
    "theatlantic.com", "vox.com", "slate.com", "salon.com",
    "govtech.com", "statescoop.com", "fedscoop.com", "nextgov.com",
    "citylab.com", "smartcitiesdive.com", "govinsider.asia",
}

# Domains and patterns we should skip entirely (no useful signal)
_SKIP_DOMAINS = {"bing.com", "google.com"}

# Social media domains to look for when scanning a homepage for social links
_SOCIAL_DOMAINS = {
    "twitter.com", "x.com", "linkedin.com", "facebook.com", "instagram.com",
    "youtube.com", "youtu.be", "bsky.app", "medium.com", "reddit.com",
    "substack.com", "tiktok.com",
}


def resolve_duckduckgo(url):
    """
    Follow a DuckDuckGo !ducky (I'm Feeling Ducky) URL to its final destination.
    Returns the resolved URL, or None if resolution failed or stayed on DuckDuckGo.
    """
    try:
        r = get_limited(url)
        final = r.url
        if "duckduckgo.com" not in final:
            return final
    except Exception:
        pass
    return None


def classify_url(url):
    """
    Returns one of: "skip", "article", "homepage".
    "skip"     → placeholder / search engine URL, ignore completely.
    "article"  → known media domain; try to find real URL.
    "homepage" → treat as the project's actual website.
    Note: DuckDuckGo URLs are resolved before this is called.
    """
    if not url:
        return "skip"
    parsed = urlparse(url)
    netloc = parsed.netloc.lower().removeprefix("www.")

    if netloc in _SKIP_DOMAINS:
        return "skip"

    if netloc in _ARTICLE_DOMAINS:
        return "article"

    return "homepage"


# ── Homepage discovery from article pages ─────────────────────────────────────

from html.parser import HTMLParser as _HTMLParser

def _netloc(url):
    """The host part of a URL, or None when the URL will not parse.

    Links come from other people's pages and from free-text fields, and
    urlparse raises on some malformed ones (an unclosed "[" reads as a broken
    IPv6 host). Callers skip a None so one bad link costs only that link.
    """
    if not isinstance(url, str):
        return None
    try:
        return urlparse(url).netloc.lower()
    except ValueError:
        return None


class _LinkExtractor(_HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []  # list of (href, anchor_text)
        self._current_anchor = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attrs_dict = dict(attrs)
            # A bare <a href> gives None, which the link loops cannot use.
            self._current_anchor = attrs_dict.get("href") or ""

    def handle_data(self, data):
        if self._current_anchor is not None:
            self.links.append((self._current_anchor, data.strip()))

    def handle_endtag(self, tag):
        if tag == "a":
            self._current_anchor = None


_SKIP_LINK_DOMAINS = {
    "twitter.com", "x.com", "facebook.com", "instagram.com", "linkedin.com",
    "youtube.com", "tiktok.com", "google.com", "apple.com", "amazon.com",
    "duckduckgo.com", "bing.com",
}
_SKIP_LINK_DOMAINS |= _ARTICLE_DOMAINS


def find_homepage_in_article(article_url):
    """
    Fetch a news article and look for external links that are likely the
    project's actual homepage. Returns a URL string or None.
    """
    try:
        r = get_limited(article_url, timeout=12)
        if r.status_code != 200:
            return None

        article_domain = urlparse(article_url).netloc.lower().removeprefix("www.")
        parser = _LinkExtractor()
        parser.feed(r.text)

        candidates = []
        for href, text in parser.links:
            if not href.startswith("http"):
                continue
            try:
                parsed_link = urlparse(href)
            except ValueError:
                continue
            link_domain = parsed_link.netloc.lower().removeprefix("www.")

            # Must be a different domain from the article
            if link_domain == article_domain:
                continue
            # Skip known non-project domains
            if link_domain in _SKIP_LINK_DOMAINS:
                continue
            # Skip very long paths (probably deep links, not homepages)
            path_depth = len([p for p in parsed_link.path.strip("/").split("/") if p])
            if path_depth > 3:
                continue

            # Prefer anchor text that suggests it's a project link
            text_lower = text.lower()
            priority = 0
            if any(w in text_lower for w in ("website", "site", "platform", "tool",
                                              "project", "learn more", "visit", "here")):
                priority = 2
            elif path_depth <= 1:
                priority = 1  # short path = likely homepage

            candidates.append((priority, href))

        # Sort by priority descending, then check if alive
        candidates.sort(key=lambda x: -x[0])
        seen = set()
        for _, href in candidates[:10]:
            domain = urlparse(href).netloc.lower()
            if domain in seen:
                continue
            seen.add(domain)
            if check_url_alive(href) is True:
                return href
    except Exception:
        pass
    return None


# ── Individual signal checks ──────────────────────────────────────────────────

# Hosts that serve snapshots rather than a project. Landing on one of these
# means the original did not answer, whatever status code comes back.
#
# This list is closed. Do not extend it with institutional archives, however
# archive-like the hostname reads. Membership requires a parseable snapshot URL
# grammar, because _extract_archive_original() must be able to recover the
# original and re-check it, and a host recognised here without that grammar
# lands in the recognised-but-unparseable state that rules a listing dead
# without a single fetch. Hostnames matching the intuition are also often live
# canonical homes for real items: arXiv, SSRN, Zenodo, archive.org/details.
# A host outside this list that redirects into it is already handled, by the
# effective-URL check in _try_fetch() rather than by name.
ARCHIVE_HOSTS = (
    "web.archive.org", "waybackmachine.org",
    "archive.today", "archive.ph", "archive.is",
    "archive.li", "archive.vn", "archive.md",
)


def is_archive_host(url):
    """True if the URL's host serves archive snapshots."""
    if not url:
        return False
    host = urlparse(url).netloc.lower()
    return any(host == h or host.endswith("." + h) for h in ARCHIVE_HOSTS)


def _extract_archive_original(url):
    """
    Extract the original URL from an archive link, or None.

    web.archive.org/web/20180217125651/http://example.org/  -> http://example.org/
    archive.today/?url=http://example.org/                  -> http://example.org/
    archive.ph/newest/http://example.org/                   -> http://example.org/

    Every archive host recognised by is_archive_host() must be parseable here.
    A host recognised as an archive but not parsed returns None, and the caller
    then rules the listing dead and archived without ever fetching anything,
    which is a confident wrong answer rather than a miss.
    """
    m = re.search(r'(?:web\.archive\.org|waybackmachine\.org)/web/\d+[^/]*/(.+)', url)
    if m:
        return m.group(1)
    q = parse_qs(urlparse(url).query).get("url")
    if q and q[0]:
        return q[0]
    m = re.search(r'archive\.(?:today|ph|is|li|vn|md)/(?:newest/|\d+/)?(https?://.+)', url)
    if m:
        return m.group(1)
    return None


WEBSITE_RETRY_DELAY_S = 2


def _try_fetch(url, attempt=1):
    """
    Attempt a GET and return (is_alive, exception_type).

    A hard connection error is retried once before the site is called dead.
    Resets, DNS blips and handshakes refused to a datacenter IP are transient
    or environmental rather than evidence a site is gone, and a single one of
    them costs a live listing 50 points. Timeouts already return None, so they
    need no retry.
    """
    try:
        r = SESSION.get(url, timeout=10, allow_redirects=True, stream=True)
        r.close()
        # A dead site whose owner points the domain at a snapshot of itself
        # answers 200 from an archive host. Judge the effective URL, not the
        # requested one. A domain that 302s to its own capture from years ago
        # answers 200, so reading the status code alone scores a tombstone as
        # a live site.
        if is_archive_host(r.url) and not is_archive_host(url):
            return False, "redirected_to_archive"
        # Bot-blocking responses are indeterminate — don't treat as dead
        if r.status_code in (403, 429):
            return None, "blocked"
        return (200 <= r.status_code < 400), None
    except requests.exceptions.SSLError:
        return True, None   # broken SSL but site exists
    except requests.exceptions.Timeout:
        return None, "timeout"
    except requests.exceptions.TooManyRedirects:
        return None, "redirects"
    except Exception:
        if attempt == 1:
            time.sleep(WEBSITE_RETRY_DELAY_S)
            return _try_fetch(url, attempt=2)
        return False, "error"


def check_website(url):
    """
    Returns (is_alive: bool | None, is_archived: bool, reason: str | None).

    For web archive URLs, tries the original URL first; only treats as
    archived/dead if the original URL also fails.
    None means we couldn't determine (timeout / network error).

    `reason` carries _try_fetch()'s word for why, and the one that matters is
    "blocked": a 403 or 429 is a wall in front of the page, not a fact about
    the project, and a browser gets past most of them. A timeout is not the
    same thing and reading it the same way would send us to render sites that
    are simply slow.
    """
    if not url:
        return None, False, None

    is_archive_url = is_archive_host(url)

    if is_archive_url:
        original = _extract_archive_original(url)
        if original:
            _log(f"    website  → archive URL, trying original: {original[:60]}")
            alive, why = _try_fetch(original)
            if alive is True:
                return True, False, None   # original site is live — not archived
            if alive is None:
                return None, True, why     # couldn't determine
        # Original is down or couldn't be extracted — genuinely archived
        return False, True, None

    alive, why = _try_fetch(url)
    return alive, False, why


# No archive snapshot is looked up here. Picking a snapshot belongs to the curator's dead-link triage, which chooses the one
# nearest the project's last known activity rather than the newest (the newest is
# often already a parked-domain page) and rate-limits itself to Wayback's ~15
# requests/minute.


# ── Telling a dead project from a moved page ──────────────────────────────────
#
# A failed fetch is not one finding, it is several, and they call for opposite
# rulings. The host not resolving at all means the thing is gone. The listed
# page answering 404 while its own host answers fine means the page moved and
# the organisation carried on, which the codebook calls a relink and which is
# the commonest case of the two. Scoring both as "website did not respond" and
# subtracting 50 buries the difference, and the relink cases are exactly the
# listings most worth keeping, since only the link is stale.

RELINK_PENALTY = 15   # the listed page is gone, but the site it sat on is not


# Public resolvers asked over HTTPS when the local lookup finds nothing. The
# machine running the check has its own resolver, and it can fail on a zone
# that resolves everywhere else, and reading that as a vanished host would
# score a live site as gone. HTTPS rather than
# port 53, because port 53 is the thing most often filtered on a CI runner.
DOH_RESOLVERS = (
    ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
    ("https://dns.google/resolve", {}),
)
DOH_TIMEOUT_S = 8


def _doh_resolves(host):
    """
    True when a public resolver finds an address, False when every one that
    answered says the name has none, None when none of them could be asked.
    """
    said_no = False
    for endpoint, headers in DOH_RESOLVERS:
        try:
            r = SESSION.get(endpoint, params={"name": host, "type": "A"},
                            headers=headers, timeout=DOH_TIMEOUT_S)
            if r.status_code != 200:
                continue
            data = r.json()
        except Exception:
            continue
        if data.get("Status") == 0 and any(a.get("type") in (1, 28, 5)
                                           for a in data.get("Answer") or []):
            return True
        if data.get("Status") in (0, 3):     # NOERROR with no address, or NXDOMAIN
            said_no = True
    return False if said_no else None


def host_resolves(url, timeout=None):
    """
    False only when the hostname genuinely does not resolve.

    With `timeout`, the lookup runs on a daemon thread and is given up after
    that many seconds, or not started when every lookup slot is busy, since request timeouts do not cover it and a
    lookup that hangs can take half a minute. Given up, or failing, the answer
    is None: unknown. The public-resolver check is skipped then, to keep to
    the time.

    A dangling CNAME looks like this: the record exists and points somewhere
    that no longer does, so a lookup succeeds with no address. Any error other
    than "no such host" is treated as unknown rather than absent, since a
    resolver problem is not evidence about the project.

    "No such host" from the local resolver is checked with public resolvers
    before it is believed. If they find the host, the site exists for everyone
    but this machine, and the answer is None: nothing can be said from here.
    """
    host = (urlparse(url).hostname or "").strip()
    if not host:
        return None
    if timeout is not None:
        if not _LOOKUP_SLOTS.acquire(blocking=False):
            return None
        done, result = threading.Event(), {}

        def look():
            try:
                socket.getaddrinfo(host, None)
                result["ok"] = True
            except Exception:
                result["ok"] = False
            finally:
                _LOOKUP_SLOTS.release()
                done.set()
        try:
            threading.Thread(target=look, daemon=True, name="lookup").start()
        except Exception:
            _LOOKUP_SLOTS.release()
            return None
        done.wait(max(timeout, 0))
        return True if result.get("ok") else None
    try:
        socket.getaddrinfo(host, None)
        return True
    except socket.gaierror:
        elsewhere = _doh_resolves(host)
        if elsewhere is True:
            _log(f"    website  → {host} does not resolve here but public DNS finds it; "
                 f"left unjudged")
            return None
        return False if elsewhere is False else None
    except Exception:
        return None


def site_root(url):
    """The scheme and host of a URL, or None when it has no path of its own."""
    p = urlparse(url)
    if not p.netloc or p.path.strip("/") == "":
        return None
    return "%s://%s/" % (p.scheme or "https", p.netloc)


def probe_site(url):
    """
    What a failed fetch actually means.

    Returns (alive, archived, verdict) where verdict is one of:
      "ok"         the listed page answered
      "relink"     the page is gone but its host answers, so the link is stale
                   rather than the project being over
      "no-host"    the hostname does not resolve
      "gone"       the page failed and its host gives nothing better
      "unknown"    nothing could be determined
    """
    alive, archived, why = check_website(url)
    if alive is True:
        return True, archived, "ok"
    if alive is None:
        # A wall is worth another attempt through a browser; a timeout is not.
        return None, archived, "blocked" if why == "blocked" else "unknown"

    resolves = host_resolves(url)
    if resolves is False:
        return False, archived, "no-host"
    if resolves is None:
        # The name could not be settled, most often because it resolves for
        # everyone but the machine running the check. A site that cannot be
        # reached from here is not a site that is gone.
        return None, archived, "unknown"

    root = site_root(url)
    if root:
        root_alive, _, _ = check_website(root)
        if root_alive is True:
            return None, archived, "relink"

    return False, archived, "gone"


class GitHubRateLimited(Exception):
    """
    GitHub refused a call because the rate limit is spent.

    Raised rather than returned so it cannot be mistaken for "this project has
    no repo". Nothing in the scoring path catches it; main() stops the run,
    leaving the current record and the rest of the batch unstamped so they come
    back round on the next run instead of being written up from a failed look.
    """

    def __init__(self, reset_at=None):
        self.reset_at = reset_at
        super().__init__(
            "GitHub rate limit exhausted"
            + (f", resets {reset_at:%H:%M:%S} UTC" if reset_at else "")
        )


def _gh_rate_limited(response):
    """
    True if this refusal is the rate limiter rather than an ordinary denial.

    A 403 also covers a private or blocked repo, which IS a real absence, so
    the status code alone is not enough. GitHub marks the primary limit with
    x-ratelimit-remaining: 0 and a secondary limit with retry-after.
    """
    if response.status_code not in (403, 429):
        return False
    if response.headers.get("x-ratelimit-remaining") == "0":
        return True
    return "retry-after" in response.headers


def _gh_limit_reset(response):
    """When the limit lifts, as a datetime, or None if GitHub didn't say."""
    reset = response.headers.get("x-ratelimit-reset")
    if reset:
        try:
            return datetime.fromtimestamp(int(reset), timezone.utc)
        except (ValueError, OverflowError):
            pass
    retry = response.headers.get("retry-after")
    if retry:
        try:
            return datetime.now(timezone.utc) + timedelta(seconds=int(retry))
        except ValueError:
            pass
    return None


def _gh_get(path, params=None):
    """
    GET a GitHub API path; returns parsed JSON, or None when there is genuinely
    nothing there. Raises GitHubRateLimited when the call was refused over the
    rate limit, which is a fact about the run and not about the project.
    """
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        r = requests.get(f"https://api.github.com{path}", headers=headers,
                         params=params or {}, timeout=10)
    except requests.RequestException:
        return None

    if r.status_code == 200:
        try:
            return r.json()
        except ValueError:
            return None

    # A refusal over the rate limit is not an absence of data. Returning None
    # for both would score the project as having no GitHub activity at all,
    # write that to Airtable, and exit green: an active project can drop from
    # 100/Active to 25/Possibly Inactive purely on when the run hit the ceiling.
    if _gh_rate_limited(r):
        raise GitHubRateLimited(_gh_limit_reset(r))

    return None


FUTURE_GRACE_DAYS = 1


def reject_future(dt):
    """
    Drop a date more than FUTURE_GRACE_DAYS ahead of now.

    Commit dates, RSS pubDates and social post dates are all set by whoever
    published them, so any of the three can land in the future through a wrong
    clock or a deliberate stamp. recency_base_score floors age at 0 days, so a
    future date would score the maximum forever and would also be written to
    Airtable as the last activity date. The grace day absorbs clock skew.
    """
    if dt is None:
        return None
    if (dt - datetime.now(timezone.utc)).days >= FUTURE_GRACE_DAYS:
        return None
    return dt


def _gh_dt(s):
    """Parse a GitHub ISO-8601 timestamp into a timezone-aware datetime."""
    if not s:
        return None
    try:
        return reject_future(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        return None


_GH_MAINTAINER_ROLES = {"OWNER", "MEMBER", "COLLABORATOR"}

# How far back the issue/PR resolution rate is read. The rate has to be
# time-boxed to say anything about now: an all-time closed-to-open ratio never
# decays, so a repo that closed 900 issues between 2015 and 2020 and nothing
# since still scores as well maintained. Six months is long enough that a
# volunteer project going quiet for a summer is not read as abandoned.
ISSUE_RESOLUTION_WINDOW_DAYS = 180

# Below this many items touched inside the window there is not enough tracker
# traffic to read either way, and no adjustment is made. A live two-person
# project with three issues a year would otherwise be marked unattended for
# having nothing to close.
ISSUE_RESOLUTION_MIN_SAMPLE = 5


def _gh_issue_activity(owner, repo):
    """
    Returns (best_date, resolution).

    best_date is the most recent *maintainer* activity on issues/PRs, or None.
    Outsiders filing or commenting on issues doesn't count — a dead repo
    still accumulates those. Counts only:
      - merged PRs (merging needs write access)
      - issues/PRs authored by the owner / org members / collaborators
      - an outsider's issue closed by someone other than its author

    resolution is {"touched": n, "resolved": n} over the items updated inside
    ISSUE_RESOLUTION_WINDOW_DAYS, or None when the sample is too small to read.
    It answers a different question from best_date: not when the tracker was
    last touched, but whether what came in is being dealt with.

    Both come out of the same request, so the resolution rate costs no calls.
    """
    issues = _gh_get(f"/repos/{owner}/{repo}/issues",
                     {"state": "all", "sort": "updated", "direction": "desc", "per_page": 20})
    if not issues:
        return None, None

    window_start = datetime.now(timezone.utc) - timedelta(days=ISSUE_RESOLUTION_WINDOW_DAYS)
    touched = resolved = 0

    dates = []
    outsider_closed = []  # closed, outsider-authored: self-closed or maintainer-closed?
    for it in issues:
        merged_at = _gh_dt((it.get("pull_request") or {}).get("merged_at"))
        closed_at = _gh_dt(it.get("closed_at"))

        # Resolution rate, over the items the window can actually speak about.
        if (upd := _gh_dt(it.get("updated_at"))) and upd >= window_start:
            touched += 1
            ended = merged_at or closed_at
            if ended and ended >= window_start:
                resolved += 1

        if merged_at:
            dates.append(merged_at)
        if it.get("author_association") in _GH_MAINTAINER_ROLES:
            for key in ("created_at", "closed_at"):
                if (dt := _gh_dt(it.get(key))):
                    dates.append(dt)
        elif closed_at:
            outsider_closed.append((closed_at, it))

    # Check who closed the most recent outsider-authored issue, but only if
    # that could improve on what we already have (costs one extra API call).
    if outsider_closed:
        dt, it = max(outsider_closed, key=lambda pair: pair[0])
        if not dates or dt > max(dates):
            detail = _gh_get(f"/repos/{owner}/{repo}/issues/{it.get('number')}")
            closed_by = ((detail or {}).get("closed_by") or {}).get("login")
            author    = (it.get("user") or {}).get("login")
            if closed_by and closed_by != author:
                dates.append(dt)

    resolution = ({"touched": touched, "resolved": resolved}
                  if touched >= ISSUE_RESOLUTION_MIN_SAMPLE else None)
    return (max(dates) if dates else None), resolution


def _check_github_repo(owner, repo):
    """
    Gather activity signals for one repo. Returns a dict:
        best_date  – most recent across all signals (or None)
        archived   – repo is archived (read-only)
        dates      – {signal: datetime} for push / release / commit / issue_pr
        resolution – recent issue/PR resolution counts, or None
    or None if the repo can't be fetched.
    """
    info = _gh_get(f"/repos/{owner}/{repo}")
    if info is None:
        return None

    dates = {}
    if (dt := _gh_dt(info.get("pushed_at"))):
        dates["push"] = dt

    rel = _gh_get(f"/repos/{owner}/{repo}/releases/latest")
    if rel and (dt := _gh_dt(rel.get("published_at"))):
        dates["release"] = dt

    commits = _gh_get(f"/repos/{owner}/{repo}/commits", {"per_page": 1})
    if commits:
        commit_date = (commits[0].get("commit", {}).get("committer") or {}).get("date")
        if (dt := _gh_dt(commit_date)):
            dates["commit"] = dt

    # Issue/PR activity, restricted to signals of maintainer involvement
    issue_date, resolution = _gh_issue_activity(owner, repo)
    if issue_date:
        dates["issue_pr"] = issue_date

    return {
        "best_date":  max(dates.values()) if dates else None,
        "archived":   bool(info.get("archived")),
        "dates":      dates,
        "resolution": resolution,
    }


def check_github(url):
    """
    GitHub activity signals: pushes, releases, commits, issue/PR activity,
    and archived status. Handles repo URLs (github.com/org/repo) and org/user
    profile URLs (checked via their most recently pushed repo).
    Returns the dict from _check_github_repo, or None.
    """
    if not url:
        return None

    parsed = urlparse(url)
    if "github.com" not in parsed.netloc:
        return None

    parts = [p for p in parsed.path.strip("/").split("/") if p]

    if len(parts) >= 2:
        return _check_github_repo(parts[0], re.sub(r"\.git$", "", parts[1]))

    if len(parts) == 1:
        owner = parts[0]
        for entity in ("orgs", "users"):
            repos = _gh_get(f"/{entity}/{owner}/repos",
                            {"sort": "pushed", "per_page": 1})
            if repos:
                name = repos[0].get("name")
                if name:
                    return _check_github_repo(owner, name)
                break

    return None


def check_blog_feed(url):
    """Returns most recent post date as a timezone-aware datetime, or None."""
    return _parse_feed_latest(url) if url else None


def latest_blog_date(stored_feeds, website_url, url_class):
    """
    The newest post date across a project's feeds, or None.

    A stored feed is tried first. When nothing is stored, the homepage is
    searched for one. A stored feed that yields no date is searched from as
    well, because the field often holds the blog's own HTML page rather than
    its feed: /blog/ parses to no entries, while the page itself advertises
    the real feed.
    """
    stored = list(filter(None, stored_feeds or []))
    feeds  = list(stored)
    if not feeds and website_url and url_class == "homepage":
        auto_feed = discover_feed_url(website_url)
        if auto_feed:
            _log(f"    blog     → auto-discovered feed: {auto_feed}")
            feeds = [auto_feed]

    def newest(urls, best):
        for feed_url in urls:
            d = reject_future(check_blog_feed(feed_url))
            if d and (best is None or d > best):
                best = d
        return best

    blog_date = newest(feeds, None)
    if blog_date is None and stored:
        tried = set(feeds)
        pages = stored + ([website_url] if website_url and url_class == "homepage" else [])
        for page in pages:
            found = discover_feed_url(page)
            if found and found not in tried:
                tried.add(found)
                _log(f"    blog     → stored feed gave no date; found {found}")
                blog_date = newest([found], blog_date)
    return blog_date


def check_url_alive(url):
    """Quick HEAD check. Returns True / False / None (error)."""
    if not url:
        return None
    try:
        r = SESSION.head(url, timeout=5, allow_redirects=True)
        return 200 <= r.status_code < 400
    except Exception:
        return None


def discover_feed_url(website_url):
    """
    Try to find an RSS/Atom feed URL for a site when none is explicitly stored.
    1. Fetch homepage and look for <link rel="alternate" type="application/rss+xml|atom+xml">
    2. Try common feed paths (/feed, /rss, /feed.xml, etc.)
    Returns a feed URL string or None.
    """
    if not website_url:
        return None
    parsed = urlparse(website_url)
    base   = f"{parsed.scheme}://{parsed.netloc}"

    # Step 1: autodiscovery link tag in homepage HTML
    try:
        r = get_limited(website_url)
        if r.status_code == 200:
            # Match <link ... type="application/rss+xml" ... href="..."> in either attribute order
            for pattern in (
                re.compile(r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]+href=["\']([^"\']+)["\']', re.I),
                re.compile(r'<link[^>]+href=["\']([^"\']+)["\'][^>]+type=["\']application/(?:rss|atom)\+xml["\']', re.I),
            ):
                m = pattern.search(r.text)
                if m:
                    href = m.group(1)
                    return href if href.startswith("http") else base + (href if href.startswith("/") else "/" + href)
    except Exception:
        pass

    # Step 2: try common feed paths
    for path in ("/feed", "/rss", "/feed.xml", "/atom.xml", "/rss.xml", "/blog/feed"):
        try:
            url = base + path
            r   = get_limited(url, timeout=8)
            ct  = r.headers.get("content-type", "")
            if r.status_code == 200 and any(s in ct for s in ("xml", "rss", "atom")):
                return url
        except Exception:
            continue

    # Step 3: feedparser fallback for /feed and /rss — handles platforms like
    # Substack where the page is JS-rendered (no autodiscovery link) and the
    # feed endpoint may not return an XML content-type header.
    for path in ("/feed", "/rss"):
        try:
            url = base + path
            r   = get_limited(url, timeout=8)
            if r.status_code == 200:
                feed = feedparser.parse(r.content)
                if feed.entries:
                    return url
        except Exception:
            continue

    return None


def discover_social_links(website_url):
    """
    Fetch website homepage and extract social media profile links.
    Returns a list of URL strings, one per domain (de-duplicated).
    """
    if not website_url:
        return []
    try:
        html, _ = get_page_cached(website_url)
        if not html:
            return []
        parser = _LinkExtractor()
        parser.feed(html)
        found = {}
        for href, _ in parser.links:
            if not href.startswith("http"):
                continue
            if _netloc(href) is None:
                continue
            netloc = _site_host(href)
            if netloc in _SOCIAL_DOMAINS and netloc not in found:
                found[netloc] = href
        return list(found.values())
    except Exception:
        return []




# ── Social recency checkers ───────────────────────────────────────────────────

def _parse_feed_latest(url, extra_headers=None):
    """Fetch a feed URL and return the most recent entry datetime, or None."""
    try:
        headers = dict(extra_headers) if extra_headers else None
        r = get_limited(url, headers=headers)
        if r.status_code != 200:
            return None
        feed   = feedparser.parse(r.content)
        latest = None
        for entry in feed.entries:
            for attr in ("published_parsed", "updated_parsed"):
                t = getattr(entry, attr, None)
                if t:
                    dt = datetime(*t[:6], tzinfo=timezone.utc)
                    if latest is None or dt > latest:
                        latest = dt
        # Fall back to channel-level date (lastBuildDate / updated) if no entry dates
        if latest is None:
            for attr in ("updated_parsed", "published_parsed"):
                t = getattr(feed.feed, attr, None)
                if t:
                    latest = datetime(*t[:6], tzinfo=timezone.utc)
                    break
        return latest
    except Exception:
        return None


def _check_youtube(parsed):
    """Return most recent video date from a YouTube channel, or None."""
    if not YOUTUBE_API_KEY:
        return None
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if not parts:
        return None

    try:
        # Determine how to look up the channel
        if parts[0] == "channel" and len(parts) >= 2:
            chan_params = {"id": parts[1], "part": "contentDetails", "key": YOUTUBE_API_KEY}
        elif parts[0].startswith("@"):
            chan_params = {"forHandle": parts[0][1:], "part": "contentDetails", "key": YOUTUBE_API_KEY}
        elif parts[0] in ("c", "user") and len(parts) >= 2:
            chan_params = {"forUsername": parts[1], "part": "contentDetails", "key": YOUTUBE_API_KEY}
        else:
            return None

        r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                         params=chan_params, timeout=10)
        if r.status_code != 200:
            return None
        items = r.json().get("items", [])
        if not items:
            return None

        uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

        r2 = requests.get("https://www.googleapis.com/youtube/v3/playlistItems",
                          params={"playlistId": uploads_id, "part": "snippet",
                                  "maxResults": 1, "key": YOUTUBE_API_KEY},
                          timeout=10)
        if r2.status_code != 200:
            return None
        items2 = r2.json().get("items", [])
        if not items2:
            return None
        pub = items2[0]["snippet"].get("publishedAt")
        if pub:
            return datetime.fromisoformat(pub.replace("Z", "+00:00"))
    except Exception:
        pass
    return None


def _check_bluesky(path):
    """Return most recent post date from a Bluesky profile, or None."""
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) < 2 or parts[0] != "profile":
        return None
    actor = parts[1]
    try:
        r = requests.get(
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
            params={"actor": actor, "limit": 1},
            timeout=10,
        )
        if r.status_code == 200:
            feed = r.json().get("feed", [])
            if feed:
                indexed_at = feed[0].get("post", {}).get("indexedAt")
                if indexed_at:
                    return datetime.fromisoformat(indexed_at.replace("Z", "+00:00"))
    except Exception:
        pass
    return None


def _check_medium(url, parsed):
    """Return most recent post date from a Medium profile/publication, or None."""
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if parts and parts[0].startswith("@"):
        feed_url = f"https://medium.com/feed/{parts[0]}"
    elif parsed.netloc != "medium.com":
        feed_url = f"{parsed.scheme}://{parsed.netloc}/feed"
    else:
        feed_url = f"https://medium.com/feed/{parsed.path.strip('/')}"
    return _parse_feed_latest(feed_url)


def _check_reddit(parsed):
    """Return most recent post date from a Reddit subreddit or user page, or None."""
    clean_path = parsed.path.rstrip("/")
    feed_url   = f"https://www.reddit.com{clean_path}.rss"
    return _parse_feed_latest(feed_url)


def _check_substack(parsed):
    """Return most recent post date from a Substack newsletter, or None."""
    feed_url = f"{parsed.scheme}://{parsed.netloc}/feed"
    return _parse_feed_latest(feed_url)


def _check_fediverse(url):
    """Return most recent post date from a Mastodon/fediverse profile, or None."""
    feed_url = url.rstrip("/") + ".rss"
    return _parse_feed_latest(feed_url)


# Domains where we know RSS / API isn't available (check alive only)
_NO_DATE_DOMAINS = {
    "twitter.com", "x.com", "facebook.com", "instagram.com",
    "linkedin.com", "tiktok.com", "signal.org",
}

# Regex for fediverse-style /@username paths
_FEDIVERSE_PATH = re.compile(r"/+@[^/]+/?$")


def check_social_recency(url):
    """
    Try to retrieve the most recent post date from a social URL.
    Returns (datetime | None, platform_label: str | None).
    """
    if not url:
        return None, None

    parsed = urlparse(url)
    netloc = parsed.netloc.lower().removeprefix("www.")

    if "youtube.com" in netloc or "youtu.be" in netloc:
        return _check_youtube(parsed), "YouTube"

    if "bsky.app" in netloc:
        return _check_bluesky(parsed.path), "Bluesky"

    if "medium.com" in netloc or netloc.endswith(".medium.com"):
        return _check_medium(url, parsed), "Medium"

    if "reddit.com" in netloc:
        return _check_reddit(parsed), "Reddit"

    if "substack.com" in netloc:
        return _check_substack(parsed), "Substack"

    # Fediverse: any /@username URL on a domain not in the known-no-date list
    if netloc not in _NO_DATE_DOMAINS and _FEDIVERSE_PATH.search(parsed.path):
        return _check_fediverse(url), "Fediverse"

    return None, None


# ── Scoring ───────────────────────────────────────────────────────────────────

# A social page that loads says nothing about whether anything was posted to it,
# so reachability is weak evidence and is capped to a nudge. Uncapped, a live
# homepage and a few loading social pages would carry a listing with no dated
# signal anywhere into Likely Active on nothing but pages existing. Posting
# recency is scored separately by social_recency_score(), which is unaffected.
SOCIAL_REACHABLE_BONUS_MAX = 10

# A listing added to the directory recently, with the launch field filled in, is
# very likely still running whatever dated signals exist for it. Treated as a
# floor rather than a cap: real measured evidence above this still wins.
RECENT_LAUNCH_DAYS  = 274   # ~9 months
RECENT_LAUNCH_SCORE = 60    # lands in the "Likely Active" band
# A launch in the last 90 days is as fresh as any dated signal the scorer reads,
# so it scores the top of the scale.
FRESH_LAUNCH_DAYS   = 90
FRESH_LAUNCH_SCORE  = 100

# A live homepage is only evidence of current work alongside something dated and
# recent. A site that loads while the newest signal is over a year old earns the
# reduced bonus: enough to keep the listing off the dead-site penalty, not enough
# to carry stale work upward. With the full bonus, a blog post from eighteen
# months ago plus a live site would score 55 + 15, exactly on the Active line.
# What a footer copyright naming this year or last is worth: 10 points for this year and 5 for last, on top of
# whatever else was found, and never less than 45. The floor covers a site
# being kept up with nothing dated on it. Templates print the year on sites
# nobody touches, so the points can lift a score that rests on older work, or on
# a recent launch alone, from Likely Active into Active.
COPYRIGHT_FRESH_FLOOR     = 45   # the foot of the "Likely Active" band
COPYRIGHT_FRESH_BONUS     = 10   # this year's
COPYRIGHT_LAST_YEAR_BONUS = 5    # last year's: older, so worth half
# How much of a rendered page's footer text is kept. Matches readable_page()'s
# footer_cap.
RENDERED_FOOTER_CAP       = 800
# Below this, a Last-Modified header is the server's clock rather than the age
# of anything on the page.
LAST_MODIFIED_MIN_AGE_DAYS = 2
# Under this many characters of readable text, a page that answered is a
# JavaScript shell rather than a page. CTFG-curator uses the same threshold in
# maybeRenderThinPage() before it re-reads the page through a browser.
MIN_READABLE_PAGE_CHARS = 200
# How long to wait before re-checking a site that failed, when the failure is
# about to be written as a permanent verdict.
RECHECK_PAUSE_S = 5
# What a listing scores once its own page says it has finished. Matches the cap
# an archive snapshot gets: both are the page telling us the thing is over.
CLOSED_CAP = 10

# Where the finding came from is part of the finding. A wording match is a rule
# anyone can check; a reading is a judgement, and the breakdown says which one
# this was, so a project that disagrees knows exactly what to take up. Written
# here as one sentence with two openings because the same breakdown line is
# rebuilt when a reading is accepted hours later, and two copies of this
# wording would drift.
CLOSURE_SOURCE_WORDING = "The project's own page says"
CLOSURE_SOURCE_READING = "A reading of the project's own page finds"


def closure_sentence(source, phrase, capped=""):
    """The breakdown line for a page that says the thing it describes is over."""
    # The sentence supplies the quotation marks, so a phrase that arrives
    # already quoted must not bring its own. A reading often quotes the page
    # itself, and nesting the two would open the breakdown line on a double
    # quote mark.
    phrase = re.sub(r'^[\s"\u201c\u201d\u00ab\u00bb\u2018\u2019]+|'
                    r'[\s"\u201c\u201d\u00ab\u00bb\u2018\u2019]+$', "", str(phrase or ""))
    phrase = phrase.replace('"', "\u201d")
    return ('%s it has finished ("%s"), so it is not scored on how recently '
            'that page changed%s' % (source, phrase, capped))


WEBSITE_ALIVE_BONUS       = 15
WEBSITE_ALIVE_BONUS_STALE = 5
WEBSITE_BONUS_FRESH_DAYS  = 365


# Whether the issue tracker is being worked, as a tiebreaker on the dated
# signals rather than a score of its own. Worth 5 points and no more, for two
# reasons: it correlates with the issue_pr date that may already have set the
# base score, and it can be inflated without anyone meaning to, by a stale bot
# closing everything untouched for 60 days. Telling a bot's closure from a
# maintainer's costs one API call per issue, which a 200-record batch cannot
# afford, so that false positive is priced in at 5 points instead of chased.
ISSUE_RESOLUTION_BONUS      = 5
ISSUE_RESOLUTION_PENALTY    = 5
ISSUE_RESOLUTION_GOOD_RATIO = 0.5


def issue_resolution_adjustment(resolution):
    """
    Points for how much of the recent issue/PR traffic got resolved, as
    (points, label for the breakdown), for _adjustment() to render. (0, None)
    when there is nothing worth saying: too small a sample, or a middling rate.

    Only a tracker with traffic and nothing closed is penalised. A backlog of
    old issues left open is not evidence of anything on its own, since a
    maintained project that triages carefully carries one and a project that
    runs a stale bot does not.
    """
    if not resolution:
        return 0, None

    touched, resolved = resolution["touched"], resolution["resolved"]
    window = f"{ISSUE_RESOLUTION_WINDOW_DAYS // 30} months"

    if resolved == 0:
        return -ISSUE_RESOLUTION_PENALTY, (
            f"None of the {touched} issues and pull requests active in the last "
            f"{window} were closed")

    if resolved / touched >= ISSUE_RESOLUTION_GOOD_RATIO:
        return ISSUE_RESOLUTION_BONUS, (
            f"{resolved} of the {touched} issues and pull requests active in the "
            f"last {window} were closed or merged")

    return 0, None


# Wording for the public score breakdown. The scorer keeps GitHub sub-signals
# apart because they mean different things to a reader: a release is a decision
# to ship, a push is only that somebody touched the repo.
GH_SIGNAL_LABELS = {
    "push":     "GitHub push",
    "release":  "GitHub release",
    "commit":   "GitHub commit",
    "issue_pr": "GitHub issue and pull request activity",
}


def describe_age(dt, now):
    """Age of a signal in words, for the breakdown shown on the profile page."""
    days = max(0, (now - dt).days)
    if days == 0:  return "today"
    if days == 1:  return "yesterday"
    if days < 60:  return f"{days} days ago"
    if days < 365: return f"{min(11, round(days / 30.44))} months ago"
    years = max(1, round(days / 365.25))
    return f"{years} year{'' if years == 1 else 's'} ago"


def _adjustment(label, nominal, applied):
    """
    One breakdown line, reporting the points actually applied rather than the
    points the rule nominally offers. The two differ whenever the 100 ceiling or
    the 0 floor bites, and a public breakdown whose figures do not add up to its
    own total is worse than no breakdown at all.
    """
    if applied == nominal:
        return f"{label} ({applied:+g})"
    limit = "above 100" if nominal > 0 else "below 0"
    if applied == 0:
        return f"{label} (no change, the score cannot go {limit})"
    return f"{label} ({applied:+g}, because the score cannot go {limit})"


# Types that mean something is still running, whatever else sits on the record.
# Legislation is here on purpose: a law is in force or it is repealed, so it
# takes Active or Inactive like anything else rather than N/A.
ONGOING_TYPES = {
    "project", "organization", "tool or platform", "campaign", "media", "event",
    "network", "program", "space", "publication", "database", "course", "game",
    "legislation",
}


def is_finished_work(project):
    """
    True when this is a finished piece of work rather than something that runs.

    A book or a report does not go stale, so asking how recently it moved is
    the wrong question and the answer is N/A rather than a low score.

    A finished piece of work is only finished when nothing ongoing sits beside
    it. Something typed both Organization and Document is an organization that
    published something, and the organization is still there. Without this the
    rule reads the document and retires the organization.
    """
    names = [str(t).strip().lower() for t in (project.types or [])]
    if any(n in ONGOING_TYPES for n in names):
        return False
    if any("document" in n for n in names):
        return True
    return any(str(f).strip().lower() == "books" for f in (project.formats or []))


def launch_age_days(project, now):
    """
    Days since the project launched, when it carries anything in the "New
    launch?" field and has a launch date in `added`. None otherwise. Negative
    for a launch date still to come. A time up to an hour ahead is clock skew
    and counts as now.
    """
    if not str(project.launch_flag or "").strip():
        return None
    created = project.added
    if not created:
        return None
    try:
        dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    gap = now - dt
    if gap < -timedelta(hours=1):
        return min(gap.days, -1)
    return max(gap.days, 0)


def recently_launched(project, now):
    """
    True when the listing launched in the last RECENT_LAUNCH_DAYS and carries
    anything in the "New launch?" field.

    Distinct from the is_excluded() launch rule, which drops a record from
    scoring entirely and needs both an "x" and a launch date in the current
    year. This is deliberately looser: any non-empty value plus a recent
    createdTime is evidence the project is still there, and evidence is what
    the undated case is short of.
    """
    age = launch_age_days(project, now)
    # A launch date further ahead than FRESH_LAUNCH_DAYS is a plan, not a launch.
    return age is not None and -FRESH_LAUNCH_DAYS <= age <= RECENT_LAUNCH_DAYS


# ── What the page says about itself ───────────────────────────────────────────
#
# Many projects have nothing but a website, so the dates a page states about
# itself are the only dated signal they can offer.
#
# _decode_entities, _clean, meta_content and readable_page are ports of
# CTFG-curator lib/page-fetch.mjs, which already solved the two awkward parts:
# reading a <meta> whichever order its attributes come in, and isolating
# <footer>/<address> from the body. The footer split is what makes a copyright
# line readable — as CTFG-curator's own project-status.mjs puts it, "a year
# anywhere in the page text is the copyright line as often as it is the date of
# the thing", so the year is only trusted where copyright lines actually live.

_NAMED_ENTITIES = {"lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " ",
                   "copy": "\u00a9", "reg": "\u00ae", "mdash": "\u2014",
                   "ndash": "\u2013", "rsquo": "\u2019", "lsquo": "\u2018"}


def _decode_entities(s):
    s = str(s or "")
    s = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), s)
    for name, ch in _NAMED_ENTITIES.items():
        s = s.replace("&%s;" % name, ch)
    return s.replace("&amp;", "&")   # last, so &amp;#39; does not double-decode


def _clean(s):
    return re.sub(r"\s+", " ", _decode_entities(re.sub(r"<[^>]+>", " ", str(s or "")))).strip()


def meta_content(html, prop):
    """
    A <meta> content value by property or name. The tag's attributes are read
    in whatever order and quoting the page uses, so a content="Bob's Widget"
    before its property still counts.
    """
    want = prop.lower()
    for tag in re.findall(r"<meta\b[^>]*>", html or "", re.I):
        attrs = {k.lower(): v1 if v1 or not v2 else v2
                 for k, v1, v2 in re.findall(r'([\w:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', tag)}
        if want in (attrs.get("property", "").lower(), attrs.get("name", "").lower()):
            value = (attrs.get("content") or "").strip()
            if value:
                return _decode_entities(value)
    return None


def readable_page(html, text_cap=12000, footer_cap=800):
    """Strip a page to its own words, keeping the footer separate."""
    stripped = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    stripped = re.sub(r"<style[\s\S]*?</style>", " ", stripped, flags=re.I)
    stripped = re.sub(r"<!--[\s\S]*?-->", " ", stripped)
    stripped = re.sub(r"<nav\b[\s\S]*?</nav>", " ", stripped, flags=re.I)
    footer = "\n".join(
        _clean(m.group(1))
        for m in re.finditer(r"<(?:footer|address)[^>]*>([\s\S]*?)</(?:footer|address)>",
                             stripped, re.I)
    )[:footer_cap]
    return {"footer": footer or None, "text": _clean(stripped)[:text_cap]}


# Month names in the languages this directory actually meets. A date is a
# recency signal whatever language the page is written in, and reading only
# English ones would leave most of the directory's pages with no readable date.
#
# West and South Slavic month names are deliberately absent. They collide
# across languages in the one way that matters: "listopad" is November in
# Polish and October in Croatian, "srpanj" is July in Croatian while Czech
# "srpen" is August, and nothing on the page says which language it is. Finding
# no date is a safe answer and is already handled everywhere downstream. A date
# eleven months out is not, because it is indistinguishable from a real one.
_MONTH_NAMES = {
    1:  "January enero janeiro janvier Januar Jänner gennaio januari januar "
        "tammikuu Ocak ianuarie gener",
    2:  "February febrero fevereiro février Februar febbraio februari februar "
        "helmikuu Şubat februarie febrer",
    3:  "March marzo março mars März marzo maart mars marts maaliskuu Mart "
        "martie març",
    4:  "April abril avril aprile april huhtikuu Nisan aprilie",
    5:  "May mayo maio mai Mai maggio mei maj toukokuu Mayıs mayis maig",
    6:  "June junio junho juin Juni giugno juni kesäkuu Haziran iunie juny",
    7:  "July julio julho juillet Juli luglio juli heinäkuu Temmuz iulie juliol",
    8:  "August agosto agosto août August agosto augustus augusti elokuu "
        "Ağustos august agost",
    9:  "September septiembre setiembre setembro septembre September settembre "
        "syyskuu Eylül septembrie setembre",
    10: "October octubre outubro octobre Oktober ottobre oktober lokakuu Ekim "
        "octombrie octubre",
    11: "November noviembre novembro novembre November novembre marraskuu "
        "Kasım kasim noiembrie novembre",
    12: "December diciembre dezembro décembre Dezember dicembre december "
        "desember joulukuu Aralık aralik decembrie desembre",
}

# Russian and Ukrainian, in the nominative, in the genitive a date uses
# ("7 декабря"), and in their usual abbreviations ("нояб.", "лист."). Cyrillic "листопада" is November in Ukrainian only; the
# Latin-script "listopad" that clashes between Polish and Croatian stays out.
_CYRILLIC_MONTH_NAMES = {
    1:  "январь января січень січня січ",
    2:  "февраль февраля февр лютий лютого лют",
    3:  "март марта березень березня берез",
    4:  "апрель апреля квітень квітня квіт",
    5:  "май мая травень травня трав",
    6:  "июнь июня червень червня черв",
    7:  "июль июля липень липня",
    8:  "август августа серпень серпня серп",
    9:  "сентябрь сентября сент вересень вересня верес",
    10: "октябрь октября жовтень жовтня жовт",
    11: "ноябрь ноября нояб листопад листопада лист",
    12: "декабрь декабря грудень грудня груд",
}
for _i, _names in _CYRILLIC_MONTH_NAMES.items():
    _MONTH_NAMES[_i] += " " + _names

_MONTHS = {}
for _i, _names in _MONTH_NAMES.items():
    for _n in _names.split():
        _MONTHS[_n.lower()] = _i

# Three-letter forms, generated rather than listed, then any that two different
# months both claim is dropped. French "juin" and "juillet" both shorten to
# "jui", and Finnish "marraskuu" collides with every language's March; keeping
# either would turn a date the page states plainly into a wrong one.
_prefixes = {}
for _n, _i in _MONTHS.items():
    if len(_n) > 3:
        _prefixes.setdefault(_n[:3], set()).add(_i)
for _p, _months in _prefixes.items():
    if len(_months) == 1 and _p not in _MONTHS:
        _MONTHS[_p] = next(iter(_months))

# English abbreviations put back by hand, because the rule above drops "mar" to
# protect against Finnish "marraskuu" and "Mar" is the single most common
# abbreviation on the web. No Finnish page writes November as "mar"; Finnish
# abbreviates its months as numbers.
for _abbr, _i in {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                  "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10,
                  "nov": 11, "dec": 12}.items():
    _MONTHS[_abbr] = _i

# Arabic: the Egyptian and Gulf names, the Maghreb ones, and the Levantine
# single-word ones, with and without the hamza. Added after the abbreviations
# above because Arabic does not shorten its month names. Levantine "تشرين" and
# "كانون" each name two months (the first and second Tishreen, Kanun) and only
# the word after them tells which, so they stay out; "آب" is too short to tell
# from an ordinary word.
_ARABIC_MONTH_NAMES = {
    1:  "يناير جانفي",
    2:  "فبراير فيفري شباط",
    3:  "مارس آذار اذار",
    4:  "أبريل ابريل إبريل أفريل افريل نيسان",
    5:  "مايو ماي أيار ايار",
    6:  "يونيو يونيه جوان حزيران",
    7:  "يوليو يوليه جويلية تموز",
    8:  "أغسطس اغسطس أوت اوت",
    9:  "سبتمبر أيلول ايلول",
    10: "أكتوبر اكتوبر",
    11: "نوفمبر",
    12: "ديسمبر",
}
for _i, _names in _ARABIC_MONTH_NAMES.items():
    for _n in _names.split():
        _MONTHS[_n] = _i

# A wrong month is worse than no month, so the table is checked at import rather
# than trusted. Anything that would resolve two ways is a bug in the lists above.
_claims = {}
for _i, _names in list(_MONTH_NAMES.items()) + list(_ARABIC_MONTH_NAMES.items()):
    for _n in _names.split():
        _claims.setdefault(_n.lower(), set()).add(_i)
assert all(len(v) == 1 for v in _claims.values()), "a month name claimed by two months"

# Any Unicode letter, so "février", "März" and "Ağustos" are month names rather
# than gibberish. [A-Za-z] silently truncated every accented name to the run of
# plain letters inside it.
_L = r"[^\W\d_]"

# The day, with whatever a language puts after it: a dot in German and Finnish,
# an ordinal suffix in English, "er" in French, a masculine ordinal in Iberian
# and Italian writing.
_DAY = r"(\d{1,2})(?:\.|st|nd|rd|th|er|º|°|ª)?"
# "16 de septiembre de 2026", "16 di settembre", "16th of March".
_OF = r"(?:\s+(?:de|di|of|d'))?"
# Between the parts: spaces, a dot, or nothing after a dot the day or the month
# already took ("7.DEC.2026"). A hyphen or slash counts only when the same one
# also stands between the month and the year ("07-Dec-2026"): alone, it is a
# range ("Mar 3-Dec 2025", "Jan 2024 - Mar 2025"), and reading across it would
# make a date nobody wrote.
# A month joined to the day by a dot needs a dot before the year too
# (7.DEC.2026), so a numbered heading ("Chapter 3.May 2026") is not a date.
_SEP_DAY = r"(?:(?P<sep>[-/.])|\s+|(?P<dot>(?<=\.)))"
_SEP_YEAR = r"(?(sep)(?P=sep)|(?(dot)(?:\.|(?<=\.))|[,،]?\s+))"
# An Arabic month paired with its Levantine name: "ديسمبر/كانون الأول".
_PAIRED = r"(?:/[\u0600-\u06FF]{2,12}(?:\s+[\u0600-\u06FF]{2,12})?)?"


_AMBIGUOUS_HEAD = re.compile(r"\d[\d./-]*\d")
# A range only when another date follows the dash: "05/12/2026 - 18h00" is a time.
_RANGE_AFTER = re.compile(r"\s*(?:[-–—]|to\b|until\b|bis\b|au\b|al\b|tot\b)\s*"
                          r"(?=\d{1,2}[/.-]\d|\d{1,2}\.?\s*[^\W\d_]{3}|[^\W\d_]{3,}\.?\s+(?:\d{4}|\d{1,2}(?![:h\d]|\.\d))|\d{4})",
                          re.I | re.U)


# Han, kana and Hangul: pages in Chinese, Japanese and Korean, where
# 2026.12.05 is the everyday way to write a date.
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
# Not a release: "v2024.10.12", "2024.10.12 릴리스", "2025.3.1 版本".
_NOT_RELEASE = r"(?!\s*(?:버전|版本|版|リリース|릴리스|릴리즈|(?i:ver(?:sion)?\b|release\b|build\b|v\d)))"
# A full ISO date is a date even before "Release 2.0"; only a CJK version word
# makes it a tag.
_NOT_CJK_RELEASE = r"(?!\s*(?:버전|版本|版|リリース|릴리스|릴리즈))"
# 2026. 12. 7., the Korean way, only on Korean or other CJK text: elsewhere
# "Top 10 of 2025. 1. 2. 3." is a list.
# "Release" also opens press releases ("プレスリリース", "Press release"), so
# only words that mean a version count here.
_VERSION_BEFORE = re.compile(r"(?:버전|版本|第\s*\d+\s*版|릴리스|릴리즈"
                             r"|(?i:\b(?:version|ver\.?|build|v)))\s*[:：]?\s*$")


def _cjk_dates(s):
    """The CJK-style dates in s, leaving out release numbers ("版本 2025.03.01")."""
    for rx in (_CJK_DOTTED, _KO_SPACED):
        for m in re.finditer(rx, s):
            if not _VERSION_BEFORE.search(s[max(0, m.start() - 12):m.start()]):
                yield m


_KO_SPACED = r"(?<![\d.])(\d{4})\.\s(\d{1,2})\.\s(\d{1,2})\.(?!\d)"
_CJK_DOTTED = (r"(?<![A-Za-z\d./-])(\d{4})(?P<s>[./-])(\d{1,2})(?P=s)(\d{1,2})(?![./-]?[0-9A-Za-z])"
               + _NOT_RELEASE)


def _range_follows(s, at):
    """Where the date after a dash at s[at] starts, or None when what follows
    is not a date ("- 20 Dec" and "- 20/06/2026" are; "- Sala 3", "- 9am" not)."""
    m = _RANGE_AFTER.match(s, at)
    if not m:
        return None
    w = re.match(r"[^\W\d_]+", s[m.end():], re.U)
    if w and w.group(0).lower() not in _MONTHS:
        return None
    if re.match(r"\d{1,2}\s*[ap]\.?m\b", s[m.end():], re.I):
        return None
    return m.end()


def _parse_date_loose(raw, now, whole_value=False, cjk=False):
    got = _date_with_pos(raw, now, whole_value, cjk)
    return got[0] if got else None


def _date_with_pos(raw, now, whole_value=False, cjk=False):
    """
    (date, where it starts in the cleaned text, the cleaned text), or None.

    A date from any of the shapes a page states one in, or None.

    The first date written counts, whatever its shape: in a range or a line
    with two dates ("16 September 2026 – 2026-09-20") the first is the one meant.

    whole_value says raw is a tag's whole value (a meta, time or ld+json date),
    where a dotted 2026.12.07 is a date; in running text it is more often a
    release number.

    Rejects anything in the future or before 2000: a page carrying a 1970 epoch
    stamp or a 2031 copyright is stating a template default, not activity.
    """
    s = _clean(raw)[:60]
    if not s:
        return None

    found = _numeric_candidates(s, whole_value)
    if cjk:
        for m in _cjk_dates(s):
            found.append((m.start(), tuple(int(g) for g in m.groups() if g and g.isdigit())))
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})" + _NOT_CJK_RELEASE, s)                       # ISO
    if m:
        found.append((m.start(), tuple(int(g) for g in m.groups())))
    # 2026年12月7日 / 2026년 12월 7일, with the day's own mark: "2026年11月 3件"
    # is a month archive and a count, not a date.
    m = re.search(r"(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]", s)
    if m:
        found.append((m.start(), tuple(int(g) for g in m.groups())))
    # 20 March 2026 / 16. September 2026 / 16 de septiembre de 2026 / 7.DEC.2026
    # Groups: 1 the day, 2 the separator, 3 the empty dot marker, 4 the month,
    # 5 the year.
    for m in re.finditer(r"(?<!\d)%s%s%s(%s{3,12})\.?%s%s%s(\d{4})"
                         % (_DAY, _OF, _SEP_DAY, _L, _PAIRED, _OF, _SEP_YEAR), s, re.U):
        if m.group(4).lower() in _MONTHS:
            found.append((m.start(), (int(m.group(5)), _MONTHS[m.group(4).lower()],
                                      int(m.group(1)))))
    for m in re.finditer(r"(%s{3,12})\.?\s+(\d{1,2}),?\s+(\d{4})" % _L, s, re.U):  # March 20, 2026
        if m.group(1).lower() in _MONTHS:
            found.append((m.start(), (int(m.group(3)), _MONTHS[m.group(1).lower()],
                                      int(m.group(2)))))
    # The earliest date written. A numeric date that could be either day or
    # month first (12/05/2026) gives way to the next date, unless it opens a
    # range whose end that next date is. A future or impossible first date
    # gives no date: the next one may be an older date the label never meant.
    if cjk:
        # On CJK pages a version number comes in every year-first shape
        # ("版本：2025/03/01", "2025-03-01-beta"), so all of them get the check.
        found = [f for f in found
                 if not _VERSION_BEFORE.search(s[max(0, f[0] - 12):f[0]])
                 and not re.match(r"\d{4}[./-]\d{1,2}[./-]\d{1,2}-[A-Za-z]", s[f[0]:])]
    found.sort(key=lambda f: f[0])
    while found:
        pos, ymd = found[0]
        try:
            dt = datetime(*ymd, tzinfo=timezone.utc) if ymd else None
        except ValueError:
            dt = None
        if dt:
            break
        head = _AMBIGUOUS_HEAD.match(s, pos)
        end = _range_follows(s, head.end()) if head else None
        if end is not None and len(found) > 1 and found[1][0] == end:
            # A range whose end is the next date: a readable end would be the
            # wrong date to report, and an unreadable one goes with its start.
            if found[1][1]:
                return None
            found.pop(0)
        found.pop(0)
    if not found:
        return None
    if dt > now + timedelta(days=1) or dt.year < 2000:
        return None
    return dt, pos, s


_YEAR_FIRST = (r"(?<![A-Za-z\d.,/-])(\d{4})"
               r"(?:/(\d{2})/(\d{2})|-(\d{2})-(\d{2})"
               r")"
               r"(?!\d)" + _NOT_CJK_RELEASE)


def _parse_numeric_date(s, whole_value=False):
    """(y, m, d) from the first all-digits date in s, or None."""
    found = _numeric_candidates(s, whole_value)
    return min(found, key=lambda f: f[0])[1] if found else None


def _numeric_candidates(s, whole_value=False):
    """
    (y, m, d) from an all-digits date, or None when the order cannot be known.

    16.09.2026 is read as day first. The dot form is European convention and is
    not written the American way round, so it is safe to read on sight.

    16/09/2026 is not. The slash form is day-first across most of the world and
    month-first in the United States, and 05/06/2026 is a real date in both
    readings, eleven months of error apart. So it is read only when one of the
    first two numbers is over 12 and can therefore only be a day. An ambiguous
    one returns None, which leaves the listing exactly where it would have been
    before any of this existed.
    """
    # The first date written wins, whichever form it takes: in a range or a
    # line with two dates the first is the one the page means
    # ("16/09/2026 – 2026/09/20").
    found = []

    # Year first: 2026/12/07, 2026-12-07, "2026. 12. 7.". No country writes the
    # day before the month after a leading year, so this order is safe. The year
    # must not follow another date's separator, or "01.09.2026 - 05.10.2026"
    # would read its first year as the start of a year-first date.
    for m in re.finditer(_YEAR_FIRST, s):
        y, mo, d = [int(g) for g in m.groups() if g is not None]
        found.append((m.start(), (y, mo, d) if 1 <= mo <= 12 else None))
    # 2026.12.07 or 2026/1/2 only as the whole value, the way a meta or time tag
    # gives it; in running text both are release numbers far more often.
    m = re.fullmatch(r"(\d{4})(?:\.(\d{2})\.(\d{2})|/(\d{1,2})/(\d{1,2}))",
                     s.strip()) if whole_value else None
    if m:
        y, mo, d = [int(g) for g in m.groups() if g is not None]
        found.append((0, (y, mo, d) if 1 <= mo <= 12 else None))

    for m in re.finditer(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", s):
        d, mo, y = (int(g) for g in m.groups())
        found.append((m.start(), (y, mo, d) if 1 <= mo <= 12 else None))

    for m in re.finditer(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", s):
        a, b, y = (int(g) for g in m.groups())
        if a > 12 and 1 <= b <= 12:
            got = (y, b, a)           # first number cannot be a month
        elif b > 12 and 1 <= a <= 12:
            got = (y, a, b)           # second cannot be, so the first is
        else:
            got = None                # both under 13: unknowable, so not read
        found.append((m.start(), got))
    return found


# Where a page states its own date, best evidence first.
_META_DATE_PROPS = ["article:modified_time", "og:updated_time", "article:published_time",
                    "dateModified", "datePublished", "last-modified", "DC.date", "date"]

# The words a page puts in front of its own date, in the languages above. The
# capture is a lookahead so the match itself ends at the keyword. A page that
# prints "Published: 6 January 2026 Last updated: 20 March 2026" as two stacked
# lines collapses to one line of text once the tags are stripped, and a
# consuming capture would swallow the second label with the first date and
# report the older of the two as the page's date.
#
# Longest first, so "last updated" is not matched as "updated" and "última
# atualização" is not matched as "atualizado".
_DATE_LABELS = "|".join([
    r"last\s+updated", r"last\s+modified", r"updated\s+on", r"published\s+on",
    r"published", r"posted", r"updated",
    r"zuletzt\s+aktualisiert", r"veröffentlicht\s+am", r"aktualisiert\s+am",
    r"geändert\s+am", r"veröffentlicht", r"aktualisiert",
    r"derni[èe]re\s+mise\s+[àa]\s+jour", r"mis\s+[àa]\s+jour\s+le",
    r"mis\s+[àa]\s+jour", r"publi[ée]\s+le", r"modifi[ée]\s+le",
    r"[úu]ltima\s+actualizaci[óo]n", r"actualizado\s+el", r"publicado\s+el",
    r"modificado\s+el", r"actualizado", r"publicado",
    r"[úu]ltima\s+atualiza[çc][ãa]o", r"atualizado\s+em", r"publicado\s+em",
    r"ultimo\s+aggiornamento", r"aggiornato\s+il", r"pubblicato\s+il",
    r"laatst\s+bijgewerkt", r"bijgewerkt\s+op", r"gepubliceerd\s+op",
    r"senast\s+uppdaterad", r"uppdaterad(?:es|e)?", r"publicerad(?:es|e)?",
    r"sist\s+oppdatert", r"oppdatert", r"publisert",
    r"senest\s+opdateret", r"opdateret", r"offentliggjort",
    r"p[äa]ivitetty", r"julkaistu",
    r"son\s+g[üu]ncelleme", r"g[üu]ncellendi", r"yay[ıi]nland[ıi]",
    r"ultima\s+actualizare", r"actualizat[ăa]?", r"publicat[ăa]?",
    r"snapshot\s+date", r"snapshot",
    r"последнее\s+обновление", r"дата\s+публикации", r"обновлено", r"опубликовано",
    r"останнє\s+оновлення", r"дата\s+публікації", r"оновлено", r"опубліковано",
    r"更新时间", r"更新時間", r"更新日期", r"发布时间", r"發布時間", r"发布日期",
    r"發佈日期", r"发布于", r"發佈於", r"更新于", r"更新於",
    r"最終更新日時", r"最終更新日", r"最終更新", r"更新日時", r"更新日", r"公開日時",
    r"公開日", r"投稿日時", r"投稿日",
    r"최종\s*수정일", r"수정일", r"게시일", r"작성일", r"등록일", r"업데이트",
    r"آخر\s+تحديث", r"تاريخ\s+النشر", r"نشر\s+في", r"تم\s+التحديث",
])

_GENERIC_LABEL = re.compile(r"snapshot(?:\s+date)?|업데이트", re.I)


_WEEKDAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
             "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
             # Spanish, French, German, Portuguese, Italian, Dutch
             "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
             "lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche",
             "montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag",
             "segunda", "terça", "quarta", "quinta", "sexta", "segunda-feira", "terça-feira",
             "quarta-feira", "quinta-feira", "sexta-feira", "feira",
             "lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica",
             "maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag",
             "lun", "mié", "mer", "jeu", "ven", "sam", "dim", "mo", "di", "mi", "do",
             "fr", "sa", "so", "seg", "ter", "qua", "qui", "sex", "sáb", "dom",
             "gio", "sab", "ma", "wo", "vr", "za", "zo",
             # Norwegian, Danish, Swedish, Finnish, Romanian, Turkish, Indonesian, Polish
             "mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag",
             "måndag", "tisdag", "lördag", "söndag",
             "maanantai", "tiistai", "keskiviikko", "torstai", "perjantai", "lauantai", "sunnuntai",
             "luni", "marți", "marti", "miercuri", "joi", "vineri", "sâmbătă", "sambata", "duminică", "duminica",
             "pazartesi", "salı", "çarşamba", "perşembe", "cuma", "cumartesi", "pazar",
             "senin", "selasa", "rabu", "kamis", "jumat", "sabtu", "minggu",
             "poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela",
             # Arabic, Russian, Ukrainian
             "الأحد", "الاثنين", "الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت",
             "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
             "пн", "вт", "ср", "чт", "пт", "сб", "вс",
             "понеділок", "вівторок", "середа", "четвер", "пʼятниця", "п'ятниця", "субота",
             "неділя", "нд"}


def _words(text):
    """Words, keeping "п'ятниця" and "segunda-feira" whole."""
    return re.findall(r"[^\W\d_]+(?:['ʼ’-][^\W\d_]+)*", text, re.U)


_DATE_FILLERS = {"st", "nd", "rd", "th", "of", "de", "del", "du", "den", "der", "a", "г"}


def _date_leads(text, dt):
    """
    True when the text after a generic label opens with its date: a number or a
    month name first, and no other year ahead of the date's own. "Snapshot
    2019 report, 7 Dec 2026" and "Snapshot of the network, 3 March 2019" fail.
    """
    text = re.sub(r"^[^\w]+", "", text)
    first = re.match(r"[^\W\d_]+(?:['ʼ’-][^\W\d_]+)*", text, re.U)
    if first and first.group(0).lower() in _WEEKDAYS:
        text = re.sub(r"^[.,،\s]+", "", text[first.end():])
        first = re.match(r"[^\W\d_]+(?:['ʼ’-][^\W\d_]+)*", text, re.U)
    if not (text[:1].isdigit() or (first and first.group(0).lower() in _MONTHS)):
        return False
    year = re.search(r"(?<!\d)\d{4}(?!\d)", text)
    if not year or int(year.group(0)) != dt.year:
        return False
    # Only the date's own words before its year: "12 projects tracked since
    # 7 Dec 2026" opens with a number that is not the date.
    words = _words(text[:year.start()])
    return all(w.lower() in _MONTHS or w.lower() in _DATE_FILLERS for w in words)

# A letter of a script that puts spaces between words: a label must not sit
# inside such a word ("Publications"). Chinese, Japanese and Korean labels sit
# inside longer phrases ("页面更新时间") and need no boundary.
_LATIN_LETTER = r"[^\W\d_\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"
# Arabic attaches its conjunctions to the next word ("وتم التحديث").
_LETTER_BEFORE = r"[^\W\d_\u0600-\u06ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"

_TEXT_DATE_RE = re.compile(
    r"(?<!%s)(%s)(?!%s)\s*[:：\-–]?\s*(?=((?:[^\w<\n]{1,3}\s*)?(?:\d|%s)[^<\n|·•]{5,48}))" % (_LETTER_BEFORE, _DATE_LABELS, _LATIN_LETTER, _L),
    re.I | re.U)


def page_date_signals(html, headers, now, text=None):
    """
    Every date the page states about itself, as (datetime, label) pairs.

    `text` replaces the page's own words when they only exist after rendering.
    The markup sources above it still read the static html, which is where
    meta tags and ld+json live whether or not the body was painted by script.
    """
    out = []

    for block in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',
                            html, re.I)[:5]:
        try:
            data = json.loads(block.strip())
        except Exception:
            continue
        stack, seen = [data], 0
        while stack and seen < 200:
            node = stack.pop()
            seen += 1
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                for key in ("dateModified", "datePublished"):
                    dt = _parse_date_loose(node.get(key), now, whole_value=True)
                    if dt:
                        out.append((dt, "the page's own %s" % key))
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))

    for prop in _META_DATE_PROPS:
        dt = _parse_date_loose(meta_content(html, prop), now, whole_value=True)
        if dt:
            out.append((dt, "the page's %s tag" % prop))

    for raw in re.findall(r'<time[^>]+datetime=["\']([^"\']+)["\']', html, re.I)[:20]:
        dt = _parse_date_loose(raw, now, whole_value=True)
        if dt:
            out.append((dt, "a date marked up on the page"))

    words = text if text is not None else readable_page(html)["text"]
    for m in _TEXT_DATE_RE.finditer(words[:4000]):
        cjk = bool(_CJK.search(m.group(1)))
        generic = _GENERIC_LABEL.fullmatch(_clean(m.group(1)))
        after = m.group(2)
        # The other labels read the 32 characters main always read, more only
        # when a weekday opens the date ("miércoles, 16 de septiembre de 2026").
        lead = re.match(r"[^\w]*([^\W\d_]+(?:['ʼ’-][^\W\d_]+)*)([.,،]?)\s*(\d|[^\W\d_]+)?",
                        after, re.U)
        # A full weekday name, or an abbreviation with its dot or comma, right
        # before the day or month: "so far" and "Sat with partners" are words.
        # A full name may be followed by "the" ("Wednesday the 16th of").
        weekday = bool(lead and lead.group(1).lower() in _WEEKDAYS and (
            len(lead.group(1)) > 3
            or (lead.group(2) and lead.group(3)
                and (lead.group(3).isdigit() or lead.group(3).lower() in _MONTHS))))
        if not generic and not weekday:
            after = after[:33 if after[:1].isdigit() or not after[:1].isalpha() else 32]
        dt = _parse_date_loose(after, now, cjk=cjk)
        # A bare "snapshot" or "업데이트" next to today's date is as likely a
        # header clock or a page built on request as a real update, so those
        # two labels get the same today-or-yesterday discard as an unlabelled date.
        # Those two also count only right before a date ("SNAPSHOT 7.DEC.2026"),
        # never a date somewhere in the sentence after them.
        if dt and generic and ((now - dt).days < 2 or not _date_leads(m.group(2), dt)):
            continue
        if dt:
            out.append((dt, 'the page\'s "%s" line' % _clean(m.group(1)).lower()))

    # Last-Modified, but only when it is not simply the server's clock. A page
    # generated per request carries the time of the request, so a page can
    # answer with the current second and score as though the project had been
    # worked on that day. A real static mtime is days or months old; a stamp
    # inside LAST_MODIFIED_MIN_AGE_DAYS says nothing about the content, so it is
    # dropped rather than believed.
    dt = _parse_date_loose((headers or {}).get("Last-Modified"), now)
    if dt and (now - dt).days >= LAST_MODIFIED_MIN_AGE_DAYS:
        out.append((dt, "the server's Last-Modified header"))

    return out


# ── The project's own news, blog and events pages ────────────────────────────
#
# A homepage often carries no date at all while the page one click away lists
# every post with its date, including an old one that shows the blog has
# stopped. So the links a
# homepage gives to its own news, blog, updates and events pages are followed,
# a few of them, and the newest date listed there is a signal like a blog post.

# Path segments and anchor words that name a page of dated items, across the
# languages the directory covers. Matched against the last path segment or the
# anchor text, whole-word, case-insensitively.
_NEWS_WORDS = (
    r"blog|blogs|news|updates|press|newsroom|stories|articles|posts|"
    r"events|event|calendar|announcements|"
    r"noticias|novedades|prensa|eventos|agenda|actualidad|"
    r"not[íi]cias|novidades|imprensa|"
    r"actualit[ée]s|nouvelles|[ée]v[ée]nements|"
    r"nachrichten|neuigkeiten|aktuelles|veranstaltungen|termine|"
    r"notizie|eventi|nieuws|evenementen|nyheter|uutiset|haberler|"
    r"berita|kegiatan|acara|artikel|habari|matukio|"
    r"新闻|消息|活动|動態|お知らせ|ニュース|イベント|活動報告|소식|뉴스|행사"
)
_NEWS_RE = re.compile(r"(?:^|[\W_])(?:%s)(?:$|[\W_])" % _NEWS_WORDS, re.I | re.U)

# Pages followed per record. Each costs one fetch inside the per-record time
# budget, and the first two nearly always include the one that matters.
NEWS_PAGES_MAX = 2

# Distinct dates a page has to list before it counts as a page of dated items.
NEWS_MIN_DATES = 2

# A date with a day, a month name and a year, standing on its own in the text:
# "October 7, 2020", "7 October 2020", "7 de octubre de 2020". An index page
# lists its items like this without a label in front, which is exactly what
# page_date_signals does not read, since on an ordinary page an unlabelled date
# is as likely to be a founding date as a post. On a page of dated items the
# newest one is the signal; an old founding date loses to it by construction.
_BARE_DATE_RE = re.compile(
    r"(?:%s%s\s+%s{3,12}\.?%s%s[,،]?\s+\d{4})|(?:%s{3,12}\.?\s+\d{1,2},?\s+\d{4})"
    % (r"\d{1,2}", r"(?:\.|\s+de|\s+of)?", r"[^\W\d_]", _PAIRED, r"(?:\s+de)?", r"[^\W\d_]")
    # 2026年12月7日 / 2026년 12월 7일
    + r"|(?:\d{4}\s*[年년]\s*\d{1,2}\s*[月월]\s*\d{1,2}\s*[日일])"
    # Year first: 2026/12/07, 2026-12-07, "2026. 12. 7.". Not 2024.04.01 unlabelled:
    # on a releases page that is a version number.
    + r"|(?:(?<![A-Za-z\d.,/-])\d{4}(?:/\d{2}/\d{2}|-\d{2}-\d{2})(?!\d)" + _NOT_CJK_RELEASE + r")"
    # Compact, the same separator on both sides: 7.DEC.2026, 07-Dec-2026, 7/dec/2026
    + r"|(?:(?<!\d)\d{1,2}\.[^\W\d_]{3,12}\.\d{4})"
    + r"|(?:(?<!\d)\d{1,2}-[^\W\d_]{3,12}-\d{4})"
    + r"|(?:(?<!\d)\d{1,2}/[^\W\d_]{3,12}/\d{4})",
    re.U)


def find_news_pages(html, base_url, limit=NEWS_PAGES_MAX):
    """
    Links on the homepage to the site's own news, blog or events pages.

    Same host only: a link out to Medium is a feed or a social account, and is
    already handled as one. Blog and news are preferred to events, since an
    events page can list an annual meeting that says little about the rest.
    """
    if not html:
        return []
    host = urlparse(base_url).netloc.lower().removeprefix("www.")
    parser = _LinkExtractor()
    try:
        parser.feed(html)
    except Exception:
        return []
    found = {}
    for href, text in parser.links:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        # A malformed href (an unclosed "[" reads as a broken IPv6 host) makes
        # urljoin raise. One bad link on a page is skipped, not the page.
        try:
            url = urljoin(base_url, href).split("#")[0]
            parsed = urlparse(url)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower().removeprefix("www.") != host:
            continue
        if re.search(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|jpe?g|png|gif|svg|mp[34])$", parsed.path, re.I):
            continue
        last = [seg for seg in parsed.path.split("/") if seg][-1:] or [""]
        # Anchor text only counts when it is short. A long anchor is usually
        # the organization's own name ("Example Daily News Network")
        # linking to its About page, which lists a founding date, not posts.
        short_text = text if text and len(text.split()) <= 3 else ""
        if not (_NEWS_RE.search(last[0]) or _NEWS_RE.search(short_text)):
            continue
        if url.rstrip("/") == base_url.rstrip("/") or url in found:
            continue
        events = bool(re.search(r"event|agenda|calendar|evento|[ée]v[ée]nement|veranstaltung|termine|acara|イベント|活动|행사", url + " " + (text or ""), re.I))
        found[url] = 1 if events else 0
    return sorted(found, key=lambda u: found[u])[:limit]


def news_page_dates(url, now):
    """(datetime, label) pairs for the dated items one news or events page lists."""
    html, headers = get_page_cached(url)
    if not html:
        return []
    out = [(dt, lbl) for dt, lbl in page_date_signals(html, headers, now)
           if lbl != "the server's Last-Modified header"]
    words = readable_page(html)["text"]
    cjk = len(_CJK.findall(words[:12000])) >= 20
    bare = _BARE_DATE_RE.findall(words[:12000])
    if cjk:
        bare += [m.group(0) for m in _cjk_dates(words[:12000])]
    for raw in bare:
        dt = _parse_date_loose(raw, now, cjk=cjk)
        # Today's date, unlabelled, is a header widget far more often than a
        # post: news templates print the current date above the masthead, and
        # believing it would score every such site as updated this morning.
        if dt and (now - dt).days >= 2:
            out.append((dt, "a dated item"))
    out = [(dt, lbl) for dt, lbl in out if reject_future(dt)]
    # A page of dated items lists more than one. A single date is an About
    # page's founding year or one article's byline, and on its own it is too
    # thin to say when the project was last active.
    if len({dt.date() for dt, _ in out}) < NEWS_MIN_DATES:
        return []
    return out


def latest_news_date(html, base_url, now):
    """The newest date on the site's own news, blog or events pages, and where."""
    best = None
    for url in find_news_pages(html, base_url):
        dates = news_page_dates(url, now)
        if dates:
            dt = max(d for d, _ in dates)
            _log(f"    news     → {url}: newest item {dt:%Y-%m-%d}")
            if best is None or dt > best[0]:
                best = (dt, url)
        else:
            _log(f"    news     → {url}: nothing dated")
    return best


# Where "a while ago" stops meaning likely active. A project silent for longer
# than this has to clear Possibly Inactive on other evidence. The sitemap's age
# limit below is the same eighteen months.
STALE_AFTER_DAYS = 548   # eighteen months


# ── The site's sitemap ────────────────────────────────────────────────────────
#
# A site that prints no date on its homepage often lists one for every page in
# its sitemap. Read only when nothing else dated was found, since it costs up to
# SITEMAP_MAX_FETCHES requests and a dated signal already found is better
# evidence than a file visitors do not read.
#
# Two things make a sitemap date wrong, and both are guarded against. A sitemap
# built on each request stamps every entry with the time of the request, which
# is the same trap as the Last-Modified header, so the same two-day rule
# applies. A sitemap rebuilt by a deploy stamps entries with the build time,
# which says a build ran rather than that anything on the site changed. Such a
# pass (sitemap_newest_entry: one run of stamps on 80% of the entries, or one
# day carrying 1,000 entries and half the file) is set aside as a publish and
# scores like a change the archive saw, never like a page's own date.

SITEMAP_PATHS           = ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml")
SITEMAP_MAX_FETCHES     = 8     # robots.txt included
SITEMAP_MAX_DEPTH       = 2     # an index, and an index inside it
SITEMAP_CHILDREN        = 4     # child sitemaps read from each index
SITEMAP_DEADLINE_S      = 25    # wall clock for the whole search
SITEMAP_TIMEOUT_S       = 8
SITEMAP_STAMP_MIN_COUNT = 5     # entries that must share a timed stamp to call it a build
# A bare date is coarse: a small site whose few pages were all edited on one
# day looks the same as a build. It takes this many entries to call it one.
SITEMAP_DAY_STAMP_MIN_COUNT = 20
SITEMAP_LABEL           = "Newest change listed in the site's sitemap"
SITEMAP_BUILD_LABEL     = "Whole-site publish listed in the site's sitemap"


class SitemapFind(NamedTuple):
    """
    (date, sitemap url, build) from sitemap_date(). build is True when the
    best date is a pass that stamped the site at once (a build pass, as
    sitemap_newest_entry defines one): somebody
    published the site, which says it is kept up and no more, so it scores
    like a change the archive saw rather than like a page's own date.
    """
    date: datetime
    source: str
    build: bool = False
    # With a build, the newest page date the same file listed, when there is
    # one: older than the publish and scoring lower, but still the newest date
    # the site gave for a page, so it is reported as the last activity.
    page_date: datetime | None = None
# The sitemap may lift a listing out of Unknown and never push one down. A
# lastmod up to eighteen months old scores at least 40, and the 5
# a responding site earns brings that to 45, the foot of Likely Active. Older
# dates would land a live site in Possibly Inactive or Inactive on the strength
# of a file visitors do not read, so they count for nothing and the archive
# is asked instead.
SITEMAP_MAX_AGE_DAYS    = STALE_AFTER_DAYS
# A sitemap can list its newest entries last, and a plain
# urlset of 25,000 entries runs to a few megabytes, so it gets a larger cap
# than a page. The deadline still bounds the read.
SITEMAP_MAX_BYTES       = 10_000_000

_SITEMAP_ENTRY_RE = re.compile(r"<(?:\w+:)?(url|sitemap)\b[^>]*>([\s\S]*?)</(?:\w+:)?\1\s*>", re.I)
# The image, video and news extensions put a <loc> of their own inside an
# entry, and one of those can come before the page's own address.
_SITEMAP_LOC_RE   = re.compile(r"<(?!(?:image|video|news|xhtml):)(?:\w+:)?loc\b[^>]*>"
                               r"\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.I)
_SITEMAP_MOD_RE   = re.compile(r"<(?:\w+:)?lastmod\b[^>]*>\s*([^<\s]+)", re.I)
SITEMAP_MAX_TEXT_BYTES = 8_000_000     # unpacked size kept from a .gz sitemap
SITEMAP_BUILD_SHARE    = 0.8           # share of entries on one day that means a build


def _gunzip_prefix(body):
    """
    As much of a gzip body as unpacks, capped at SITEMAP_MAX_TEXT_BYTES.

    The download stops at SITEMAP_MAX_BYTES, so a large .xml.gz can arrive
    cut short. The entries in the part that did arrive are still good, and a
    small file that unpacks to something huge is cut off rather than held.
    """
    try:
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, SITEMAP_MAX_TEXT_BYTES)
    except zlib.error:
        return None


def _sitemap_body(url, deadline):
    """
    (text, final url, root kind) for the sitemap at url, or None when it is
    not one. The final url is where any redirect landed; the kind is
    "urlset" or "sitemapindex".
    """
    if deadline - time.monotonic() <= 1:
        return None
    try:
        r = get_within(url, deadline, SITEMAP_TIMEOUT_S, max_bytes=SITEMAP_MAX_BYTES)
    except Exception:
        return None
    if r.status_code != 200 or not r.content:
        return None
    body = r.content
    if body[:2] == b"\x1f\x8b":
        body = _gunzip_prefix(body)
        if not body:
            return None
    text = body.decode("utf-8", errors="replace")
    # A missing sitemap often answers 200 with the site's own 404 page.
    kind = _sitemap_root(text)
    if kind is None:
        return None
    return text, (r.url or url), kind


# What may come before a sitemap's root element: whitespace, the XML
# declaration, stylesheet and other processing instructions, comments and a
# doctype. A generator's comment can run to thousands of characters.
_XML_PREAMBLE = re.compile(r"\s+|<\?[\s\S]*?\?>|<!--[\s\S]*?-->|<!DOCTYPE[^>]*>", re.I)
_SITEMAP_ROOT = re.compile(r"<(?:\w+:)?(urlset|sitemapindex)\b", re.I)


def _sitemap_root(text):
    """"urlset" or "sitemapindex" for a sitemap's root element, or None for anything else."""
    pos = 1 if text.startswith("\ufeff") else 0
    while True:
        m = _XML_PREAMBLE.match(text, pos)
        if not m or m.end() == pos:
            break
        pos = m.end()
    m = _SITEMAP_ROOT.match(text, pos)
    return m.group(1).lower() if m else None


def parse_sitemap(text, root=None):
    """
    ("index" | "urlset", [(loc, lastmod raw or None), ...]) for a sitemap's
    text. `root` is the root element _sitemap_body() already found, when the
    caller has it.
    """
    root = root if root is not None else _sitemap_root(text)
    kind = "index" if root == "sitemapindex" else "urlset"
    want = "sitemap" if kind == "index" else "url"
    entries = []
    for m in _SITEMAP_ENTRY_RE.finditer(text):
        if m.group(1).lower() != want:
            continue
        loc = _SITEMAP_LOC_RE.search(m.group(2))
        mod = _SITEMAP_MOD_RE.search(m.group(2))
        if loc:
            entries.append((html_unescape(loc.group(1).strip()), mod.group(1).strip() if mod else None))
    return kind, entries


# ISO 639-1 codes, so /ai, /us, /dc or /go, which are sections, are not read
# as a language. /hr is Croatian, but appears more often as a human-resources
# section, so it is left out.
_LANGUAGE_CODES = frozenset("""
ab aa af ak sq am ar an hy as av ae ay az bm ba eu be bn bi bs br bg my ca ch
ce ny zh cv kw co cr cs da dv nl dz en eo et ee fo fj fi fr ff gl ka de el gn
gu ht ha he hz hi ho hu ia ie ga ig ik io is it iu ja jv kl kn kr ks kk km ki
rw ky kv kg ko ku kj la lb lg li ln lo lt lu lv gv mk mg ms ml mt mi mr mh mn
na nv nd ne ng nb nn no ii nr oc oj cu om or os pa pi fa pl ps pt qu rm rn ro
ru sa sc sd se sm sg sr gd sn si sk sl so st es su sw ss sv ta te tg th ti bo
tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa cy wo fy xh yi yo za zu
""".split())


# A language code with any short tail (/en-asia, /ar-gcc): sites name their
# regional homepages with market codes no registry lists.
_LANGUAGE_ROOT = re.compile(r"^/([a-z]{2})(?:[-_][a-z]{2,4})?$", re.I)


def _is_language_root(path):
    """
    A path that is one locale segment and nothing else: /en, /pt-br, /es-419,
    or a language with a regional market code (/en-asia).
    """
    m = re.fullmatch(r"/([^/]+)", path or "")
    if m and _is_locale_segment(m.group(1)):
        return True
    m = _LANGUAGE_ROOT.match(path or "")
    return bool(m) and m.group(1).lower() in _LANGUAGE_CODES


def _path_prefix(url):
    """The listed URL's path, or "" when it is the root of its site."""
    path = (urlparse(url).path or "").rstrip("/")
    # /index.html and its kin name the directory they sit in.
    path = re.sub(r"/(?:index|default)\.\w+$", "", path, flags=re.I)
    # /en or /pt-br is the site's homepage in one language, not a section of
    # it: the sitemap often lists only the default language's pages.
    return "" if _is_language_root(path) else path


def _path_within(path, prefix):
    """
    True when a path sits at or under the listed path, case aside. A listed
    path under a language root (/en/labs/civic) also takes entries under the
    same path without it (/labs/civic), since a sitemap often lists only the
    default language.
    """
    if not prefix:
        return True
    path = path.rstrip("/").lower()
    prefixes = {prefix.lower()}
    segments = [x for x in prefix.lower().split("/") if x]
    if len(segments) > 1 and _is_language_root("/" + segments[0]):
        prefixes.add("/" + "/".join(segments[1:]))
    return any(path == p or path.startswith(p + "/") for p in prefixes)


_TRACKING_PARAM = re.compile(r"^(?:utm_\w+|fbclid|gclid|mc_cid|mc_eid|ref|source)$", re.I)


def _section_word(prefix):
    """The first segment of a listing's path, after a language root: /en/labs/civic → labs."""
    segments = [x for x in prefix.strip("/").lower().split("/") if x]
    if len(segments) > 1 and _is_language_root("/" + segments[0]):
        segments = segments[1:]
    return segments[0] if segments else ""


def _names_section(loc, section):
    """
    True when a child sitemap's address names the listing's section: as a
    whole path segment, or as a whole word of its file name split on - _ and .
    "lab" matches /lab/sitemap.xml and lab-sitemap.xml, not collaboration.xml.
    """
    if not section:
        return False
    segments = [x for x in (urlparse(loc).path or "").lower().split("/") if x]
    if section in segments[:-1]:
        return True
    return bool(segments) and section in re.split(r"[-_.]", segments[-1])


def _hash_route(p):
    """True for a #/ or #!/ route: the page is built in the browser from it."""
    return p.fragment.startswith(("/", "!/"))


def _identifying_query(query):
    """True when a query string picks out the page, not just tags the visit."""
    return any(not _TRACKING_PARAM.match(k)
               for k, _ in parse_qsl(query or "", keep_blank_values=True))


def _site_host(url):
    """A URL's host without a leading www or a default port, for telling one site from another."""
    return _host_key(_netloc(url) or "")


def _host_key(netloc):
    """A netloc without a leading www or a default port, lower case."""
    return re.sub(r":(?:80|443)$", "", netloc.lower()).removeprefix("www.")


# Where a candidate date came from: the project's own evidence, or one of the
# two last resorts.
OWN, SITEMAP, WAYBACK = "own", "sitemap", "wayback"


class Candidate(NamedTuple):
    """One dated signal: its points, its date, how the breakdown names it, and where it came from."""
    score: float
    date: datetime
    label: str
    source: str

    @property
    def own(self):
        """True for evidence the project left itself, not a sitemap's or the archive's."""
        return self.source == OWN
# A whole-site publish from the sitemap. Weighted and reported like WAYBACK.
BUILD = "build"


SITEMAP_PASS_GAP_S = 120   # stamps this close are one generator pass
SITEMAP_PASS_MAX_S = 1800  # and one pass spans no more than half an hour


def _stamp_time(mod):
    """
    A lastmod's time to the second in UTC, or None for a bare date. An offset
    such as +02:00 is applied, so stamps one run wrote in different zones line
    up; a time with no offset is taken as UTC.
    """
    m = re.search(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?(?:\.\d+)?"
                  r"\s*(Z|[+-]\d{2}:?\d{2})?", mod)
    if not m:
        return None
    try:
        t = datetime.strptime("%s %s:%s" % (m.group(1), m.group(2), m.group(3) or "00"),
                              "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    tz = m.group(4)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        t -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return t


_MIDNIGHT = re.compile(r"T00:00(?::00(?:\.0+)?)?\s*(?:Z|[+-]\d{2}:?\d{2})?\s*$", re.I)


def _build_passes(mods):
    """
    One key per lastmod, shared by the stamps one generator pass wrote: ("d",
    day) for a bare date, ("p", n) for a time. Times join a pass while each
    falls within SITEMAP_PASS_GAP_S of the one before, in UTC, so a pass that
    takes minutes to write a large site, or runs across midnight, is still one.
    A pass ends after SITEMAP_PASS_MAX_S, so a day of steady hand edits a
    minute or two apart is not one long pass.
    """
    keys = [None] * len(mods)
    timed = []
    for i, mod in enumerate(mods):
        # A time of exactly midnight, with any offset, is a date written as a
        # timestamp: as coarse as a bare date, and judged like one.
        t = _stamp_time(mod)
        if t is not None and _MIDNIGHT.search(mod):
            # Its day in UTC, the same day _lastmod_date gives it.
            keys[i] = ("d", t.date().isoformat())
        elif t is None:
            m = re.search(r"\d{4}-\d{2}-\d{2}", mod)
            keys[i] = ("d", m.group(0) if m else mod.strip())
        else:
            timed.append((t, i))
    timed.sort()
    n, prev, first = -1, None, None
    for t, i in timed:
        if (prev is None or (t - prev).total_seconds() > SITEMAP_PASS_GAP_S
                or (t - first).total_seconds() > SITEMAP_PASS_MAX_S):
            n += 1
            first = t
        keys[i] = ("p", n)
        prev = t
    return keys


# Pages a CMS creates on install. A date on one says somebody installed the
# site, or touched a page they never replaced, not that the project is kept up.
_CMS_DEFAULT_PAGE = re.compile(
    r"/(?:sample-page|hello-world|hello-world-\d+|uncategorized|category/uncategorized|"
    r"author/admin|blank|blank-\d+|new-page|new-page-\d+|untitled|untitled-\d+|"
    r"blog/hello-world|blog/welcome-to-your-blog|welcome-to-your-blog|"
    r"blog/first-blog-post|example-page|test-page)/?$", re.I)

# A large site restamped in one day is a regeneration even when the stamps
# spread across the day and fall short of SITEMAP_BUILD_SHARE: a community
# platform writing 4,577 entries on one day is the platform, not its members.
SITEMAP_BIG_DAY_MIN   = 1000
SITEMAP_BIG_DAY_SHARE = 0.5


def _lastmod_date(mod, now):
    """
    A lastmod as the day it names, at midnight UTC, or None. Sitemaps write
    ISO 8601, so that is read directly; only an odd shape goes to the loose
    parser, which costs far more per entry on a file of tens of thousands.
    """
    raw = mod.strip()
    d = None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        # The day in UTC, the same as _stamp_time, so a stamp late in the
        # evening west of Greenwich dates the next day there too.
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        d = parsed.date()
    except ValueError:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if m:
            try:
                d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
            except ValueError:
                d = None
    if d is None:
        return _parse_date_loose(mod, now)
    dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    if dt > now + timedelta(days=1) or dt.year < 2000:
        return None
    return dt


def sitemap_newest_entry(entries, now, prefix="", hosts=None, builds=None, deadline=None):
    """
    (date, source) for the newest believable lastmod among a sitemap's entries,
    or None. Entries are (loc, lastmod) or (loc, lastmod, source), where
    source is the sitemap file the entry came from.

    Only entries at or under `prefix` count, so a listing that points deep into
    a large site is dated by its own section rather than by the whole site. And
    only entries on `hosts`: a robots.txt can name a sitemap of another site
    entirely, and that site's changes say nothing about this one.

    A deploy that regenerates the site restamps every generated page with the
    day of the build. When one pass carries SITEMAP_BUILD_SHARE of the entries,
    that pass is set aside, and the entries left over, usually the pages
    somebody edited by hand, date the site. Each pass set aside is added to
    `builds` as (date, source). Parsing stops at `deadline` (time.monotonic()),
    and what was read by then is judged.
    """
    # Build passes are judged on every entry on the site, then the listing's
    # section is picked out: a regeneration stamps the whole file, and a
    # section of a few pages would otherwise slip under every threshold.
    kept = []
    for n, entry in enumerate(entries):
        if deadline is not None and n % 500 == 0 and time.monotonic() >= deadline:
            break
        loc, mod = entry[0], entry[1]
        src = entry[2] if len(entry) > 2 else None
        if not mod:
            continue
        try:
            parts = urlparse(loc)
        except ValueError:
            continue
        if hosts and _host_key(parts.netloc) not in hosts:
            continue
        path = parts.path or ""
        if _CMS_DEFAULT_PAGE.search(path):
            continue
        dt = _lastmod_date(mod, now)
        if dt is not None:
            kept.append((dt, mod, src, _path_within(path, prefix)))
    if not any(ins for _, _, _, ins in kept):
        return None
    raws = _build_passes([m for _, m, _, _ in kept])
    # The server's clock, not a change: dropped before anything else is
    # judged, so one such entry cannot make a real build look old.
    dated = [(dt, key, src, ins) for (dt, _, src, ins), key in zip(kept, raws)
             if (now - dt).days >= LAST_MODIFIED_MIN_AGE_DAYS]

    def set_aside(keep):
        """Drop the entries keep() rejects, noting the newest in-section one as a build."""
        nonlocal dated
        gone = [(d, s) for d, k, s, ins in dated if ins and not keep(d, k)]
        if builds is not None and gone:
            builds.append(max(gone, key=lambda g: g[0]))
        dated = [x for x in dated if keep(x[0], x[1])]

    # A generator that writes one stamp on every entry, a date or a time, says
    # when the file was built, not when anything changed. Below five entries
    # one sitting of edits can look the same, so it is believed.
    def enough(key, n):
        """Enough entries to call a shared stamp a build: more for a bare date."""
        return n >= (SITEMAP_DAY_STAMP_MIN_COUNT if key[0] == "d" else SITEMAP_STAMP_MIN_COUNT)

    if len(set(raws)) == 1 and enough(raws[0], len(raws)):
        set_aside(lambda d, k: False)
        return None
    # Pages edited by hand are not stamped minutes apart in one run. When one
    # pass covers SITEMAP_BUILD_SHARE of the entries, a generator wrote them,
    # so they are set aside even when the pass is the newest thing in the
    # file, and the rest date the site. A bare date shared that widely is the
    # same thing at a coarser grain: a generator that writes only the day.
    if dated:
        stamp, count = Counter(k for _, k, _, _ in dated).most_common(1)[0]
        if enough(stamp, count) and count >= SITEMAP_BUILD_SHARE * len(dated):
            set_aside(lambda d, k: k != stamp)
    if len(dated) >= SITEMAP_BIG_DAY_MIN:
        day, count = Counter(d.date() for d, _, _, _ in dated).most_common(1)[0]
        if count >= SITEMAP_BIG_DAY_MIN and count >= SITEMAP_BIG_DAY_SHARE * len(dated):
            set_aside(lambda d, k: d.date() != day)
    mine = [(d, s) for d, _, s, ins in dated if ins]
    if not mine:
        return None
    return max(mine, key=lambda x: x[0])


def _robots_sitemaps(root, deadline):
    """The sitemap urls robots.txt names, at most three."""
    if deadline - time.monotonic() <= 1:
        return []
    try:
        r = get_within(root + "/robots.txt", deadline, SITEMAP_TIMEOUT_S)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    found = re.findall(r"(?im)^\s*sitemap\s*:\s*(\S+)", r.text[:200_000])
    return [u for u in found if u.lower().startswith(("http://", "https://"))][:3]


def sitemap_date(url, now, deadline=None, landed=None):
    """
    SitemapFind(date, sitemap url, build) for the newest believable change a
    site's sitemap lists for the listed address, or None. `deadline` is a
    time.monotonic() value the search stops at, on top of SITEMAP_DEADLINE_S.
    `landed` is where the listed homepage moved on a trusted move, as
    score_project() works it out once; without it, landed_url() is asked.

    Sitemaps named in robots.txt come first, then the usual addresses. The first
    one that yields a date is the one used: a site that publishes several
    usually publishes the same list under each name. One that yields nothing,
    such as another site's sitemap named in robots.txt, does not end the search.

    Entries count when they are on the listed host or on a host the site
    redirects to, since a site that moved to a new name or to www lists its
    pages under the name it moved to.
    """
    p = urlparse(url)
    if not p.netloc:
        return None
    # A page named by its query or by a #/ route shares its path with every
    # other page of that kind, so no sitemap entry can be told to be this one.
    if _identifying_query(p.query) or _hash_route(p):
        return None
    hosts = {_site_host(url)}
    # The listed address decides which section of the site counts, unless its
    # homepage moved to another host on a trusted move (landed_url): then the
    # site is the new one, and the section is where it landed. Where robots.txt
    # redirects is not trusted: a parked or hijacked robots.txt can land anywhere.
    landed = landed if landed is not None else landed_url(url)
    if landed != url:
        lp = urlparse(landed)
        # The page the site moved to has to be one the sitemap can find too.
        if _identifying_query(lp.query) or _hash_route(lp):
            return None
        hosts.add(_site_host(landed))
        p = lp

    # One rule for the section: a listed front page is the whole site, on
    # whatever host it landed; a listed deeper page is the section it landed
    # in, which is its own path when it did not move.
    prefix = "" if _path_prefix(url) == "" else _path_prefix(landed)
    root = "%s://%s" % (p.scheme or "https", p.netloc)
    deadline = min(time.monotonic() + SITEMAP_DEADLINE_S,
                   deadline if deadline is not None else float("inf"))
    if deadline - time.monotonic() <= 1:
        return None
    # A name lookup is outside every request timeout, so it gets its own limit.
    # A host the homepage fetch already reached has resolved.
    reached = {urlparse(u).hostname for pair in _PAGE_FINAL.items() for u in pair}
    if (p.hostname not in reached
            and host_resolves(root, timeout=min(SITEMAP_TIMEOUT_S, deadline - time.monotonic() - 1))
            is not True):
        _log("    sitemap  → the site's name did not resolve in time")
        return None
    fetches = 1
    tops = _robots_sitemaps(root, deadline)
    tops += [root + s for s in SITEMAP_PATHS if root + s not in tops]

    # Final addresses already read, so one index reached under two names, such
    # as /sitemap.xml redirecting to /sitemap_index.xml, is read once.
    visited = set()
    section = _section_word(prefix)
    for top in tops:
        if fetches >= SITEMAP_MAX_FETCHES:
            break
        if top in visited:
            continue
        fetches += 1
        got = _sitemap_body(top, deadline)
        if got is None:
            continue
        text, final, root_kind = got
        if final in visited:
            continue
        visited.update((top, final))
        # Where the site's own sitemap address redirected is the site too, when
        # it stays within the same registered domain and trusted_move accepts
        # it from the sitemap's address: the same host, www or not, or the
        # apex's own subdomain from a front-page listing. Never a sibling: the
        # project's name on the homepage says nothing about the sibling's
        # list. Never up to a parent host. The page it
        # landed on, not the homepage, is checked for parking. A sitemap
        # robots.txt names on some other host does not make that host this site.
        if (_site_host(top) in hosts
                and _registrable(_site_host(final)) == _registrable(_site_host(top))
                and trusted_move(url, final, check_parked=False, start=top)
                and not _looks_parked(url, final, html=text)):
            hosts.add(_site_host(final))
        # Every entry under one top sitemap is judged together, so a generator
        # pass split across many small child files is still one pass.
        gathered = []
        queue = [(final, text, root_kind, 0)]
        while queue:
            src, body, body_kind, depth = queue.pop(0)
            kind, entries = parse_sitemap(body, body_kind)
            # Some sitemaps list paths rather than full addresses.
            entries = [(urljoin(src, loc), mod) for loc, mod in entries]
            if kind == "urlset":
                gathered.extend((loc, mod, src) for loc, mod in entries)
                continue
            if depth >= SITEMAP_MAX_DEPTH:
                continue
            # Children named for the listing's section first, so a lab's page on
            # a university site reads the lab's sitemap, then the newest-stamped.
            children = sorted(
                (e for e in entries if e[0] not in visited),
                key=lambda e: (_names_section(e[0], section), e[1] or ""),
                reverse=True)
            for loc, _ in children[:SITEMAP_CHILDREN]:
                if fetches >= SITEMAP_MAX_FETCHES:
                    break
                fetches += 1
                child = _sitemap_body(loc, deadline)
                if child is not None and child[1] not in visited:
                    visited.update((loc, child[1]))
                    queue.append((child[1], child[0], child[2], depth + 1))
        builds = []
        newest = sitemap_newest_entry(gathered, now, prefix, hosts, builds, deadline=deadline)
        found = SitemapFind(newest[0], newest[1] or final) if newest else None
        # A top sitemap that dated anything is the site's list. The other
        # names usually serve the same list again, so the search ends here,
        # and an old date is left for the archive to improve on.
        searched_enough = found is not None or bool(builds)
        recent_build = None
        if builds:
            bdt, bsrc = max(builds, key=lambda b: b[0])
            if (now - bdt).days <= WAYBACK_RECENT_CHANGE_DAYS:
                recent_build = SitemapFind(bdt, bsrc or final, build=True)
        if found and (now - found.date).days <= SITEMAP_MAX_AGE_DAYS:
            # A page date 13 to 18 months old scores below a recent publish,
            # so the publish is the better evidence then.
            if (recent_build is not None and wayback_recency_score(recent_build.date, now)
                    > sitemap_recency_score(found.date, now)):
                return recent_build._replace(page_date=found.date)
            # Reported as the file that carried the date, for the breakdown.
            return found
        # A recent publish of the whole site is weaker than a recent page date,
        # and stronger than nothing.
        if recent_build is not None:
            return recent_build
        if searched_enough:
            return None
    return None


# ── What the Wayback Machine saw change ───────────────────────────────────────
#
# The Internet Archive keeps a hash of every capture it makes. When the hash of
# a page changes, its content changed, so the first capture of the current hash
# dates the last change the archive saw. The archive also reaches sites that
# turn this checker away at a bot wall, which is why it is asked at all.
#
# It is weak evidence, weighted like the footer copyright. Many pages change
# their hash on every capture, from a rotating banner, a token in a form or a
# clock in the header, and their "last change" is then only the last capture.
# Those are detected and ignored: when most recent captures each carry a hash
# of their own, the hash measures the page's churn rather than its content.
#
# The archive limits clients to roughly 15 requests a minute, so requests are
# spaced, and a refusal or a stall pauses the archive for the rest of the run
# rather than costing every later record a timeout.

WAYBACK_CDX           = "https://web.archive.org/cdx/search/cdx"
WAYBACK_TIMEOUT_S     = 10
WAYBACK_MIN_CAPTURES  = 4       # distinct days with a real capture, before the hashes mean anything
WAYBACK_TIMEOUTS_TO_PAUSE = 2
WAYBACK_PAUSE_MIN_TIMEOUT_S = 5   # a timeout shorter than this does not count toward the pause
WAYBACK_MAX_CHURN     = 0.5     # share of captures with a new hash that means churn
WAYBACK_MIN_LENGTH    = 400     # record bytes; smaller 200s are bot checks and stubs
WAYBACK_RECENT_CHANGE_DAYS  = 365
WAYBACK_LOOKBACK_DAYS       = 400   # captures asked for: the year, and a little before it
WAYBACK_FALLBACK_DAYS       = 60    # asked for when the archive gives up on the full query
WAYBACK_MIN_INTERVAL_S = 4
WAYBACK_PAUSE_S       = 600
WAYBACK_LABEL         = "Last content change seen by the Wayback Machine"

_wayback_last_call   = 0.0
_wayback_paused_till = 0.0
_wayback_timeouts    = 0


def _note_wayback_failure(why):
    """
    One failed search that had a fair chance. One is the archive being slow;
    WAYBACK_TIMEOUTS_TO_PAUSE in a row is the archive struggling, and every
    later record would wait on it too, so it is left alone for a while.
    """
    global _wayback_timeouts, _wayback_paused_till
    _wayback_timeouts += 1
    if _wayback_timeouts >= WAYBACK_TIMEOUTS_TO_PAUSE:
        _wayback_paused_till = time.monotonic() + WAYBACK_PAUSE_S
        _wayback_timeouts = 0
        _log(f"    wayback  → {why}, twice in a row; not asked again for a while")
    else:
        _log(f"    wayback  → {why}")


def _wayback_get(url, params=None, deadline=None, count_failure=True):
    """
    One request to the archive, spaced and paused as the archive asks, or None
    when it could not be asked or refused.

    A CDX query (with params) that fails or meets a server error pauses the
    archive, since every later record would meet the same. An archived page
    read (no params) goes through get_limited, for its byte cap and deadline,
    and a failure or server error on it only skips that capture: one bad
    capture says nothing about the archive. A 429 pauses either way.

    Both go through get_limited, with the same caps. Given a deadline, the
    request is not started unless the spacing and a two-second request fit,
    and its timeouts are cut to fit what is left.

    Only a failure the archive earned counts toward the pause: a request that
    had at least WAYBACK_PAUSE_MIN_TIMEOUT_S and still got no answer, or a
    server error, on a query the caller does not mean to retry
    (count_failure). A timeout cut shorter than that to fit a deadline says
    nothing about the archive. A 429 pauses whatever the query.
    """
    page = params is None
    global _wayback_last_call, _wayback_paused_till
    now = time.monotonic()
    if now < _wayback_paused_till:
        return None
    wait = max(_wayback_last_call + WAYBACK_MIN_INTERVAL_S - now, 0)
    # A search gets at least WAYBACK_PAUSE_MIN_TIMEOUT_S, so it is started only
    # when that timeout's worst case (three of them and the shortest body
    # deadline) still fits before the deadline. A page read needs a couple of
    # seconds. Either way a skipped request does not count as a failure.
    least = 2 if page else 3 * WAYBACK_PAUSE_MIN_TIMEOUT_S + 0.5
    if deadline is not None and deadline - now - wait < least:
        return None
    if wait > 0:
        time.sleep(wait)
    _wayback_last_call = time.monotonic()
    remaining = None if deadline is None else deadline - time.monotonic()
    timeout = WAYBACK_TIMEOUT_S if remaining is None else request_caps(remaining, WAYBACK_TIMEOUT_S)
    if not page:
        # A search gets at least WAYBACK_PAUSE_MIN_TIMEOUT_S, so an archive that
        # is down is seen to be down even late in a listing's time.
        timeout = max(timeout, WAYBACK_PAUSE_MIN_TIMEOUT_S)
    # A failure counts toward the pause only when the request had a fair
    # chance: a timeout of at least WAYBACK_PAUSE_MIN_TIMEOUT_S.
    full_timeout = timeout >= WAYBACK_PAUSE_MIN_TIMEOUT_S
    if params:
        # doseq, so a list of filters goes out as one filter= each.
        url = url + "?" + urlencode(params, doseq=True)
    try:
        r = get_within(url, deadline, WAYBACK_TIMEOUT_S, timeout=timeout)
    except Exception:
        if not page and count_failure and full_timeout:
            _note_wayback_failure("no answer")
        return None
    if page and r.status_code != 429:
        return r if r.status_code == 200 else None
    if r.status_code >= 500:
        # A server error counts once toward the pause, like a request that got
        # no answer; it takes two in a row.
        if count_failure and full_timeout:
            _note_wayback_failure("server error %d" % r.status_code)
        return None
    global _wayback_timeouts
    _wayback_timeouts = 0
    if r.status_code == 429:
        _wayback_paused_till = time.monotonic() + WAYBACK_PAUSE_S
        _log(f"    wayback  → refused ({r.status_code}); not asked again for a while")
        return None
    if r.status_code != 200:
        return None
    return r


def _cdx(params, deadline=None, count_failure=True):
    """Rows from the CDX API, or None when the archive could not be asked."""
    r = _wayback_get(WAYBACK_CDX, dict(params, output="json"), deadline, count_failure)
    if r is None:
        return None
    # No captures comes back as "[]". An empty body is the archive giving up on
    # a query too heavy for it, which says nothing about the page.
    if not r.text.strip():
        _log("    wayback  → the archive returned nothing for that query")
        return None
    try:
        rows = json.loads(r.text)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    return [row for row in rows[1:] if isinstance(row, list) and len(row) >= 2]


def _cdx_time(ts):
    try:
        return datetime.strptime(str(ts)[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def wayback_change_from_captures(rows, now=None):
    """
    The first capture of the newest content, from (timestamp, digest) rows in
    time order, as (datetime | None, settled, reason). settled is False when
    the newest content already held at the start of the rows, so its first
    capture is earlier than anything here, and the rows can only bound it.

    reason is None when the rows date a change, else why not:
      "few"        fewer than two usable rows
      "noise"      the hash changes on most captures, or flips back to an
                   earlier one, so only the text can date a change. 48 of 60
                   sampled undated listings looked like this in November 2026,
                   from form tokens, rotating banners or alternating versions
      "stale"      given `now`, the capture before the change is older than
                   WAYBACK_RECENT_CHANGE_DAYS, so the change could have come
                   at any point after it
      "unsettled"  unchanged across the rows (the date is the first row's)
    """
    rows = [r for r in rows if _cdx_time(r[0]) is not None]
    if len(rows) < 2:
        return None, True, "few"
    digests = [r[1] for r in rows]
    changes = sum(1 for a, b in zip(digests, digests[1:]) if a != b)
    if changes / (len(rows) - 1) > WAYBACK_MAX_CHURN:
        return None, True, "noise"
    newest = digests[-1]
    i = len(rows) - 1
    while i > 0 and digests[i - 1] == newest:
        i -= 1
    # The current content also showing up earlier, apart from its own run, is
    # a page flipping between versions rather than one that changed.
    if newest in digests[:i]:
        return None, True, "noise"
    if (now is not None and i > 0
            and (now - _cdx_time(rows[i - 1][0])).days > WAYBACK_RECENT_CHANGE_DAYS):
        return None, True, "stale"
    if i == 0:
        return _cdx_time(rows[0][0]), False, "unsettled"
    return _cdx_time(rows[i][0]), True, None


def _real_capture(row):
    """
    False for a row that is not a capture of the page. Rows are (timestamp,
    digest, length, statuscode, mimetype), any of the last three possibly
    missing. A revisit (status "-") is the archive seeing the same content
    again and keeps its digest, so it counts. A 200 that is not HTML, or
    whose compressed record is tiny, is a bot check or a stub. length is the
    size of the archived record, not of the page, so only a very small one is
    dropped: a plain page like info.cern.ch stores about 800 bytes.
    """
    status = row[3] if len(row) > 3 else "200"
    mime = (row[4] if len(row) > 4 else "text/html") or ""
    if status == "-":
        return True
    if status != "200" or (mime and mime not in ("text/html", "application/xhtml+xml", "warc/revisit")):
        return False
    try:
        return int(row[2]) >= WAYBACK_MIN_LENGTH
    except (IndexError, ValueError, TypeError):
        return True


WAYBACK_TEXT_MIN_WORDS      = 10  # distinct words that must differ to call it a change
WAYBACK_TEXT_MIN_PAGE_WORDS = 30  # a capture with fewer is a stub, not the page
WAYBACK_TEXT_FETCHES        = 5   # archived pages read per listing, at most


def _archived_words(ts, target, deadline=None):
    """
    The distinct words of the page as the archive captured it at ts, or None
    when the capture cannot be read or is a bot check. Words only, with no
    digits, so a date or a counter in the page is not a change.
    """
    r = _wayback_get("https://web.archive.org/web/%sid_/http://%s" % (ts, target), None, deadline)
    if r is None:
        return None
    text = readable_page(r.text or "")["text"]
    if looks_like_bot_wall(text):
        return None
    words = set(re.findall(r"[^\W\d_]{3,}", text.lower()))
    return words if len(words) >= WAYBACK_TEXT_MIN_PAGE_WORDS else None


def _text_differs(a, b):
    return len(a ^ b) >= WAYBACK_TEXT_MIN_WORDS


def _archive_time_left(deadline):
    """
    False once there is not time for one more archive request: the spacing
    the archive asks for plus a two-second request, whose timeouts
    _wayback_get cuts to fit. No deadline, no limit.
    """
    if deadline is None:
        return True
    return deadline - time.monotonic() > WAYBACK_MIN_INTERVAL_S + 2


def wayback_text_change(rows, target, now, deadline=None):
    """
    When the page's text last changed within the year, read from the archived
    pages themselves, or None.

    At most WAYBACK_TEXT_FETCHES (five) archived pages are read, four seconds
    apart: the newest capture and the one before it, which must agree, so the
    current text is settled; the capture nearest six months back, and the one
    nearest a year back if the six-month one still reads the same; and the
    capture beside the one that differs, which must agree with it, so the
    earlier text held. The current text must also differ from every earlier
    text read, so a page alternating between two versions dates nothing, and
    so does a carousel or feed that rewrites part of the page on every capture.

    The date returned is the first capture after the last one read with the
    earlier text. No read pins the change closer than that, so the date is the
    earliest the current text can have appeared, and the change can be later.
    """
    recent = [r for r in rows if _cdx_time(r[0]) is not None
              and (now - _cdx_time(r[0])).days <= WAYBACK_RECENT_CHANGE_DAYS]
    if len(recent) < 4:
        return None
    reads, seen = [0], {}

    def read(i):
        if i in seen:
            return seen[i]
        if reads[0] >= WAYBACK_TEXT_FETCHES:
            _log("    wayback  → read limit reached before the text could be dated")
            return None
        if not _archive_time_left(deadline):
            _log("    wayback  → no time left to read the archived page")
            return None
        reads[0] += 1
        seen[i] = _archived_words(recent[i][0], target, deadline=deadline)
        if seen[i] is None:
            _log(f"    wayback  → the capture of {recent[i][0][:8]} could not be read")
        return seen[i]

    def nearest(days, below):
        """Index of the capture nearest `days` ago, older than index `below`."""
        return min(range(below),
                   key=lambda k: abs((now - _cdx_time(recent[k][0])).days - days))

    newest = len(recent) - 1
    current = read(newest)
    if current is None:
        return None
    settled = read(newest - 1)
    if settled is None:
        return None
    if _text_differs(settled, current):
        _log("    wayback  → the newest text is not settled yet; not dated")
        return None
    diff = None
    tried = set()
    for days in (182, WAYBACK_RECENT_CHANGE_DAYS):
        k = nearest(days, newest - 1)
        if k in tried:
            continue
        tried.add(k)
        words = read(k)
        if words is None:
            # An unreadable six-month capture leaves the year-old one to try.
            continue
        if _text_differs(words, current):
            diff, diff_words = k, words
            break
    if diff is None:
        return None
    # The earlier text has to have held for two captures: the one before the
    # differing capture, or, at the start of the year, the one after it.
    partner = diff - 1 if diff > 0 else (diff + 1 if diff + 1 < newest - 1 else None)
    if partner is None:
        _log("    wayback  → no second capture of the earlier text within the year")
        return None
    partner_words = read(partner)
    if partner_words is None:
        return None
    if _text_differs(partner_words, diff_words):
        _log("    wayback  → the page's text changes on every capture; not dated")
        return None
    # Every earlier text read must differ from the current one: a page that
    # goes back to an earlier version is alternating, not changing.
    if any(not _text_differs(w, current) for k, w in seen.items() if k <= max(diff, partner) and w):
        _log("    wayback  → the page returns to an earlier text; not dated")
        return None
    last_old = max(diff, partner)
    return _cdx_time(recent[last_old + 1][0])


def wayback_change_date(url, now=None, deadline=None, landed=None):
    """
    When the Wayback Machine last saw the page at url change, or None.
    `deadline` is a time.monotonic() value no archive request starts after.

    Only a change within WAYBACK_RECENT_CHANGE_DAYS is returned. The archive
    is evidence that somebody is keeping a page up, and too weak to be the
    evidence that somebody has stopped: an old change date would push a
    listing down on the strength of when the archive happened to look.
    """
    now = now or datetime.now(timezone.utc)
    if _hash_route(urlparse(url)):
        # A #/ route is built in the browser, so every capture is the same shell.
        return None
    # The page the site now serves, where the listed address redirects to it.
    landed = landed if landed is not None else landed_url(url)
    p = urlparse(landed)
    if not p.netloc or _hash_route(p):
        return None
    target = p.netloc + (p.path or "/")
    if _identifying_query(p.query):
        target += "?" + p.query
    if not _archive_time_left(deadline):
        _log("    wayback  → no time left for this listing")
        return None
    # Revisits (status "-") are kept: they say the content had not changed.
    base = {"url": target, "fl": "timestamp,digest,length,statuscode,mimetype",
            # Only real captures of the page and revisits of one, so the
            # one-a-day collapse keeps the first real capture of each day.
            "filter": ["statuscode:(200|-)",
                       "mimetype:(text/html|application/xhtml\\+xml|warc/revisit)"]}
    # One capture a day over the last WAYBACK_LOOKBACK_DAYS, so a page captured
    # many times a day still has captures six months and a year back in reach.
    since = (now - timedelta(days=WAYBACK_LOOKBACK_DAYS)).strftime("%Y%m%d")
    query = dict(base, fastLatest="true", collapse="timestamp:8", **{"from": since})
    # The year-long query failing does not count toward the pause: the shorter
    # one below is still to be asked.
    rows = _cdx(dict(query, limit=-(WAYBACK_LOOKBACK_DAYS + 10)), deadline=deadline,
                count_failure=False)
    if rows is None and time.monotonic() >= _wayback_paused_till:
        # A heavily archived page can make the year-long query time out inside
        # the archive. The latest WAYBACK_FALLBACK_DAYS days still date a
        # recent change, though a capture a year back is then out of reach.
        rows = _cdx(dict(query, limit=-WAYBACK_FALLBACK_DAYS), deadline=deadline)
        # Sixty days cannot show a capture six months or a year back, so the
        # text comparison, which needs them, is not tried on these rows.
        short_window = True
    else:
        short_window = False
    if not rows:
        return None
    # Every day of the window is kept, so the six-month and one-year captures
    # and the hash check see the whole year, not only the last few weeks.
    rows = sorted((r for r in rows if _real_capture(r)), key=lambda r: r[0])
    # The query asks for one capture a day, so the count is of distinct days.
    if len({r[0][:8] for r in rows}) < WAYBACK_MIN_CAPTURES:
        _log("    wayback  → too few captures of the page to judge")
        return None
    dt, settled, reason = wayback_change_from_captures(rows, now)
    # The text is compared only on a homepage. A deep page on an institution's
    # site carries the institution's news box, so its text changes with the
    # host's news, not with the listing. Deep pages keep to the hashes.
    # Both the listed address and the page actually read have to be a homepage:
    # a homepage that redirects into a deep page reads that page's news box.
    def is_home(u):
        return _path_prefix(u) == "" and not _identifying_query(urlparse(u).query)
    homepage = is_home(url) and is_home(landed)
    if reason == "noise" and homepage and not short_window:
        dt = wayback_text_change(rows, target, now, deadline)
        if dt is None:
            _log("    wayback  → the page's text did not change within the year, "
                 "or could not be read")
            return None
        _log(f"    wayback  → text changed; current text first captured {dt:%Y-%m-%d}")
        return reject_future(dt)
    if dt is None:
        _log({"few": "    wayback  → too few captures",
              "noise": "    wayback  → the hash changes on most captures, and a deep "
                       "page's text is not compared",
              "stale": "    wayback  → the archive did not look for a year before "
                       "the change"}.get(reason, "    wayback  → no date"))
        return None
    if not settled:
        # Unchanged across the whole window: the change is somewhere before
        # it, which is only a bound, and an old one at that.
        _log("    wayback  → no change in the recent captures")
        return None
    if (now - dt).days > WAYBACK_RECENT_CHANGE_DAYS:
        _log(f"    wayback  → last change {dt:%Y-%m-%d}, too old to count")
        return None
    return reject_future(dt)


def wayback_recency_score(dt, now):
    """
    45 for a change the Wayback Machine saw within the last year, else 0.

    45 is the footer copyright's floor: a page seen to change this year is a
    page somebody is keeping up, and no more than that. It never counts toward
    the website bonus, so a live site with a social account tops out in Likely
    Active on this evidence alone.
    """
    if dt is None or (now - dt).days > WAYBACK_RECENT_CHANGE_DAYS:
        return 0
    return COPYRIGHT_FRESH_FLOOR


def footer_copyright_year(html, rendered_footer=None):
    """
    The newest year in a copyright line in the footer, or None.

    Only the footer, and only next to a copyright mark. A bare year in body text
    is as likely to be a citation as a sign of life, and this is weak enough
    evidence already.

    `rendered_footer` is the text of the footer a browser painted, for a shell
    whose footer only exists once its JavaScript runs. A shell's static footer
    can carry an old year the script replaces, so the newer of the two wins.
    """
    html_footer = (readable_page(html) or {}).get("footer") if html else None
    years = [_copyright_year_in(html_footer),
             _copyright_year_in(rendered_footer, rendered=True)]
    years = [y for y in years if y is not None]
    return max(years) if years else None


# Map widgets paint their providers' marks with the current year at the foot of
# the page ("Map data ©2026 Google"), on a site nobody maintains as readily as
# on one somebody does. On a rendered page, a mark whose whole owner is one of
# these is the map's, not the site's. The owner has to be the provider's name
# and nothing more, so "Here Now Collective" and "Built on Google Sites" still
# count. A static <footer> is the site's own markup and is not checked.
_MAP_PROVIDER = (r"(?:google|mapbox|openstreetmap|osm|here|esri|carto|maxar|tomtom|leaflet|"
                 r"maptiler|stadia|thunderforest|bing|microsoft|apple|inegi)"
                 r"(?:\s+(?:contributors|inc|llc|technologies|corporation))?")
# The provider names that are only ever a map's. The rest (Google, HERE, Apple,
# Microsoft, Bing, OSM) are as likely to be a site's own name, and are read as a
# map's credit only next to map wording.
_MAP_PROVIDER_ONLY = (r"(?:mapbox|openstreetmap|esri|carto|maxar|tomtom|leaflet|maptiler|"
                      r"stadia|thunderforest|inegi)"
                      r"(?:\s+(?:contributors|inc|llc|technologies|corporation))?")
# The agencies an ArcGIS credit names after Esri ("Esri, HERE, Garmin, USGS").
_MAP_AGENCY = (r"|garmin|usgs|noaa|nasa|fao|meti|epa|nps|nga|geotechnologies|"
               r"intermap|increment p|geobase|kadaster|ign|ordnance survey")
_MAP_LINK = (r"(?:terms(?: of use)?|legal|privacy|improve this map|report a map error|"
             r"keyboard shortcuts|feedback|t[eé]rminos(?: y condiciones)?|termos|conditions|"
             r"nutzungsbedingungen|informar un error(?: en el mapa)?|signaler une erreur)")
_MAP_COCREDITS = r"(?:\s*[,/&]\s*(?:" + _MAP_PROVIDER + _MAP_AGENCY + r"))*"
MAP_ATTRIBUTION_RE = re.compile(
    # A map-only provider first, then any co-credits: other providers, or the
    # agencies ArcGIS credits.
    r"^\W*" + _MAP_PROVIDER_ONLY + _MAP_COCREDITS +
    # Then nothing, or only the links a map widget prints after its credit.
    r"(?:(?:\W+" + _MAP_LINK + r")*\W*$"
    # Or, with more footer text after it, links a site's own name would not
    # carry: two of them, or one of several words.
    r"|(?:\W+" + _MAP_LINK + r"\b){2}|\W+(?:terms of use|keyboard shortcuts|"
    r"t[eé]rminos y condiciones)\b)"
    # Any provider, ambiguous ones included, next to wording only a map prints.
    r"|^\W*" + _MAP_PROVIDER + _MAP_COCREDITS + r"(?:\W+" + _MAP_LINK + r")*?"
    r"\W+(?:improve this map|report a map error|"
    r"informar un error en el mapa|signaler une erreur)\b", re.I)
# The words a map widget prints before its mark ("Map data ©2026 Google").
MAP_CREDIT_LEAD_RE = re.compile(
    r"(?:map data|datos (?:del|de) mapas?|dados (?:do|de) mapas?|"
    r"donn[ée]es cartographiques|kartendaten)\W*$", re.I)


def _copyright_year_in(footer, rendered=False):
    """
    The newest year next to a copyright mark in `footer`. On `rendered` text,
    marks that belong to a map widget are skipped.
    """
    if not footer:
        return None
    years = []
    # In rendered prose "(c)" is as often a list letter as a copyright mark.
    mark = r"(?:©|copyright)" if rendered else r"(?:©|\(c\)|copyright)"
    for m in re.finditer(mark + r"[^0-9]{0,20}((?:19|20)\d{2})"
                         r"(?:\s*[-–—]\s*((?:19|20)\d{2}))?", footer, re.I):
        # The owner follows the year; "Map data" comes just before the mark.
        if rendered:
            window = footer[m.end():m.end() + 60]
            if m.end() + 60 < len(footer):
                window = window.rsplit(" ", 1)[0]   # no half word at the cut
            owner = re.split(r"©|\(c\)|\|", window, flags=re.I)[0]
            between = footer[m.start():m.start(1)]
            between = re.sub(r"^(?:©|\(c\)|copyright)", "", between, flags=re.I)
            lead = re.split(r"©|\d{4}|\|", footer[max(0, m.start() - 25):m.start()])[-1]
            if (MAP_ATTRIBUTION_RE.search(owner) or MAP_ATTRIBUTION_RE.search(between)
                    or MAP_CREDIT_LEAD_RE.search(lead)):
                continue
        # Next year is a site rolling over early or a time zone ahead of UTC,
        # and reads as this year. Anything later is a placeholder, and would
        # hide this year's mark if it were kept.
        this_year = datetime.now(timezone.utc).year
        years.extend(min(int(g), this_year) for g in m.groups()
                     if g and int(g) <= this_year + 1)
    return max(years) if years else None


# ── Reading a page that builds itself in the browser ──────────────────────────
#
# Roughly a tenth of reachable project sites serve a shell to a plain fetch and
# paint everything that matters after the JavaScript runs, sometimes including
# a notice that the project has closed. Those pages are
# re-read through a real browser, and only those: rendering every page would
# multiply the run for no gain on the nine in ten that are already readable.
#
# Ported from CTFG-curator server.js (renderPageText / maybeRenderThinPage),
# including the resource blocking, the bounded networkidle wait and the settle
# afterwards. Everything here fails soft: no Playwright, no browser, a crash
# mid-render: all return None and leave the listing recorded as unread.

RENDER_THIN_PAGES = os.environ.get("RENDER_THIN_PAGES", "1") != "0"
RENDER_GOTO_MS    = 15_000
RENDER_SETTLE_MS  = 2_500
RENDER_TEXT_CAP   = 12_000

# Headless Chromium says so in its own User-Agent, and a great many WAFs refuse
# on that string alone. Measured on 20 sites that each returned 403 to a plain
# fetch: with Playwright's default User-Agent, 6 of 20 rendered real content;
# with this one, 13 of 20. The only difference is not announcing ourselves as a
# headless browser. Nothing else here is disguised, the crawler is not pretending
# to be a person, and a site that still says no is left alone.
RENDER_USER_AGENT = os.environ.get(
    "RENDER_USER_AGENT",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")

# The wall's own words. A challenge page is not short: the five that stayed
# blocked in that test rendered between 256 and 686 characters, all of it above
# MIN_READABLE_PAGE_CHARS, so length cannot tell a wall from a page. Reading one
# as the project's own text would score Cloudflare's copyright year and
# Cloudflare's wording as the project's.
_BOT_WALL_RE = re.compile(
    r"just a moment|checking your browser|enable javascript and cookies|"
    r"verify (?:you are human|yourself)|are you a robot|access denied|"
    r"attention required|performing security verification|"
    r"you have been blocked|unusual traffic|ddos protection|"
    r"request unsuccessful|pardon our interruption|"
    r"security service to protect|complete the security check", re.I)


def looks_like_bot_wall(text):
    """True when the rendered text is the challenge page rather than the site."""
    return bool(text) and bool(_BOT_WALL_RE.search(text[:1500]))

_BROWSER = None
_BROWSER_FAILED = False
_PLAYWRIGHT = None

# Matched against the HOST, never the whole URL. A path-wide match blocked a
# first-party bundle chunk that happened to be named analytics.js, and the app
# it belonged to then rendered nothing at all — a page that reads as empty for
# the same reason a dead site does.
_RENDER_BLOCKED_HOSTS = re.compile(
    r"(?:^|\.)(?:googletagmanager\.com|google-analytics\.com|analytics\.google\.com|"
    r"hotjar\.com|hotjar\.io|intercom\.io|intercomcdn\.com|hubspot\.com|hs-scripts\.com|"
    r"segment\.io|segment\.com|doubleclick\.net|facebook\.net|mixpanel\.com|"
    r"plausible\.io|matomo\.cloud|clarity\.ms|fullstory\.com)$", re.I)


def _render_should_block(request):
    """True for a request that cannot affect the page's words."""
    if request.resource_type in ("media", "font", "image"):
        return True
    host = (urlparse(request.url).hostname or "").lower()
    return bool(_RENDER_BLOCKED_HOSTS.search(host))


def _get_browser():
    """One chromium for the whole run, or None if it cannot be had."""
    global _BROWSER, _BROWSER_FAILED, _PLAYWRIGHT
    if _BROWSER is not None or _BROWSER_FAILED:
        return _BROWSER
    try:
        from playwright.sync_api import sync_playwright
        _PLAYWRIGHT = sync_playwright().start()
        _BROWSER = _PLAYWRIGHT.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    except Exception as e:
        _BROWSER_FAILED = True
        _log(f"    render   → unavailable ({type(e).__name__}); thin pages stay unread")
    return _BROWSER


def close_browser():
    global _BROWSER, _PLAYWRIGHT
    try:
        if _BROWSER:
            _BROWSER.close()
        if _PLAYWRIGHT:
            _PLAYWRIGHT.stop()
    except Exception:
        pass
    _BROWSER, _PLAYWRIGHT = None, None


def render_page_text(url):
    """The page's visible text once its JavaScript has run, or None."""
    if not RENDER_THIN_PAGES:
        return None
    browser = _get_browser()
    if browser is None:
        return None
    page = None
    try:
        page = browser.new_page(user_agent=RENDER_USER_AGENT)

        def _route(route):
            # Both calls have to swallow their own errors. A route that has
            # already been handled, or one whose request died with the frame,
            # raises here, and an exception escaping this handler takes the
            # whole navigation down with it — the page then renders nothing at
            # all, which looks exactly like a site with no content.
            try:
                if _render_should_block(route.request):
                    route.abort()
                else:
                    route.continue_()
            except Exception:
                pass

        page.route("**/*", _route)
        # networkidle can hang on a page holding a socket open, so the wait is
        # bounded and a timeout reads whatever painted rather than failing.
        try:
            page.goto(url, timeout=RENDER_GOTO_MS, wait_until="networkidle")
        except Exception as e:
            if "imeout" not in str(e):
                raise
        # A short settle lets late client-side renders paint. Deliberately not
        # cut short on a length threshold: nav chrome and a cookie banner clear
        # any low bar well before the content does.
        page.wait_for_timeout(RENDER_SETTLE_MS)
        text = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        _RENDERED_FOOTER[url] = None
        try:
            # The page's own footer: every visible outermost footer that is not
            # inside an article, a quotation, an aside or a dialog, in page
            # order. All of them, since a cookie widget or a hidden mobile
            # footer can come after the real one.
            footer = page.evaluate(
                "() => { const all = [...document.querySelectorAll('footer, [role=contentinfo]')]"
                ".filter(e => !e.closest('article, blockquote, aside, dialog, [role=dialog], [aria-modal]')"
                " && e.getClientRects().length > 0);"
                " const outer = all.filter(e => !all.some(o => o !== e && o.contains(e)));"
                " return outer.map(e => e.innerText).filter(t => t && t.trim()); }") or []
            # The copyright line usually comes last, after the link columns, so
            # each footer keeps its own tail.
            parts = [re.sub(r"\s+", " ", f).strip()[-RENDERED_FOOTER_CAP:] for f in footer]
            _RENDERED_FOOTER[url] = " | ".join(p for p in parts if p) or None
        except Exception:
            pass   # the page text already read stands without it
        return re.sub(r"\s+", " ", text).strip()[:RENDER_TEXT_CAP] or None
    except Exception as e:
        _log(f"    render   → failed ({type(e).__name__})")
        return None
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass


# ── Pages the rules cannot settle ─────────────────────────────────────────────
#
# Some questions do not reduce to a keyword. A conference closes registration
# because it is about to happen; a consultation closes because it is over. Both
# write "closed" on the page, and a subject list that tells them apart for one
# gets the other wrong: a list containing "registration" reads a conference
# about to happen as finished, and a list without it misses an initiative whose
# page says only that its final round of voting has closed.
#
# Those pages need reading, and reading is a model's job. It does not have to
# happen while the sweep is running, though, and there are good reasons for it
# not to. A call in the middle of scoring puts a paid API on the critical path
# of a 200-record run, makes the run's cost a function of how many odd pages it
# happened to meet, and gives the model's answer the same authority as a
# regexp, written to Airtable in the same second with nothing between it and a
# listing being retired.
#
# So this returns the page instead. One the rules cannot settle comes back in
# result["adjudication"], carrying its text and what the scoring made of it
# without any reading, and the scoring carries on. Reading it is a separate
# pass the caller runs, and a verdict that would retire a project is worth
# holding for review rather than writing.
#
# The record's own score is unaffected by the queueing: it is scored exactly as
# it would have been had no model existed, which is also what it keeps if the
# pass is never run. Nothing in the public breakdown mentions a pending
# reading, deliberately: a line saying a verdict is coming would sit on the
# profile page forever if the pass never came. For a listing that redirects
# to its own shutdown notice (sunset_landing), the scorer dates nothing from
# the notice, its feeds or its social accounts, and the rules set no Status
# while the reading waits in the queue. The breakdown names the notice, which stays
# true whether or not a reading ever comes.

ADJUDICATE          = os.environ.get("ADJUDICATE", "1") != "0"
ADJUDICATE_PAGE_CAP = 6000


def adjudication_candidate(name, url, text):
    """
    The page as a queue row, or None when there is nothing worth asking about.

    Only the page and its address. What the scoring made of it is added at the
    end of score_project(), where the arithmetic is still in scope.
    """
    if not (ADJUDICATE and text and text.strip()):
        return None
    return {"name": name, "url": url, "text": text[:ADJUDICATE_PAGE_CAP]}




# ── Pages that say the thing is over ──────────────────────────────────────────
#
# A date is not automatically a sign of life. "This questionnaire closed on
# July 2, 2026" is the page saying it has finished, and read as a recency signal
# it would score the consultation as freshly active — the opposite of what it
# says. Same shape as CTFG-curator's isPastEvent(), which rules that an event
# naming a year now past has happened.
#
# The wording has to carry both a subject that can close and a closing verb.
# "Closed" alone is far too common to trust: closed source, closed beta, closed
# captions, closed loop, a closed Facebook group. So the subject is named
# explicitly, and the generic patterns underneath require the sentence to be
# about the thing itself having ended.

# Only subjects whose closing means the thing itself is over. An intake window
# shutting says nothing: a healthy conference closes registration precisely
# because it is about to happen, and a "Registration is Closed" banner on a
# live site with a current footer would otherwise cap it at 10. Applications,
# nominations, entries, submissions, voting and
# registration all close on schedule every year on programmes that are running,
# so none of them belongs here.
_CLOSED_SUBJECTS = (r"questionnaire|survey|consultation|"
                    r"programme|program|project|pilot|initiative|campaign|"
                    r"competition|contest|challenge|fund|service|platform|tool|site")

_CLOSURE_PATTERNS = [
    # "This questionnaire closed on July 2, 2026" / "applications closed 1 March 2025"
    re.compile(r"\b(?:this |the )?(?:%s)\s+(?:has |have |was |were |is |are )?"
               r"(?:now )?(?:closed|ended|finished|concluded)\b" % _CLOSED_SUBJECTS, re.I),
    # "no longer accepting submissions", "we are no longer taking applications"
    re.compile(r"\bno longer (?:accepting|taking|open to|receiving)\b", re.I),
    # A passed deadline is an intake window closing, not the thing ending, so it
    # is not read as a closure on its own.
    # "this project has ended", "the programme is now closed"
    re.compile(r"\bthis (?:project|programme|program|pilot|initiative|campaign)\s+"
               r"(?:has |had )?(?:ended|closed|finished|concluded|wound down)\b", re.I),
    # "applications are now closed" written the other way round
    re.compile(r"\b(?:%s)\s+(?:are|is)\s+(?:now\s+)?closed\b" % _CLOSED_SUBJECTS, re.I),
]

# A closure sentence often names the date it closed. Read it only to confirm the
# closing is in the past; a date still ahead means the thing is open until then.
_CLOSURE_DATE_RE = re.compile(r"(?:closed|ended|closes|ends|deadline)[^.]{0,40}?"
                              r"((?:\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})|"
                              r"(?:[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})|"
                              r"(?:\d{4}-\d{2}-\d{2}))", re.I)


def page_says_closed(html, now, text=None):
    """
    (closed, phrase) when the page says the thing it describes has finished.

    Only the page's own words, and only the first stretch of them: a closure
    notice is put at the top, while further down "applications closed" is as
    likely to be describing a past round in a history section.
    """
    text = (text if text is not None else readable_page(html)["text"])[:3000]
    if not text:
        return False, None
    for pattern in _CLOSURE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        # If the sentence names a date, believe the closure only once that date
        # has actually arrived.
        window = text[m.start():m.start() + 160]
        dm = _CLOSURE_DATE_RE.search(window)
        if dm:
            dt = _parse_date_loose(dm.group(1), now)
            if dt and dt > now:
                continue
        return True, re.sub(r"\s+", " ", m.group(0)).strip()[:80]
    return False, None


def page_recency_score(dt, now):
    """
    Score 0–70 for a date the project's own page states about itself.

    Under recency_base_score's 85 because a page date is easier to be wrong
    about: a CMS stamps dateModified when a template changes, and a hand-written
    "last updated" line goes stale in place. Over social_recency_score's 55
    because it is the project talking about itself on its own site.
    """
    if dt is None:
        return 0
    age_days = max(0, (now - dt).days)
    if age_days <= 90:   return 70
    if age_days <= 180:  return 65
    if age_days <= 365:  return 55
    if age_days <= STALE_AFTER_DAYS: return 50
    if age_days <= 1095: return 25
    if age_days <= 1825: return 10
    return 3


# A sitemap lastmod between a year and eighteen months old stays under the 45 a
# recent publish or archive change earns, so either of those still outranks it.
SITEMAP_OLD_SCORE = 40


def sitemap_recency_score(dt, now):
    """Score for a sitemap lastmod: a page date's, held to SITEMAP_OLD_SCORE past a year."""
    score = page_recency_score(dt, now)
    if dt is not None and (now - dt).days > 365:
        return min(score, SITEMAP_OLD_SCORE)
    return score


def website_alive_bonus(best_date, now):
    """Points a reachable website earns, given the newest dated signal."""
    if best_date is None:
        return WEBSITE_ALIVE_BONUS_STALE
    if (now - best_date).days <= WEBSITE_BONUS_FRESH_DAYS:
        return WEBSITE_ALIVE_BONUS
    return WEBSITE_ALIVE_BONUS_STALE




def recency_base_score(dt, now):
    """
    Score 0–85 for GitHub / blog signals based on recency.
    Primary tunable parameter of the algorithm.
    """
    if dt is None:
        return 0
    age_days = max(0, (now - dt).days)
    if age_days <= 90:   return 85
    if age_days <= 180:  return 80
    if age_days <= 365:  return 70
    if age_days <= STALE_AFTER_DAYS: return 55
    if age_days <= 1095: return 35
    if age_days <= 1825: return 15
    return 5


def social_recency_score(dt, now):
    """
    Score 0–55 for social media signals. Same time brackets as recency_base_score
    but capped at 55 and zeroed beyond 1 year.
    """
    if dt is None:
        return 0
    age_days = max(0, (now - dt).days)
    if age_days <= 90:  return 55
    if age_days <= 180: return 50
    if age_days <= 365: return 45
    return 0  # beyond 1 year: no social score


def score_to_activity_status(score):
    """Full 5-value scale for the Activity status field."""
    if score >= 70: return "Active"
    if score >= 45: return "Likely Active"
    if score >= 20: return "Possibly Inactive"
    return "Inactive"


def score_to_status(score):
    """
    Definitive write to the existing Status field.
    Only returns a value when confidence is high; None = don't touch Status.
    """
    if score >= 70: return "Active"
    if score < 20:  return "Inactive"
    return None


# ── Main computation ──────────────────────────────────────────────────────────

def _parses(url):
    return _netloc(url) is not None


def _without_unparseable_urls(project):
    """
    The project with every URL that will not parse dropped.

    These come from free-text fields, and urlparse raises on some malformed
    ones, so a single bad value would otherwise end the score. A dropped URL is
    treated as never supplied, the same as an empty field.
    """
    dropped = []
    website, repo = project.website, project.repo
    if website and not _parses(website):
        dropped.append(website)
        website = None
    if repo and not _parses(repo):
        dropped.append(repo)
        repo = None
    feeds = []
    for f in filter(None, project.feeds or []):
        (feeds if _parses(f) else dropped).append(f)
    links = []
    for item in project.links or []:
        if not isinstance(item, dict):
            item = {"url": item}
        if item.get("url") and _parses(item["url"]):
            links.append(item)
        elif item.get("url"):
            dropped.append(item["url"])
        else:
            _log("    skipped  → a supplied link with no URL")
    for u in dropped:
        _log(f"    skipped  → unparseable URL {str(u)[:60]}")
    return replace(project, website=website, repo=repo, feeds=feeds, links=links)


LAST_RESORTS_S = 40   # sitemap and archive together, when the caller sets no budget
SITEMAP_SHARE_S = 15  # the sitemap's part of it at most; the archive keeps the rest


def score_project(project, budget_s=None):
    """
    Runs all signal checks and returns:
      score (float), last_activity_date (ISO str | None), status (str)

    budget_s, when given, is how many seconds the caller allows this project
    from now. The sitemap and the archive, which run last, stop asking once it
    has passed. Without it they share LAST_RESORTS_S between them, on top of
    their own caps (SITEMAP_DEADLINE_S, and
    WAYBACK_TEXT_FETCHES archive reads at WAYBACK_MIN_INTERVAL_S apart).
    """
    deadline = None if budget_s is None else time.monotonic() + budget_s
    name   = project.name
    now    = datetime.now(timezone.utc)
    _PAGE_CACHE.clear()
    _PAGE_FINAL.clear()
    _RENDERED_FOOTER.clear()

    _log(f"\n  [{name}]")
    website_unreadable = bool(project.website) and not _parses(project.website)
    project = _without_unparseable_urls(project)

    # ── Website ──────────────────────────────────────────────────────────────
    raw_url = project.website
    if raw_url and "duckduckgo.com" in raw_url and "!ducky" in raw_url:
        resolved = resolve_duckduckgo(raw_url)
        if resolved:
            _log(f"    website  → resolved DDG URL to: {resolved[:70]}")
            raw_url = resolved
        else:
            _log(f"    website  → DDG URL could not be resolved, skipping")
            raw_url = None
    if raw_url and not _parses(raw_url):
        _log(f"    website  → resolved URL does not parse, skipping")
        raw_url = None
    url_class  = classify_url(raw_url)
    website_url = raw_url
    discovered_url = None

    if url_class == "skip":
        _log(f"    website  → no usable URL ({(raw_url or 'none')[:60]})")
        website_alive, is_archived, site_verdict = None, False, "unknown"
    elif url_class == "article":
        _log(f"    website  → article URL detected, searching for homepage…")
        discovered_url = find_homepage_in_article(raw_url)
        if discovered_url:
            _log(f"    website  → found homepage: {discovered_url}")
            website_url = discovered_url
            website_alive, is_archived, site_verdict = probe_site(discovered_url)
        else:
            _log(f"    website  → could not find homepage from article")
            website_alive, is_archived, site_verdict = None, False, "unknown"
    else:
        website_alive, is_archived, site_verdict = probe_site(raw_url)
        _log(f"    website  → alive={website_alive}  archived={is_archived}  {site_verdict}")

    # A dead site is NOT looked up in the Wayback Machine and its Website URL is
    # never replaced with a snapshot. Swapping in an archive link is the
    # graveyard ruling from the dead-link triage codebook, and it is written as
    # one unit with the Graveyard category and Status: Inactive by a curator who
    # has first ruled out relink (the project moved and is live elsewhere, which
    # is the common case). A failed fetch cannot tell relink from graveyard, and
    # writing one third of the ruling leaves a record in a state the codebook
    # has no name for: an archive URL, no Graveyard tag, Status still Active.
    # A snapshot merely existing is also no evidence a project is dead.
    # is_archived stays set only by check_website, for a Website URL that a
    # curator already pointed at an archive and whose original no longer answers.

    # A listed page that now redirects to its own shutdown notice: nothing on
    # that page, its feed or its social links is the product's, so none of it
    # dates the product, and the page goes to a reading instead.
    notice = None
    if website_url and website_alive is True and url_class != "skip":
        get_page_cached(website_url)
        notice = sunset_landing(website_url, _PAGE_FINAL.get(website_url), name)
        if notice:
            _log(f"    website  → redirects to what looks like a shutdown notice: "
                 f"{_notice_address(_PAGE_FINAL.get(website_url))}")

    # ── GitHub ───────────────────────────────────────────────────────────────
    gh = check_github(project.repo)
    github_date     = gh["best_date"] if gh else None
    github_archived = bool(gh and gh["archived"])
    if gh:
        detail = "  ".join(f"{k}={v.date()}" for k, v in sorted(gh["dates"].items()))
        flag   = "ARCHIVED  " if github_archived else ""
        if (res := gh.get("resolution")):
            detail += f"  resolved={res['resolved']}/{res['touched']}"
        _log(f"    github   → {flag}{detail or 'no dated activity'}")
    else:
        _log(f"    github   → no data")
    time.sleep(0.3)  # respect GitHub rate limits

    # ── Blog feeds ───────────────────────────────────────────────────────────
    # On a notice the scorer drops the feeds too, supplied ones included: they are
    # usually the organization's, still posting after the product ended. The
    # product's own repository below still counts.
    blog_date = None if notice else latest_blog_date(project.feeds, website_url, url_class)
    _log(f"    blog     → latest post: {blog_date}")

    # ── Social links: recency + accessibility ────────────────────────────────
    # Links arrive already resolved. In the Field Guide they live in a second
    # table, but that is one deployment's storage rather than anything the
    # scoring needs to know, so the caller hands over a list of
    # {"url", "type"} and this stays out of it.
    link_items = list(project.links)
    all_social_urls = [item["url"] for item in link_items]
    _log(f"    links    → {len(link_items)} link(s) supplied")

    # Auto-discover social links from the website homepage
    if website_url and url_class == "homepage" and not notice:
        discovered_social = discover_social_links(website_url)
        if discovered_social:
            existing_domains = {_site_host(u) for u in all_social_urls}
            added = []
            for su in discovered_social:
                domain = _site_host(su)
                if domain not in existing_domains:
                    all_social_urls.append(su)
                    existing_domains.add(domain)
                    added.append(su)
            if added:
                _log(f"    links    → auto-discovered {len(added)} social link(s) from homepage")

    accessible_count  = 0
    social_dated      = []  # list of (datetime, platform_label)

    # Social accounts go the same way on a notice, for the same reason.
    for url in ([] if notice else all_social_urls):
        alive = check_url_alive(url)
        if alive is True:
            accessible_count += 1
        dt, platform = check_social_recency(url)
        dt = reject_future(dt)
        if dt:
            social_dated.append((dt, platform))
            _log(f"    social   → {platform}: last post {dt.date()}")

    # No cap on the count here: SOCIAL_REACHABLE_BONUS_MAX already caps what
    # reachability is worth, and the breakdown should report how many accounts
    # were actually reached.

    # ── Combine all signals ───────────────────────────────────────────────────
    # Every dated signal becomes a (points, date, label, source) candidate.
    # source is OWN for evidence the project left, or SITEMAP or WAYBACK for
    # the two last resorts. A sitemap date is the site dating itself, so it
    # earns the website bonus and is reported as the last activity date. A
    # Wayback change does neither, and neither last resort sets Status Active
    # or settles the page against a reading. The score is
    # the single best of these and never their sum, which is exactly the part a
    # reader cannot infer from the final number, so the breakdown has to name
    # which signal won and show the others as also-rans.
    candidates = []

    if github_date:
        s = recency_base_score(github_date, now)
        if github_archived:
            s = min(s, 15)  # maintainers explicitly stopped work on the repo
        kind = next((k for k, v in gh["dates"].items() if v == github_date), None)
        candidates.append(Candidate(s, github_date, GH_SIGNAL_LABELS.get(kind, "GitHub activity"), OWN))

    if blog_date:
        candidates.append(Candidate(recency_base_score(blog_date, now), blog_date, "Blog post", OWN))

    for dt, platform in social_dated:
        candidates.append(Candidate(social_recency_score(dt, now), dt, f"{platform} post", OWN))

    # What the project's own page says about itself. The page was already
    # downloaded for the social-link scrape, so this costs no extra request.
    page_copyright_year = None
    page_unreadable = False
    page_closed, page_closed_phrase = False, None
    pending_adjudication = None

    # A site behind a bot wall answered 403 or 429, which is the wall talking
    # and says nothing about the project. Roughly two thirds of them serve their
    # real page to a browser, so those get one, and what comes back is only
    # believed when it is not the challenge page itself. A site that still says
    # no stays exactly where it was: unread, and recorded as unread.
    #
    # This is the only place the browser is used on a page that did not answer.
    # It is deliberately not extended to a timeout or a connection error, where
    # there is nothing to render and the wait would be paid twice.
    blocked_text = None
    js_shell = False
    homepage_html = None
    homepage_text = None
    if website_url and site_verdict == "blocked" and not is_archived:
        _log(f"    website  → behind a bot check; trying a browser")
        candidate = render_page_text(website_url)
        if candidate and looks_like_bot_wall(candidate):
            _log(f"    render   → got the bot wall, not the site; left unread")
        elif candidate and len(candidate) >= MIN_READABLE_PAGE_CHARS:
            blocked_text = candidate
            website_alive = True
            _log(f"    render   → {len(candidate)} chars past the wall")
        elif candidate:
            _log(f"    render   → only {len(candidate)} chars past the wall; left unread")

    if website_url and website_alive is True:
        page_html, page_headers = get_page_cached(website_url)
        # A page reached only through the browser has no HTML here: the fetch
        # that would have filled the cache is the one the wall refused. Its
        # rendered words are all there is, so they stand in for the page and the
        # markup-based checks below simply find nothing, which is accurate.
        if page_html is None and blocked_text:
            page_html, page_headers = "", {}
        homepage_html = page_html
        if page_html is not None:
            # A site can answer and still say nothing. An app that paints itself
            # in the browser serves a shell: the questionnaire, the dates, the
            # notice that it closed months ago all arrive with the JavaScript,
            # and none of it is in the HTML. Reading no date off a shell is not
            # the same finding as reading no date off a page, so it is recorded
            # as its own fact rather than left to look like an absence.
            readable = blocked_text or readable_page(page_html)["text"]
            # The words a visitor sees, rendered past a wall when that is how
            # they were read, kept for the parked check below.
            homepage_text = readable
            page_unreadable = len(readable) < MIN_READABLE_PAGE_CHARS
            js_shell = page_unreadable and blocked_text is None

            # A shell is worth a second look through a browser, where the words
            # actually exist. Only a shell: the nine in ten pages that already
            # read fine would pay for a render that told us nothing new. A page
            # already rendered past a wall is not re-rendered.
            rendered = blocked_text
            if blocked_text is None and page_unreadable and not is_archived:
                _log(f"    page     → only {len(readable)} chars of text; rendering")
                rendered = render_page_text(website_url)
                if rendered and len(rendered) >= MIN_READABLE_PAGE_CHARS:
                    page_unreadable = False
                    _log(f"    render   → {len(rendered)} chars of text")

            if rendered and not page_unreadable:
                # A shell the browser filled in: its words are the page's.
                homepage_text = rendered
            page_signals = [] if notice else page_date_signals(page_html, page_headers, now, text=rendered)
            if page_signals:
                pdt, plabel = max(page_signals, key=lambda c: c[0])
                candidates.append(Candidate(page_recency_score(pdt, now), pdt, plabel, OWN))
                _log(f"    page     → {plabel}: {pdt:%Y-%m-%d}")
            news = latest_news_date(page_html, website_url, now) if page_html and not notice else None
            if news:
                candidates.append(Candidate(recency_base_score(news[0], now), news[0],
                                   "Newest item on the site's own news page", OWN))
            page_closed, page_closed_phrase = page_says_closed(page_html, now, text=rendered)
            if page_closed:
                _log(f"    page     → says it has closed: {page_closed_phrase!r}")
            if notice and not page_closed and not page_unreadable:
                # A notice that also says it ended has its answer already: the
                # closure's Inactive stands, as on any page that says so.
                words = rendered if rendered is not None else readable
                pending_adjudication = adjudication_candidate(name, website_url, words)
                if pending_adjudication:
                    _log(f"    page     → shutdown notice queued for reading")
            elif page_closed:
                pass
            elif not page_unreadable and not page_signals and not news:
                # The wording check found nothing and neither did any date. This
                # is the narrow band the rules cannot settle, so it is the only
                # band worth queueing for a reading. The run does not wait for
                # one: it scores this record as though no reading existed. The
                # sitemap and the archive, asked below, neither add to this band
                # nor take from it: a homepage rewritten to announce a closure
                # is exactly the change the archive sees.
                words = rendered if rendered is not None else readable
                pending_adjudication = adjudication_candidate(name, website_url, words)
                if pending_adjudication:
                    _log(f"    page     → nothing the rules can settle; queued for reading")
            if page_unreadable:
                _log(f"    page     → still unread after rendering")
            elif not notice:
                # Only a shell the browser filled in. Text read past a bot wall can be
                # the wall's own page, and a wall prints its vendor's year.
                page_copyright_year = footer_copyright_year(
                    page_html,
                    rendered_footer=_RENDERED_FOOTER.get(website_url)
                    if rendered and blocked_text is None and not looks_like_bot_wall(rendered)
                    and not looks_like_bot_wall(_RENDERED_FOOTER.get(website_url))
                    else None)
                if page_copyright_year:
                    _log(f"    page     → footer copyright {page_copyright_year}")

    # Two last resorts for a site that answered, or sat behind a wall, and
    # dated nothing: the site's sitemap, then the archive's record of when the
    # page last changed. Both are asked only here, when the record would
    # otherwise be Unknown, because both cost requests and both are weaker than
    # any signal already found. A site that did not respond, is gone, or whose
    # page moved is not asked: the archive would date a page nobody can reach.
    # An article with no homepage found in it, or an address that cannot be
    # checked, is not the project's site, so neither is asked about either.
    # Behind a wall only the archive is asked, since the wall that refused the
    # homepage refuses the sitemap too.
    fresh_copyright = (page_copyright_year is not None
                       and now.year - 1 <= page_copyright_year <= now.year)
    project_site = url_class == "homepage" or (url_class == "article" and discovered_url)
    # A stale social post scores 0 and is no reason to stop looking.
    # Asked when nothing the project left is recent: a three-year-old commit
    # scoring 35 is no reason not to look for something newer.
    recent_own = any(c.own and c.score > 0 and (now - c.date).days <= STALE_AFTER_DAYS
                     for c in candidates)
    # A listed homepage that itself reads as parked or for sale is not the
    # project's site, and its sitemap and archive would date the parking page.
    last_resorts = bool(
        not recent_own and website_url and project_site and not notice
        and not page_closed and not is_archived and site_verdict in ("ok", "blocked")
        # A snapshot address dates the snapshot, not the project, whether
        # or not the original still answers.
        and not is_archive_host(raw_url) and not is_archive_host(website_url))
    # Worked out only when the last resorts would run, from the words already
    # read, rendered past a wall included.
    parked = last_resorts and _looks_parked(
        website_url, _PAGE_FINAL.get(website_url) or website_url,
        html=homepage_html, text=homepage_text)
    if last_resorts and not parked:
        found = None
        # The last resorts get LAST_RESORTS_S of their own, cut shorter when the
        # caller's budget runs out first. A large budget never lengthens them:
        # a slow archive would otherwise take whatever the caller had left on
        # every project.
        stage = time.monotonic() + LAST_RESORTS_S
        lr_deadline = stage if deadline is None else min(deadline, stage)
        # Where the homepage moved, worked out once for both last resorts.
        # The parked verdict is already settled above, and the last resorts
        # only run on a page that is not parked.
        landed = landed_url(website_url, check_parked=False)
        if website_alive is True and site_verdict == "ok":
            # The sitemap gets SITEMAP_SHARE_S of it at most, so the archive's
            # reads, four seconds apart, still fit in what is left.
            sitemap_deadline = min(lr_deadline, time.monotonic() + SITEMAP_SHARE_S)
            found = sitemap_date(website_url, now, deadline=sitemap_deadline, landed=landed)
            if found:
                if found.build:
                    candidates.append(Candidate(wayback_recency_score(found.date, now), found.date,
                                       SITEMAP_BUILD_LABEL, BUILD))
                    _log(f"    sitemap  → whole-site publish {found.date:%Y-%m-%d} in {found.source[:70]}")
                    if found.page_date is not None:
                        # The publish scores; the older page date is still the
                        # newest the site gave a page, so it stays on record.
                        candidates.append(Candidate(sitemap_recency_score(found.page_date, now),
                                           found.page_date, SITEMAP_LABEL, SITEMAP))
                else:
                    candidates.append(Candidate(sitemap_recency_score(found.date, now), found.date,
                                       SITEMAP_LABEL, SITEMAP))
                    _log(f"    sitemap  → newest change {found.date:%Y-%m-%d} in {found.source[:70]}")
            else:
                _log(f"    sitemap  → nothing dated and believable")
        # A page built by script changes its bundle's name on every deploy, so
        # the archive sees a new hash whether or not anything on it changed.
        # A sitemap date older than a year scores below what a recent change
        # in the archive would, so the archive is asked then too, and the
        # higher of the two wins as the strongest signal.
        sitemap_old = found and (now - found.date).days > WAYBACK_RECENT_CHANGE_DAYS
        if (not found or sitemap_old) and not fresh_copyright and not js_shell:
            changed = wayback_change_date(website_url, now, deadline=lr_deadline, landed=landed)
            if changed:
                candidates.append(Candidate(wayback_recency_score(changed, now), changed,
                                   WAYBACK_LABEL, WAYBACK))
                _log(f"    wayback  → content last changed {changed:%Y-%m-%d}")

    best_score = max((c.score for c in candidates), default=0)
    best_date  = max((c.date for c in candidates), default=None)
    # The archive's date is when the archive looked, not something the project
    # did, so it counts toward the score and nothing else: it does not earn a
    # live site the bonus a recent dated signal does, and it is not reported as
    # the project's last activity.
    last_date = max((c.date for c in candidates if c.source not in (WAYBACK, BUILD)), default=None)
    # Whether Status may say Active follows the signal that set the score. A
    # three-year-old commit beside a winning sitemap date does not make the
    # sitemap's score the project's own.
    winner = max(candidates, key=lambda c: (c.score, c.date)) if candidates else None
    # The website bonus counts the newest dated signal, as before, unless the
    # signal that set the score is the archive's or a publish.
    bonus_date = (None if winner is not None and winner.source in (WAYBACK, BUILD)
                  else last_date)

    score = float(best_score)

    # The public explanation, written to Airtable and shown on the profile page.
    # Built alongside the arithmetic rather than reconstructed afterwards: a 70
    # could be a 300-day-old commit or social posting plus a live site, and the
    # score on its own cannot tell those apart.
    why = []

    if candidates:
        why.append(f"Strongest signal: {winner.label}, {describe_age(winner.date, now)} ({winner.score})")
        others = sorted((c for c in candidates if c is not winner),
                        key=lambda c: c.score, reverse=True)
        if others:
            why.append("Also found: " + ", ".join(
                f"{c.label} {describe_age(c.date, now)} ({c.score})" for c in others))
        if github_archived:
            why.append("The GitHub repository is archived, so however recent its last "
                       "activity is, it counts for at most 15")
    else:
        why.append(("No dated activity found in code (0)" if project.repo else
                    "No code repository to date it (0)") if notice else
                   "No dated activity found in code, feeds, social posts or on the "
                   "project's own page (0)")

    # Issue tracker responsiveness. A tiebreaker on the dated signals above,
    # never a base score, so it is applied after the winner is chosen. Skipped
    # for an archived repo: nothing can be closed in one, and the archive cap
    # has already said what needs saying.
    if gh and not github_archived:
        resolution_adj, resolution_label = issue_resolution_adjustment(gh.get("resolution"))
        if resolution_label:
            before = score
            score  = max(0.0, min(score + resolution_adj, 100))
            why.append(_adjustment(resolution_label, resolution_adj, score - before))

    # Website modifiers
    if is_archived:
        score = min(score, 10)      # almost certainly dead if pointing to web archive
        why.append("The listed address is an archive snapshot and the original no "
                   "longer answers (score capped at 10)")
    elif website_alive is True and notice:
        pass   # the page that answered is the organization's notice, not the product
    elif website_alive is True:
        bonus  = website_alive_bonus(bonus_date, now)
        before = score
        score  = min(score + bonus, 100)
        if bonus == WEBSITE_ALIVE_BONUS:
            label = "Website is responding"
        elif winner is not None and winner.source == WAYBACK:
            label = ("Website is responding; the strongest sign is the Wayback Machine's "
                     "record of the page changing")
        elif winner is not None and winner.source == BUILD:
            label = ("Website is responding; the strongest sign is a publish of the whole "
                     "site listed in its sitemap")
        else:
            label = "Website is responding, but nothing dated and recent was found to go with it"
        why.append(_adjustment(label, bonus, score - before))
    elif site_verdict == "relink":
        # The page is gone and its host is not. That is a stale link, not a
        # dead project, and the two want opposite rulings, so it takes a much
        # smaller penalty and says what a curator has to decide.
        before = score
        score  = max(score - RELINK_PENALTY, 0)
        why.append(_adjustment(
            "The page listed here is gone, but the site it sat on still answers, so "
            "the link needs checking rather than the project being counted as over",
            -RELINK_PENALTY, score - before))
    elif site_verdict == "no-host":
        before = score
        score  = max(score - 50, 0)
        why.append(_adjustment("The web address does not exist any more", -50, score - before))
    elif website_alive is False:
        before = score
        score  = max(score - 50, 0)  # strong signal of death
        why.append(_adjustment("Website did not respond", -50, score - before))
    elif url_class == "article" and not discovered_url:
        why.append("The listed address is an article about the project rather than the "
                   "project itself, and no homepage could be found from it")
    elif website_unreadable:
        why.append("The website address on this listing is malformed, so it could not be checked")
    elif not raw_url:
        why.append("No website address on this listing to check")
    elif url_class == "skip":
        why.append("The listed address is not one that can be checked")
    elif site_verdict == "blocked":
        # Said out loud because it is a fact about the wall, not about the
        # project, and a reader comparing two low scores should be able to tell
        # "we could not look" from "we looked and found nothing".
        if winner is not None and winner.source == WAYBACK:
            why.append("The site is behind a bot check that refused both an ordinary "
                       "request and a browser, so the score rests on the Wayback "
                       "Machine's record of the page changing")
        else:
            why.append("The site is behind a bot check that refused both an ordinary "
                       "request and a browser, so nothing on it could be read. This is "
                       "not evidence either way about the project")
    else:
        why.append("Website could not be checked: it timed out or refused the request")

    # Social presence bonus, capped: a page that loads says nothing about whether
    # anything was ever posted to it.
    social_bonus = min(accessible_count * 10, SOCIAL_REACHABLE_BONUS_MAX)
    before = score
    score  = min(score + social_bonus, 100)
    if social_bonus:
        why.append(_adjustment(
            f"{accessible_count} social account"
            f"{'' if accessible_count == 1 else 's'} reachable",
            social_bonus, score - before))

    if page_unreadable:
        why.append("The website answers, but its text is built in the browser, so "
                   "nothing on the page could be read without running it")

    # A recent launch is evidence in its own right, and the only positive
    # evidence available for a listing with nothing dated anywhere. Applied as a
    # floor so a measured score above it is left alone.
    recent_launch = recently_launched(project, now)
    # A launch flag cannot outvote the site being gone. Added to the directory in
    # March says nothing about a domain that stopped answering in August, and an
    # address that now resolves to an archive snapshot has already been capped
    # for exactly that reason — the floor would undo the cap.
    if recent_launch and notice:
        why.append("Added to the directory in the last nine months and marked as a "
                   "launch, but its address now redirects to a shutdown notice")
        recent_launch = False
    if recent_launch and (website_alive is False or is_archived):
        why.append("Added to the directory in the last nine months and marked as a "
                   "launch, but %s, which is the better evidence"
                   % ("its address is an archive snapshot" if is_archived
                      else "its website no longer answers"))
        recent_launch = False
    fresh_launch = False
    if recent_launch:
        before = score
        # The launch field is the evidence, so a site that couldn't be read
        # doesn't hold a launch back. A stale link keeps the lower floor,
        # which never sets Status, so a curator still sees it. A dead or
        # archived site never gets here.
        # A launch still to come keeps the lower floor too: listed, but not
        # yet out.
        fresh  = (0 <= launch_age_days(project, now) <= FRESH_LAUNCH_DAYS
                  and site_verdict != "relink")
        floor  = FRESH_LAUNCH_SCORE if fresh else RECENT_LAUNCH_SCORE
        score  = max(score, floor)
        fresh_launch = fresh
        if score > before:
            why.append(_adjustment(
                "Launched in the last 90 days" if fresh else
                "Added to the directory in the last nine months and marked as a launch, "
                "so it is very likely still running",
                floor - before, score - before))
        else:
            why.append("Added to the directory in the last nine months and marked as a "
                       "launch, but the signals found already score higher than that on "
                       "their own")

    # A footer copyright naming this year or last. Weak on its own — plenty of
    # templates render the year server-side or in JS on a site nobody has touched
    # in years — so it is worth a little and never a date. It does count as
    # evidence, though, which is enough to keep the listing out of Unknown: a
    # page that is being rebuilt each year is not a page nothing is known about.
    # Applied after the launch floor so a recent launch with a kept-up footer
    # scores above one without.
    if fresh_copyright:
        before = score
        bonus  = COPYRIGHT_FRESH_BONUS if page_copyright_year >= now.year else COPYRIGHT_LAST_YEAR_BONUS
        score  = min(max(score + bonus, COPYRIGHT_FRESH_FLOOR), 100)
        if score > before:
            why.append(_adjustment(
                "The site's footer copyright reads %d, so someone is keeping the site up"
                % page_copyright_year,
                max(bonus, COPYRIGHT_FRESH_FLOOR - before), score - before))
        else:
            why.append("The site's footer copyright reads %d, which the signals above "
                       "already account for" % page_copyright_year)

    if notice:
        why.append("The listed address now redirects to %s, which reads as a shutdown "
                   "notice, so the scorer counts nothing dated on that page%s" % (
                       _notice_address(_PAGE_FINAL.get(website_url)) or notice,
                       ", and no feed or social account, since those are usually the "
                       "organization's" if (project.feeds or all_social_urls) else ""))

    # The page saying it has finished outranks everything above it, including a
    # recent launch: something added to the directory in March and closed in July
    # was both. Applied last so nothing can lift it back up.
    if page_closed:
        before = score
        score  = min(score, CLOSED_CAP)
        capped = "" if score == before else " (capped at %g)" % CLOSED_CAP
        why.append(closure_sentence(CLOSURE_SOURCE_WORDING, page_closed_phrase, capped))

    # Fully unknown: nothing could be checked at all
    no_signals = (best_date is None and website_alive is None and accessible_count == 0
                  and not recent_launch)

    # Nothing dated was found anywhere. A reachable website says the address still
    # resolves, not that anyone is still behind it, so this reports Unknown rather
    # than a floor score. A floor reads as a measurement to whoever sees the
    # profile, and "we found nothing" is not the same claim as "this looks
    # inactive". A site that failed to respond, an archive snapshot and a recent
    # launch all carry real evidence, so none of them land here.
    undated = (best_date is None
               and not page_closed
               and not recent_launch
               and not fresh_copyright
               and not is_archived
               and website_alive is not False)

    unknown = no_signals or undated

    score  = round(score, 1)
    activity_status = "Unknown" if unknown else score_to_activity_status(score)
    status          = None      if unknown else score_to_status(score)
    # The sitemap and the archive are the weakest dates there are. A score that
    # rests on them alone can read Active, but it is not the confidence the
    # Status field asks for, so Status is left alone. A launch in the last 90
    # days set the score itself, so the weak date beneath it doesn't matter.
    if status == "Active" and winner is not None and not winner.own and not fresh_launch:
        status = None
    # A listing whose address now redirects to its shutdown notice gets no
    # Status from the rules, queued or not: a fresh commit says the code moved,
    # not that the product runs, and only a person reading the notice can say
    # what it means.
    if notice and not page_closed and status in ("Active", "Inactive"):
        status = None

    # A finished piece of work is N/A, and it outranks anything the signals say.
    # A report does not stop being a report because the site hosting it went
    # down, and Inactive on one reads as a project that ended, which is a claim
    # about something that was never running in the first place.
    #
    # is_na_candidate() carries the guard that keeps an organization which
    # published something out of this: an ongoing type beside the Document wins.
    if is_finished_work(project):
        status = "N/A"
        why.append("This listing is a finished piece of work rather than something "
                   "that runs, so it is recorded as not applicable instead of being "
                   "scored on how recently anything happened")

    # Status "Inactive" is a claim that the thing is over, so it needs one of
    # two kinds of evidence: it cannot be reached, or it says itself that it has
    # finished. A page announcing that it has closed is the clearest signal
    # there is and counts on its own, whatever the site still serves.
    #
    # Age is not that evidence. Plenty of listings are static resources — a
    # guide, a dataset, a reference site — unchanged for years and perfectly
    # usable because they are still up. A low score is the right reading of how
    # much is happening there, and Activity status keeps carrying it; the score
    # exists precisely so that case does not have to collapse into a binary.
    if status == "Inactive":
        says_finished = page_closed
        # A relink is the one failure that is explicitly not a verdict: the
        # organisation is still answering and only the link is stale, which is
        # a curator's call to make and not one to write permanently.
        unreachable   = ((website_alive is False) or is_archived or no_signals) \
                        and site_verdict != "relink"

        # A single failed fetch is not proof a site has gone. _try_fetch()
        # already retries a connection error once, and a blip lasting seconds
        # survives that. Since this
        # verdict removes the record from the queue for good, an unreachable
        # site is checked once more before it counts, far enough after the first
        # attempt to outlast a blip. Only the handful of records heading for
        # Inactive pay for it.
        if unreachable and website_alive is False and website_url:
            time.sleep(RECHECK_PAUSE_S)
            again, _, _ = check_website(website_url)
            if again is not False:
                why.append("The website did not answer when it was first checked but "
                           "answered when it was tried again, so this is not recorded "
                           "as inactive")
                unreachable = False

        if not (says_finished or unreachable):
            why.append("The score is low, but the site still answers and nothing on it "
                       "says the project has finished, so it is not recorded as "
                       "inactive: a resource that is still up is still usable")
            status = None
    # What a "finished" verdict would make of this record, worked out here where
    # the rest of the arithmetic is still in scope. The reading happens hours
    # later against nothing but the queue file, so the alternative has to travel
    # with the row: a score alone cannot be turned back into one, because a
    # closure does not only cap the number. It also settles the question Unknown
    # was reported for, so a record with nothing dated stops being Unknown and
    # becomes a measurement. Only a listing with nothing checkable at all stays
    # Unknown, and that is what no_signals already means.
    if pending_adjudication is not None:
        closed_score = round(min(score, CLOSED_CAP), 1)
        pending_adjudication.update({
            "score":                  None if unknown else score,
            # The number before Unknown could clear it and before any cap, which
            # is what tells the applier whether the closure cap actually moved
            # anything or the score was already under it.
            "raw_score":              score,
            "activity_status":        activity_status,
            "status":                 status,
            # The reasons as they stand here, which is deliberately before the
            # closing lines: the "nothing dated was found" paragraph and the
            # Total are both answers to questions a closure re-opens, and a
            # rebuilt breakdown wants them written fresh rather than stripped.
            "reasons":                list(why),
            # The full address the listing now redirects to, when it reads as
            # the product's shutdown notice. The Field Guide's review step
            # shows it, and sends the page to a person whatever the reading.
            "notice_url":             _notice_address(_PAGE_FINAL.get(website_url)) if notice else None,
            "closed_score":           None if no_signals else closed_score,
            "closed_activity_status": "Unknown" if no_signals
                                      else score_to_activity_status(closed_score),
            # A page that says it has finished is the evidence the Inactive
            # guard above asks for, so score_to_status() is not second-guessed
            # here the way it is for a low score with no such statement.
            "closed_status":          None if no_signals
                                      else score_to_status(closed_score),
        })

    if unknown:
        score = None            # clears the field rather than publishing a number

    if no_signals and site_verdict == "blocked":
        # Distinct from the message below it on purpose. "No working website
        # address" is false here: the address works and a wall is standing in
        # front of it, which is a different thing for a curator to act on.
        why = ["The website is behind a bot check that refused both an ordinary "
               "request and a browser, and there is no code repository, feed or "
               "reachable social account to go on instead. Nothing here is "
               "evidence about whether the project is running."]
    elif no_signals and is_archived:
        why = ["The address on this listing is an archive snapshot, and the original "
               "could not be reached to see whether the project is still there."]
    elif no_signals and website_unreadable:
        why = ["The website address on this listing is malformed, so it could not be "
               "checked, and there is no code repository, feed or reachable social "
               "account to go on instead."]
    elif no_signals:
        why = ["Nothing on this listing could be checked: no working website address, "
               "no code repository, no feed and no reachable social accounts."]
    elif undated and notice:
        why.append("The scorer found nothing dated besides the notice, and it does not "
                   "date a notice. Reported as Unknown rather than scored.")
    elif undated:
        why.append("Nothing dated was found in code, feeds or social posts, so there is "
                   "no evidence either way about whether this project is still running. "
                   "A reachable website only shows the address still resolves. Reported "
                   "as Unknown rather than scored.")
    else:
        why.append(f"Total: {score:g} out of 100 - {activity_status}")
    breakdown = "\n".join(why)

    last_activity_str = last_date.strftime("%Y-%m-%d") if last_date else None
    _log(f"    → score={'(cleared)' if score is None else score}  activity={activity_status}  "
          f"status={status or '(no change)'}  last_activity={last_activity_str}")
    if discovered_url:
        _log(f"    → discovered homepage: {discovered_url}  (original was article URL)")

    return {
        "score":              score,
        "last_activity_date": last_activity_str,
        "activity_status":    activity_status,
        "status":             status,
        "breakdown":          breakdown,
        "discovered_url":     discovered_url,
        "adjudication":       pending_adjudication,
        # Set when the listed address redirects to the product's own shutdown
        # notice, so a caller that settles an Unknown from somewhere else (a
        # parent organization's score) can leave this one alone.
        "notice_url":         _notice_address(_PAGE_FINAL.get(website_url)) if notice else None,
    }
