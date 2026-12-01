"""运行 python3 验证/台词检索对照.py。需要启用 FTS5 trigram 的 SQLite。"""
from math import ceil
from sqlite3 import connect, sqlite_version
from statistics import median
from time import perf_counter_ns
import platform


ROWS = 120_000
PAIRS = 60
RARE = '缓缓合上雨伞'
COMMON = '他转过身'
SCAN = 'SELECT id FROM line WHERE instr(text, ?) > 0 ORDER BY id LIMIT 100'
LOOKUP = '''SELECT rowid FROM words
            WHERE words MATCH ? AND instr(text, ?) > 0
            ORDER BY rowid LIMIT 100'''


def generate_lines():
    for key in range(1, ROWS + 1):
        text = f'第{key}句，灯光渐渐暗了下来。'
        if key % 997 == 0:
            text += RARE + '。'
        if key % 4 == 0:
            text += COMMON + '。'
        yield key, text


def query(connection, phrase, indexed):
    statement, args = (LOOKUP, ('"' + phrase + '"', phrase)) if indexed else (SCAN, (phrase,))
    start = perf_counter_ns()
    rows = connection.execute(statement, args).fetchall()
    return rows, (perf_counter_ns() - start) / 1_000_000


def p95(values):
    return sorted(values)[ceil(0.95 * len(values)) - 1]


def main():
    db = connect(':memory:')
    try:
        db.execute('CREATE TABLE line (id INTEGER PRIMARY KEY, text TEXT NOT NULL)')
        db.executemany('INSERT INTO line VALUES (?, ?)', generate_lines())
        db.execute("CREATE VIRTUAL TABLE words USING fts5(text, tokenize='trigram', content='line', content_rowid='id')")
        start = perf_counter_ns()
        db.execute("INSERT INTO words(words) VALUES ('rebuild')")
        db.commit()
        print(f'{platform.system()} {platform.machine()}, SQLite {sqlite_version}, {ROWS} 行, 新建索引 {(perf_counter_ns()-start)/1e9:.3f} 秒')
        for phrase in [RARE, COMMON]:
            expected, _ = query(db, phrase, False)
            initial, _ = query(db, phrase, True)
            assert len(expected) == 100 and initial == expected
            times = {True: [], False: []}
            for pair in range(PAIRS):
                modes = (False, True) if pair % 2 == 0 else (True, False)
                for indexed in modes:
                    rows, elapsed = query(db, phrase, indexed)
                    assert rows == expected
                    times[indexed].append(elapsed)
            scan, index = times[False], times[True]
            print(f'{phrase} | 全扫/倒排 P50 {median(scan):.3f}/{median(index):.3f} ms | P95 {p95(scan):.3f}/{p95(index):.3f} ms | P95 比值 {p95(scan)/p95(index):.1f}×')
    finally:
        db.close()


if __name__ == '__main__':
    main()
