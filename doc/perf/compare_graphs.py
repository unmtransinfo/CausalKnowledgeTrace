#!/usr/bin/env python3
"""
Compare two graph builds of the same configuration, e.g. the old query path
(GRAPH_USE_EDGE_SUMMARY=off) against the new one (edge summary).

    python3 doc/perf/compare_graphs.py OLD_DIR NEW_DIR

Each directory must hold one <name>_causal_assertions.json (and optionally the
matching <name>.json Cytoscape file). Exit code 0 = same edge set.
"""
import glob
import json
import os
import sys


def load_assertions(directory):
    files = glob.glob(os.path.join(directory, '*_causal_assertions.json'))
    if len(files) != 1:
        sys.exit(f'{directory}: expected one *_causal_assertions.json, found {len(files)}')
    with open(files[0]) as f:
        data = json.load(f)
    edges = {}
    for a in data.get('assertions', []):
        key = (a.get('subj_cui'), a.get('predicate'), a.get('obj_cui'))
        e = edges.setdefault(key, {'ev': 0, 'pmids': set()})
        e['ev'] += int(a.get('ev_count') or 0)
        e['pmids'].update(str(p) for p in a.get('pmid_refs') or [])
    return files[0], edges


def load_cytoscape(assertions_file):
    path = assertions_file.replace('_causal_assertions.json', '.json')
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    els = data.get('elements', data)
    if isinstance(els, dict):
        nodes, edges = els.get('nodes', []), els.get('edges', [])
    else:
        nodes = [e for e in els if 'source' not in e.get('data', {})]
        edges = [e for e in els if 'source' in e.get('data', {})]
    return {'nodes': len(nodes), 'edges': len(edges),
            'size_mb': os.path.getsize(path) / 1e6,
            'backend': (data.get('metadata') or {}).get('query_backend', 'n/a')}


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    old_file, old = load_assertions(sys.argv[1])
    new_file, new = load_assertions(sys.argv[2])

    only_old = sorted(set(old) - set(new))
    only_new = sorted(set(new) - set(old))
    common = set(old) & set(new)
    ev_diff = [k for k in common if old[k]['ev'] != new[k]['ev']]
    pmid_diff = [k for k in common if old[k]['pmids'] != new[k]['pmids']]

    print(f'OLD {old_file}: {len(old)} edges')
    print(f'NEW {new_file}: {len(new)} edges')
    for label, f in (('OLD', old_file), ('NEW', new_file)):
        c = load_cytoscape(f)
        if c:
            print(f'  {label} cytoscape: {c["nodes"]} nodes, {c["edges"]} edges, '
                  f'{c["size_mb"]:.1f} MB, backend={c["backend"]}')
    print(f'Edges only in OLD: {len(only_old)}')
    for k in only_old[:10]:
        print('   ', k, 'ev', old[k]['ev'])
    print(f'Edges only in NEW: {len(only_new)}')
    for k in only_new[:10]:
        print('   ', k, 'ev', new[k]['ev'])
    print(f'Common edges with different evidence count: {len(ev_diff)}')
    for k in sorted(ev_diff)[:10]:
        print('   ', k, 'old', old[k]['ev'], 'new', new[k]['ev'])
    print(f'Common edges with different PMID lists: {len(pmid_diff)}')

    same = not only_old and not only_new
    print('RESULT:', 'SAME EDGE SET' if same else 'EDGE SETS DIFFER')
    sys.exit(0 if same else 1)


if __name__ == '__main__':
    main()
