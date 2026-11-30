"""Explicit held-master login with fake SSH/tmux; never contacts a site or sends MFA."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import kit_fixture

REFUSED = 'echo "Control socket connect($CONTROL): Connection refused" >&2; exit 255'


class HeldLoginTests(unittest.TestCase):
    def fixture(self, tmux, check='exit 1'):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = kit_fixture.write_site(root)
        fake = root / 'bin'; fake.mkdir()
        # Every ssh call of the login path is `-O check` or `-O exit`.
        scripts = dict(ssh=check, sleep='exit 0', tmux=tmux)
        for name, body in scripts.items():
            path = fake / name; path.write_text('#!/bin/bash\n' + body + '\n'); path.chmod(0o700)
        env = dict(os.environ, HOME=str(root), PATH=str(fake) + ':' + os.environ['PATH'], CONTROL=str(root / 'ctl.sock'),
                   HPC_CONFIG_DIR=str(config), HPC_STATE_DIR=str(root / 'state'),
                   PYTHONPATH=str(kit_fixture.ROOT / 'src'))
        return root, env

    def marker(self, root):
        return root / 'state/sites/msi/login-attempt.marker'

    def dead_socket(self, root):
        # Bind and close without unlinking: the file remains but nothing listens.
        server = socket.socket(socket.AF_UNIX); server.bind(str(root / 'ctl.sock')); server.close()
        return root / 'ctl.sock'

    def login(self, env):
        return subprocess.run([sys.executable, '-m', 'hpc_kit', 'auth', 'login'], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True, timeout=20)

    def test_healthy_master_is_reused_without_tmux(self):
        root, env = self.fixture('echo used >> "$HOME/tmux"', check='exit 0')
        result = self.login(env)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('HPC_LOGIN_REUSED', result.stdout)
        self.assertFalse((root / 'tmux').exists())

    def test_stale_scrollback_does_not_request_or_report_push(self):
        root, env = self.fixture('''case "$*" in
*has-session*) exit 0 ;;
*display-message*) echo 'ssh|1' ;;
*capture-pane*) printf 'Passcode or option: \\nPushed a login request\\n' ;;
*send-keys*) echo BAD > "$HOME/sent" ;;
esac''')
        result = self.login(env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('HPC_LOGIN_FAILED', result.stdout)
        self.assertNotIn('MFA_PUSH_SENT', result.stdout)
        self.assertNotIn('MFA_PUSH_REQUESTED', result.stdout)
        self.assertFalse((root / 'sent').exists())

    def test_fresh_prompt_sends_one_selection_without_claiming_confirmation(self):
        root, env = self.fixture('''case "$*" in
*has-session*) exit 0 ;;
*display-message*) echo 'ssh|1' ;;
*capture-pane*) cat "$HOME/state/sites/msi/login-attempt.marker"; echo 'Passcode or option (1-1):' ;;
*send-keys*) echo once >> "$HOME/sent" ;;
esac''')
        result = self.login(env)
        self.assertIn('MFA_PUSH_REQUESTED', result.stdout)
        self.assertNotIn('MFA_PUSH_SENT', result.stdout)
        self.assertEqual((root / 'sent').read_text(), 'once\n')

    def test_confirmed_push_times_out_after_the_approval_window(self):
        root, env = self.fixture('''case "$*" in
*has-session*) exit 0 ;;
*display-message*) echo 'ssh|0' ;;
*capture-pane*) cat "$HOME/state/sites/msi/login-attempt.marker"; echo 'Pushed a login request to your device' ;;
*send-keys*) echo BAD >> "$HOME/sent" ;;
esac''')
        self.marker(root).parent.mkdir(parents=True)
        self.marker(root).write_text('HPC_AUTH_ATTEMPT_TEST\n')
        site = (Path(env['HPC_CONFIG_DIR']) / 'sites/msi.toml')
        site.write_text(site.read_text() + '[login.mfa]\napproval_seconds = 2\nattempt_seconds = 4\n')
        result = self.login(env)
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertEqual(result.stdout.count('MFA_PUSH_SENT'), 1)
        self.assertIn('HPC_LOGIN_TIMEOUT', result.stdout)
        self.assertFalse((root / 'sent').exists())

    def test_stale_socket_is_removed_before_a_new_master(self):
        root, env = self.fixture('''case "$*" in
*has-session*) exit 1 ;;
*new-session*) touch "$HOME/started" ;;
*display-message*) echo 'ssh|1' ;;
esac''', check=REFUSED)
        path = self.dead_socket(root)
        result = self.login(env)
        self.assertIn('HPC_STALE_SOCKET_REMOVED', result.stdout)
        self.assertFalse(path.exists())
        self.assertTrue((root / 'started').exists())

    def test_answering_socket_is_reused_and_kept(self):
        # The first two checks fail while the master is still binding; the third answers.
        root, env = self.fixture('''case "$*" in
*new-session*) touch "$HOME/started" ;;
esac''', check='n=$(( $(cat "$HOME/n" 2>/dev/null || echo 0) + 1 )); echo $n > "$HOME/n"; [ $n -ge 3 ]')
        path = self.dead_socket(root)
        result = self.login(env)
        self.assertIn('HPC_LOGIN_REUSED', result.stdout)
        self.assertTrue(path.exists())
        self.assertFalse((root / 'started').exists())

    def test_unexplained_check_failure_keeps_the_socket(self):
        root, env = self.fixture('''case "$*" in
*new-session*) touch "$HOME/started" ;;
esac''', check='echo "mux_client_hello_exchange: read packet failed" >&2; exit 255')
        path = self.dead_socket(root)
        result = self.login(env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('HPC_LOGIN_FAILED', result.stdout)
        self.assertTrue(path.exists())
        self.assertFalse((root / 'started').exists())

    def test_disabled_multiplexing_fails_fast_and_stops_the_master(self):
        root, env = self.fixture('''case "$*" in
*has-session*) exit 0 ;;
*display-message*) echo 'ssh|0' ;;
*capture-pane*) cat "$HOME/state/sites/msi/login-attempt.marker"
 echo "ControlSocket $CONTROL already exists, disabling multiplexing" ;;
*kill-pane*) touch "$HOME/killed" ;;
esac''')
        self.marker(root).parent.mkdir(parents=True)
        self.marker(root).write_text('HPC_AUTH_ATTEMPT_TEST\n')
        result = self.login(env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('multiplexing disabled', result.stdout)
        self.assertNotIn('HPC_LOGIN_TIMEOUT', result.stdout)
        self.assertTrue((root / 'killed').exists())

    def test_concurrent_attempt_is_refused(self):
        root, env = self.fixture('exit 1')
        lock = root / 'state/sites/msi/login.lock'
        lock.parent.mkdir(parents=True)
        holder = subprocess.Popen(['flock', str(lock), 'sleep', '5'])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        result = self.login(env)
        self.assertEqual(result.returncode, 5, result.stdout)
        self.assertIn('HPC_LOGIN_ALREADY_PENDING', result.stdout)


if __name__ == '__main__':
    unittest.main()
