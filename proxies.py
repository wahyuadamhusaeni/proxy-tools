from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import io
from ipaddress import ip_address
import json
import re
from urllib.parse import urlsplit

import certifi
import pycurl


PROTOCOLS = ('http', 'https', 'socks4', 'socks5')
CHECK_URL = 'https://api.ipify.org?format=json'
MAX_LIST = 8 * 1024 * 1024
GEONODE = 'https://proxylist.geonode.com/api/proxy-list?limit=500&page={}&sort_by=lastChecked&sort_type=desc'
PROXORA = 'https://api.proxora.io/api/tools/free-proxies?per_page=500&page={}'


@dataclass(frozen=True)
class Source:
    name: str
    project: str
    feeds: tuple[tuple[str, str], ...]
    layout: str = 'text'

    @property
    def category(self):
        return 'github' if self.project.startswith('https://github.com/') else 'web'


def github(name, repo, path, protocols=('http',), layout='text'):
    root = f'https://raw.githubusercontent.com/{repo}/'
    feeds = tuple((root + path.format(p=p, upper=p.upper()), p) for p in protocols)
    return Source(name, f'https://github.com/{repo}', feeds, layout)


def website(name, domain):
    return Source(name, f'https://{domain}', tuple(
        (f'https://{domain}/{p}.txt', p) for p in PROTOCOLS
    ))


def api_source(name, project, template, protocols):
    return Source(name, project, tuple((template.format(p=p), p) for p in protocols))


