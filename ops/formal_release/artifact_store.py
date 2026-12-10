"""Append-only release artifact transport. Does not decide whether checks passed.

The SSH credential is scoped to artifact_receiver.py; it cannot execute a shell,
change production, delete archives, or overwrite a published run/attempt/name.
GitHub remains authoritative for run/job/commit identity.
"""
from __future__ import annotations
import argparse, glob, hashlib, json, os, re, subprocess, sys, tempfile, zipfile
from release_profiles import HOOK_SOURCE_BRANCHES
from pathlib import Path, PurePosixPath

REPO = 'edwardzhang0304/chejinworker'
NAME = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,159}'
NUMBER = r'[1-9][0-9]{0,19}'
MAX_BYTES = 1_500_000_000


def transfer_timeout_seconds(name):
    """Use the same bounded budget for uploading and reading sealed packages."""
    return 2700 if re.fullmatch(r'CheJinWorkerClient_V[0-9]+\.[0-9]+\.[0-9]+', name) else 900


def require(ok, code):
    if not ok:
        raise ValueError(code)


def artifact_id(run, attempt, name, digest):
    require(re.fullmatch(NUMBER, str(run)) and re.fullmatch(NUMBER, str(attempt))
            and re.fullmatch(NAME, name) and re.fullmatch(r'[a-f0-9]{64}', digest), 'INVALID_ARTIFACT_ID')
    return f'self:{run}:{attempt}:{name}:{digest}'


def parse_artifact_id(identifier, *, run=None):
    """Validate both archive stores; self-hosted IDs also bind their origin run."""
    require(isinstance(identifier, str), 'INVALID_ARTIFACT_ID')
    if re.fullmatch(NUMBER, identifier):
        return None
    parts = identifier.split(':')
    require(len(parts) == 5 and parts[0] == 'self'
            and identifier == artifact_id(*parts[1:]), 'INVALID_ARTIFACT_ID')
    require(run is None or parts[1] == str(run), 'ARTIFACT_RUN_MISMATCH')
    return parts[1:]


def ssh(command, *, input_file=None, output_file=None, timeout_seconds=900):
    cfg = json.loads(os.environ['CHEJIN_EVIDENCE_SSH_SECRET'])
    require(re.fullmatch(r'[A-Za-z0-9.-]+', cfg['host']) and cfg['user'] == 'chejin-evidence'
            and 1 <= int(cfg['port']) <= 65535, 'INVALID_STORE_ENDPOINT')
    with tempfile.TemporaryDirectory(prefix='release-store-auth-') as d:
        key, hosts = Path(d)/'key', Path(d)/'known_hosts'
        # OpenSSH keys require LF even when Python runs on Windows.
        key.write_bytes((cfg['private_key'].replace('\r\n', '\n').rstrip()+'\n').encode('utf-8'))
        key.chmod(0o600)
        host = cfg['host'] if int(cfg['port']) == 22 else f"[{cfg['host']}]:{cfg['port']}"
        hosts.write_text(host+' '+cfg['host_key'].strip()+'\n')
        executable = 'ssh'
        if sys.platform == 'win32':
            # Git Bash's SSH uses different path/permission conventions.
            executable = str(Path(os.environ['SystemRoot'])/'System32'/'OpenSSH'/'ssh.exe')
            require(Path(executable).is_file(), 'WINDOWS_OPENSSH_MISSING')
            # Temp files can contain explicit ACEs: removing inheritance alone
            # does not remove them. Replace this owned temporary file's ACL.
            acl = '''$ErrorActionPreference='Stop';
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User;
$acl=New-Object System.Security.AccessControl.FileSecurity;
$acl.SetOwner($sid); $acl.SetAccessRuleProtection($true,$false);
$rule=New-Object System.Security.AccessControl.FileSystemAccessRule($sid,'FullControl','Allow');
$acl.AddAccessRule($rule); Set-Acl -LiteralPath $env:CHEJIN_STORE_KEY_PATH -AclObject $acl'''
            # Windows PowerShell 5.1 must rebuild its own module search path.
            # An inherited PowerShell 7 path can make Set-Acl load incompatible modules.
            env = {k: v for k, v in os.environ.items() if k.lower() != 'psmodulepath'}
            env['CHEJIN_STORE_KEY_PATH'] = str(key)
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', acl],
                           env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        args = [executable, '-T', '-i', str(key), '-p', str(cfg['port']), '-o', 'BatchMode=yes',
                '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=20',
                '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4',
                '-o', 'UserKnownHostsFile='+str(hosts), cfg['user']+'@'+cfg['host'], command]
        result = subprocess.run(args, stdin=input_file or subprocess.DEVNULL,
                                stdout=output_file or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_seconds)
        if result.returncode:
            error = (result.stderr or b'').decode('utf-8', errors='replace').lower()
            # Report only fixed categories: never echo key, endpoint or remote output.
            category = next((code for needle, code in (
                ('invalid format', 'KEY_FORMAT'), ('error in libcrypto', 'KEY_FORMAT'),
                ('bad permissions', 'KEY_PERMISSIONS'), ('permission denied', 'AUTHENTICATION'),
                ('host key verification failed', 'HOST_KEY'), ('timed out', 'TIMEOUT'),
                ('connection refused', 'CONNECTION_REFUSED')) if needle in error), 'REMOTE_OR_TRANSPORT')
            raise ValueError(f'RELEASE_STORE_TRANSFER_FAILED:{category}:exit={result.returncode}')
        return result.stdout


def sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def list_artifacts(run):
    require(re.fullmatch(NUMBER, str(run)), 'INVALID_RUN_ID')
    items = json.loads(ssh('list '+str(run)))
    require(isinstance(items, list), 'INVALID_ARTIFACT_LIST')
    for a in items:
        require(a['id'] == artifact_id(run, a['run_attempt'], a['name'], a['digest'].removeprefix('sha256:'))
                and a['run_id'] == str(run) and 0 < a['size_in_bytes'] <= MAX_BYTES
                and re.fullmatch(r'[a-f0-9]{40}', a['commit']), 'INVALID_STORE_METADATA')
    return items


def package_mirror(identifier):
    """Optional exact-byte package mirror. Reports stay in the restricted store."""
    parts = parse_artifact_id(identifier)
    configured = os.environ.get('CHEJIN_RELEASE_PACKAGE_MIRRORS', '')
    if not configured:
        return None
    mirrors = json.loads(configured)
    require(isinstance(mirrors, dict), 'INVALID_PACKAGE_MIRRORS')
    for key, asset_id in mirrors.items():
        origin = parse_artifact_id(key)
        require(origin is not None and re.fullmatch(r'CheJinWorkerClient_V[0-9]+\.[0-9]+\.[0-9]+', origin[2])
                and isinstance(asset_id, str) and re.fullmatch(NUMBER, asset_id), 'INVALID_PACKAGE_MIRROR')
    asset_id = mirrors.get(identifier)
    if asset_id is None:
        return None
    endpoint = f'repos/{REPO}/releases/assets/{asset_id}'
    asset = json.loads(subprocess.check_output(['gh', 'api', endpoint]))
    require(str(asset.get('id')) == asset_id and asset.get('state') == 'uploaded'
            and asset.get('name') == parts[2]+'-'+parts[3]+'.zip'
            and asset.get('label') == identifier
            and type(asset.get('size')) is int and 0 < asset['size'] <= MAX_BYTES
            and asset.get('digest') == 'sha256:'+parts[3], 'PACKAGE_MIRROR_IDENTITY_MISMATCH')
    # Fixed repository/API endpoint: no configurable URL or credential-bearing redirect.
    with tempfile.TemporaryFile() as f:
        subprocess.run(['gh', 'api', endpoint, '-H', 'Accept: application/octet-stream'],
                       stdout=f, stderr=subprocess.DEVNULL, check=True, timeout=900)
        require(f.tell() == asset['size'], 'PACKAGE_MIRROR_SIZE_MISMATCH')
        f.seek(0)
        raw = f.read()
    require(hashlib.sha256(raw).hexdigest() == parts[3], 'ARTIFACT_HASH_MISMATCH')
    return raw


def download(identifier):
    parts = parse_artifact_id(identifier)
    require(parts is not None, 'SELF_HOSTED_ARTIFACT_REQUIRED')
    mirrored = package_mirror(identifier)
    if mirrored is not None:
        return mirrored
    with tempfile.TemporaryFile() as f:
        # Large sealed packages cross the private store link; report/metadata
        # operations retain their existing budget. Hash/identity checks still apply.
        ssh('get '+' '.join(parts), output_file=f,
            timeout_seconds=transfer_timeout_seconds(parts[2]))
        require(0 < f.tell() <= MAX_BYTES, 'ARTIFACT_SIZE_INVALID')
        f.seek(0); raw = f.read()
    require(hashlib.sha256(raw).hexdigest() == parts[-1], 'ARTIFACT_HASH_MISMATCH')
    return raw


