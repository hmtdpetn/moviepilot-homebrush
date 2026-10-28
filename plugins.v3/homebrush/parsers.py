"""Offline RSS, existing detail-heading and metainfo parsing; never fetch pages."""
from dataclasses import dataclass, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from hashlib import sha1
from pathlib import PurePosixPath
from urllib.parse import urljoin
import re
from lxml import etree, html
from .policy import GuardError, checked_url, torrent_id, stamp


@dataclass(frozen=True)
class Candidate:
    """One feed/API candidate; unknown promotion is distinct from ordinary."""
    site: str
    tid: str
    title: str
    size: int
    detail: str
    download: str
    published: float = 0
    deadline: float = 0
    free: bool | None = None
    hr: bool | None = None


def parse_rss(content, key, base):
    """Parse only supplied XML with entities/network disabled, cap the batch."""
    if len(content) > 8 * 1024 * 1024 or b'<!DOCTYPE' in content.upper():
        raise GuardError('RSS过大或包含外部声明')
    try:
        root = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError:
        raise GuardError('RSS不是有效XML') from None
    if root.tag not in {'rss', '{http://www.w3.org/2005/Atom}feed'}:
        raise GuardError('RSS返回了其他页面')
    out = []
    for item in root.findall('.//item')[:100]:
        link = urljoin(base, item.findtext('link') or '')
        enclosure = item.find('enclosure')
        dl = urljoin(base, enclosure.get('url', '') if enclosure is not None else link)
        tid = torrent_id(link, key)
        checked_url(dl, key, {'/download.php'})
        if torrent_id(dl, key) != tid:
            raise GuardError('RSS详情与下载ID不同')
        # Some NexusPHP feeds put the download URL in both link/enclosure.
        # Derive a canonical details URL locally; never request the link first.
        detail = urljoin(base, '/details.php?id=' + tid)
        checked_url(detail, key, {'/details.php'})
        raw_size = enclosure.get('length') if enclosure is not None else None
        try:
            size = int(raw_size or item.findtext('size') or 0)
        except ValueError:
            size = 0
        try:
            published = parsedate_to_datetime(item.findtext('pubDate') or '').timestamp()
        except (ValueError, TypeError, OverflowError):
            published = 0
        out.append(Candidate(key, tid, item.findtext('title') or '', size, detail, dl, published))
    return out


def parse_detail(body, candidate):
    """Reuse one heading response for Free/deadline/HR; no second HR request."""
    if candidate.site == 'hddolby':
        raise GuardError('杜比禁止HTML详情解析或访问')
    checked_url(candidate.detail, candidate.site, {'/details.php'})
    try:
        doc = html.fromstring(body)
    except (ValueError, etree.ParserError):
        raise GuardError('详情结构无效') from None
    if not doc.xpath('//a[contains(@href,"userdetails")]'):
        raise GuardError('详情登录状态无法确认')
    if candidate.site == 'hhclub':
        scopes = doc.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," promotion-tag ")]')
        scope = scopes[0] if scopes else None
        for _ in range(4):
            if scope is None or re.search('剩[余餘](?:时间|時間)', scope.text_content()):
                break
            scope = scope.getparent()
        state = scopes[0].get('class', '').split() if scopes else []
        free = 'promotion-tag-free' in state or 'promotion-tag-twoupfree' in state
    else:
        scopes = doc.xpath('//*[@id="top"]')
        scope = scopes[0] if scopes else None
        states = scope.xpath('.//font[@class] | .//span[@class]') if scope is not None else []
        tokens = set().union(*(set(n.get('class', '').split()) for n in states)) if states else set()
        if tokens & {'free', 'twoupfree'} and tokens & {'halfdown', 'twouphalfdown', 'thirtypercent'}:
            raise GuardError('促销标记冲突')
        free = any(set(n.get('class', '').split()) & {'free', 'twoupfree'} for n in states)
    if not free:
        return replace(candidate, free=False)
    if scope is None or not re.search('剩[余餘](?:时间|時間)', scope.text_content()):
        raise GuardError('原详情缺少促销截止')
    dates = set()
    for value in scope.xpath('.//span/@title'):
        try:
            dates.add(stamp(value))
        except GuardError:
            pass
    if len(dates) != 1:
        raise GuardError('截止缺失或冲突')
    # Sky has no HR according to the user's explicit rule. Other three retain
    # the established NexusPHP img.hitandrun detector, on this same response.
    hr = False if candidate.site == 'hdsky' else bool(doc.xpath(
        '//img[contains(concat(" ",normalize-space(@class)," ")," hitandrun ")]'))
    return replace(candidate, free=True, deadline=dates.pop(), hr=hr)