STANDARD = ('http', 'socks4', 'socks5')
SOURCES = (
    github('Proxifly', 'proxifly/free-proxy-list', 'main/proxies/all/data.txt'),
    github('monosans', 'monosans/proxy-list', 'main/proxies/all.txt'),
    github('TheSpeedX', 'TheSpeedX/PROXY-List', 'master/{p}.txt', STANDARD),
    github('ProxyScrape', 'ProxyScrape/free-proxy-list', 'main/proxies/all/data.txt'),
    github('FusionProxies', 'FusionProxies/free-proxy-list', 'main/proxies/all.txt'),
    github('Litport', 'litportnet/free-proxy-list', 'live/proxies/all.txt'),
    github('ProxMint', 'proxmint/free-proxy-list', 'main/proxies/all.txt'),
    github('Maximilian Feix', 'maximilianfeix/free-proxy-list', 'main/all.txt'),
    github('mmpx12', 'mmpx12/proxy-list', 'HEAD/proxies.txt'),
    github('Hproxy', 'hproxy-com/free-proxy-list', 'main/{p}.txt', PROTOCOLS),
    github('Dahono', 'Dahono-com/free-proxy-list', 'main/proxies/{p}.txt', PROTOCOLS),
    github('Proxy Free', 'proxy-free/free-proxy-list', 'main/{p}.txt', STANDARD),
    github('GProxy', 'gproxynet/free-proxy-list', 'main/{p}.txt', STANDARD),
    github('Proxio', 'proxio-io/proxy-list', 'main/{p}.txt', PROTOCOLS),
    github('Vakhov', 'vakhov/fresh-proxy-list', 'master/{p}.txt', PROTOCOLS),
    github('Hookzof', 'hookzof/socks5_list', 'master/proxy.txt', ('socks5',)),
    github('Roosterkid', 'roosterkid/openproxylist', 'main/{upper}_RAW.txt',
           ('https', 'socks4', 'socks5')),
    github('HideIP.me', 'zloi-user/hideip.me', 'main/{p}.txt', PROTOCOLS),
    github('Sunny9577', 'sunny9577/proxy-scraper', 'master/generated/http_proxies.txt'),
    website('ProxySpace', 'proxyspace.pro'),
    website('OpenProxyList', 'api.openproxylist.xyz'),
    github('IPLocate', 'iplocate/free-proxy-list', 'main/protocols/{p}.txt', PROTOCOLS),
    github('ElliottOphellia', 'elliottophellia/proxylist',
           'master/results/{p}/global/{p}_checked.txt', STANDARD),
    github('ALIILAPRO', 'ALIILAPRO/Proxy', 'main/{p}.txt', STANDARD),
    github('ErcinDedeoglu', 'ErcinDedeoglu/proxies', 'main/proxies/{p}.txt', PROTOCOLS),
    github('mzyui', 'mzyui/proxy-list', 'main/{p}.txt', STANDARD),
    github('Fyvri', 'fyvri/fresh-proxy-list', 'archive/storage/classic/{p}.txt', PROTOCOLS),
    github('MADEVAL', 'MADEVAL/free-proxy-list', 'main/{p}.txt', PROTOCOLS),
    github('Argh94', 'Argh94/Proxy-List', 'HEAD/{upper}.txt', STANDARD),
    github('Watchttvv', 'watchttvv/free-proxy-list', 'HEAD/proxy.txt', layout='annotated'),
    github('Vann-Dev', 'Vann-Dev/proxy-list', 'HEAD/proxies/{p}.txt', PROTOCOLS),
    github('MrMarble', 'MrMarble/proxy-list', 'HEAD/{p}.txt', PROTOCOLS),
    github('Thordata', 'Thordata/awesome-free-proxy-list', 'HEAD/proxies/{p}.txt', PROTOCOLS),
    github('VPSLabCloud', 'VPSLabCloud/VPSLab-Free-Proxy-List', 'HEAD/{p}_all.txt', STANDARD),
    github('Stormsia', 'stormsia/proxy-list', 'HEAD/working_proxies.txt'),
    github('VMHeaven', 'vmheaven/VMHeaven.io-Free-Proxy-List', 'HEAD/{p}.txt', PROTOCOLS),
    github('Proxy Health', 'xyzs996/free-proxy-health-list', 'HEAD/{p}.txt', PROTOCOLS),
    github('DailyProxy', 'handeveloper1/DailyProxy---Auto-Update-List', 'HEAD/Proxy-TuanMinPay/http.txt'),
    github('Solproxy', 'solproxy/sol-free-proxy-list', 'HEAD/{p}.txt', ('http', 'https')),
    github('Komutan234', 'komutan234/Proxy-List-Free', 'HEAD/proxies/{p}.txt', STANDARD),
    github('Bes-js', 'Bes-js/public-proxy-list', 'HEAD/proxies.txt'),
    github('Rituraj', 'theriturajps/proxy-list', 'HEAD/proxies.txt'),
    github('6yyn', '6yyn/free-proxy-list', 'HEAD/{p}.txt', ('http', 'https')),
    github('CB-X2-Jun', 'CB-X2-Jun/proxy-lists', 'HEAD/proxy.txt', layout='country_suffix'),
    github('Z3a4', 'z3a4/free-proxy-list', 'HEAD/proxies/unchecked/{p}-proxies.txt', PROTOCOLS),
    github('ProxyGenerator', 'proxygenerator1/ProxyGenerator', 'HEAD/Stable/{p}.txt', PROTOCOLS),
    github('LoneKingCode', 'LoneKingCode/free-proxy-db', 'HEAD/proxies/http.txt'),
    github('EDT-Pages', 'EDT-Pages/Proxy-List', 'HEAD/data/{p}.json',
           ('http', 'https', 'socks5'), 'json'),
    github('Rix4uni', 'rix4uni/fresh-proxy-list', 'HEAD/proxylist.json', layout='flags'),
    api_source('FreeProxyHub', 'https://freeproxyhub.net/api',
               'https://freeproxyhub.net/api/v1/proxies?protocol={p}&format=txt', STANDARD),
    api_source('Proxy Scraper', 'https://proxyscraper.com/api',
               'https://api.proxyscraper.com/v1/{p}.txt', ('http', 'socks5')),
    api_source('ProxyNests', 'https://proxynests.net/',
               'https://api.proxynests.net/public/proxies?protocol={p}&limit=300&format=text', STANDARD),
    api_source('FreeProxyDB', 'https://freeproxydb.com/documentation/apiDocs',
               'https://freeproxydb.com/api/proxy/search?protocol={p}&page_size=100&fields=connect_string', STANDARD),
    api_source('Proxy-List.download', 'https://www.proxy-list.download/',
               'https://www.proxy-list.download/api/v1/get?type={p}', ('http', 'https')),
    Source('Spys.me', 'https://spys.me/proxy.txt',
           (('https://spys.me/proxy.txt', 'http'),), 'annotated'),
    Source('ProxyLister', 'https://proxylister.com/api',
           (('https://proxylister.com/api/v1/proxies/export?format=csv', 'http'),), 'csv'),
    Source('Proxora', 'https://proxora.io/free-proxy-list/api', ((PROXORA.format(1), 'http'),), 'paged'),
    Source('GeoNode', 'https://geonode.com/free-proxy-list', ((GEONODE.format(1), 'http'),), 'paged'),
    github('SevenworksDev', 'SevenworksDev/proxy-list', 'HEAD/proxies/{p}.txt', PROTOCOLS),
    github('SoliSpirit', 'SoliSpirit/proxy-list', 'HEAD/{p}.txt', PROTOCOLS),
    github('Tsprnay', 'Tsprnay/Proxy-lists', 'HEAD/proxies/{p}.txt', PROTOCOLS),
)


