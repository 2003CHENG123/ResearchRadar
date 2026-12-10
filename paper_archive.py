"""Append successfully pushed literature metadata to a persistent CSV index.
No private notes, API keys, abstracts, or model reports are stored here.
Call save_history only after the relevant delivery success check.
"""
import csv
import os
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HISTORY_CSV = Path(__file__).resolve().parent / 'data' / 'paper_history.csv'
FIELDS = ('paperId', 'title', 'authors', 'venue', 'publicationDate', 'year',
          'doi', 'url', 'isOA', 'oaStatus', 'pdfUrl', 'oaUrl', 'oaVersion', 'firstPushedAt')


def clean_doi(value):
    value = str(value or '').strip().lower()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'https://dx.doi.org/', 'http://dx.doi.org/', 'doi:'):
        if value.startswith(prefix):
            return value[len(prefix):].strip()
    return value


def cell(value):
    # Prevent spreadsheet formula execution when a CSV is opened in Excel.
    text = str(value if value is not None else '')
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t','\r','\n')) else text


def save_history(papers, path=HISTORY_CSV):
    """Add new records; repeated calls with the same IDs/DOIs are idempotent.
    firstPushedAt records the time this function is called, not publication time.
    Serialize concurrent jobs in the workflow to avoid lost updates.
    """
    path = Path(path)
    old = []
    if path.exists() and path.stat().st_size:
        with path.open(encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            if tuple(reader.fieldnames or ()) != FIELDS:
                raise ValueError('历史文献库字段不匹配，请先迁移文件。')
            old = list(reader)
    ids = {r['paperId'] for r in old}
    dois = {clean_doi(r['doi']) for r in old if r['doi']}
    stamp = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')
    added = []
    for p in papers:
        pid = str(p.get('paperId') or '').strip()
        doi = clean_doi((p.get('externalIds') or {}).get('DOI'))
        if not pid or pid in ids or (doi and doi in dois):
            continue
        authors = '; '.join(str(a.get('name') or '') for a in (p.get('authors') or []) if isinstance(a, dict))
        row = {k: p.get(k, '') for k in FIELDS}
        row.update(authors=authors, doi=doi, firstPushedAt=stamp)
        added.append({k: cell(row.get(k)) for k in FIELDS})
        ids.add(pid)
        if doi:
            dois.add(doi)
    if not added:
        print(f'历史文献库：新增0篇，累计{len(old)}篇。')
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, encoding='utf-8-sig', newline='', delete=False) as f:
            tmp = Path(f.name)
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(old + added)
        os.replace(tmp, path)
    finally:
        if tmp and tmp.exists():
            tmp.unlink()
    print(f'历史文献库：新增{len(added)}篇，累计{len(old)+len(added)}篇。')
    return len(added)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'history.csv'
        a = {'paperId':'W1', 'title':'=test', 'externalIds':{'DOI':'10.test/one'}, 'authors':[{'name':'Test Author'}], 'pdfUrl':'https://example.org/test.pdf'}
        b = dict(a, paperId='W2')
        c = dict(a, paperId='W3', externalIds={'DOI':'10.test/two'})
        assert save_history([a,b], path) == 1
        assert save_history([a], path) == 0
        assert save_history([c], path) == 1
        with path.open(encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2 and rows[0]['title'] == "'=test" and rows[0]['pdfUrl'].endswith('.pdf')
        assert rows[0]['firstPushedAt'].endswith('+08:00')
    print('离线测试通过：历史文献追加、重复编号/DOI过滤、CSV格式及北京时间。')
