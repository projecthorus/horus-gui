# Icom LAN Audio Source
#
# Receives the demodulated RX audio stream from the network ('LAN') interface
# of an Icom IC-9700 (and other radios implementing the Icom 'RS-BA1' network
# protocol, e.g. IC-705, IC-7610), as 16-bit signed little-endian samples,
# mono, 48 kHz.
#
# Protocol implementation based on information from:
#   - wfview (https://gitlab.com/eliggett/wfview) - GPLv3
#   - kappanhang (https://github.com/nonoo/kappanhang) - MIT
#
import errno
import logging
from queue import Empty, Queue
import random
import select
import socket
import struct
import threading
import time

import numpy as np

# Name used for this input in the audio device selection list.
ICOM_LAN_DEVICE_NAME = "Icom Network (LAN/WLAN)"

ICOM_WIDE_IF_LABEL = "IF (24 kHz Span)"

_DIAL_POLL_INTERVAL = 1.0
_DIAL_REPLY_TIMEOUT = 0.75
_CIV_RECOVERY_INTERVAL = 15.0
_OUTPUT_RETRY_INTERVAL = 15.0
_SESSION_RESUME_TIMEOUT = 30.0
_LINK_ERRORS = {errno.EADDRNOTAVAIL, errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH}
if hasattr(errno, "EHOSTDOWN"):
    _LINK_ERRORS.add(errno.EHOSTDOWN)

# Default CI-V address and LAN/WLAN Output Select setting (command 1A 05).
_OUTPUT_SETTINGS = {
    "IC-705": (0xA4, bytes.fromhex("01 14")),
    "IC-905": (0xAC, bytes.fromhex("01 22")),
    "IC-9700": (0xA2, bytes.fromhex("01 10")),
    "IC-R8600": (0x96, bytes.fromhex("00 89")),
}

# The Icom network protocol streams RX audio at a fixed 48 kHz.
ICOM_LAN_SAMPLE_RATE = 48000

# Centre frequency of the radio's '12 kHz IF' output mode.
ICOM_LAN_IF_CENTRE = 12000.0

# Substitution table used to obfuscate the username and password in the
# login packet. Index 0 of this table corresponds to ASCII 32 (space).
_PASSCODE_TABLE = bytes(
    [
        0x47, 0x5D, 0x4C, 0x42, 0x66, 0x20, 0x23, 0x46, 0x4E, 0x57, 0x45, 0x3D,
        0x67, 0x76, 0x60, 0x41, 0x62, 0x39, 0x59, 0x2D, 0x68, 0x7E, 0x7C, 0x65,
        0x7D, 0x49, 0x29, 0x72, 0x73, 0x78, 0x21, 0x6E, 0x5A, 0x5E, 0x4A, 0x3E,
        0x71, 0x2C, 0x2A, 0x54, 0x3C, 0x3A, 0x63, 0x4F, 0x43, 0x75, 0x27, 0x79,
        0x5B, 0x35, 0x70, 0x48, 0x6B, 0x56, 0x6F, 0x34, 0x32, 0x6C, 0x30, 0x61,
        0x6D, 0x7B, 0x2F, 0x4B, 0x64, 0x38, 0x2B, 0x2E, 0x50, 0x40, 0x3F, 0x55,
        0x33, 0x37, 0x25, 0x77, 0x24, 0x26, 0x74, 0x6A, 0x28, 0x53, 0x4D, 0x69,
        0x22, 0x5C, 0x44, 0x31, 0x36, 0x58, 0x3B, 0x7A, 0x51, 0x5F, 0x52,
    ]
)


def _passcode(s):
    """ Obfuscate a username/password string into the 16-byte wire format """
    out = bytearray(16)
    for i in range(min(len(s), 16)):
        p = ord(s[i]) + i
        if p > 126:
            p = 32 + p % 127
        if 32 <= p <= 126:
            out[i] = _PASSCODE_TABLE[p - 32]
    return bytes(out)


