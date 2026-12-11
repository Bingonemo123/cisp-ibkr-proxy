"""gateway-watchdog.sh: when it restarts a gateway that is not logged in, and when it leaves it alone."""
import subprocess
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).parent.parent / 'gateway-watchdog.sh').read_text()
MINUTE = 60
ROW = '   0: 00000000000000000000000000000000:{:04X} 00000000000000000000000000000000:0000 {} 00000000:00000000\n'


class Container:
    """The script with its clock, its view of the sockets and the process it kills replaced."""

    def __init__(self, tmp_path):
        self.now = self.started = 1_000_000
        self.state, self.net = tmp_path / 'state', tmp_path / 'net'
        self.log, self.kills, self.session = tmp_path / 'log', tmp_path / 'kills', tmp_path / 'autorestart'
        self.refused = tmp_path / 'refused'
        self.listening()
        text = SCRIPT
        for old, new in (('/tmp/gateway-watchdog', str(self.state)), ('/proc/net/tcp /proc/net/tcp6', str(self.net)),
                         ('>/proc/1/fd/1', f'>>{self.log}'), ('$(date +%s)', '$NOW'), ('$(ps -o etimes= -p 1)', '$UP'),
                         ('/home/ibgateway/Jts/*/autorestart', str(self.session)),
                         ('/home/ibgateway/Jts/loginFailFrequency.txt', str(self.refused)),
                         ('pkill -KILL -f ibcstart.sh', f'cat {self.state} >>{self.kills}')):
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        self.text = text

    def listening(self, *rows):
        # 4004 is the container's own forwarder, which listens whether or not the gateway is logged in
        self.net.write_text(''.join(ROW.format(port, state) for port, state in ((4004, '0A'), *rows)))

    def check(self):
        return subprocess.run(['bash', '-c', self.text], capture_output=True, text=True,
                              env={'PATH': '/usr/bin:/bin', 'NOW': str(self.now), 'UP': str(self.now - self.started)})

    def run(self, minutes):
        """One check a minute; returns the minutes at which the gateway was restarted."""
        restarts = []
        for m in range(minutes):
            before = self.killed
            assert self.check().returncode == 1
            if self.killed > before:
                restarts.append(m)
                self.started = self.now
            self.now += MINUTE
        return restarts

    @property
    def killed(self):
        return len(self.kills.read_text().splitlines()) if self.kills.exists() else 0


@pytest.fixture
def box(tmp_path):
    return Container(tmp_path)


@pytest.mark.parametrize('port', [4001, 4002])
def test_logged_in(box, port):
    box.listening((port, '0A'))
    r = box.check()
    assert (r.returncode, r.stdout, r.stderr) == (0, 'logged in\n', '')
    assert not box.killed and not box.state.exists()


@pytest.mark.parametrize('row', [(4003, '0A'), (4002, '01'), (4002, '06')])    # a forwarder, a connection, a closed one
def test_only_a_listening_api_port_counts(box, row):
    box.listening(row)
    r = box.check()
    assert (r.returncode, r.stderr) == (1, '')


def test_three_restarts_then_it_stops(box):
    assert box.run(24 * 60) == [15, 15 + 60, 15 + 60 + 240]
    assert box.log.read_text().splitlines() == [
        f'gateway-watchdog: not logged in for {m} minutes, restarting the gateway (restart {n} of 3)'
        for n, m in ((1, 15), (2, 60), (3, 240))]


def test_the_count_is_saved_before_the_kill(box):
    start = box.now
    box.run(24 * 60)
    assert box.kills.read_text().splitlines() == [f'{start + m * MINUTE} {n}' for n, m in ((1, 15), (2, 75), (3, 315))]


def test_no_restart_when_the_count_cannot_be_saved(box):
    box.check()
    box.state.chmod(0o444)
    assert box.run(60) == []


def test_the_second_restart_drops_the_saved_session(box):
    box.session.write_text('')
    assert box.run(70) == [15] and box.session.exists()
    assert box.run(10) == [5] and not box.session.exists()


def test_an_open_port_is_no_login_once_ibkr_refused_it(box):
    box.listening((4002, '0A'))
    assert box.check().returncode == 0
    box.refused.write_text('1796966123542\n1\n')
    box.session.write_text('')
    assert box.run(20) == [15]
    assert not box.session.exists()     # the refused session is not tried again
    box.refused.unlink()                # the gateway does this at the next good login
    assert box.check().returncode == 0


def test_a_login_refused_every_time_is_tried_three_times(box):
    box.listening((4002, '0A'))
    box.refused.write_text('1796966123542\n1\n')
    assert box.run(24 * 60) == [15, 75, 315]


def test_logins_that_are_soon_refused_again_do_not_start_the_count_again(box):
    box.listening((4002, '0A'))
    for _ in range(11 * 60 // 21):      # 11 hours of: logged in for a minute, then refused for 20
        assert box.check().returncode == 0
        box.now += MINUTE
        box.refused.write_text('1796966123542\n1\n')
        box.run(20)
        box.refused.unlink()
    assert box.killed == 1              # the second restart waits an hour without a login
    box.check()
    box.refused.write_text('1796966123542\n1\n')
    assert box.run(24 * 60) == [60, 300]


def test_a_nightly_restart_is_left_alone(box):
    assert box.run(14) == []
    box.listening((4002, '0A'))
    assert box.check().returncode == 0
    box.listening()
    assert box.run(15) == []            # the wait started again


@pytest.mark.parametrize('hours, restarts', [(12, [15]), (11.9, [])])
def test_a_login_12_hours_after_the_restart_starts_the_count_again(box, hours, restarts):
    assert box.run(16) == [15]
    box.now = box.started + int(hours * 60) * MINUTE
    box.listening((4002, '0A'))
    assert box.check().returncode == 0
    box.listening()
    assert box.run(20) == restarts


def test_time_while_the_container_was_stopped_does_not_count(box):
    assert box.run(5) == []
    box.now += 600 * MINUTE             # docker compose stop, and a start ten hours later
    box.started = box.now
    assert box.run(20) == [15]


def test_a_damaged_state_file_starts_over(box):
    box.state.write_text('')
    assert box.run(20) == [15]