def source_stats(db):
    # Ignore history for feeds that have since been retired.
    feeds = {row['url']: row for row in db.execute('SELECT * FROM feed')}
    for source in sorted(SOURCES, key=lambda s: s.name.lower()):
        rows = [feeds[url] for url, _ in source.feeds if url in feeds]
        yield {
            'name': source.name,
            'category': source.category,
            'project': source.project,
            'feeds': len(source.feeds),
            'valid': sum(row['valid'] for row in rows),
            'success': sum(row['error'] is None for row in rows),
            'last': max((row['fetched_at'] for row in rows), default=None),
            'errors': [row['error'] for row in rows if row['error']],
        }


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


IPV4_LINE = re.compile(r'([0-9.]+):([0-9]{1,5})')


def parse_list(content, default, cancel=None):
    entries = set()
    skipped = 0
    for line in re.split(r'[\r\n,]+', content.lstrip('\ufeff')):
        if cancel is not None and cancel.is_set():
            return [], 0
        token = line.split('#', 1)[0].strip()
        if not token:
            continue
        try:
            if match := IPV4_LINE.fullmatch(token):
                value, raw_port = match.groups()
                port = int(raw_port)
                address = ip_address(value)
                if not 0 < port <= 65535 or not is_public(address):
                    raise ValueError
                entries.add((f'{default}://{value}:{port}', default))
                continue
            if any(c.isspace() for c in token) or '%' in token:
                raise ValueError
            url = urlsplit(token if '://' in token else f'{default}://{token}')
            scheme = {'socks5h': 'socks5', 'socks4a': 'socks4'}.get(url.scheme, url.scheme)
            if (scheme not in PROTOCOLS or url.username is not None or not url.port
                    or url.path not in ('', '/') or url.query or url.fragment):
                raise ValueError
            address = ip_address(url.hostname)
            if not is_public(address):
                raise ValueError
            host = f'[{address}]' if address.version == 6 else str(address)
            entries.add((f'{scheme}://{host}:{url.port}', scheme))
        except ValueError:
            skipped += 1
    return sorted(entries), skipped


def is_public(address):
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    return address.version == 4 or not (address.ipv4_mapped or address.is_site_local)


def request_https(url, timeout, limit, proxy='', cancel=None):
    data = bytearray()

    def consume(chunk):
        if len(data) + len(chunk) > limit:
            return 0
        data.extend(chunk)
        return len(chunk)

    with pycurl.Curl() as curl:
        curl.setopt(pycurl.URL, url)
        curl.setopt(pycurl.PROXY, proxy)
        curl.setopt(pycurl.NOPROXY, '')
        curl.setopt(pycurl.NOSIGNAL, 1)
        curl.setopt(pycurl.PROTOCOLS, pycurl.PROTO_HTTPS)
        curl.setopt(pycurl.ACCEPT_ENCODING, '')
        curl.setopt(pycurl.TIMEOUT_MS, int(timeout * 1000))
        curl.setopt(pycurl.CAINFO, certifi.where())
        if proxy.startswith('https://'):
            curl.setopt(pycurl.PROXY_CAINFO, certifi.where())
        curl.setopt(pycurl.USERAGENT, 'ProxyTools/1.0')
        curl.setopt(pycurl.WRITEFUNCTION, consume)
        if cancel is not None:
            curl.setopt(pycurl.NOPROGRESS, 0)
            curl.setopt(pycurl.XFERINFOFUNCTION, lambda *_: int(cancel.is_set()))
        curl.perform()
        return curl.getinfo(pycurl.RESPONSE_CODE), bytes(data), round(curl.getinfo(pycurl.TOTAL_TIME) * 1000)