class IFDemodulator(object):
    """
    SSB (USB) demodulator for the radio's '12 kHz IF' output mode
    (SET -> Connectors -> USB (B)/LAN Output -> Output Select -> IF).

    In this mode the radio streams its IF passband centred at 12 kHz instead
    of demodulated speaker audio. The radio's dial frequency corresponds to
    12 kHz, so demodulating as USB with a 12 kHz carrier produces the same
    audio as tuning the signal in USB mode - tune the dial ~1.5 kHz below
    the signal as usual.

    Signal path: complex band-pass FIR selects the upper sideband
    (12 kHz .. 12 kHz + bandwidth) as an analytic signal, which is then
    mixed down to baseband and the real part taken.
    """

    def __init__(
        self,
        fs=ICOM_LAN_SAMPLE_RATE,
        if_centre=ICOM_LAN_IF_CENTRE,
        bandwidth=6000.0,
        num_taps=401,
    ):
        # Windowed-sinc low-pass prototype, cutoff at half the passband width.
        _n = np.arange(num_taps) - (num_taps - 1) / 2.0
        _cutoff = bandwidth / 2.0
        _proto = np.sinc(2.0 * _cutoff * _n / fs) * np.hamming(num_taps)
        _proto /= np.sum(_proto)

        # Modulate up to a complex band-pass centred on the USB passband.
        _centre = if_centre + _cutoff
        self.taps = (
            _proto * np.exp(2j * np.pi * _centre / fs * np.arange(num_taps))
        ).astype(np.complex64)

        # Filter memory - the last num_taps-1 input samples.
        self.filter_state = np.zeros(num_taps - 1, dtype=np.float32)

        # NCO for the final mix down to baseband.
        self.phase = 0.0
        self.phase_step = -2.0 * np.pi * if_centre / fs

    def process(self, data):
        """ Demodulate a block of 16-bit signed LE IF samples to AF, in the same format. """
        _in = np.frombuffer(data, dtype="<i2").astype(np.float32)
        if len(_in) == 0:
            return b""

        # Band-pass filter, maintaining state across blocks.
        _buf = np.concatenate((self.filter_state, _in))
        _analytic = np.convolve(_buf, self.taps, mode="valid")
        self.filter_state = _buf[-(len(self.taps) - 1):]

        # Mix down to baseband and take the real part. The x2 restores the
        # amplitude halved by selecting a single sideband of a real signal.
        _phases = self.phase + self.phase_step * np.arange(len(_analytic))
        self.phase = (self.phase + self.phase_step * len(_analytic)) % (2.0 * np.pi)
        _audio = 2.0 * (_analytic * np.exp(1j * _phases)).real

        return np.clip(_audio, -32767.0, 32767.0).astype("<i2").tobytes()


