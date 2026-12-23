#!/usr/bin/env python
#
#   Basic Icom IC-9700 network ('RS-BA1' protocol) emulator, for testing
#   Horus-GUI's 'Icom Network (LAN/WLAN)' audio source without a radio.
#
#   Implements the radio side of the protocol: connect handshakes, login,
#   token exchange, stream negotiation, pings, and the RX audio stream,
#   which is replayed from a WAV file (16-bit mono 48 kHz - as recorded by
#   record_ic9700_samples.py) in a loop, at real-time pace. Client
#   disconnect/reconnect cycles are handled, so Horus-GUI can be started
#   and stopped repeatedly against a running emulator.
#
#   Usage:
#     python testing/ic9700_emulator.py --wav testing/ic9700_sample.wav
#
#   Then in Horus-GUI:
#     - Select the 'Icom Network (LAN/WLAN)' audio device.
#     - In the Radio tab, set the address to 127.0.0.1, port 50001. Any
#       username/password is accepted, unless the emulator is started with
#       --username / --password.
#     - Set the 'Audio Output' selection to match the content of the WAV
#       file. The included ic9700_sample.wav was recorded (with
#       record_ic9700_samples.py) from an IC-9700 receiving a live Horus
#       Binary v3 transmitter ('4FSKTEST', 32-byte frames, ~3 second TX
#       cycle) with the radio's Output Select set to IF, so select
#       'IF (24 kHz Span)' when replaying it. The 4FSK signal sits ~1.7 kHz
#       above the 12 kHz IF centre, and decodes 19 CRC-valid telemetry
#       packets per pass through the file.
#
#   Use --port to run on a different control port. The CIV/audio ports are
#   always control port +1 / +2.
#
import argparse
import logging
import os
import select
import socket
import struct
import sys
import time
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from horusgui.icomlan import _passcode, ICOM_LAN_SAMPLE_RATE

# 480 samples (10 ms) per audio packet, matching the real radio.
AUDIO_SAMPLES_PER_PACKET = 480
AUDIO_PACKET_INTERVAL = AUDIO_SAMPLES_PER_PACKET / ICOM_LAN_SAMPLE_RATE

# Model-specific CI-V address and LAN/WLAN Output Select command.
RADIOS = {
    "IC-705": (0xa4, "1a 05 01 14"),
    "IC-905": (0xac, "1a 05 01 22"),
    "IC-9700": (0xa2, "1a 05 01 10"),
    "IC-R8600": (0x96, "1a 05 00 89"),
}
RADIO_GUID = bytes(range(16))
TOKEN = b"\x11\x22\x33\x44"


