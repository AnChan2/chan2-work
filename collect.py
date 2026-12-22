#!/usr/bin/env python3
"""sites.json에 적힌 사이트에서 자료를 수집해 data.json으로 저장한다.

수집 방식(type)
- feed  : RSS/Atom 피드를 읽는다.
- links : 목록 페이지에서 키워드가 들어간 링크를 모은다.
- hash  : 페이지 내용을 해시로 저장해 바뀌었는지만 감지한다.
"""
import hashlib
import html as htmllib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; site-dashboard/1.0)"}
TIMEOUT = 25
MAX_ITEMS = 200
# COLLECT_MODE: hosted = GitHub 서버(전부 시도하되, 막혀서 실패한 "runner":"local" 사이트는 내 PC가 모아 둔 결과를 덮어쓰지 않음),
#               local  = 내 PC(source에 "runner":"local"이 붙은 접속 차단 사이트만 수집)
MODE = os.environ.get("COLLECT_MODE", "").strip().lower()


def src_wanted(src):
    if MODE == "local":
        return src.get("runner") == "local"
    return True
# 사용자가 필요 없다고 한 분야(환경영향평가·감리·건설사업관리·도로·상하수도·수자원·교통·조경)는 제목에 포함되면 수집 결과에서 뺀다.
EXCLUDE_TITLE = re.compile(r"환경\s*영향|감리|건설\s*사업\s*관리|도로|상\W?하수도|하수|상수도|수자원|교통(?!부)|조경|하천|비행장|공원|안전\s*점검|안전\s*진단|성능\s*평가|항만|터널\s*운영\s*관리|급경사지|(?<!이)전기|정보\s*통신|궤도|철도|건축\s*설계|업무\s*여유도")


def is_old_date(d, days=45):
    """게시일이 오늘보다 days일 넘게 지난 공고는 '새 항목'이 아니라 기존 공고로 본다."""
    try:
        dt = datetime.strptime(str(d)[:10], "%Y-%m-%d").date()
    except Exception:
        return False
    return (datetime.now(timezone(timedelta(hours=9))).date() - dt).days > days


def today():
    return datetime.now(KST).strftime("%Y-%m-%d")


DROP_PARAMS = {
    "curpage", "listpage", "page", "pageindex", "pageunit", "startpage", "paging",
    "orderby", "srchbegindt", "srchenddt", "srchkey", "srchtext", "searchcnd",
    "searchkrwd", "searchtype", "keyword", "article.offset", "articlelimit", "title", "conifmstdt", "conifmenddt", "start", "page_no", "currpageno",
}


def clean_link(link):
    """글을 구분하는 번호는 남기고, 페이지 이동/검색용 파라미터만 지운다."""
    p = urlsplit(link)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
         if k.lower() not in DROP_PARAMS]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


HIDDEN = set()  # 이번 사이트에서 찾았지만 제외 기준 때문에 숨긴 공고 제목


def passes(title, src, track=True):
    """제목 필터. keywords(하나라도), require(모두), exclude(하나라도 있으면 제외)."""
    kw = src.get("keywords") or []
    if kw and not any(k in title for k in kw):
        return False
    if any(r not in title for r in src.get("require", [])):
        return False
    if any(x in title for x in src.get("exclude", [])):
        if track:
            HIDDEN.add(" ".join(title.split()))
        return False
    return True


BAD_HOSTS = set()  # 이번 실행에서 접속이 안 된 사이트(같은 사이트를 계속 두드리지 않는다)


def check_host(url):
    host = urlsplit(url).netloc
    if host in BAD_HOSTS:
        raise requests.ConnectionError(f"{host} 접속 불가(이번 실행에서 이미 실패)")
    return host


def mark_if_unreachable(url, ex):
    if isinstance(ex, (requests.ConnectTimeout, requests.ConnectionError)):
        BAD_HOSTS.add(urlsplit(url).netloc)


BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
}


