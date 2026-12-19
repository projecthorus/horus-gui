# UDP Audio Source (Obtaining audio from GQRX)
import socket
from threading import Event, Lock


class UDPStream(object):
    """ Listen for UDP Audio data from GQRX (s16, 48kHz), and pass data around to different callbacks """

    def __init__(self, udp_port=7355, fs=48000, block_size=8192, fft_input=None, modem=None, stats_callback = None):

        self.udp_port = udp_port
        self.fs = fs
        self.block_size = block_size

        self.fft_input = fft_input

        self.modem = modem
        self.stats_callback = stats_callback

        self._stopped = Event()
        self._listener_lock = Lock()

    def udp_listen_thread(self, info_callback=None):
        """Open a UDP socket and listen for incoming data."""
        with self._listener_lock:
            # The thread pool may start this worker after Stop was clicked.
            if self._stopped.is_set():
                return

            if info_callback:
                self.stats_callback = info_callback

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except (AttributeError, OSError):
                    pass

                sock.bind(('127.0.0.1', self.udp_port))
                while not self._stopped.is_set():
                    try:
                        data, _ = sock.recvfrom(65535)
                    except socket.timeout:
                        continue

                    if not self._stopped.is_set():
                        self.handle_samples(data, len(data) // 2)

    def handle_samples(self, data, frame_count, time_info="", status_flags=""):
        """ Handle incoming samples from pyaudio """

        # Pass samples directly into fft.
        if self.fft_input:
            self.fft_input(data)

        if self.modem:
            # Add samples to modem
            _stats = self.modem.add_samples(data)
            # Send any stats data back to the stats callback
            if _stats:
                if self.stats_callback:
                    self.stats_callback.emit(_stats)

        return (None, None)

    def stop(self):
        """ Halt stream """
        self._stopped.set()
        # Wait for any native modem call and socket cleanup before GUI teardown.
        with self._listener_lock:
            pass


if __name__ == "__main__":
    import time

    udp = UDPStream()

    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        udp.close()