class IcomEmulator(object):
    def __init__(self, wav_file, control_port=50001, username=None, password=None,
                 model="IC-9700", output="IF", dial_hz=434650000, move_dial=False):
        self.move_dial = move_dial
        self.base_dial_hz = dial_hz
        self.dial_hz = dial_hz
        self.model = model
        self.civ_address, command = RADIOS[model]
        self.output_command = bytes.fromhex(command)
        self.output = output
        self.username = username
        self.password = password

        # Load the entire sample file into memory.
        _wav = wave.open(wav_file, "rb")
        if _wav.getnchannels() != 1 or _wav.getsampwidth() != 2:
            raise ValueError("WAV file must be 16-bit mono.")
        if _wav.getframerate() != ICOM_LAN_SAMPLE_RATE:
            raise ValueError(f"WAV file must be {ICOM_LAN_SAMPLE_RATE} Hz.")
        self.audio_data = _wav.readframes(_wav.getnframes())
        _wav.close()
        logging.info(
            f"Loaded {wav_file}: {len(self.audio_data) / 2 / ICOM_LAN_SAMPLE_RATE:.1f} seconds of audio."
        )

        self.ports = {
            "control": control_port,
            "civ": control_port + 1,
            "audio": control_port + 2,
        }
        self.socks = {}
        for _name, _port in self.ports.items():
            _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            _s.bind(("0.0.0.0", _port))
            _s.setblocking(False)
            self.socks[_s] = _name
        logging.info(
            f"Listening on UDP ports {self.ports['control']} (control), "
            f"{self.ports['civ']} (civ), {self.ports['audio']} (audio)."
        )

        self.my_sid = 0xAABBCCDD
        self.running = True
        self.reset_session()

    def reset_session(self):
        """ Clear all per-client session state """
        self.peers = {}          # channel name -> (addr, client sid)
        self.seq = {"control": 1, "civ": 1, "audio": 1}
        self.audio_streaming = False
        self.civ_seq = 0
        self.audio_seq = 0
        self.audio_pos = 0
        self.next_audio_time = None
        self.next_ping_time = None
        self.ping_inner_seq = 0

    #
    # Packet transmission helpers
    #
    def header(self, name, length, ptype, seq):
        _client_sid = self.peers.get(name, (None, 0))[1]
        return struct.pack("<IHH", length, ptype, seq) + struct.pack(
            ">II", self.my_sid, _client_sid
        )

    def send(self, sock, name, data):
        if name in self.peers:
            sock.sendto(data, self.peers[name][0])

    def send_tracked(self, sock, name, pkt):
        pkt = bytearray(pkt)
        pkt[6] = self.seq[name] & 0xFF
        pkt[7] = (self.seq[name] >> 8) & 0xFF
        self.seq[name] += 1
        self.send(sock, name, bytes(pkt))

    #
    # Packet handling
    #
    def handle(self, sock, name, r, addr):
        if len(r) < 16:
            return
        _ptype = struct.unpack("<H", r[4:6])[0]
        _client_sid = struct.unpack(">I", r[8:12])[0]

        if len(r) == 16 and _ptype == 0x03:
            # pkt3 'are you there' -> pkt4 answer.
            if name == "control" and self.peers.get("control", (None,))[0] != addr:
                # New client connecting - reset any previous session.
                logging.info(f"Control connection from {addr[0]}:{addr[1]}")
                self.reset_session()
            self.peers[name] = (addr, _client_sid)
            self.send(sock, name, self.header(name, 0x10, 0x04, 0))
            return

        if len(r) == 16 and _ptype == 0x06:
            # pkt6 'are you ready' -> pkt6 answer.
            self.send(sock, name, self.header(name, 0x10, 0x06, 0x0001))
            if name == "audio" and not self.audio_streaming:
                logging.info("Audio channel up - starting stream.")
                self.audio_streaming = True
                self.audio_pos = 0
                if self.move_dial:
                    self.dial_hz = self.base_dial_hz
                    self.next_dial_move = time.monotonic() + 10
                self.next_audio_time = time.monotonic() + 0.1
                self.next_ping_time = time.monotonic() + 1.0
            return

        if len(r) == 16 and _ptype == 0x05:
            # Disconnect.
            if name == "control":
                logging.info("Client disconnected.")
                self.reset_session()
            return

        if len(r) == 21 and _ptype == 0x07:
            # Ping.
            if r[16] == 0x00:
                # Request from the client -> send a reply.
                _seq = struct.unpack("<H", r[6:8])[0]
                self.send(
                    sock, name,
                    self.header(name, 0x15, 0x07, _seq) + b"\x01" + r[17:21],
                )
            return

        if len(r) == 16 and _ptype == 0x00:
            # Idle.
            return

        if _ptype == 0x01 or _ptype == 0x18:
            # Retransmit request - the audio stream is real-time, so ignore it.
            logging.debug(f"Ignoring retransmit request on {name} channel.")
            return

        if name == "control" and len(r) == 0x80:
            self.handle_login(sock, name, r)
            return

        if name == "control" and len(r) == 0x40:
            # Token packet - echo the magic back as a confirmation.
            _p = bytearray(self.header(name, 0x40, 0x00, 0)) + bytes(0x40 - 16)
            _p[16:20] = b"\x00\x00\x00\x30"
            _p[20] = 0x02
            _p[21] = r[21]
            _p[26:32] = r[26:32]
            self.send_tracked(sock, name, bytes(_p))
            return

        if name == "control" and len(r) == 0x90:
            self.handle_conninfo(sock, name, r)
            return

        if name == "civ" and len(r) == 0x16:
            # CIV stream open/close - accept silently.
            return

        if name == "civ" and len(r) > 21 and r[16] == 0xc1:
            self.handle_civ(sock, r)
            return

        logging.debug(f"Unhandled packet on {name}: {r.hex()}")

    def handle_civ(self, sock, packet):
        frame = packet[21:]
        if (struct.unpack_from("<H", packet, 17)[0] != len(frame)
                or len(frame) < 6 or frame[:3] != bytes([0xfe, 0xfe, self.civ_address])
                or frame[-1] != 0xfd):
            return
        cmd = frame[4:-1]
        if cmd == b"\x03":
            if self.dial_hz == 0:
                return  # Simulate a CAT timeout while continuing to stream audio.
            digits = 12 if self.dial_hz >= 10_000_000_000 else 10
            payload = cmd + bytes.fromhex(f"{self.dial_hz:0{digits}d}")[::-1]
        elif cmd == self.output_command:
            payload = cmd + bytes([int(self.output == "IF")])
        elif cmd[:-1] == self.output_command and cmd[-1] in (0, 1):
            self.output = ("AF", "IF")[cmd[-1]]
            logging.info("LAN/WLAN output changed to %s.", self.output)
            payload = b"\xfb"
        else:
            payload = b"\xfa"
        reply = b"\xfe\xfe" + bytes([frame[3], self.civ_address]) + payload + b"\xfd"
        header = self.header("civ", 21 + len(reply), 0, 0)
        envelope = struct.pack("<BH", 0xc1, len(reply)) + struct.pack(">H", self.civ_seq)
        self.civ_seq = (self.civ_seq + 1) & 0xffff
        self.send_tracked(sock, "civ", header + envelope + reply)

    def handle_login(self, sock, name, r):
        _user_ok = self.username is None or r[64:80] == _passcode(self.username)
        _pass_ok = self.password is None or r[80:96] == _passcode(self.password)

        if _user_ok and _pass_ok:
            logging.info("Login accepted.")
            _p = bytearray(self.header(name, 0x60, 0x00, 0)) + bytes(0x60 - 16)
            _p[16:20] = b"\x00\x00\x00\x50"
            _p[20] = 0x02
            _p[26:28] = r[26:28]          # token request echo
            _p[28:32] = TOKEN
            _p[64:68] = b"FTTH"           # connection type string
            self.send_tracked(sock, name, bytes(_p))

            # Follow up with the radio capabilities packet.
            _c = bytearray(self.header(name, 0xA8, 0x00, 0)) + bytes(0xA8 - 16)
            _c[16:20] = b"\x00\x00\x00\x98"
            _c[64:66] = struct.pack("<H", 1)   # number of radios
            _c[66:82] = RADIO_GUID
            _c[82:114] = self.model.encode("ascii").ljust(32, b"\0")
            _c[148] = self.civ_address
            self.send_tracked(sock, name, bytes(_c))
        else:
            logging.warning("Login rejected - incorrect username/password.")
            _p = bytearray(self.header(name, 0x60, 0x00, 0)) + bytes(0x60 - 16)
            _p[16:20] = b"\x00\x00\x00\x50"
            _p[26:28] = r[26:28]
            _p[48:52] = b"\xff\xff\xff\xfe"    # auth error
            self.send_tracked(sock, name, bytes(_p))

    def handle_conninfo(self, sock, name, r):
        logging.info("Stream request received - sending stream ports.")
        # Status packet (0x50), containing our civ/audio port numbers.
        _p = bytearray(self.header(name, 0x50, 0x00, 0)) + bytes(0x50 - 16)
        _p[16:20] = b"\x00\x00\x00\x40"
        _p[0x42:0x44] = struct.pack(">H", self.ports["civ"])
        _p[0x46:0x48] = struct.pack(">H", self.ports["audio"])
        self.send_tracked(sock, name, bytes(_p))
        # Conninfo response.
        _p = bytearray(self.header(name, 0x90, 0x00, 0)) + bytes(0x90 - 16)
        _p[96] = 0x01
        self.send_tracked(sock, name, bytes(_p))

    #
    # Audio streaming
    #
    def send_audio_packet(self):
        _sock = [s for s, n in self.socks.items() if n == "audio"][0]

        _payload = self.audio_data[
            self.audio_pos : self.audio_pos + AUDIO_SAMPLES_PER_PACKET * 2
        ]
        self.audio_pos += AUDIO_SAMPLES_PER_PACKET * 2
        if self.audio_pos >= len(self.audio_data):
            self.audio_pos = 0
            logging.info("Sample file looped.")

        _pkt = bytearray(self.header("audio", 24 + len(_payload), 0x00, self.audio_seq & 0xFFFF))
        _pkt += bytes([0x80, 0x00])
        _pkt += struct.pack(">H", self.audio_seq & 0xFFFF)
        _pkt += b"\x00\x00"
        _pkt += struct.pack(">H", len(_payload))
        _pkt += _payload
        self.send(_sock, "audio", bytes(_pkt))
        self.audio_seq = (self.audio_seq + 1) & 0xFFFF

    def send_ping(self, name):
        _sock = [s for s, n in self.socks.items() if n == name][0]
        self.ping_inner_seq = (self.ping_inner_seq + 1) & 0xFFFFFFFF
        self.send(
            _sock, name,
            self.header(name, 0x15, 0x07, 0)
            + b"\x00"
            + struct.pack("<I", self.ping_inner_seq),
        )

    #
    # Main loop
    #
    def run(self):
        while self.running:
            _readable, _, _ = select.select(list(self.socks.keys()), [], [], 0.005)
            for _sock in _readable:
                while True:
                    try:
                        _r, _addr = _sock.recvfrom(4096)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:
                        break
                    try:
                        self.handle(_sock, self.socks[_sock], _r, _addr)
                    except Exception as e:
                        logging.exception(f"Error handling packet: {e}")

            _now = time.monotonic()
            if self.audio_streaming:
                if self.move_dial and _now >= self.next_dial_move:
                    self.dial_hz = (self.base_dial_hz + 1000 if self.dial_hz == self.base_dial_hz
                                    else self.base_dial_hz)
                    logging.info("Simulated dial change: %.6f MHz", self.dial_hz / 1e6)
                    self.next_dial_move = _now + 10
                # Send any audio packets that are due. Catch up if we're
                # behind, but don't build up an unbounded backlog.
                _sent = 0
                while _now >= self.next_audio_time and _sent < 20:
                    self.send_audio_packet()
                    self.next_audio_time += AUDIO_PACKET_INTERVAL
                    _sent += 1
                if _now - self.next_audio_time > 1.0:
                    self.next_audio_time = _now

                # Periodic pings, like the real radio.
                if _now >= self.next_ping_time:
                    for _name in ("control", "civ", "audio"):
                        if _name in self.peers:
                            self.send_ping(_name)
                    self.next_ping_time = _now + 1.0