def get(url, verify=True, tries=3, browser=False):
    """접속이 끊기거나 느린 사이트가 있어서 몇 번 다시 시도한다.
    browser=True 이면 브라우저처럼 보이는 헤더로, 먼저 사이트 첫 화면을 열어 쿠키를 받은 뒤 접속한다."""
    check_host(url)
    last = None
    for n in range(tries):
        try:
            if browser:
                sp = urlsplit(url)
                origin = f"{sp.scheme}://{sp.netloc}/"
                sess = requests.Session()
                sess.headers.update(BROWSER_HEADERS)
                try:
                    sess.get(origin, timeout=(8, TIMEOUT), verify=verify)
                except requests.RequestException:
                    pass
                r = sess.get(url, headers={"Referer": origin}, timeout=(8, TIMEOUT), verify=verify)
            else:
                r = requests.get(url, headers=HEADERS, timeout=(8, TIMEOUT), verify=verify)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            return r
        except requests.RequestException as ex:
            last = ex
            mark_if_unreachable(url, ex)
            if urlsplit(url).netloc in BAD_HOSTS:
                break
            if n < tries - 1:
                time.sleep(2 * (n + 1))
    raise last


def post(url, data, verify=True, tries=2, extra=None):
    """검색 양식을 POST로 보내야 하는 사이트용."""
    check_host(url)
    last = None
    for n in range(tries):
        try:
            r = requests.post(url, data=data, headers={**HEADERS, **(extra or {})}, timeout=(8, TIMEOUT), verify=verify)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            return r
        except requests.RequestException as ex:
            last = ex
            mark_if_unreachable(url, ex)
            if urlsplit(url).netloc in BAD_HOSTS:
                break
            time.sleep(2 * (n + 1))
    raise last


def from_feed(src):
    items, errors = [], []
    for url in src["urls"]:
        try:
            r = get(url, src.get("verify", True))
            parsed = feedparser.parse(r.content)
            if not parsed.entries and not parsed.get("version"):
                raise ValueError("피드 형식이 아님")
            for e in parsed.entries:
                date = None
                if e.get("published_parsed"):
                    date = datetime(*e.published_parsed[:6]).strftime("%Y-%m-%d")
                if not passes((e.get("title") or "").strip(), src):
                    continue
                items.append({
                    "title": (e.get("title") or "").strip(),
                    "link": e.get("link", ""),
                    "date": date,
                })
        except Exception as ex:
            errors.append(f"{url} -> {ex}")
    return items, errors


DATE_RX = re.compile(r"(20\d{2})[-./](\d{1,2})[-./](\d{1,2})")


def row_date(a):
    """링크가 들어 있는 목록 행(tr/li)에서 YYYY-MM-DD 날짜를 찾는다."""
    row = a.find_parent(["tr", "li"])
    if not row:
        return None
    m = DATE_RX.search(row.get_text(" ", strip=True))
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    return f"{y:04d}-{mo:02d}-{d:02d}"


def from_links(src):
    url = src["url"]
    if src.get("post"):
        r = post(url, src["post"], src.get("verify", True))
    else:
        r = get(url, src.get("verify", True), browser=src.get("browser", False))
    soup = BeautifulSoup(r.text, "html.parser")
    root = soup.select_one(src["container"]) if src.get("container") else None
    root = root or soup
    keywords = src.get("keywords", [])
    link_rx = re.compile(src["link_regex"]) if src.get("link_regex") else None
    skip_titles = set(src.get("skip_titles", []))
    base = clean_link(url)

    items, seen, js_links, real_links = [], set(), 0, 0
    for a in root.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith("javascript:"):
            js_links += 1
            continue
        if href.startswith(("#", "mailto:", "tel:")):
            continue
        real_links += 1
        title = " ".join(a.get_text(" ", strip=True).split())
        if not title or title in skip_titles:
            continue
        if not passes(title, src):
            continue
        link = clean_link(urljoin(url, href))
        if link_rx and not link_rx.search(link):
            continue
        if link == base or link in seen:
            continue
        seen.add(link)
        items.append({"title": title, "link": link, "date": row_date(a)})

    errors = []
    if not items and js_links and not real_links:
        errors.append(f"{url} -> 자바스크립트 링크라 주소를 읽지 못함")
    return items, errors


def parse_citynet_rows(html, base):
    """citynet 고시/공고 목록의 행(<tr onclick="viewData('번호','A')">)을 읽는다."""
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for tr in soup.find_all("tr", onclick=True):
        m = re.search(r"viewData\('(\d+)'\s*,\s*'(\w*)'", tr["onclick"])
        tds = tr.find_all("td")
        if not m or len(tds) < 4:
            continue
        sno, gbn = m.group(1), m.group(2) or "A"
        link = urljoin(
            base,
            "/citynet/jsp/sap/SAPGosiBizProcess.do?command=searchDetail"
            f"&flag=gosiGL&svp=Y&sido=&sno={sno}&gosiGbn={gbn}",
        )
        title = " ".join(tds[1].get_text(" ", strip=True).split())
        date = " ".join(tds[3].get_text(" ", strip=True).split())
        rows.append({"title": title, "link": link,
                     "date": date if DATE_RX.fullmatch(date) else None})
    return rows