class _IcomUDPChannel(object):
    """
    A single UDP 'connection' to the radio (control, civ or audio port),
    handling the common connect handshake, ping (0x07) and idle (0x00)
    packets, and retransmit requests from the radio.
    """

    def __init__(self, name):
        self.name = name
        self.local_sid = 0
        self.remote_sid = 0
        self.connected = False

        # Tracked (retransmittable) packet state
        self.send_seq = 1
        self.tx_cache = {}

        # Ping state
        self.ping_send_seq = 0
        self.ping_inner_seq = 0x8304
        self.last_ping_time = 0

        # Idle packet state
        self.send_idles = False
        self.last_idle_time = 0

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))

    @property
    def local_port(self):
        return self.sock.getsockname()[1]

    def connect(self, host, port):
        """ Set the remote endpoint, and derive our local session ID """
        self.sock.connect((host, port))
        _ip, _port = self.sock.getsockname()[:2]
        _ip_bytes = socket.inet_aton(_ip)
        self.local_sid = (
            (_ip_bytes[2] << 24) | (_ip_bytes[3] << 16) | (_port & 0xFFFF)
        )
        self.connected = True

    def close(self):
        self.connected = False
        try:
            self.sock.close()
        except:
            pass

    def send(self, data):
        self.sock.send(data)

    def _header(self, length, pkt_type, seq):
        """ Common 16-byte packet header """
        return (
            struct.pack("<IHH", length, pkt_type, seq)
            + struct.pack(">II", self.local_sid, self.remote_sid)
        )

    def send_tracked(self, packet):
        """ Send a packet the radio may ask us to retransmit """
        packet = bytearray(packet)
        packet[6] = self.send_seq & 0xFF
        packet[7] = (self.send_seq >> 8) & 0xFF
        packet = bytes(packet)
        self.tx_cache[self.send_seq] = packet
        # Only keep a limited number of packets around for retransmission.
        if len(self.tx_cache) > 64:
            for _key in sorted(self.tx_cache.keys())[:-64]:
                self.tx_cache.pop(_key, None)
        self.send_seq = (self.send_seq + 1) & 0xFFFF
        self.send(packet)

    def send_idle(self, tracked=True, seq=0):
        if tracked:
            self.send_tracked(self._header(0x10, 0x00, 0))
        else:
            self.send(self._header(0x10, 0x00, seq))
        self.last_idle_time = time.time()

    def send_ping(self):
        _reply_id = bytes(
            [
                random.randint(0, 255),
                self.ping_inner_seq & 0xFF,
                (self.ping_inner_seq >> 8) & 0xFF,
                0x06,
            ]
        )
        self.ping_inner_seq = (self.ping_inner_seq + 1) & 0xFFFF
        self.send(self._header(0x15, 0x07, self.ping_send_seq) + b"\x00" + _reply_id)
        self.ping_send_seq = (self.ping_send_seq + 1) & 0xFFFF
        self.last_ping_time = time.time()

    def send_disconnect(self):
        _pkt = self._header(0x10, 0x05, 0)
        self.send(_pkt)
        self.send(_pkt)

    def handshake(self, timeout=3.0):
        """
        Perform the initial 'connect' handshake on this channel.
        Must be performed before the socket is used in the main select loop.
        """
        self.sock.settimeout(0.5)
        _start = time.time()
        _pkt3 = self._header(0x10, 0x03, 0)

        # Send pkt3 ('are you there') until we get a pkt4 ('I am here') answer.
        _got_pkt4 = False
        while time.time() - _start < timeout:
            self.send(_pkt3)
            try:
                _r = self.sock.recv(2048)
            except socket.timeout:
                continue
            if len(_r) == 16 and _r[4] == 0x04:
                self.remote_sid = struct.unpack(">I", _r[8:12])[0]
                _got_pkt4 = True
                break

        if not _got_pkt4:
            raise IOError(f"No response from radio on {self.name} port.")

        # Send pkt6 ('are you ready') until we get a pkt6 answer.
        _pkt6 = self._header(0x10, 0x06, 0x0001)
        _got_pkt6 = False
        while time.time() - _start < timeout:
            self.send(_pkt6)
            try:
                _r = self.sock.recv(2048)
            except socket.timeout:
                continue
            if len(_r) == 16 and _r[4] == 0x06:
                _got_pkt6 = True
                break

        if not _got_pkt6:
            raise IOError(f"Radio not ready on {self.name} port.")

        # Handshake done - hand the socket over to the main select loop.
        self.sock.setblocking(False)
        logging.debug(f"Icom LAN - {self.name} channel connected.")

    def handle_common(self, r):
        """
        Handle protocol housekeeping packets (pings, idles, retransmit
        requests). Returns True if the packet was consumed.
        """
        # Ping (0x07) packets.
        if len(r) == 21 and r[4] == 0x07:
            if r[16] == 0x00:
                # Ping request from the radio - echo it back with the reply flag set.
                _seq = struct.unpack("<H", r[6:8])[0]
                self.send(self._header(0x15, 0x07, _seq) + b"\x01" + r[17:21])
            return True

        if len(r) >= 16 and r[4] == 0x01:
            # Retransmit request(s) from the radio for packets we sent.
            if len(r) == 16:
                _seqs = [struct.unpack("<H", r[6:8])[0]]
            else:
                # Ranges of sequence numbers, as pairs of (first, last).
                _seqs = []
                _ranges = r[16:]
                while len(_ranges) >= 4:
                    _first, _last = struct.unpack("<HH", _ranges[:4])
                    _count = ((_last - _first) & 0xFFFF) + 1
                    _seqs.extend([(_first + i) & 0xFFFF for i in range(min(_count, 32))])
                    _ranges = _ranges[4:]
            for _seq in _seqs:
                _pkt = self.tx_cache.get(_seq)
                if _pkt:
                    self.send(_pkt)
                    self.send(_pkt)
                else:
                    # We don't have that packet anymore - send an idle in its place.
                    self.send_idle(tracked=False, seq=_seq)
                    self.send_idle(tracked=False, seq=_seq)
            return True

        # Idle packets from the radio need no response.
        if len(r) == 16 and r[4] == 0x00:
            return True

        return False

    def periodic(self):
        """ Send periodic ping / idle packets as required. """
        _now = time.time()
        if _now - self.last_ping_time > 3.0:
            self.send_ping()
        if self.send_idles and (_now - self.last_idle_time > 1.0):
            self.send_idle(tracked=True)


