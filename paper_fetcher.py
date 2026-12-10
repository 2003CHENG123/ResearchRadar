"""ResearchRadar course project: OpenAlex literature retrieval.
Keeps the DailyPaper-style record contract for the analysis module.
No API call at import time. Run --self-test for offline testing.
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

CONFIG = Path(__file__).resolve().parent / 'config'
BASE = 'https://api.openalex.org'
FIELDS = 'id,doi,title,publication_year,publication_date,primary_location,authorships,abstract_inverted_index,open_access,best_oa_location'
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
    name = unicodedata.normalize('NFKC', str(name or '')).casefold().replace('&', ' and ')
    name = ' '.join(re.sub(r'[^\w\s]', ' ', name).split())
    name = re.sub(r'^the\s+', '', name)
    aliases = {'manufacturing service operations management': 'manufacturing and service operations management'}
    return aliases.get(name, name)


def short_id(value):
    return str(value or '').rstrip('/').rsplit('/', 1)[-1]


def clean_doi(value):
    return re.sub(r'^(https?://(?:dx\.)?doi\.org/|doi:\s*)', '', str(value or '').strip(), flags=re.I).lower()


def restore_abstract(index):
    if not isinstance(index, dict):
        return ''
    ordered = []
    for word, positions in index.items():
        if isinstance(positions, list):
            ordered.extend((p, word) for p in positions if isinstance(p, int) and p >= 0)
    return ' '.join(word for _, word in sorted(ordered)).strip()


class OpenAlexClient:
    def __init__(self):
        key = os.getenv('OPENALEX_API_KEY', '').strip()
        if not key:
            raise RuntimeError('缺少 OPENALEX_API_KEY；请检查 GitHub Secrets 和工作流 env。')
        self.session = requests.Session()
        # Header authentication avoids placing the secret in URLs or error logs.
        self.session.headers.update({'Authorization': f'Bearer {key}', 'Accept': 'application/json'})
        self.last_request = 0.0

    def get(self, path, params=None):
        for attempt in range(4):
            time.sleep(max(0, 1.1 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                res = self.session.get(BASE + path, params=params, timeout=30)
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 3:
                    raise RuntimeError(f'OpenAlex 网络请求失败：{path}') from None
                delay = 2 ** (attempt + 1) + random.random()
            else:
                if res.ok:
                    return res.json()
                if res.status_code == 429:
                    try:
                        reason = res.json().get('reason')
                    except (ValueError, AttributeError):
                        reason = None
                    if reason == 'daily_budget':
                        raise RuntimeError('OpenAlex 今日 API 额度已用完。')
                if res.status_code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise RuntimeError(f'OpenAlex HTTP {res.status_code}：{path}')
                delay = 2 ** (attempt + 1) + random.random()
                retry_after = res.headers.get('Retry-After', '')
                if retry_after.isdigit():
                    delay = max(delay, int(retry_after))
                if delay > 60:
                    raise RuntimeError(f'OpenAlex 要求较长退避时间，停止本次请求：{path}')
                print(f'OpenAlex HTTP {res.status_code}；退避 {delay:.1f} 秒')
            time.sleep(delay)


def resolve_sources(client, whitelist):
    """Resolve only exact normalized journal names; report missing/ambiguous names."""
    sources = {}
    unresolved = []
    # Verified OpenAlex source ID for this journal; avoids ambiguous name search.
    source_overrides = {
        normalize('Manufacturing & Service Operations Management'): 'S81410195',
    }
    for journal in whitelist:
        known_id = source_overrides.get(normalize(journal))
        if known_id:
            sources[known_id] = journal
            continue
        data = client.get('/sources', {'search': journal, 'filter': 'type:journal',
                                     'select': 'id,display_name', 'per_page': 50})
        matches = {short_id(s.get('id')) for s in data.get('results', [])
                   if normalize(s.get('display_name')) == normalize(journal) and s.get('id')}
        matches = {s for s in matches if re.fullmatch(r'S\d+', s)}
        if len(matches) != 1:
            unresolved.append(journal)
            print(f'警告：期刊编号未唯一匹配：{journal}')
            continue
        sources[next(iter(matches))] = journal
    print(f'期刊白名单识别：{len(sources)}/{len(whitelist)}')
    if not sources:
        raise RuntimeError('未识别到任何白名单期刊，请检查期刊名称。')
    if unresolved:
        print('本次检索未覆盖的期刊：' + '；'.join(unresolved))
    return sources


def convert_work(work, sources):
    loc = work.get('primary_location') or {}
    source = loc.get('source') or {}
    sid = short_id(source.get('id'))
    pid = short_id(work.get('id'))
    if sid not in sources or not re.fullmatch(r'W\d+', pid):
        return None
    doi = clean_doi(work.get('doi'))
    authors = []
    for entry in work.get('authorships') or []:
        author = entry.get('author') or {}
        name = author.get('display_name') or entry.get('raw_author_name')
        if name:
            authors.append({'name': name, 'authorId': short_id(author.get('id')) or None})
    oa = work.get('open_access') or {}
    best = work.get('best_oa_location') or {}
    # Only expose HTTP(S) links reported as open access by OpenAlex.
    def safe_link(value):
        return value if isinstance(value, str) and value.startswith(('https://', 'http://')) else ''
    is_oa = oa.get('is_oa') is True
    return {
        'paperId': pid,
        'title': work.get('title') or '',
        'abstract': restore_abstract(work.get('abstract_inverted_index')),
        'authors': authors,
        'venue': sources[sid],
        'publicationDate': work.get('publication_date'),
        'year': work.get('publication_year'),
        'externalIds': {'DOI': doi} if doi else {},
        'url': 'https://doi.org/' + doi if doi else loc.get('landing_page_url') or work.get('id'),
        'tldrText': '',
        'isOA': is_oa,
        'oaStatus': oa.get('oa_status') or 'unknown',
        'pdfUrl': safe_link(best.get('pdf_url')) if is_oa else '',
        'oaUrl': (safe_link(best.get('landing_page_url')) or safe_link(oa.get('oa_url'))) if is_oa else '',
        'oaVersion': (best.get('version') or '') if is_oa else '',
    }


def paper_date(paper):
    try:
        value = paper.get('publicationDate')
        return date.fromisoformat(value) if value else date(int(paper.get('year')), 1, 1)
    except (ValueError, TypeError):
        return date.min


def filter_papers(papers, blacklist, seen, start_year, end_year, limit=TOP_N):
    blocked = {normalize(x) for x in blacklist}
    seen_ids = {short_id(s) for s in seen}
    seen_dois = {clean_doi(s) for s in seen if s.lower().startswith(('doi:', 'https://doi.org/', '10.'))}
    selected, ids, dois = [], set(), set(seen_dois)
    for p in sorted((p for p in papers if p), key=paper_date, reverse=True):
        pid = p.get('paperId')
        doi = clean_doi((p.get('externalIds') or {}).get('DOI'))
        day = paper_date(p)
        if not pid or pid in seen_ids or pid in ids or (doi and doi in dois):
            continue
        if not start_year <= day.year <= end_year or day > date.today():
            continue
        if normalize(p.get('venue')) in blocked:
            continue
        if not (p.get('abstract') or '').strip() or not (p.get('title') or '').strip():
            continue
        selected.append(p)
        ids.add(pid)
        if doi:
            dois.add(doi)
        if len(selected) >= limit:
            break
    return selected


def get_paper_recommendations():
    """Return the original ten fields plus five optional open-access fields."""
    today = date.today()
    start = int(os.getenv('PAPER_START_YEAR', today.year - 1))
    end = int(os.getenv('PAPER_END_YEAR', today.year))
    if not 1900 <= start <= end <= today.year:
        raise ValueError('发表年份范围无效。')
    whitelist = read_list('journal_whitelist.txt')
    if not whitelist:
        raise RuntimeError('缺少 config/journal_whitelist.txt 或白名单为空。')
    keywords = read_list('search_keywords.txt') or DEFAULT_KEYWORDS
    client = OpenAlexClient()
    sources = resolve_sources(client, whitelist)
    candidates = []
    # 24 journals fit the documented 100-value OR limit. Chunk for later expansion.
    source_ids = list(sources)
    for offset in range(0, len(source_ids), 50):
        chunk = source_ids[offset:offset + 50]
        filters = ','.join(('primary_location.source.id:' + '|'.join(chunk),
                            f'from_publication_date:{start}-01-01',
                            f'to_publication_date:{min(today, date(end,12,31)).isoformat()}',
                            'has_abstract:true', 'type:article|review'))
        for keyword in keywords:
            data = client.get('/works', {'search': keyword, 'filter': filters,
                                        'sort': 'publication_date:desc', 'per_page': 50,
                                        'select': FIELDS})
            works = data.get('results', [])
            print(f'关键词 [{keyword}]：本次取得 {len(works)} 条（每组最多50条）')
            candidates.extend(convert_work(w, sources) for w in works)
    selected = filter_papers(candidates, read_list('blacklisted_venues.txt'),
                             set(read_list('seen_papers.txt')), start, end)
    print(f'候选记录（含重复）{len(candidates)} 条；年份 {start}–{end}；输出 {len(selected)} 篇。')
    return selected


def self_test():
    from unittest.mock import patch
    from tempfile import TemporaryDirectory
    now = date.today()
    def work(pid, sid='S1', doi=None, year=now.year, abstract=True):
        return {'id': 'https://openalex.org/' + pid, 'doi': doi, 'title': 'Test article',
                'publication_year': year, 'publication_date': f'{year}-01-01',
                'primary_location': {'source': {'id': 'https://openalex.org/' + sid}},
                'authorships': [{'author': {'id': 'https://openalex.org/A1', 'display_name': 'Test Author'}}],
                'abstract_inverted_index': {'results': [2], 'We': [0], 'report': [1]} if abstract else None}
    assert restore_abstract({'world': [1,3], 'hello': [0,2]}) == 'hello world hello world'
    sources = {'S1': 'The Accounting Review', 'S2': 'Management Science'}
    raw = [work('W1', doi='https://doi.org/10.test/dup'), work('W2', doi='10.TEST/DUP'),
           work('W3', 'S9'), work('W4', year=now.year-3), work('W5', abstract=False),
           work('W6', 'S2'), work('W7'), work('W1')]
    rows = [convert_work(w, sources) for w in raw]
    expected = {'paperId','title','abstract','authors','venue','publicationDate','year','externalIds','url','tldrText','isOA','oaStatus','pdfUrl','oaUrl','oaVersion'}
    assert rows[2] is None and set(rows[0]) == expected and rows[0]['abstract'] == 'We report results'
    assert rows[0]['authors'][0]['name'] == 'Test Author' and rows[0]['tldrText'] == ''
    assert rows[0]['isOA'] is False and rows[0]['pdfUrl'] == ''
    oa_work = dict(raw[0], open_access={'is_oa': True, 'oa_status': 'green', 'oa_url': 'https://example.org/read'}, best_oa_location={'pdf_url': 'https://example.org/test.pdf', 'landing_page_url': 'https://example.org/read', 'version': 'acceptedVersion'})
    oa_row = convert_work(oa_work, sources)
    assert oa_row['isOA'] and oa_row['pdfUrl'].endswith('.pdf') and oa_row['oaVersion'] == 'acceptedVersion'
    assert convert_work(dict(oa_work, best_oa_location=None), sources)['oaUrl'] == 'https://example.org/read'
    assert convert_work(dict(oa_work, open_access={'is_oa':False}), sources)['pdfUrl'] == ''
    result = filter_papers(rows, ['Management Science'], {'W7'}, now.year-1, now.year)
    assert [p['paperId'] for p in result] == ['W1'], result
    class FakeClient:
        def get(self, path, params):
            if path == '/sources':
                return {'results': [{'id':'https://openalex.org/S1','display_name':'Accounting Review'},
                                    {'id':'https://openalex.org/S9','display_name':'Accounting Review and Finance'}]}
            assert path == '/works' and 'primary_location.source.id:S1' in params['filter']
            return {'results': [raw[0], raw[1], raw[2]]}
    assert resolve_sources(FakeClient(), ['Manufacturing & Service Operations Management']) == {
        'S81410195': 'Manufacturing & Service Operations Management'
    }
    with TemporaryDirectory() as tmp:
        path = Path(tmp)
        (path / 'journal_whitelist.txt').write_text('The Accounting Review\n', encoding='utf-8')
        (path / 'search_keywords.txt').write_text('financial reporting\n', encoding='utf-8')
        with patch(__name__ + '.CONFIG', path), patch(__name__ + '.OpenAlexClient', FakeClient), patch.dict(os.environ, {'PAPER_START_YEAR':str(now.year-1),'PAPER_END_YEAR':str(now.year)}):
            assert [p['paperId'] for p in get_paper_recommendations()] == ['W1']
    print('离线测试通过：期刊匹配、摘要还原、原10字段及5个开放获取字段转换、白名单、黑名单、时间筛选、历史及DOI去重、缺失摘要过滤、模拟接口流程。')
    print('注意：模拟结果不代表真实 OpenAlex API 已验证。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='ResearchRadar 文献获取独立测试')
    parser.add_argument('--self-test', action='store_true', help='离线测试，不调用 API')
    parser.add_argument('--require-results', action='store_true', help='真实测试至少需要一篇文献，否则报错')
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        papers = get_paper_recommendations()
        for p in papers:
            print(json.dumps({k: p[k] for k in ('paperId','title','venue','year','url','isOA','oaStatus','pdfUrl','oaUrl','oaVersion')}, ensure_ascii=False))
        print(f'开放获取文献：{sum(p["isOA"] for p in papers)}/{len(papers)}；PDF链接：{sum(bool(p["pdfUrl"]) for p in papers)}/{len(papers)}')
        if args.require_results and not papers:
            raise SystemExit('真实检索未取得可用文献，请检查期刊匹配、关键词与摘要覆盖。')