def from_citynet(src):
    """대구/경남/제주 등이 쓰는 고시공고 시스템. 제목 검색(POST)을 먼저 시도하고,
    안 되면 최신 목록 몇 페이지에서 제목을 거른다."""
    base = src["url"]
    pages = int(src.get("pages", 3))
    sess = requests.Session()
    sess.headers.update(HEADERS)
    verify = src.get("verify", True)

    def fetch(method, url, **kw):
        check_host(url)
        last = None
        for n in range(2):
            try:
                r = sess.request(method, url, timeout=(8, TIMEOUT), verify=verify, **kw)
                r.raise_for_status()
                r.encoding = r.apparent_encoding or "euc-kr"
                return r
            except requests.RequestException as ex:
                last = ex
                mark_if_unreachable(url, ex)
                if urlsplit(url).netloc in BAD_HOSTS:
                    break
                time.sleep(2 * (n + 1))
        raise last

    first = fetch("GET", base)
    soup = BeautifulSoup(first.text, "html.parser")
    form = soup.find("form", attrs={"name": "myform"}) or soup.find("form")
    hidden = {}
    if form:
        for i in form.find_all("input"):
            if i.get("name"):
                hidden[i["name"]] = i.get("value", "")
    action = urljoin(
        base,
        "/citynet/jsp/sap/SAPGosiBizProcess.do?command=searchList&flag=gosiGL&svp=Y&sido=",
    )

    found, errors = [], []
    start = (datetime.now(KST) - timedelta(days=365 * 5)).strftime("%Y%m%d")
    end = datetime.now(KST).strftime("%Y%m%d")
    for page in range(1, pages + 1):
        data = dict(hidden)
        data.update({
            "conTitle": src.get("search", "세부평가기준"),
            "conIfmStdt": f"{start[:4]}-{start[4:6]}-{start[6:]}", "conIfmStdt_Date": start,
            "conIfmEnddt": f"{end[:4]}-{end[4:6]}-{end[6:]}", "conIfmEnddt_Date": end,
            "currPageNo": str(page), "gosiGbn": hidden.get("gosiGbn") or "A",
        })
        try:
            r = fetch("POST", action, data=urlencode(data, encoding="euc-kr"),
                      headers={"Content-Type": "application/x-www-form-urlencoded; charset=euc-kr"})
        except Exception as ex:
            errors.append(f"{action} (page {page}) -> {ex}")
            break
        rows = parse_citynet_rows(r.text, base)
        if not rows:
            break
        found.extend(rows)

    # 검색이 먹히지 않은 경우를 대비해 최신 목록 첫 페이지도 함께 거른다
    found.extend(parse_citynet_rows(first.text, base))

    seen, items = set(), []
    for it in found:
        if it["link"] in seen or not passes(it["title"], src):
            continue
        seen.add(it["link"])
        items.append(it)
    return items, errors


def from_attach_list(src):
    """LH 자료실 팝업처럼 '문서명(YYYY/MM/DD)' 첨부 목록을 읽어 최신 N건만 남긴다."""
    r = post(src["url"], src["post"], src.get("verify", True))
    soup = BeautifulSoup(r.text, "html.parser")
    found = []
    for a in soup.find_all("a"):
        if "fn_attach_dnload" not in (a.get("onclick", "") + a.get("onkeypress", "")):
            continue
        title = " ".join(a.get_text(" ", strip=True).split())
        m = re.search(r"\((\d{4})/(\d{2})/(\d{2})\)\s*$", title)
        if not m or not passes(title, src):
            continue
        date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        key = hashlib.md5((src["link"] + title).encode("utf-8")).hexdigest()[:10]
        found.append({"id": f"{src['link']}#{key}", "title": f"{src.get('label', '')}{title}",
                      "link": src["link"], "date": date})
    found.sort(key=lambda x: x["date"], reverse=True)
    return found[: src.get("latest", 2)], []


