"""Create and reopen synthetic study databases using an actual pre-upgrade checkout."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from study_route.db import DATABASE
from study_route.legacy_names import LEGACY_DATABASE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    old = args.legacy_source.resolve()
    current = Path(__file__).resolve().parents[2]

    def run(source, operation, data):
        paths = [source / "src", source / "tests"]
        env = {
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join(map(str, paths)),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        result = subprocess.run(
            [sys.executable, "-c", operation, str(data)],
            cwd=source,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(result.stdout)

    setup = """from pathlib import Path
from contextlib import closing
import json, sys
from test_app import api
from test_short_answer_flow import Tutor
from test_study_runs import submission
from study_route.db import connect
from study_route.turns import service
root=Path(sys.argv[1])
rows=[]
with api(root,Tutor()) as c:
    for label in ('completed','eventless','inflight'):
        url, body=submission(c)
        if label=='inflight':
            with closing(connect(root)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                rid,_=service.reserve(db,url.split('/')[-1],**body,replay=True)
        else:
            rid=c.post(url+'/turns',json=body).raise_for_status().json()['id']
        if label=='eventless':
            with closing(connect(root)) as db, db:
                db.execute('DELETE FROM study_run_events WHERE turn_id=?',(rid,))
        run=url+'/runs/study/'+rid
        rows.append(dict(label=label,body=body,run=run,page=c.get(run).json(),turn=c.get(url).json()['turns'][0]))
print(json.dumps(rows))"""
    sample = root / "pre-upgrade"
    fixtures = run(old, setup, sample)
    (root / "receipts.json").write_text(json.dumps(fixtures, ensure_ascii=False))
    upgraded = root / "upgraded"
    shutil.copytree(sample, upgraded)
    renamed = (upgraded / LEGACY_DATABASE).is_file()
    if renamed:
        # Only the disposable fixture changes name. Neither release opens the other's file.
        if (upgraded / DATABASE).exists():
            raise ValueError("Ambiguous study fixture")
        (upgraded / LEGACY_DATABASE).rename(upgraded / DATABASE)
    compare = """from pathlib import Path
import json, sys
from test_app import api
from test_short_answer_flow import Tutor
root=Path(sys.argv[1]); fixtures=json.loads((root.parent/'receipts.json').read_text())
with api(root,Tutor()) as c:
    for f in fixtures:
        url=f['run'].split('/runs/study/')[0]
        assert c.get(f['run']).json()==f['page']
        assert c.get(url).json()['turns'][0]==f['turn']
        assert c.post(url+'/runs/study',json=f['body']).json()==f['page']
        if f['label']=='eventless':
            assert not f['page']['events'] and f['page']['cursor']==0
print(json.dumps({'identical':len(fixtures)}))"""
    assert run(current, compare, upgraded) == {"identical": 3}
    queue = """from pathlib import Path
import json, sys
from fastapi.testclient import TestClient
from test_study_runs import submission
from study_route.app import create_app
from study_route.agent.runtime import OpenAICompatibleModel
root=Path(sys.argv[1]); app=create_app(root,OpenAICompatibleModel(base_url='',model=''),study_v2=True)
c=TestClient(app,base_url='http://127.0.0.1')
prior=json.loads((root.parent/'receipts.json').read_text())[-1]
url=prior['run'].split('/runs/study/')[0]
assert c.post(url+'/turns',json=prior['body']|{'submission_id':'new'}).status_code==409
url,body=submission(c); page=c.post(url+'/runs/study',json=body).json()
assert page['engine_version']==2 and page['state']=='queued'
print(json.dumps({'run':url+'/runs/study/'+page['run_id'],'page':page,'body':body}))"""
    pending = run(current, queue, upgraded)
    (root / "queued.json").write_text(json.dumps(pending))
    standby = """from pathlib import Path
import json, sys
from fastapi.testclient import TestClient
from study_route.app import create_app
from study_route.agent.runtime import OpenAICompatibleModel
root=Path(sys.argv[1]); q=json.loads((root.parent/'queued.json').read_text())
with TestClient(create_app(root,OpenAICompatibleModel(base_url='',model=''),study_installed=False),base_url='http://127.0.0.1') as c:
    assert c.get(q['run']).json()==q['page']
    assert c.post(q['run'].rsplit('/',1)[0],json=q['body']).json()==q['page']
print(json.dumps({'state':'queued','engine_version':2}))"""
    assert run(current, standby, upgraded)["engine_version"] == 2
    # Probe the actual old reader only on a disposable copy of the upgraded file.
    downgrade = root / "old-reader-on-upgraded-copy"
    shutil.copytree(upgraded, downgrade)
    if renamed:
        (downgrade / DATABASE).rename(downgrade / LEGACY_DATABASE)
    old_read = """from pathlib import Path
import json,sys
from test_app import api
from test_short_answer_flow import Tutor
root=Path(sys.argv[1]); q=json.loads((root.parent/'queued.json').read_text())
with api(root,Tutor()) as c:
    print(json.dumps(c.get(q['run']).json()))"""
    incompatible = run(old, old_read, downgrade)
    assert incompatible["state"] == "interrupted" and "engine_version" not in incompatible
    restored = root / "restored-pre-upgrade"
    shutil.copytree(sample, restored)
    assert run(old, compare, restored) == {"identical": 3}
    with closing(sqlite3.connect(upgraded / DATABASE)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    print(
        json.dumps(
            {
                "legacy_receipts": 3,
                "historical_event_sequences": [r["page"]["last_seq"] for r in fixtures],
                "queued_on_standby": pending["page"]["state"],
                "old_reader_on_upgraded_copy": incompatible["state"],
                "old_reader_after_restoring_backup": "3 identical receipts",
                "integrity": "ok",
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
