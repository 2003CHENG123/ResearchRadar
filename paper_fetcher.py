"""ResearchRadar: literature retrieval and filtering for the course project.
Independent of the LLM and notification modules. Based on the DailyPaper workflow.
"""
import argparse
import json
import os
import random
import re
import time
import unicodedata
from datetime import date
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'config'
BASE = 'https://api.semanticscholar.org'
FIELDS = 'paperId,title,abstract,authors,url,venue,externalIds,publicationDate,year,journal,publicationVenue'
DEFAULT_KEYWORDS = ('financial reporting', 'corporate finance', 'asset pricing',
                    'corporate governance', 'organizational management', 'supply chain management')
TOP_N = 10


def read_list(name):
    path = CONFIG / name
    if not path.exists():
        return []
    return [s.strip() for s in path.read_text(encoding='utf-8-sig').splitlines()
            if s.strip() and not s.lstrip().startswith('#')]


def normalize(name):
    name = unicodedata.normalize('NFKC', str(name or '')).casefold()
    name = name.replace('&', ' and ')
    name = re.sub(r'[^\w\s]', ' ', name)
    return re.sub(r'^the\s+', '', ' '.join(name.split()))


# Explicit aliases only: no broad substring matching that would admit unrelated journals.
ALIASES = {
    'J Account Econ': 'Journal of Accounting and Economics',
    'J Account Res': 'Journal of Accounting Research',
    'Account Rev': 'The Accounting Review',
    'J Finance': 'Journal of Finance',
    'J Financ Econ': 'Journal of Financial Economics',
    'Rev Financ Stud': 'Review of Financial Studies',
    'Manag Sci': 'Management Science',
    'Manufacturing and Service Operations Management': 'Manufacturing & Service Operations Management',
    'Manufacturing Service Operations Management': 'Manufacturing & Service Operations Management',
    'INFORMS J Comput': 'INFORMS Journal on Computing',
    'J Oper Manag': 'Journal of Operations Management',
    'Organ Sci': 'Organization Science',
    'Strateg Manag J': 'Strategic Management Journal',
}


def paper_venues(paper):
    journal = paper.get('journal') or {}
    venue = paper.get('publicationVenue') or {}
    return [paper.get('venue') or '', journal.get('name') or '',
            venue.get('name') or '', venue.get('alternate_names') or []]


def match_venue(paper, whitelist):
    names = {normalize(v): v for v in whitelist}
    aliases = {normalize(k): normalize(v) for k, v in ALIASES.items()}
    candidates = paper_venues(paper)
    for candidate in candidates[:3] + candidates[3]:
        key = normalize(candidate)
        key = aliases.get(key, key)
        if key in names:
            return names[key]
    return None


def paper_year(paper):
    try:
        return int(paper.get('year') or str(paper.get('publicationDate') or '')[:4])
    except (ValueError, TypeError):
        return 0


def paper_date(paper):
    # Unknown month/day is not silently presented as December 31.
    value = paper.get('publicationDate')
    try:
        return date.fromisoformat(value) if value else date(paper_year(paper), 1, 1)
    except (ValueError, TypeError):
        return date.min


def filter_papers(papers, whitelist, blacklist, seen, start_year, end_year, limit=TOP_N):
    if not whitelist:
        raise ValueError('期刊白名单为空，请检查 config/journal_whitelist.txt')
    blocked = [normalize(v) for v in blacklist if normalize(v)]
    unique = {}
    for p in papers:
        if not p or not p.get('paperId'):
            continue
        pid = p['paperId']
        if pid in seen or pid in unique:
            continue
        if not start_year <= paper_year(p) <= end_year or paper_date(p) > date.today():
            continue
        journal = match_venue(p, whitelist)
        if not journal:
            continue
        if any(b in normalize(journal) for b in blocked):
            continue
        if not (p.get('abstract') or '').strip():
            continue
        row = dict(p)
        row['venue'] = journal
        row.setdefault('tldrText', '')
        unique[pid] = row
    # Also remove duplicates with the same DOI, keeping the latest eligible record.
    result, dois = [], set()
    for p in sorted(unique.values(), key=paper_date, reverse=True):
        doi = ((p.get('externalIds') or {}).get('DOI') or '').strip().lower()
        if doi and doi in dois:
            continue
        if doi:
            dois.add(doi)
        result.append(p)
        if len(result) >= limit:
            break
    return result