def from_ebid_ex(src):
    """한국도로공사 전자조달(자바스크립트 화면). default.do 의 보안 토큰(CSRF)을 얻어
    자료실 분류별 파일 목록(findListBbsDetail.do)을 직접 읽는다. 파일마다 수정일이 있다."""
    found, errors = [], []
    base = src.get("base", "https://ebid.ex.co.kr")
    check_host(base)
    sess = requests.Session()
    try:
        r = sess.get(base + "/default.do", headers=HEADERS, timeout=(8, TIMEOUT))
        r.raise_for_status()
        m = re.search(r'name="_csrf"\s+content="([^"]+)"', r.text)
        if not m:
            raise ValueError("보안 토큰을 찾지 못함")
        token = m.group(1)
    except Exception as ex:
        mark_if_unreachable(base, ex)
        return [], [f"{base}/default.do -> {ex}"]
    hdr = {**HEADERS, "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
           "menucode": src.get("menucode", "NBBS00004"), "X-CSRF-TOKEN": token,
           "Accept": "application/json", "Referer": base + "/default.do"}
    kst = timezone(timedelta(hours=9))
    for gid, label in src["groups"]:
        try:
            r = sess.post(base + "/ui/sp/common/bbs/findListBbsDetail.do",
                          data=json.dumps({"grp_cd": gid, "editable": False}), headers=hdr, timeout=(8, TIMEOUT))
            r.raise_for_status()
            files = r.json()
        except Exception as ex:
            errors.append(f"{label} -> {ex}")
            continue
        rows = []
        for o in files:
            try:
                d = datetime.fromisoformat(o["mod_dt"].replace("Z", "+00:00")).astimezone(kst).strftime("%Y-%m-%d")
            except Exception:
                d = ""
            rows.append({"id": f"{src['link']}#{o.get('file_att_id') or o.get('att_file_nm')}",
                         "title": f"[{label}] {o.get('orgn_file_nm', '')}", "link": src["link"], "date": d})
        rows.sort(key=lambda x: x["date"], reverse=True)
        found += rows[: src.get("latest", 3)]
    return found, errors


def from_onclick_rows(src):
    """상세 주소가 없고 행마다 onclick="함수('번호')" 로만 열리는 게시판(경북 등).
    목록 주소(GET, {page} 가능)를 읽어 행의 번호·제목·날짜를 뽑는다. 링크는 목록 주소로 건다."""
    found, errors, seen = [], [], set()
    id_rx = re.compile(src.get("id_regex", r"\(\s*['\"]?([\w-]+)['\"]?"))
    for page in range(1, src.get("pages", 1) + 1):
        url = src["url"].replace("{page}", str(page))
        try:
            r = get(url, src.get("verify", True))
        except Exception as ex:
            errors.append(f"{url} -> {ex}")
            break
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.select(src.get("row_selector", "tbody tr"))
        if not rows:
            break
        for tr in rows:
            oc = next((t["onclick"] for t in [tr] + tr.find_all(True) if t.get("onclick")), "")
            m = id_rx.search(oc)
            tt = tr.select_one(src.get("title_selector", "a")) or tr
            title = " ".join(tt.get_text(" ", strip=True).split()).replace(" NEW", "")
            if not m or not title or not passes(title, src):
                continue
            dm = DATE_RX.search(tr.get_text(" ", strip=True))
            date = dm.group(0).replace(".", "-").replace("/", "-") if dm else ""
            iid = f"{src['link']}#{m.group(1)}"
            link = src["link_tpl"].replace("{id}", m.group(1)) if src.get("link_tpl") else src["link"]
            if iid in seen:
                continue
            seen.add(iid)
            found.append({"id": iid, "title": title, "link": link, "date": date})
    return found, errors


G2B_BASE = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService"