def main():
    parser = argparse.ArgumentParser(description="Icom IC-9700 network protocol emulator")
    parser.add_argument(
        "--wav",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "ic9700_sample.wav"),
        help="16-bit mono 48 kHz WAV file to stream (default: ic9700_sample.wav)",
    )
    parser.add_argument("--port", type=int, default=50001, help="Control port (audio/civ = +1/+2)")
    parser.add_argument("--model", choices=RADIOS, default="IC-9700")
    parser.add_argument("--output", choices=("AF", "IF"), default="IF",
                        help="Initial emulated output setting (WAV samples are played as supplied)")
    parser.add_argument("--move-dial", action="store_true",
                        help="Alternate the reported dial by 1 kHz every 10 seconds during playback")
    parser.add_argument("--dial-hz", type=int, default=434650000,
                        help="Dial frequency in Hz (0 simulates no CAT frequency reply)")
    parser.add_argument("--username", default=None, help="Require this username (default: accept any)")
    parser.add_argument("--password", default=None, help="Require this password (default: accept any)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.dial_hz < 10**12:
        parser.error("--dial-hz must be between 0 and 999999999999")

    if args.move_dial and not 0 < args.dial_hz < 10**12 - 1000:
        parser.error("--move-dial requires a nonzero dial with room for a 1 kHz step")

    logging.basicConfig(
        format="%(asctime)s %(levelname)s: %(message)s",
        level=logging.DEBUG if args.verbose else logging.INFO,
    )

    emulator = IcomEmulator(
        wav_file=args.wav,
        control_port=args.port,
        username=args.username,
        password=args.password,
        model=args.model,
        output=args.output,
        dial_hz=args.dial_hz,
        move_dial=args.move_dial,
    )
    try:
        emulator.run()
    except KeyboardInterrupt:
        logging.info("Exiting.")


if __name__ == "__main__":
    main()