import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_firewall_fences_only_nanobot_and_is_idempotent(tmp_path):
    fake = tmp_path / 'fake'
    fake.mkdir()
    command = fake / 'command'
    command.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'id':
    print('999' if args[-1] == 'flipboard' else os.environ.get('FAKE_UID', '1000'))
elif name == 'tailscale':
    print('100.64.0.10' if args[-1] == '-4' else 'fd7a:115c:a1e0::10')
else:
    path = Path(os.environ['RULES'])
    rules = json.loads(path.read_text()) if path.exists() else []
    op = args.index('-C') if '-C' in args else args.index('-I')
    rule = [name, *args[op + 1:]]
    if args[op] == '-C':
        sys.exit(0 if rule in rules else 1)
    rules.append(rule)
    path.write_text(json.dumps(rules))
''')
    command.chmod(0o755)
    for name in ('id', 'tailscale', 'iptables', 'ip6tables'):
        (fake / name).symlink_to(command)
    env = {**os.environ, 'PATH': str(fake) + ':' + os.environ['PATH'], 'RULES': str(tmp_path / 'rules'),
           'NANOBOT_USER': 'user'}
    script = ROOT / 'deploy/firewall.sh'
    for _ in range(2):
        subprocess.run(['bash', str(script)], check=True, env=env)
    rules = json.loads((tmp_path / 'rules').read_text())
    assert len(rules) == 4
    for rule in rules:
        assert rule[rule.index('--uid-owner') + 1] == '1000'
        assert rule[-2:] == ['-j', 'REJECT']
    assert any(r[0] == 'iptables' and '-d' in r and r[r.index('-d') + 1] == '100.64.0.10' and
               r[r.index('--dport') + 1] == '443' for r in rules)
    assert any(r[0] == 'ip6tables' and '-d' in r and r[r.index('-d') + 1] == 'fd7a:115c:a1e0::10' and
               r[r.index('--dport') + 1] == '443' for r in rules)
    for uid in ('0', '999'):
        result = subprocess.run(['bash', str(script)], env={**env, 'FAKE_UID': uid}, capture_output=True, check=False)
        assert result.returncode != 0
    assert json.loads((tmp_path / 'rules').read_text()) == rules


def test_firewall_follows_tailscaled_restarts():
    unit = (ROOT / 'deploy/flipboard-firewall.service').read_text()
    for setting in ('After=tailscaled.service', 'Wants=tailscaled.service', 'PartOf=tailscaled.service'):
        assert setting in unit
    assert 'tailscaled.service' in unit.split('WantedBy=')[1]


def test_service_write_paths_are_enforced():
    for service in ('worker', 'discord'):
        unit = (ROOT / f'deploy/flipboard-{service}.service').read_text()
        assert 'ProtectSystem=strict' in unit
        assert 'NoNewPrivileges=true' in unit
        assert 'PrivateTmp=true' in unit
        assert 'ReadWritePaths=/var/lib/flipboard' in unit
    worker = (ROOT / 'deploy/flipboard-worker.service').read_text()
    assert '/home/flipboard/.codex' in worker
    assert '/home/flipboard/.local/share/marketplace-publishing' in worker
    assert '/home/flipboard/.cache' in worker


def test_setup_stops_services_before_mutation_and_stays_stopped_on_failure(tmp_path):
    fake = tmp_path / 'bin'
    fake.mkdir()
    command = fake / 'command'
    command.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
with open(os.environ['COMMAND_LOG'], 'a') as log:
    log.write(json.dumps([name, *sys.argv[1:]]) + '\\n')
sys.exit(17 if name == 'uv-fail' else 0)
''')
    command.chmod(0o755)
    for name in ('id', 'install', 'systemctl', 'rsync', 'uv-fail'):
        (fake / name).symlink_to(command)
    # Redirect all deployment paths; fake commands only log calls and never change this host.
    script = (ROOT / 'deploy/setup.sh').read_text()
    for prefix in ('/opt/', '/etc/', '/home/', '/var/'):
        script = script.replace(prefix, str(tmp_path) + prefix)
    (tmp_path / 'opt/flipboard').mkdir(parents=True)
    path = tmp_path / 'setup.sh'
    path.write_text(script)
    log = tmp_path / 'commands'
    env = {**os.environ, 'PATH': str(fake) + ':' + os.environ['PATH'], 'UV': str(fake / 'uv-fail'),
           'COMMAND_LOG': str(log)}
    result = subprocess.run(['bash', str(path)], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 17
    commands = [json.loads(line) for line in log.read_text().splitlines()]
    sync_index = next(i for i, c in enumerate(commands) if c[0] == 'rsync')
    for service in ('flipboard-web', 'flipboard-worker', 'flipboard-discord'):
        assert any(c[:2] == ['systemctl', 'stop'] and service in c for c in commands[:sync_index])
    assert not any(c[:2] == ['systemctl', 'restart'] for c in commands)
    assert 'remain stopped' in result.stderr
    rsync = commands[sync_index]
    excluded = [rsync[i + 1] for i, part in enumerate(rsync[:-1]) if part == '--exclude']
    assert {'.agents', '.aws', '.codex', '.ruff_cache', '.pytest_cache', 'tests'} <= set(excluded)


def test_firewall_waits_for_tailscale_address_at_boot(tmp_path):
    """Right after boot tailscaled has no address yet; failing would keep the board (Requires=) from starting."""
    fake = tmp_path / 'fake'
    fake.mkdir()
    command = fake / 'command'
    command.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'id':
    print('999' if args[-1] == 'flipboard' else '1000')
elif name == 'sleep':
    pass
elif name == 'tailscale':
    calls = Path(os.environ['CALLS'])
    n = int(calls.read_text()) if calls.exists() else 0
    calls.write_text(str(n + 1))
    if args[-1] == '-6':
        sys.exit(1)  # a tailnet without IPv6
    if n < 2:
        sys.exit(1)
    print('100.64.0.10')
else:
    path = Path(os.environ['RULES'])
    rules = json.loads(path.read_text()) if path.exists() else []
    op = args.index('-C') if '-C' in args else args.index('-I')
    rule = [name, *args[op + 1:]]
    if args[op] == '-C':
        sys.exit(0 if rule in rules else 1)
    rules.append(rule)
    path.write_text(json.dumps(rules))
''')
    command.chmod(0o755)
    for name in ('id', 'sleep', 'tailscale', 'iptables', 'ip6tables'):
        (fake / name).symlink_to(command)
    env = {**os.environ, 'PATH': str(fake) + ':' + os.environ['PATH'], 'RULES': str(tmp_path / 'rules'),
           'CALLS': str(tmp_path / 'calls'), 'NANOBOT_USER': 'user'}
    subprocess.run(['bash', str(ROOT / 'deploy/firewall.sh')], check=True, env=env)
    rules = json.loads((tmp_path / 'rules').read_text())
    assert any(r[0] == 'iptables' and '-d' in r and r[r.index('-d') + 1] == '100.64.0.10' for r in rules)
    assert not any(r[0] == 'ip6tables' and '-d' in r for r in rules)
