#!/usr/bin/env python
#
#   Record the raw RX audio stream from an Icom IC-9700 (or other RS-BA1
#   protocol radio) to a WAV file, for later replay with ic9700_emulator.py
#
#   The stream is recorded as received from the radio - no demodulation is
#   performed, so if the radio's Output Select is set to 'IF', the file will
#   contain the 12 kHz-centred IF passband.
#
#   Usage:
#     python testing/record_ic9700_samples.py --host 192.168.1.160 \
#         --username ic9700 --password ic9700pass --duration 60 \
#         --output testing/ic9700_sample.wav
#
import argparse
import logging
import os
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from horusgui.icomlan import IcomLANStream, ICOM_LAN_SAMPLE_RATE


def main():
    parser = argparse.ArgumentParser(description="Record an Icom LAN audio stream to WAV")
    parser.add_argument("--host", required=True, help="Radio IP address")
    parser.add_argument("--port", type=int, default=50001, help="Radio control port")
    parser.add_argument("--username", default="", help="Network User ID")
    parser.add_argument("--password", default="", help="Network User password")
    parser.add_argument("--duration", type=float, default=60.0, help="Recording duration (seconds)")
    parser.add_argument(
        "--output",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "ic9700_sample.wav"),
        help="Output WAV file",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        format="%(asctime)s %(levelname)s: %(message)s",
        level=logging.DEBUG if args.verbose else logging.INFO,
    )

    _wav = wave.open(args.output, "wb")
    _wav.setnchannels(1)
    _wav.setsampwidth(2)
    _wav.setframerate(ICOM_LAN_SAMPLE_RATE)
    _lock = threading.Lock()
    _bytes_written = [0]

    def _write_samples(data):
        with _lock:
            _wav.writeframes(data)
            _bytes_written[0] += len(data)

    # if_mode=False so the stream is recorded exactly as the radio sends it.
    stream = IcomLANStream(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        if_mode=False,
        fft_input=_write_samples,
        modem=None,
    )

    _thread = threading.Thread(target=stream.listen_thread)
    _thread.start()

    # Wait for audio to start flowing before starting the duration timer.
    _start = time.time()
    while _bytes_written[0] == 0 and (time.time() - _start < 30.0):
        time.sleep(0.1)

    if _bytes_written[0] == 0:
        logging.error("No audio received within 30 seconds - aborting.")
        stream.stop()
        _thread.join(timeout=5)
        _wav.close()
        os.remove(args.output)
        sys.exit(1)

    logging.info(f"Recording {args.duration:.0f} seconds to {args.output}...")
    _start = time.time()
    while time.time() - _start < args.duration:
        time.sleep(0.5)

    stream.stop()
    _thread.join(timeout=5)
    with _lock:
        _wav.close()

    logging.info(
        f"Recorded {_bytes_written[0]} bytes "
        f"({_bytes_written[0] / 2 / ICOM_LAN_SAMPLE_RATE:.1f} seconds) to {args.output}"
    )


if __name__ == "__main__":
    main()