def api(path, binary=False):
    match = re.fullmatch(r'actions/artifacts/(self:[^/]+)/zip', path)
    if match:
        require(binary, 'BINARY_ARTIFACT_REQUIRED')
        return download(match[1])
    raw = subprocess.check_output(['gh', 'api', f'repos/{REPO}/{path}'])
    if binary:
        return raw
    data = json.loads(raw)
    match = re.fullmatch(r'actions/runs/([1-9][0-9]*)/artifacts(?:\?per_page=100)?', path)
    if match and os.environ.get('CHEJIN_EVIDENCE_SSH_SECRET'):
        external = list_artifacts(match[1])
        if external:
            run = api('actions/runs/'+match[1])
            require(run['repository']['full_name'] == REPO and run['head_branch'] in HOOK_SOURCE_BRANCHES
                    and run['event'] in ('workflow_dispatch', 'push'), 'UNTRUSTED_STORE_RUN')
            require(all(a['commit'] == run['head_sha'] and int(a['run_attempt']) <= run['run_attempt']
                        for a in external), 'STORE_RUN_IDENTITY_MISMATCH')
            data['artifacts'] += external
            data['total_count'] = len(data['artifacts'])
    return data


def archive_paths(patterns, destination):
    files, roots = set(), []
    for pattern in patterns.splitlines():
        pattern = pattern.strip()
        if not pattern:
            continue
        p = Path(pattern)
        root = p
        if glob.has_magic(pattern):
            while glob.has_magic(str(root)):
                root = root.parent
        elif not p.is_dir():
            root = p.parent
        matches = glob.glob(pattern, recursive=True)
        matched = set()
        for name in matches:
            f = Path(name)
            if f.is_dir():
                matched.update(x for x in f.rglob('*') if x.is_file())
            elif f.is_file():
                matched.add(f)
        if matched:
            require(all(not f.is_symlink() for f in matched), 'ARTIFACT_SYMLINK_REJECTED')
            roots.append(root.resolve()); files.update(f.resolve() for f in matched)
    if not files:
        return False
    base = Path(os.path.commonpath(roots))
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            require(not f.is_symlink(), 'ARTIFACT_SYMLINK_REJECTED')
            rel = f.relative_to(base)
            require(not any(part.startswith('.') for part in rel.parts), 'HIDDEN_ARTIFACT_REJECTED')
            z.write(f, rel.as_posix())
    return True


def extract(raw, target):
    import io
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for i in z.infolist():
            p = PurePosixPath(i.filename)
            require(not p.is_absolute() and '..' not in p.parts and '\\' not in i.filename
                    and ':' not in i.filename and (i.external_attr >> 16) & 0o170000 != 0o120000,
                    'UNSAFE_ARTIFACT_MEMBER')
        z.extractall(target)


def main():
    p = argparse.ArgumentParser(); p.add_argument('operation', choices=('upload', 'download'))
    args = p.parse_args(); name = os.environ['ARTIFACT_NAME']; require(re.fullmatch(NAME, name), 'INVALID_NAME')
    if args.operation == 'upload':
        require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == REPO
                and os.environ.get('GITHUB_REF') in {'refs/heads/' + b for b in HOOK_SOURCE_BRANCHES}, 'TRUSTED_UPLOADER_REQUIRED')
        run, attempt, commit = [os.environ[n] for n in ('GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','GITHUB_SHA')]
        require(re.fullmatch(r'[a-f0-9]{40}', commit), 'INVALID_COMMIT')
        with tempfile.TemporaryDirectory() as d:
            z = Path(d)/'artifact.zip'
            if not archive_paths(os.environ['ARTIFACT_PATH'], z):
                require(os.environ.get('ARTIFACT_MISSING','error') in ('ignore','warn'), 'ARTIFACT_FILES_MISSING')
                print('No artifact files; policy permits missing diagnostics'); return
            size = z.stat().st_size; digest = sha(z); identifier = artifact_id(run,attempt,name,digest)
            require(size <= MAX_BYTES, 'ARTIFACT_TOO_LARGE')
            with z.open('rb') as f:
                receipt = json.loads(ssh(f'put {run} {attempt} {commit} {name} {size} {digest}',
                                         input_file=f, timeout_seconds=transfer_timeout_seconds(name)))
            require(receipt['id'] == identifier and receipt['size_in_bytes'] == size
                    and receipt['commit'] == commit, 'UPLOAD_RECEIPT_MISMATCH')
            print(json.dumps(receipt))
    else:
        run = os.environ.get('ARTIFACT_RUN') or os.environ['GITHUB_RUN_ID']
        items = api(f'actions/runs/{run}/artifacts?per_page=100')['artifacts']
        matches = [a for a in items if a['name'] == name and not a['expired']]
        require(len(matches) == 1, 'ARTIFACT_MISSING_OR_AMBIGUOUS')
        a = matches[0]; raw = api(f"actions/artifacts/{a['id']}/zip", binary=True)
        require(a['digest'] == 'sha256:'+hashlib.sha256(raw).hexdigest(), 'ARTIFACT_DIGEST_MISMATCH')
        extract(raw, os.environ['ARTIFACT_PATH'])

if __name__ == '__main__':
    main()