def from_g2b(src):
    """조달청 나라장터 입찰공고정보서비스(공공데이터포털 API)에서 기관별 용역 입찰공고를 읽는다.
    인증키는 환경변수 G2B_API_KEY(GitHub Secrets)로 받는다. 키가 없으면 건너뛰고 안내만 남긴다."""
    key = os.environ.get("G2B_API_KEY", "").strip()
    if not key:
        return [], ["G2B_API_KEY가 없어 나라장터 조회를 건너뜀(저장소 Settings > Secrets에 등록 필요)"]
    key = unquote(key)
    op = src.get("operation", "getBidPblancListInfoServc")
    url = f"{src.get('base', G2B_BASE)}/{op}"
    days = int(src.get("days", 10))
    now = datetime.now(KST)
    bgn = (now - timedelta(days=days)).strftime("%Y%m%d0000")
    end = now.strftime("%Y%m%d2359")
    found, errors, seen = [], [], set()
    for inst in src.get("institutions", []):
        for page in range(1, int(src.get("pages", 5)) + 1):
            params = {
                "serviceKey": key, "pageNo": page, "numOfRows": 100, "type": "json",
                "inqryDiv": "1", "inqryBgnDt": bgn, "inqryEndDt": end, "ntceInsttNm": inst,
            }
            try:
                r = get_params(url, params)
                body = r.json().get("response", {})
            except Exception as ex:
                errors.append(f"나라장터 {inst} -> {str(ex)[:120]}")
                break
            head = body.get("header", {})
            if str(head.get("resultCode", "00")) not in ("00", "0"):
                errors.append(f"나라장터 {inst} -> {head.get('resultCode')} {head.get('resultMsg')}")
                break
            b = body.get("body", {}) or {}
            its = b.get("items") or []
            if isinstance(its, dict):
                its = its.get("item") or []
            if isinstance(its, dict):
                its = [its]
            its = [x.get("item", x) if isinstance(x, dict) else x for x in its]
            if page == 1 and its:
                print(f"          (나라장터 응답 필드: {', '.join(list(its[0].keys())[:14])})")
            for x in its:
                title = (x.get("bidNtceNm") or "").strip()
                no = x.get("bidNtceNo") or ""
                if not title or not no or no in seen or not passes(title, src):
                    continue
                if inst not in (x.get("ntceInsttNm") or "") and inst not in (x.get("dminsttNm") or ""):
                    continue
                seen.add(no)
                link = x.get("bidNtceDtlUrl") or x.get("bidNtceUrl") or "https://www.g2b.go.kr"
                found.append({
                    "id": f"g2b:{no}", "title": f"[나라장터] {title}", "link": link,
                    "date": (x.get("bidNtceDt") or "")[:10] or None,
                })
            try:
                total = int(b.get("totalCount") or 0)
            except (TypeError, ValueError):
                total = 0
            if page * 100 >= total:
                break
    return found, errors


def get_params(url, params):
    last = None
    for n in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=(8, TIMEOUT))
            r.raise_for_status()
            return r
        except requests.RequestException as ex:
            last = ex
            time.sleep(2 * (n + 1))
    raise last


def dig(obj, path):
    for k in path.split("."):
        if obj is None:
            return None
        obj = obj.get(k) if isinstance(obj, dict) else None
    return obj


def from_json_api(src):
    """JSON 본문(POST)으로 목록을 주는 사이트(K-water 전자조달 등).
    body 안의 {page} 는 쪽수로 바뀐다. list_path/id_field/title_field/date_field 로 항목을 읽는다."""
    found, errors, seen = [], [], set()
    url = src["url"]
    hdr = {**HEADERS, "Content-Type": "application/json", "Accept": "application/json", **src.get("headers", {})}
    for page in range(1, src.get("pages", 1) + 1):
        body = json.loads(json.dumps(src["body"]).replace('"{page}"', str(page)).replace("{page}", str(page)))
        check_host(url)
        try:
            r = requests.post(url, data=json.dumps(body), headers=hdr, timeout=(8, TIMEOUT), verify=src.get("verify", True))
            r.raise_for_status()
            rows = dig(r.json(), src["list_path"]) or []
        except Exception as ex:
            mark_if_unreachable(url, ex)
            errors.append(f"{url} (page {page}) -> {ex}")
            break
        if not rows:
            break
        for o in rows:
            num = str(o.get(src.get("id_field", "id")))
            title = " ".join(htmllib.unescape(str(o.get(src.get("title_field", "title"), ""))).split())
            if num in seen or not title or not passes(title, src):
                continue
            seen.add(num)
            date = str(o.get(src.get("date_field", "date"), ""))[:10]
            prefix = ""
            if src.get("prefix_field") and o.get(src["prefix_field"]):
                prefix = f"[{' '.join(str(o[src['prefix_field']]).split())}] "
            found.append({"id": f"{src['link']}#{num}", "title": prefix + title, "link": src["link"], "date": date})
    return found, errors