def paged_records(url, cancel):
    templates = {pattern.format(1): pattern for pattern in (GEONODE, PROXORA)}
    template = templates[url]
    for page in range(1, 21):
        if cancel.is_set():
            return
        code, body, _ = request_https(template.format(page), 15, MAX_LIST, cancel=cancel)
        if code != 200:
            raise ValueError(f'HTTP {code} pada halaman {page}')
        data = json.loads(body)
        records = data['data'] if template == GEONODE else data['items']
        yield from records
        if not records or page * 500 >= int(data['total']):
            break


def structured_lines(records, layout):
    for item in records:
        if not isinstance(item, dict):
            continue
        host = item.get('ip') or item.get('host')
        port = str(item.get('port', ''))
        if not isinstance(host, str) or not port.isdecimal():
            continue
        try:
            address = ip_address(host)
        except ValueError:
            continue
        host = f'[{address}]' if address.version == 6 else str(address)
        if layout == 'flags':
            protocols = [key for key in STANDARD if item.get(key) == '1']
        else:
            protocols = item.get('protocols') or [item.get('protocol')]
        for value in protocols:
            scheme = str(value).lower()
            if scheme in PROTOCOLS:
                yield f'{scheme}://{host}:{port}'


def feed_text(url, layout, cancel):
    if layout == 'paged':
        return '\n'.join(structured_lines(paged_records(url, cancel), layout))
    code, body, _ = request_https(url, 25, MAX_LIST, cancel=cancel)
    if code != 200:
        raise ValueError(f'HTTP {code}')
    content = body.decode('utf-8-sig', errors='replace')
    if layout in ('json', 'flags', 'csv'):
        records = csv.DictReader(io.StringIO(content)) if layout == 'csv' else json.loads(content)
        return '\n'.join(structured_lines(records, layout))
    if layout == 'annotated':
        return '\n'.join(line.split(maxsplit=1)[0] for line in content.splitlines() if line.strip())
    if layout == 'country_suffix':
        return re.sub(r'(?m):[A-Z]{2}(?=\r?$)', '', content)
    if '/zloi-user/hideip.me/' in url or '/sunny9577/proxy-scraper/' in url:
        # These lists append a country or type after the IPv4 port.
        content = re.sub(r'(?m)^([0-9.]+:[0-9]+):[^\r\n]+', r'\1', content)
    return content


def fetch_feed(url, protocol, cancel, layout='text'):
    content = feed_text(url, layout, cancel)
    entries, _ = parse_list(content, protocol, cancel)
    if not entries:
        raise ValueError('Daftar kosong atau format tidak dikenali')
    return entries


def check_proxy(proxy, timeout, cancel):
    transport = proxy.replace('socks5://', 'socks5h://', 1)
    try:
        code, body, elapsed = request_https(CHECK_URL, timeout, 2048, transport, cancel)
        if code != 200:
            raise ValueError(f'HTTP {code}')
        result = json.loads(body)
        if not isinstance(result, dict) or not isinstance(result.get('ip'), str):
            raise ValueError('Respons IP tidak valid')
        exit_ip = ip_address(result['ip'])
        if not exit_ip.is_global or exit_ip.is_multicast:
            raise ValueError('IP keluar bukan IP publik')
        return ('active', elapsed, str(exit_ip), None, timestamp(), proxy)
    except pycurl.error as error:
        code, detail = error.args
        reason = {
            7: 'Koneksi ke proxy gagal',
            28: 'Waktu tunggu habis',
            35: 'Negosiasi TLS gagal',
            56: 'Gagal menerima data',
            60: 'Sertifikat TLS tidak valid',
            97: 'Negosiasi proxy gagal',
        }.get(code, 'Kesalahan koneksi')
        return ('failed', None, None, f'{reason} ({code}) · {detail[:240]}', timestamp(), proxy)
    except ValueError as error:
        return ('failed', None, None, str(error)[:300], timestamp(), proxy)


def completed_batches(items, workers, operation, cancel):
    items = iter(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = set()

        def fill():
            while len(futures) < workers and not cancel.is_set():
                try:
                    item = next(items)
                except StopIteration:
                    break
                futures.add(pool.submit(operation, item))

        fill()
        while futures and not cancel.is_set():
            done, futures = wait(futures, timeout=0.25, return_when=FIRST_COMPLETED)
            if done and not cancel.is_set():
                yield [future.result() for future in done]
            fill()
