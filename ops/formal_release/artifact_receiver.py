"""Restricted SSH forced command: append-only ZIP storage, no shell/deletion.

Install this file and artifact_store.py root-owned outside the writable store.
Use a dedicated unprivileged account with restrict,command=... authorized_keys.
"""
from __future__ import annotations
import fcntl, hashlib, json, os, re, shutil, sys, tempfile
from pathlib import Path
from artifact_store import NAME, NUMBER, MAX_BYTES, artifact_id, require
ROOT = Path('/var/lib/chejin-release-evidence')


def serve(command, source, sink, root=ROOT):
    parts = command.split(); require(parts and parts[0] in ('put','get','list'), 'INVALID_OPERATION')
    op = parts[0]
    require(len(parts) == {'put':7,'get':5,'list':2}[op], 'INVALID_ARGUMENTS')
    run = parts[1]; require(re.fullmatch(NUMBER, run), 'INVALID_RUN')
    folder = root/run
    if op == 'list':
        records = [json.loads(p.read_text()) for p in sorted(folder.glob('*/*.json'))] if folder.exists() else []
        sink.write(json.dumps(records).encode()); return
    attempt = parts[2]; require(re.fullmatch(NUMBER, attempt), 'INVALID_ATTEMPT')
    name = parts[4] if op == 'put' else parts[3]
    require(re.fullmatch(NAME, name), 'INVALID_NAME')
    folder = folder/attempt
    if op == 'get':
        digest = parts[4]; record = json.loads((folder/(name+'.json')).read_text())
        require(record['id'] == artifact_id(run,attempt,name,digest), 'ARTIFACT_ID_MISMATCH')
        with (folder/(name+'.zip')).open('rb') as f: shutil.copyfileobj(f,sink)
        return
    commit, size, digest = parts[3], parts[5], parts[6]
    require(re.fullmatch(r'[a-f0-9]{40}',commit) and re.fullmatch(NUMBER,size)
            and 0 < int(size) <= MAX_BYTES, 'INVALID_UPLOAD')
    identifier = artifact_id(run,attempt,name,digest)
    require(shutil.disk_usage(root).free > int(size)+2_000_000_000, 'STORE_CAPACITY_LOW')
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    record={'id':identifier,'name':name,'size_in_bytes':int(size),'digest':'sha256:'+digest,
            'expired':False,'run_id':run,'run_attempt':attempt,'commit':commit,'storage':'self-hosted'}
    # Lock excludes concurrent writes. No replacement, even with valid credential.
    with (folder/(name+'.lock')).open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        dest=folder/(name+'.zip');meta=folder/(name+'.json')
        require(not dest.exists() and not meta.exists(), 'ARTIFACT_ALREADY_SEALED')
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(dir=folder,delete=False) as f:
                temporary=Path(f.name);remaining=int(size);h=hashlib.sha256()
                while remaining:
                    chunk=source.read(min(1024*1024,remaining));require(bool(chunk),'TRUNCATED_UPLOAD')
                    f.write(chunk);h.update(chunk);remaining-=len(chunk)
                require(not source.read(1),'UPLOAD_SIZE_MISMATCH')
                require(h.hexdigest()==digest,'UPLOAD_HASH_MISMATCH');f.flush();os.fsync(f.fileno())
            os.replace(temporary,dest);temporary=None
            with meta.open('x') as f:json.dump(record,f);f.flush();os.fsync(f.fileno())
        finally:
            if temporary:temporary.unlink(missing_ok=True)
    sink.write(json.dumps(record).encode())

if __name__=='__main__':
    try:serve(os.environ.get('SSH_ORIGINAL_COMMAND',''),sys.stdin.buffer,sys.stdout.buffer)
    except Exception as exc:
        print('ARTIFACT_RECEIVER_REJECTED: '+type(exc).__name__,file=sys.stderr);sys.exit(1)