class S2Client:
    def __init__(self):
        self.session = requests.Session()
        key = os.getenv('S2_API_KEY')
        if key:
            self.session.headers['x-api-key'] = key
        self.last_request = 0.0

    def request(self, method, path, **kwargs):
        # One request per second or slower, with bounded exponential backoff and jitter.
        for attempt in range(4):
            time.sleep(max(0, 1.1 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                response = self.session.request(method, BASE + path, timeout=30, **kwargs)
                if response.status_code not in (429, 500, 502, 503, 504):
                    response.raise_for_status()
                    return response.json()
                if attempt == 3:
                    response.raise_for_status()
                delay = 2 ** (attempt + 1) + random.uniform(0, 1)
                retry_after = response.headers.get('Retry-After')
                if retry_after and retry_after.isdigit():
                    delay = max(delay, int(retry_after))
                if delay > 60:
                    response.raise_for_status()
                print(f'API {response.status_code}，{delay:.1f} 秒后重试')
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 3:
                    raise
                delay = 2 ** (attempt + 1) + random.uniform(0, 1)
            time.sleep(delay)

    def batch(self, ids, fields):
        if not ids:
            return []
        return self.request('POST', '/graph/v1/paper/batch',
                            params={'fields': fields}, json={'ids': ids})


def seed_recommendations(client):
    positive = read_list('seed_paper_positive.csv')
    negative = read_list('seed_paper_negative.csv')
    if not positive:
        return []
    # Resolve DOI or arXiv identifiers to native Semantic Scholar paper IDs first.
    seeds = client.batch(positive + negative, 'paperId')
    pos = [p['paperId'] for p in seeds[:len(positive)] if p and p.get('paperId')]
    neg = [p['paperId'] for p in seeds[len(positive):] if p and p.get('paperId')]
    print(f'种子文献识别：正向 {len(pos)}/{len(positive)}，负向 {len(neg)}/{len(negative)}')
    if not pos:
        return []
    result = client.request('POST', '/recommendations/v1/papers/',
                            params={'fields': 'paperId', 'limit': 100},
                            json={'positivePaperIds': pos, 'negativePaperIds': neg})
    ids = [p['paperId'] for p in result.get('recommendedPapers', []) if p.get('paperId')]
    return [p for p in client.batch(ids, FIELDS) if p]


def get_paper_recommendations():
    whitelist = read_list('journal_whitelist.txt')
    if not whitelist:
        raise ValueError('缺少有效的期刊白名单')
    today = date.today()
    start = int(os.getenv('PAPER_START_YEAR', str(today.year - 1)))
    end = int(os.getenv('PAPER_END_YEAR', str(today.year)))
    if start > end or end > today.year:
        raise ValueError('发表年份范围无效')
    keywords = read_list('search_keywords.txt') or DEFAULT_KEYWORDS
    client = S2Client()
    candidates = []
    successful = 0
    try:
        recommendations = seed_recommendations(client)
        candidates.extend(recommendations)
        successful += 1
        print(f'种子推荐获取 {len(recommendations)} 篇')
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            raise
        print(f'种子推荐暂不可用，改用关键词检索：{exc}')
    for keyword in keywords:
        try:
            data = client.request('GET', '/graph/v1/paper/search', params={
                'query': keyword, 'fields': FIELDS, 'limit': 100,
                'year': f'{start}-{end}', 'venue': ','.join(whitelist),
            })
            found = data.get('data', [])
            candidates.extend(found)
            successful += 1
            print(f'关键词 [{keyword}]：获取 {len(found)} 篇')
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 429:
                # Stop rather than repeatedly hitting a rate-limited service.
                raise
            print(f'关键词 [{keyword}] 请求失败：{exc}')
    if not successful:
        raise RuntimeError('所有文献检索请求均失败')
    selected = filter_papers(candidates, whitelist, read_list('blacklisted_venues.txt'),
                             set(read_list('seen_papers.txt')), start, end)
    print(f'候选 {len(candidates)} 条；年份 {start}–{end}；筛选后输出 {len(selected)} 篇（最多 {TOP_N} 篇）')
    if selected:
        try:
            data = client.batch([p['paperId'] for p in selected], 'paperId,tldr')
            tldrs = {p['paperId']: (p.get('tldr') or {}).get('text') or ''
                     for p in data if p and p.get('paperId')}
            for p in selected:
                p['tldrText'] = tldrs.get(p['paperId'], '')
        except requests.RequestException as exc:
            print(f'TLDR 获取失败，保留原摘要：{exc}')
    return selected


def self_test():
    year = date.today().year
    def sample(pid, venue, y=year, **extra):
        return dict(paperId=pid, venue=venue, year=y, abstract='Test abstract', **extra)
    data = [sample('a', 'Accounting Review'), sample('b', 'Journal of Finance'),
            sample('c', 'Unlisted Journal'), sample('d', 'Management Science', year-5),
            sample('e', 'Management Science'), sample('a', 'Accounting Review'),
            sample('f', 'Manufacturing and Service Operations Management'),
            sample('g', '', journal={'name': 'Journal of Accounting Research'}),
            sample('h', 'Journal of Finance and Data Science'),
            sample('i', 'Journal of Finance', externalIds={'DOI': '10.test/dup'}),
            sample('j', 'Journal of Finance', externalIds={'DOI': '10.TEST/dup'})]
    data.append(dict(paperId='k', venue='Journal of Finance', year=year, abstract=None))
    whitelist = ['The Accounting Review', 'Journal of Finance', 'Management Science',
                 'Manufacturing & Service Operations Management', 'Journal of Accounting Research']
    result = filter_papers(data, whitelist, ['Management Science'], {'b'}, year-1, year)
    assert {p['paperId'] for p in result} == {'a', 'f', 'g', 'i'}, result
    assert all('tldrText' in p for p in result)
    print('离线测试通过：期刊白名单、名称标准化、非精确名称排除、年份筛选、历史去重、黑名单、DOI 去重、缺失摘要过滤。')
    print('注意：以上为模拟数据测试，不代表真实 API 已运行成功。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='ResearchRadar 文献获取独立测试')
    parser.add_argument('--self-test', action='store_true', help='运行离线模拟测试，不调用任何 API')
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        for p in get_paper_recommendations():
            print(json.dumps({'title': p.get('title'), 'venue': p.get('venue'),
                              'year': p.get('year'), 'paperId': p.get('paperId')}, ensure_ascii=False))
