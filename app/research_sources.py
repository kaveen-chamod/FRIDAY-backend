"""Bounded search and extractive evidence. Publisher text is never a tool instruction."""
import ipaddress
import re
import socket
import time
from urllib.parse import urlsplit

from memory.private_context import safe


def public_url(url):
    if len(url) > 260 or re.search(r"[\s\\@#\x00-\x1f]", url):
        raise ValueError()
    p = urlsplit(url)
    host = p.hostname or ""
    if (p.scheme != "https" or p.port not in (None, 443) or p.query
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}", host)):
        raise ValueError()
    return host, p.path or "/"


def page(url):
    import urllib3
    host, path = public_url(url)
    addresses = [ipaddress.ip_address(row[4][0]) for row in
                 socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not addresses or any(not ip.is_global or ip.is_multicast or
                            (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))
                            for ip in addresses):
        raise ValueError()
    with urllib3.HTTPSConnectionPool(str(addresses[0]), port=443, server_hostname=host,
                                     assert_hostname=host, cert_reqs="CERT_REQUIRED",
                                     timeout=urllib3.Timeout(total=3)) as pool:
        with pool.request("GET", path, headers={"Host": host, "Accept-Encoding": "identity"},
                          retries=False, redirect=False, preload_content=False) as response:
            if (response.status != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                    or response.headers.get("Content-Type", "").split(";")[0].lower() != "text/html"):
                raise ValueError()
            data = response.read(400001)
            if len(data) > 400000:
                raise ValueError()
            return data


def search(query):
    from actions.web_search import _get_ddgs
    return _get_ddgs()(timeout=6).text(query, max_results=10, backend="duckduckgo")


def family(host):
    parts = host.split(".")
    depth = 3 if len(parts[-1]) == 2 and parts[-2] in {"gov","ac","edu","co","org","com","net"} else 2
    return ".".join(parts[-depth:])


def clean(text):
    return " ".join(text.casefold().split()).strip(" .?!")


def terms(text):
    return set(re.findall(r"[^\W\d_]+", clean(text))) - set(
        "what which why when is was are the and in of a an how does do on for to not no".split())


def extract(query, html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script, style, nav, footer, form, aside, [hidden]"):
        node.decompose()
    topic = terms(query)
    best, excerpt = 0, ""
    for para in (soup.article or soup).find_all("p", limit=100):
        for line in re.split(r"(?<=[.!?])\s+", para.get_text(" ", strip=True)):
            words = line.split()
            if not 3 <= len(words) <= 20 or len(line) > 210:
                continue
            shared = len(topic & terms(line))
            score = shared + int(clean(query) == clean(line))
            if shared >= max(1, len(topic)*0.5) and score > best:
                excerpt = safe(line, 210)
                best = score
    if not excerpt:
        raise ValueError()
    date = soup.select_one('meta[property="article:published_time"], time[datetime]')
    stamp = (date.get("content") or date.get("datetime") or "")[:10] if date else ""
    return dict(text=excerpt, author=bool(soup.select_one('meta[name="author"], [rel="author"]')),
                date=stamp if re.fullmatch(r"\d{4}-\d\d-\d\d", stamp) else "")


def collect(query, lookup=search, fetch=page):
    results, seen = [], set()
    deadline = time.monotonic() + 19
    for row in list(lookup(query))[:10]:
        if time.monotonic() > deadline or len(results) == 4:
            break
        try:
            url = row["href"]
            host, _ = public_url(url)
            if family(host) in seen:
                continue
            source = extract(query, fetch(url))
            seen.add(family(host))
            source.update(url=url, host=host)
            results.append(source)
        except Exception:
            continue
    return results


def signature(line):
    line = clean(line)
    polarity = bool(re.search(r"\b(?:not|never|no|cannot)\b", line))
    shape = re.sub(r"\b(?:not|never|no)\s+", "", line)
    numbers = re.findall(r"[-+]?\d+(?:[.,]\d+)*", shape)
    return re.sub(r"[-+]?\d+(?:[.,]\d+)*", "#", shape), numbers, polarity


def verdict(item):
    lines = [source["text"] for source in item["sources"]]
    if item["verify"]:
        lines.insert(0, item["query"])
    matches = []
    for i, line in enumerate(lines):
        shape, numbers, polarity = signature(line)
        for j, other in enumerate(lines[:i]):
            context, values, sign = signature(other)
            if shape == context and (numbers != values or polarity != sign):
                refs = ["claim" if item["verify"] and k == 0 else f"[{k+1-int(item['verify'])}]"
                        for k in (j, i)]
                return "Possible conflict " + " / ".join(refs) + " · check context and dates."
        if item["verify"] and i and clean(line) == clean(item["query"]):
            matches.append(f"[{i}]")
    if matches:
        return "Claim wording matches " + " ".join(matches) + " · independent confirmation unknown."
    if len(set(map(clean, lines))) < len(lines):
        return "Repeated wording · possibly syndicated."
    return "Insufficient evidence for a verified conclusion."