def dolby_candidates(raw_rows, domain):
    """Strict projection of API payload: missing HR/promo is never safe by default."""
    out = []
    if not isinstance(raw_rows, list):
        raise GuardError('杜比API结构无效')
    for row in raw_rows[:100]:
        if not isinstance(row, dict):
            continue
        try:
            tid = str(row['id'])
            if not re.fullmatch('[1-9][0-9]*', tid):
                continue
            token = row['downhash']
            if not isinstance(token, str) or not re.fullmatch('[a-zA-Z0-9_-]{8,256}', token):
                continue
            dl = domain.rstrip('/') + '/download.php?id=' + tid + '&downhash=' + token
            checked_url(dl, 'hddolby', {'/download.php'})
            promo = row.get('promotion_time_type')
            # Only code 2's zero-download mapping is in the inspected native
            # adapter. Code 4/other undocumented enums stay unknown, not guessed.
            free = True if type(promo) is int and promo == 2 else None
            hr_value = row.get('hr')
            hr = bool(hr_value) if type(hr_value) is int and hr_value in (0, 1) else None
            try:
                deadline = stamp(row.get('promotion_until'))
            except GuardError:
                # Keep the ID in the first API baseline even for non-free or
                # unknown-expiry rows. A zero deadline can never be admitted.
                deadline = 0
            size = int(row.get('size', 0))
            out.append(Candidate('hddolby', tid, str(row.get('name', '')), size,
                                 domain.rstrip('/') + '/details.php?id=' + tid, dl,
                                 stamp(row['added']), deadline, free, hr))
        except (GuardError, ValueError, TypeError, KeyError):
            continue
    return out


def metainfo(content):
    """Bounded bencode reader computes v1 infohash and exact safe file manifest."""
    if not isinstance(content, bytes) or not 1 <= len(content) <= 8 * 1024 * 1024:
        raise GuardError('种子文件体积无效')
    pos = 0
    info_span = None

    def read(depth=0):
        nonlocal pos, info_span
        if depth > 40 or pos >= len(content):
            raise GuardError('种子结构无效')
        t = content[pos:pos + 1]
        if t == b'i':
            end = content.find(b'e', pos + 1)
            raw = content[pos + 1:end]
            if end < 0 or not re.fullmatch(b'0|-?[1-9][0-9]*', raw):
                raise GuardError('bencode整数无效')
            pos = end + 1
            return int(raw)
        if t in (b'd', b'l'):
            pos += 1
            value = {} if t == b'd' else []
            while content[pos:pos + 1] != b'e':
                if t == b'd':
                    key = read(depth + 1)
                    if not isinstance(key, bytes) or key in value:
                        raise GuardError('bencode键无效或重复')
                    start = pos
                    value[key] = read(depth + 1)
                    if depth == 0 and key == b'info':
                        info_span = (start, pos)
                else:
                    value.append(read(depth + 1))
            pos += 1
            return value
        end = content.find(b':', pos)
        if end < 0 or not re.fullmatch(b'0|[1-9][0-9]*', content[pos:end]):
            raise GuardError('bencode字符串无效')
        length = int(content[pos:end])
        pos = end + 1
        if pos + length > len(content):
            raise GuardError('种子文件被截断')
        value = content[pos:pos + length]
        pos += length
        return value

    def part(raw):
        try:
            name = raw.decode('utf-8')
        except (AttributeError, UnicodeDecodeError):
            raise GuardError('种子路径不是明确UTF-8') from None
        if (name in {'', '.', '..'} or any(c in name for c in '/\\:\x00')
                or any(ord(c) < 32 for c in name) or name.endswith((' ', '.'))):
            raise GuardError('种子路径不安全')
        return name

    try:
        root = read()
        info = root[b'info']
        if pos != len(content) or not info_span or not isinstance(info, dict) or b'meta version' in info:
            raise GuardError('只接受结构明确的v1种子')
        name = part(info.get(b'name.utf-8', info.get(b'name')))
        piece_length = info.get(b'piece length')
        pieces = info.get(b'pieces')
        if type(piece_length) is not int or piece_length <= 0 or not isinstance(pieces, bytes) or len(pieces) % 20:
            raise GuardError('种子分块信息无效')
        files = []
        for row in info.get(b'files', [{b'length': info.get(b'length'), b'path': []}]):
            if b'attr' in row or b'symlink path' in row:
                raise GuardError('不接受链接或特殊文件种子')
            size = row[b'length']
            if type(size) is not int or size < 0:
                raise GuardError('文件长度无效')
            path = '/'.join([name] + [part(p) for p in row.get(b'path.utf-8', row[b'path'])])
            if any(f['path'] == path or path.startswith(f['path'] + '/') or f['path'].startswith(path + '/') for f in files):
                raise GuardError('文件路径重复或重叠')
            files.append(dict(path=path, size=size))
        size = sum(f['size'] for f in files)
        if size <= 0 or not files or len(files) > 20000:
            raise GuardError('种子清单无效')
        if len(pieces) // 20 != (size + piece_length - 1) // piece_length:
            raise GuardError('分块数量与文件体积不符')
        return sha1(content[info_span[0]:info_span[1]]).hexdigest(), size, files
    except (IndexError, KeyError, TypeError, ValueError, RecursionError):
        raise GuardError('不是有效且受支持的种子文件') from None