def from_korail(src):
    """한국철도공사 전자조달 규정서식(자바스크립트 표). comnRfc.do 에 조회 조건을 폼으로 보내면
    JSON 문자열로 목록을 준다. 수정일(aedat)·제목(zztitle)을 읽는다."""
    base = src.get("base", "https://ebid.korail.com")
    check_host(base)
    found, errors, seen = [], [], set()
    for q in src["queries"]:
        p = [{"value_string": q.get("class", ""), "name": "I_ZZCLASS"},
             {"value_string": q.get("code", ""), "name": "I_ZZCODE"},
             {"value_string": q.get("text", ""), "name": "I_TEXT"}]
        try:
            r = requests.post(base + "/comnRfc.do",
                              data={"p": json.dumps(p, ensure_ascii=False), "fn": json.dumps({"ZFUNCNM": "ZMME_EBID_SERV_0001"})},
                              headers={**HEADERS, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/javascript, */*; q=0.01"},
                              timeout=(8, TIMEOUT))
            r.raise_for_status()
            itab = json.loads(r.json()["data"])["itab"]
            rows = next(x["value"] for x in itab if isinstance(x.get("value"), list))
        except Exception as ex:
            mark_if_unreachable(base, ex)
            errors.append(f"{base}/comnRfc.do -> {ex}")
            break
        for o in rows:
            title = " ".join(str(o.get("zztitle", "")).split())
            key = (o.get("zzclass"), o.get("zzcode"), str(o.get("zseq", "")).strip())
            if key in seen or not title or not passes(title, src):
                continue
            seen.add(key)
            d = str(o.get("aedat", ""))
            date = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 and d != "00000000" else ""
            kind = f"[{o.get('zzclass_t', '')}] " if o.get("zzclass_t") else ""
            found.append({"id": f"{src['link']}#{key[0]}-{key[1]}-{key[2]}", "title": kind + title,
                          "link": src["link"], "date": date})
    return found, errors


def from_table_rows(src):
    """링크 없이 표 행만 있는 게시판(국가철도공단 자료실 등). url 의 {page} 를 쪽수로 바꿔 읽는다."""
    found, errors = [], []
    for page in range(1, src.get("pages", 3) + 1):
        url = src["url"].replace("{page}", str(page))
        try:
            r = get(url, src.get("verify", True))
        except Exception as ex:
            errors.append(f"{url} -> {ex}")
            break
        soup = BeautifulSoup(r.text, "html.parser")
        rows = [td.parent for td in soup.select(src.get("title_selector", "td.t_left"))]
        if not rows:
            break
        for tr in rows:
            tds = tr.find_all("td")
            title = " ".join(tr.select_one(src.get("title_selector", "td.t_left")).get_text(" ", strip=True).split())
            num = tr.select_one(src.get("id_selector", "td.irNum"))
            num = num.get_text(strip=True) if num else title
            kind = tds[1].get_text(" ", strip=True) if len(tds) > 1 and src.get("prefix_kind") else ""
            m = DATE_RX.search(tds[-1].get_text(" ", strip=True))
            date = m.group(0).replace(".", "-").replace("/", "-") if m else ""
            if passes(title, src):
                found.append({"id": f"{src.get('link', src['url'])}#{num}", "title": (kind + " " + title).strip(),
                              "link": src.get("link", src["url"]), "date": date})
    return found, errors


def from_json_list(src):
    """JSON 으로 목록을 주는 게시판(서울시, 경기도 등). url 의 {page} 를 쪽수로 바꾼다.
    post 가 있으면 POST 로 보내고, 값 안의 {page} 도 쪽수로 바꾼다."""
    found, errors = [], []
    seen = set()
    for page in range(1, src.get("pages", 1) + 1):
        url = src["url"].replace("{page}", str(page))
        try:
            if src.get("post") is not None:
                data = {k: str(v).replace("{page}", str(page)) for k, v in src["post"].items()}
                r = post(url, data, src.get("verify", True), extra={"X-Requested-With": "XMLHttpRequest", "Referer": src.get("referer", url)})
            else:
                r = get(url, src.get("verify", True))
            data = r.json()
        except Exception as ex:
            errors.append(f"{url} -> {ex}")
            break
        rows = []
        for key in src.get("list_keys", ["listVO"]):
            box = data.get(key) or []
            if isinstance(box, dict):
                box = box.get("listObject") or []
            rows += box
        if not rows:
            break
        for o in rows:
            num = str(o.get(src.get("id_field", "nttNo")))
            if num in seen:
                continue
            seen.add(num)
            title = " ".join(htmllib.unescape(str(o.get(src.get("title_field", "sj"), ""))).split())
            val = o.get(src.get("date_field", "beginDttm"))
            date = ""
            try:
                if isinstance(val, str) and "-" in val:
                    date = val[:10]
                else:
                    date = datetime.fromtimestamp(int(val) / 1000, timezone(timedelta(hours=9))).strftime("%Y-%m-%d")
            except Exception:
                date = ""
            link = src.get("link_template", src.get("link", src["url"])).replace("{id}", num)
            if passes(title, src):
                found.append({"id": link, "title": title, "link": link, "date": date})
    return found, errors


def from_hash(src):
    url = src["url"]
    r = get(url, src.get("verify", True))
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    root = soup.select_one(src["selector"]) if src.get("selector") else None
    root = root or soup.body or soup
    text = " ".join(root.get_text(" ", strip=True).split())
    if src.get("include_onclick"):  # 링크가 onclick 으로만 걸린 페이지(농어촌공사 입찰자료 등)
        text += " " + " ".join(sorted(re.findall(r"window\.open\('([^']+)'", r.text)))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    item = {
        "id": f"hash:{digest}",
        "title": "페이지 내용 변경 감지",
        "link": url,
        "date": None,
    }
    return [item], []


def run_site(site, prev):
    HIDDEN.clear()
    prev_items = (prev or {}).get("items", [])
    had_prev = bool(prev_items)
    merged = {i["id"]: i for i in prev_items}

    fetched, errors, ok_sources = [], [], 0
    for src in site.get("sources", []):
        if not src_wanted(src):
            continue
        try:
            kind = src["type"]
            if kind == "feed":
                its, errs = from_feed(src)
            elif kind == "links":
                its, errs = from_links(src)
            elif kind == "citynet":
                its, errs = from_citynet(src)
            elif kind == "json_list":
                its, errs = from_json_list(src)
            elif kind == "table_rows":
                its, errs = from_table_rows(src)
            elif kind == "korail":
                its, errs = from_korail(src)
            elif kind == "json_api":
                its, errs = from_json_api(src)
            elif kind == "onclick_rows":
                its, errs = from_onclick_rows(src)
            elif kind == "ebid_ex":
                its, errs = from_ebid_ex(src)
            elif kind == "attach_list":
                its, errs = from_attach_list(src)
            elif kind == "g2b":
                its, errs = from_g2b(src)
            elif kind == "hash":
                its, errs = from_hash(src)
            else:
                raise ValueError(f"알 수 없는 type: {kind}")
            fetched.extend(its)
            errors.extend(errs)
            if its or not errs:
                ok_sources += 1
        except Exception as ex:
            errors.append(f"{src.get('url') or src.get('urls')} -> {ex}")

    # 제외 분야 제거(이미 쌓인 항목 포함). 페이지 변경 감지용 hash 항목은 그대로 둔다.
    for it in fetched:
        if EXCLUDE_TITLE.search(it.get("title") or ""):
            HIDDEN.add(" ".join((it.get("title") or "").split()))
    fetched = [it for it in fetched if not EXCLUDE_TITLE.search(it.get("title") or "")]
    merged = {
        k: v for k, v in merged.items()
        if k.startswith("hash:") or not EXCLUDE_TITLE.search(v.get("title") or "")
    }
    filters = [x for x in site.get("sources", []) if x["type"] != "hash"]
    if filters:
        merged = {
            k: v for k, v in merged.items()
            if k.startswith("hash:") or any(passes(v["title"], f, track=False) for f in filters)
        }

    for it in fetched:
        iid = it.get("id") or it["link"]
        if iid in merged:
            old = merged[iid]
            if it["title"]:
                old["title"] = it["title"]
            if it.get("date") and not old.get("date"):
                old["date"] = it["date"]
        else:
            merged[iid] = {
                "id": iid,
                "title": it["title"],
                "link": it["link"],
                "date": it.get("date"),
                "first_seen": today(),
                # 첫 수집분은 기준본이라 '새 항목'으로 표시하지 않는다.
                "baseline": (not had_prev) or is_old_date(it.get("date")),
            }

    for sd in site.get("seed", []):
        sid = sd.get("id") or sd["link"]
        if sid not in merged:
            merged[sid] = {
                "id": sid, "title": sd["title"], "link": sd["link"],
                "date": sd.get("date"), "first_seen": today(), "baseline": True,
            }

    items = sorted(
        merged.values(),
        key=lambda i: (i.get("date") or "", i["first_seen"]),
        reverse=True,
    )[:MAX_ITEMS]

    if not site.get("sources") and not site.get("seed"):
        status = "pending"
    elif not site.get("sources"):
        status = "ok"  # 수동 등록(seed)만 있는 곳
    elif errors and ok_sources == 0:
        status = "stale" if (prev or {}).get("last_success") else "error"
    elif errors:
        status = "partial"
    elif not items:
        status = "empty"
    else:
        status = "ok"

    return {
        "id": site["id"],
        "name": site["name"],
        "url": site.get("url") or site.get("home"),
        "home": site.get("home"),
        "note": site.get("note", ""),
        "status": status,
        "checked_at": datetime.now(KST).isoformat(timespec="minutes"),
        "last_success": (
            datetime.now(KST).isoformat(timespec="minutes")
            if ok_sources
            else (prev or {}).get("last_success")
        ),
        "errors": errors,
        "items": items,
        # 찾았지만 제외 기준(환경영향·전기·(안) 의견수렴 등) 때문에 숨긴 공고. 화면에서 '관련 공고 없음' 이유를 보여 주려고 남긴다.
        "hidden": sorted(h for h in HIDDEN if h not in {i["title"] for i in items})[:30],
    }


def inspect_pages():
    """inspect.json 에 적힌 주소의 화면 구조를 debug/ 폴더에 저장한다(수집 방법을 찾을 때만 사용)."""
    path = ROOT / "inspect.json"
    if not path.exists():
        return
    out_dir = ROOT / "debug"
    out_dir.mkdir(exist_ok=True)
    for item in json.loads(path.read_text(encoding="utf-8")):
        name, url = item["name"], item["url"]
        try:
            r = post(url, item["post"], item.get("verify", True)) if item.get("post") else get(url, item.get("verify", True), tries=2)
        except Exception as ex:
            (out_dir / f"{name}.error.txt").write_text(f"{url}\n{ex}\n", encoding="utf-8")
            print(f"[inspect] {name} 실패: {ex}")
            continue
        for old in out_dir.glob(f"{name}.*"):
            old.unlink()
        html = r.text
        (out_dir / f"{name}.html").write_text(html[:400_000], encoding="utf-8")
        soup = BeautifulSoup(html, "html.parser")
        lines = [f"URL: {r.url}", f"STATUS: {r.status_code}  LEN: {len(html)}",
                 f"TITLE: {soup.title.get_text(strip=True) if soup.title else ''}", ""]
        for f in soup.find_all("form")[:6]:
            names = [i.get("name") for i in f.find_all(["input", "select"]) if i.get("name")]
            lines.append(f"FORM action={f.get('action')} method={f.get('method')} fields={names}")
        lines.append("")
        for a in soup.find_all("a")[:150]:
            txt = " ".join(a.get_text(" ", strip=True).split())[:80]
            attrs = {k: v for k, v in a.attrs.items() if k in ("href", "onclick", "data-id", "data-sno")}
            lines.append(f"A {attrs} | {txt}")
        (out_dir / f"{name}.links.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"[inspect] {name} 저장 ({len(html)}자)")


def main():
    config = json.loads((ROOT / "sites.json").read_text(encoding="utf-8"))
    data_path = ROOT / "data.json"
    prev_by_id = {}
    if data_path.exists():
        try:
            old = json.loads(data_path.read_text(encoding="utf-8"))
            prev_by_id = {s["id"]: s for s in old.get("sites", [])}
        except Exception as ex:
            print(f"이전 data.json을 읽지 못함(무시): {ex}")

    if any(
        s.get("verify") is False
        for site in config["sites"]
        for s in site.get("sources", [])
    ):
        import urllib3
        urllib3.disable_warnings()

    sites = []
    for site in config["sites"]:
        prev = prev_by_id.get(site["id"])
        if prev and site.get("sources") and not any(src_wanted(x) for x in site["sources"]):
            sites.append(prev)  # 이번 실행에서 맡을 게시판이 없으면 이전 결과를 그대로 둔다
            continue
        result = run_site(site, prev)
        if (MODE == "hosted" and prev and prev.get("status") == "ok"
                and result["status"] in ("error", "stale")
                and any(x.get("runner") == "local" for x in site.get("sources", []))):
            print(f"          (GitHub 서버에서 막힘 → 내 PC가 모아 둔 이전 결과 유지)")
            sites.append(prev)
            continue
        result["group"] = site.get("group", "광역지자체")
        sites.append(result)
        print(f"[{result['status']:>7}] {result['name']} 항목 {len(result['items'])}개")
        for err in result["errors"]:
            print(f"          ! {err}")

    out = {
        "updated_at": datetime.now(KST).isoformat(timespec="minutes"),
        "sites": sites,
    }
    data_path.write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (ROOT / "debug").mkdir(exist_ok=True)
    inspect_pages()
    return 0


if __name__ == "__main__":
    sys.exit(main())