class IcomLANStream(object):
    """
    Connect to an Icom radio over the network, login, request the RX audio
    stream, and pass the received audio to the FFT and modem, in the same
    manner as UDPStream / AudioStream.
    """

    def __init__(
        self,
        host="",
        port=50001,
        username="",
        password="",
        fs=ICOM_LAN_SAMPLE_RATE,
        block_size=8192,
        if_mode=False,
        fft_input=None,
        modem=None,
        stats_callback=None,
        desired_output=None,
        output_prompt=None,
        dial_changed=None,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.fs = fs
        self.block_size = block_size

        # In IF mode, the radio streams a 12 kHz-centred IF passband instead
        # of demodulated audio, which we demodulate as USB.
        self.if_demod = IFDemodulator(fs=fs) if if_mode else None

        self.fft_input = fft_input
        self.modem = modem
        self.stats_callback = stats_callback

        if desired_output is not None and (desired_output not in ("AF", "IF") or output_prompt is None):
            raise ValueError("Checking AF/IF requires a target mode and a prompt callback.")
        self.desired_output = desired_output
        self.output_prompt = output_prompt
        self.dial_changed = dial_changed
        self._has_streamed = False
        self._dial_hz = None
        self.output_decision = None
        self._check_state = "ready"

        self.listen_thread_running = True

        # Set while the worker thread is not running - refer stop().
        self._thread_exited = threading.Event()
        self._thread_exited.set()

        # Channels, created per-session
        self.control = None
        self.civ = None
        self.audio = None

    #
    # Main worker thread
    #
    def listen_thread(self, info_callback=None):
        """ Main thread - connect to the radio, and reconnect on errors. """
        if info_callback:
            self.stats_callback = info_callback

        self._thread_exited.clear()
        try:
            while self.listen_thread_running:
                try:
                    self._session()
                except Exception as e:
                    logging.error(f"Icom LAN - {str(e)}")

                self._disconnect_session()
                self._close_channels()

                if self.listen_thread_running:
                    logging.info("Icom LAN - Attempting reconnect in 5 seconds.")
                    _start = time.time()
                    while self.listen_thread_running and (time.time() - _start < 5.0):
                        time.sleep(0.1)
        finally:
            self._thread_exited.set()

        logging.debug("Stopped Icom LAN audio thread")

    def handle_samples(self, data, frame_count, time_info="", status_flags=""):
        """ Handle incoming audio samples (16-bit signed LE, mono, 48 kHz) """
        # Don't touch the modem once a stop has been requested - it may be
        # in the process of being closed.
        if not self.listen_thread_running:
            return

        if self.if_demod:
            data = self.if_demod.process(data)

        if self.fft_input:
            self.fft_input(data)

        if self.modem:
            _stats = self.modem.add_samples(data)
            if _stats:
                if self.stats_callback:
                    self.stats_callback.emit(_stats)

    def stop(self):
        """
        Halt stream. Blocks until the worker thread has exited, so the
        modem can be safely closed by the caller afterwards.
        """
        self.listen_thread_running = False
        if not self._thread_exited.wait(timeout=5.0):
            logging.warning("Icom LAN - Audio thread did not exit within timeout.")

    #
    # Internals
    #
    def _session(self):
        """ A single connect -> login -> stream session. """
        # Session state, populated by _handle_control_packet
        self._auth_id = None
        self._auth_ok = False
        self._radio_guid = None
        self._radio_name = None
        self._dial_valid_until = 0.0
        self._dial_deadline = 0.0
        self._next_dial_poll = 0.0
        self._output_command = None
        self._civ_seq = 0
        self._silent_dial_polls = 0
        self._next_civ_recovery = 0.0
        self._retry_output_at = float("inf")
        self._background_check = self._has_streamed
        self._check_state = "initial"
        self._wrote_output = False
        self.output_decision = None
        self._civ_port = None
        self._audio_port = None
        self._conninfo_ok = False
        self._conninfo_sent = False
        self._auth_inner_seq = 0
        self._token_request = bytes([random.randint(0, 255), random.randint(0, 255)])

        self._audio_last_seq = None
        self._audio_last_data_time = time.time()
        self._audio_lost_packets = 0

        logging.info(f"Icom LAN - Connecting to {self.host}:{self.port}...")

        self.control = _IcomUDPChannel("control")
        self.control.connect(self.host, self.port)
        self.control.handshake()
        self.control.send_idles = True

        # Login with the configured username and password.
        self.control.send_tracked(self._build_login())

        _login = self._wait_for(lambda: self._auth_id is not None, 3.0, "login answer")
        # Token exchange - one initial 'confirm', then periodic renewals.
        self._send_token(0x02)
        self._send_token(0x05)

        # Wait for the radio's capabilities packet, and token confirmation.
        self._wait_for(
            lambda: self._auth_ok and self._radio_guid is not None,
            5.0,
            "authentication and radio capabilities",
        )

        logging.info(
            f"Icom LAN - Logged in, radio: {self._radio_name}"
        )

        # Pre-create the civ/audio channels so we can tell the radio which
        # local ports we will be connecting from.
        self.civ = _IcomUDPChannel("civ")
        self.audio = _IcomUDPChannel("audio")

        # Request the audio stream (16-bit LPCM, mono, 48 kHz).
        self.control.send_tracked(self._build_conninfo())
        self._conninfo_sent = True

        self._wait_for(
            lambda: self._conninfo_ok or self._audio_port is not None,
            5.0,
            "audio stream request answer",
        )

        # If the radio didn't tell us its stream ports, fall back to the
        # defaults (control port + 1 / + 2).
        _civ_port = self._civ_port or (self.port + 1)
        _audio_port = self._audio_port or (self.port + 2)

        # Open the CI-V channel alongside the audio stream.
        self.civ.connect(self.host, _civ_port)
        self.civ.sock.setblocking(False)
        self._civ_probe = 3
        self._probe_due = 0.0
        # Give CI-V its usual head start, but let audio come up independently.
        end = time.monotonic() + 1.0
        while self.listen_thread_running and self._civ_probe and time.monotonic() < end:
            self._service_civ()
            self._poll_once(0.05)

        if not self.listen_thread_running:
            return

        # Open the audio channel.
        self.audio.connect(self.host, _audio_port)
        self.audio.handshake()

        if self.desired_output is None:
            self._check_state = "ready"
        else:
            try:
                self._read_output()
            except OSError as exc:
                self._recover_civ(str(exc))

        logging.info("Icom LAN - Audio stream started.")
        self._audio_last_data_time = time.time()

        _last_token_renewal = time.time()

        # Only retain sockets after this session has actually delivered audio.
        while self.listen_thread_running:
            try:
                self._poll_once(0.1)
                self._service_civ()
                for channel in (self.control, self.audio):
                    channel.periodic()
                now = time.time()
                if now - _last_token_renewal > 60.0:
                    self._send_token(0x05)
                    _last_token_renewal = now
            except OSError as exc:
                if exc.errno not in _LINK_ERRORS or self._audio_last_seq is None:
                    raise
                reason = str(exc)
            else:
                if now - self._audio_last_data_time <= 10.0:
                    continue
                reason = "No audio received for 10 seconds."
                if self._audio_last_seq is None:
                    raise IOError(reason)

            self._resume_session(reason)
            _last_token_renewal = time.time()

    def _resume_session(self, reason):
        # The IC-905 may still be sending to these exact ports when Wi-Fi returns.
        logging.warning(f"Icom LAN - Keeping original sockets open for recovery: {reason}")
        deadline = time.monotonic() + _SESSION_RESUME_TIMEOUT
        previous_audio = self._audio_last_data_time
        self._auth_ok = False
        self._dial_deadline = self._dial_valid_until = 0.0
        self._set_dial(None)
        next_probe = 0.0

        while self.listen_thread_running:
            now = time.monotonic()
            if now >= deadline:
                # Caller releases the original login using the original sockets.
                raise IOError("Original session did not resume. Reconnecting with a fresh login.")
            try:
                self._poll_once(0.1)
                if self._auth_ok:
                    if (self._audio_last_data_time != previous_audio
                            and time.time() - self._audio_last_data_time < 1.0):
                        logging.info("Icom LAN - Resumed audio on the original sockets.")
                        if self._check_state == "ready" and self._output_command:
                            self._retry_output_at = 0.0  # Verify AF/IF in the background.
                        self._next_dial_poll = 0.0
                        return
                    # Control is back. Give audio a short chance to follow.
                    deadline = min(deadline, now + 3.0)
                elif now >= next_probe:
                    next_probe = now + 1.0
                    self._send_token(0x05)  # Renew this login, using its existing token.
                    self.audio.send_ping()
            except OSError as exc:
                if exc.errno not in _LINK_ERRORS:
                    raise
                time.sleep(0.1)  # A disconnected interface can fail immediately.

    def _disconnect_session(self):
        # Release the old login on a watchdog reconnect just as on manual Stop.
        if self.control and self.control.connected and self._auth_id:
            try:
                self._send_token(0x01)
                time.sleep(0.2)
            except OSError:
                pass
        for channel in (self.audio, self.civ, self.control):
            if channel and channel.connected:
                try:
                    channel.send_disconnect()
                except OSError:
                    pass

    def _close_channels(self):
        self._set_dial(None)
        self.output_decision = None
        for _chan in (self.audio, self.civ, self.control):
            if _chan:
                _chan.close()
        self.control = None
        self.civ = None
        self.audio = None

    def _active_channels(self):
        return [
            c for c in (self.control, self.civ, self.audio) if c and c.connected
        ]

    def _poll_once(self, timeout):
        """ Wait for and process incoming packets on all active channels """
        _channels = self._active_channels()
        _socks = {c.sock: c for c in _channels}
        try:
            _readable, _, _ = select.select(list(_socks.keys()), [], [], timeout)
        except (OSError, ValueError):
            return

        for _sock in _readable:
            _chan = _socks[_sock]
            # Read all packets currently queued on this socket.
            while self.listen_thread_running:
                try:
                    _r = _sock.recv(4096)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError as exc:
                    if _chan is self.civ:
                        self._recover_civ(str(exc))
                        break
                    if not isinstance(exc, ConnectionResetError):
                        raise
                    # Windows raises this on ICMP port-unreachable.
                    raise IOError(f"Connection refused on {_chan.name} port.")
                if _chan is self.civ:
                    try:
                        if self._civ_probe:
                            self._handle_civ_probe(_r)
                        elif not _chan.handle_common(_r):
                            self._handle_civ_packet(_r)
                    except OSError as exc:
                        self._recover_civ(str(exc))
                        break
                    continue
                if _chan.handle_common(_r):
                    continue
                if _chan is self.control:
                    self._handle_control_packet(_r)
                elif _chan is self.audio:
                    self._handle_audio_packet(_r)

    def _recover_civ(self, reason):
        if not self._civ_probe:
            logging.warning("Icom LAN - Reopening CI-V (%s).", reason)
        self._set_dial(None)
        self._dial_deadline = 0.0
        self._silent_dial_polls = 0
        self._civ_probe = 3
        self.civ.remote_sid = 0
        self._probe_due = time.monotonic() + 0.5
        self._next_civ_recovery = time.monotonic() + _CIV_RECOVERY_INTERVAL

    def _service_civ(self):
        now = time.monotonic()
        try:
            if self._civ_probe:
                if now >= self._probe_due:
                    # Restart discovery if a peer vanished after replying to pkt3.
                    if self._civ_probe == 6 and now >= self._ready_probe_until:
                        self._civ_probe = 3
                        self.civ.remote_sid = 0
                    seq = 1 if self._civ_probe == 6 else 0
                    self.civ.send(self.civ._header(16, self._civ_probe, seq))
                    self._probe_due = now + 1.0
            else:
                self.civ.periodic()

            if self._check_state in ("reading", "writing", "prompt"):
                self._advance_output_check()
            if self._civ_probe:
                return
            if self._check_state == "ready" and now >= self._retry_output_at:
                self._background_check = True
                self._read_output()
            if self._can_decode() and self._civ_address:
                self._poll_dial()
        except OSError as exc:
            self._recover_civ(str(exc))

    def _handle_civ_probe(self, packet):
        if len(packet) != 16:
            return
        kind = int.from_bytes(packet[4:6], "little")
        if self._civ_probe == 3 and kind == 4:
            self.civ.remote_sid = int.from_bytes(packet[8:12], "big")
            self._civ_probe = 6
            self._probe_due = 0.0
            self._ready_probe_until = time.monotonic() + 3.0
        elif self._civ_probe == 6 and kind == 6:
            envelope = b"\xc0\x01\x00" + struct.pack(">H", self._civ_seq) + b"\x05"
            self.civ.send_tracked(self.civ._header(22, 0, 0) + envelope)
            self._civ_seq = (self._civ_seq + 1) & 0xffff
            self._civ_probe = 0
            self.civ.send_idles = True
            logging.info("Icom LAN - CI-V stream opened.")
            if self._check_state == "reading":
                self._send_output_command()
            elif self._check_state == "ready" and self._output_command:
                self._retry_output_at = 0.0

    def _send_civ_command(self, command):
        frame = b"\xfe\xfe" + bytes([self._civ_address, 0xe0]) + command + b"\xfd"
        header = self.civ._header(21 + len(frame), 0, 0)
        envelope = struct.pack("<BH", 0xc1, len(frame)) + struct.pack(">H", self._civ_seq)
        self.civ.send_tracked(header + envelope + frame)
        self._civ_seq = (self._civ_seq + 1) & 0xffff

    def _send_output_command(self, value=b""):
        self._check_deadline = time.monotonic() + 2.0
        if not self._civ_probe:
            self._send_civ_command(self._output_command + value)

    def _set_dial(self, hz):
        if self._dial_hz != hz:
            self._dial_hz = hz
            if self.dial_changed:
                self.dial_changed(self, hz)

    def _poll_dial(self):
        now = time.monotonic()
        if self._dial_deadline and now >= self._dial_deadline:
            self._set_dial(None)
            self._dial_deadline = 0.0
            self._silent_dial_polls += 1
            if self._silent_dial_polls >= 3 and now >= self._next_civ_recovery:
                self._recover_civ("dial read timed out repeatedly")
                return
        if now >= self._next_dial_poll:
            self._send_civ_command(b"\x03")
            self._dial_deadline = now + _DIAL_REPLY_TIMEOUT
            self._next_dial_poll = now + _DIAL_POLL_INTERVAL

    def _dial_reply(self, data):
        now = time.monotonic()
        if now >= self._dial_deadline:
            return
        self._dial_deadline = 0.0
        self._silent_dial_polls = 0
        # CI-V sends pairs of decimal digits, least significant pair first.
        # The IC-905 can send six bytes on its 10 GHz band.
        digits = data[::-1].hex()
        self._dial_valid_until = self._next_dial_poll + _DIAL_REPLY_TIMEOUT
        self._set_dial(int(digits) if len(data) in (5, 6) and digits.isdigit() else None)

    def packet_frequency_hz(self, frame):
        """Snapshot the dial and this frame's tone estimate on the receive thread."""
        if not self._dial_hz or time.monotonic() >= self._dial_valid_until:
            return None
        tones = [float(tone) for tone in frame.extended_stats.f_est if tone]
        if not tones:
            return self._dial_hz
        centre = ICOM_LAN_IF_CENTRE if self.desired_output == "IF" else 0.0
        return self._dial_hz + sum(tones) / len(tones) - centre

    def _read_output(self):
        self._retry_output_at = float("inf")
        setting = _OUTPUT_SETTINGS.get(self._radio_name.strip().upper())
        if setting is None:
            if self._background_check:
                self._check_state = "ready"
            else:
                self._ask_output("unsupported")
            return
        default_address, register = setting
        self._civ_address = self._civ_address or default_address
        self._output_command = b"\x1a\x05" + register
        self._check_state = "reading"
        self._send_output_command()

    def _ask_output(self, reason, actual=None):
        self._background_check = False
        self._check_state = "prompt"
        self.output_decision = Queue()
        self.output_prompt(self, self.output_decision, self._radio_name, reason, actual)

    def _handle_civ_packet(self, packet):
        if (len(packet) < 22 or packet[16] != 0xc1 or packet[4:6] != b"\0\0"
                or int.from_bytes(packet[:4], "little") != len(packet)
                or int.from_bytes(packet[17:19], "little") != len(packet) - 21):
            return
        prefix = b"\xfe\xfe" + bytes([0xe0, self._civ_address])
        for frame in packet[21:].split(b"\xfd")[:-1]:
            if not frame.startswith(prefix):
                continue  # Ignore our own command echo and unrelated traffic.
            payload = frame[4:]
            if payload[:1] == b"\x03" and self._can_decode():
                self._dial_reply(payload[1:])
                continue
            if self._check_state == "ready":
                if payload == b"\xfa" and self._dial_deadline:
                    self._silent_dial_polls = 0
                    self._set_dial(None)
                    self._dial_deadline = 0.0
                continue
            if self._check_state == "writing" and payload in (b"\xfb", b"\xfa"):
                self._read_output()  # Verify even if the radio rejected the write.
                return
            if self._check_state != "reading" or payload[:-1] != self._output_command:
                continue
            if payload[-1] not in (0, 1):
                continue
            actual = ("AF", "IF")[payload[-1]]
            if actual == self.desired_output:
                self._wrote_output = False
                self._check_state = "ready"
                logging.info("Icom LAN - Verified %s output on %s.", actual, self._radio_name)
            else:
                self._ask_output("still_mismatch" if self._wrote_output else "mismatch", actual)
            return

    def _advance_output_check(self):
        if self._check_state == "prompt":
            try:
                action = self.output_decision.get_nowait()
            except Empty:
                return
            self.output_decision = None
            if action == "change":
                self._wrote_output = True
                self._check_state = "writing"
                self._send_output_command(bytes([int(self.desired_output == "IF")]))
            elif action == "retry":
                self._read_output()
            elif action == "continue":
                self._check_state = "ready"
                logging.info("Icom LAN - Starting without AF/IF verification.")
        elif time.monotonic() >= self._check_deadline:
            if self._check_state == "writing":
                self._read_output()  # A lost ACK does not tell us whether the write succeeded.
            elif self._background_check:
                logging.warning("Icom LAN - AF/IF verification timed out. Continuing decoding and retrying CI-V.")
                self._check_state = "ready"
                self._retry_output_at = time.monotonic() + _OUTPUT_RETRY_INTERVAL
            else:
                self._ask_output("unverified_write" if self._wrote_output else "unverified")

    def _wait_for(self, predicate, timeout, description):
        """ Process packets until a condition is met, or timeout """
        _start = time.time()
        while self.listen_thread_running and (time.time() - _start < timeout):
            self._poll_once(0.1)
            for _chan in self._active_channels():
                _chan.periodic()
            if predicate():
                return True
        if not self.listen_thread_running:
            raise IOError("Halted.")
        raise IOError(f"Timed out waiting for {description}.")

    #
    # Control channel packets
    #
    def _handle_control_packet(self, r):
        if len(r) < 16:
            return

        _type = r[0]

        if len(r) == 0x60 and _type == 0x60:
            # Login response.
            if r[48:52] == b"\xff\xff\xff\xfe":
                raise IOError("Invalid username or password.")
            # tokrequest + token, echoed in all subsequent auth packets.
            self._auth_id = r[26:32]

        elif len(r) == 0x40 and _type == 0x40:
            # Token response.
            if r[21] == 0x05:
                self._auth_ok = True

        elif len(r) == 0x50 and _type == 0x50:
            # Connection status.
            if r[48:52] == b"\xff\xff\xff\xff":
                raise IOError("Authentication failed (radio may need a reboot).")
            if r[48:52] == b"\x00\x00\x00\x00" and r[64] == 0x01:
                raise IOError("Radio disconnected us.")
            # After a stream request, this packet contains the radio's
            # civ/audio port numbers.
            if self._conninfo_sent:
                _civ_port = struct.unpack(">H", r[0x42:0x44])[0]
                _audio_port = struct.unpack(">H", r[0x46:0x48])[0]
                if _civ_port and _audio_port:
                    self._civ_port = _civ_port
                    self._audio_port = _audio_port

        elif len(r) >= 0xA8 and _type == 0xA8:
            # Capabilities packet - contains the radio identifier and name of
            # the first (only, on an IC-9700) radio.
            self._radio_guid = r[66:82]
            _name_field = r[82:114]
            self._radio_name = (
                _name_field.split(b"\x00")[0].decode("ascii", errors="replace")
            )
            self._radio_name_raw = _name_field
            default_address, _ = _OUTPUT_SETTINGS.get(self._radio_name.strip().upper(), (0, None))
            self._civ_address = r[148] or default_address

        elif len(r) == 0x90 and _type == 0x90:
            # Stream request response.
            if r[96] == 0x01:
                self._conninfo_ok = True

    def _send_token(self, magic):
        """ Send a token packet. Magic: 0x02 = confirm, 0x05 = renew, 0x01 = remove """
        p = bytearray(self.control._header(0x40, 0x00, 0))
        p += bytes(0x40 - len(p))
        p[16:20] = b"\x00\x00\x00\x30"  # Payload size (big-endian)
        p[20] = 0x01  # Request-reply flag
        p[21] = magic
        p[22:24] = struct.pack(">H", self._auth_inner_seq)
        self._auth_inner_seq = (self._auth_inner_seq + 1) & 0xFFFF
        if self._auth_id:
            p[26:32] = self._auth_id
        else:
            p[26:28] = self._token_request
        self.control.send_tracked(bytes(p))

    def _build_login(self):
        p = bytearray(self.control._header(0x80, 0x00, 0))
        p += bytes(0x80 - len(p))
        p[16:20] = b"\x00\x00\x00\x70"  # Payload size (big-endian)
        p[20] = 0x01  # Request-reply flag
        p[21] = 0x00  # Request type: login
        p[22:24] = struct.pack(">H", self._auth_inner_seq)
        self._auth_inner_seq = (self._auth_inner_seq + 1) & 0xFFFF
        p[26:28] = self._token_request
        p[64:80] = _passcode(self.username)
        p[80:96] = _passcode(self.password)
        p[96:103] = b"icom-pc"  # Program name
        return bytes(p)

    def _build_conninfo(self):
        """ Build the stream request packet """
        p = bytearray(self.control._header(0x90, 0x00, 0))
        p += bytes(0x90 - len(p))
        p[16:20] = b"\x00\x00\x00\x80"  # Payload size (big-endian)
        p[20] = 0x01  # Request-reply flag
        p[21] = 0x03  # Request type: connection info
        p[22:24] = struct.pack(">H", self._auth_inner_seq)
        self._auth_inner_seq = (self._auth_inner_seq + 1) & 0xFFFF
        p[26:32] = self._auth_id
        p[32:48] = self._radio_guid
        p[64:96] = self._radio_name_raw[:32]
        p[96:112] = _passcode(self.username)
        p[112] = 0x01  # RX enable
        p[113] = 0x01  # TX enable (we never send TX audio)
        p[114] = 0x04  # RX codec: LPCM, 16-bit, 1 channel
        p[115] = 0x04  # TX codec: LPCM, 16-bit, 1 channel
        p[116:120] = struct.pack(">I", self.fs)  # RX sample rate
        p[120:124] = struct.pack(">I", self.fs)  # TX sample rate
        p[124:128] = struct.pack(">I", self.civ.local_port)
        p[128:132] = struct.pack(">I", self.audio.local_port)
        p[132:136] = struct.pack(">I", 150)  # TX buffer length (ms)
        p[136] = 0x01  # Convert flag
        return bytes(p)

    #
    # Audio channel packets
    #
    def _can_decode(self):
        return self._check_state == "ready" or (self._background_check and self._check_state == "reading")

    def _handle_audio_packet(self, r):
        # Audio data packets have their total length in the first 4 bytes,
        # a packet type of 0, and the PCM payload starting at byte 24.
        if len(r) <= 24:
            return
        _len, _type, _seq = struct.unpack("<IHH", r[0:8])
        if _len != len(r) or _type != 0x00:
            return

        # Basic sequence number tracking - drop duplicates and stale packets,
        # log any packet loss. (No retransmit requests / re-ordering buffer,
        # which is acceptable on a wired LAN.)
        if self._audio_last_seq is not None:
            _diff = (_seq - self._audio_last_seq) & 0xFFFF
            if _diff == 0 or _diff > 0x8000:
                # Duplicate or out-of-order packet.
                return
            if _diff > 1:
                self._audio_lost_packets += _diff - 1
                logging.debug(
                    f"Icom LAN - Lost {_diff - 1} audio packets"
                    f" ({self._audio_lost_packets} total)."
                )
        self._audio_last_seq = _seq
        self._audio_last_data_time = time.time()

        _payload_len = struct.unpack(">H", r[22:24])[0]
        _payload = r[24 : 24 + _payload_len] if _payload_len else r[24:]

        if self._can_decode():
            self._has_streamed = True
            self.handle_samples(_payload, len(_payload) // 2)


if __name__ == "__main__":
    # Very basic test - connect to a radio and print reception statistics.
    import sys

    logging.basicConfig(
        format="%(asctime)s %(levelname)s: %(message)s", level=logging.DEBUG
    )

    if len(sys.argv) < 4:
        print("Usage: python -m horusgui.icomlan <host> <username> <password>")
        sys.exit(1)

    class DummyModem:
        def __init__(self):
            self.count = 0

        def add_samples(self, data):
            self.count += len(data)
            print(f"Received {len(data)} bytes of audio ({self.count} total)")

    stream = IcomLANStream(
        host=sys.argv[1],
        username=sys.argv[2],
        password=sys.argv[3],
        modem=DummyModem(),
    )
    try:
        stream.listen_thread()
    except KeyboardInterrupt:
        stream.stop()
