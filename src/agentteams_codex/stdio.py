"""Forward Codex stdio to the private endpoint selected by the bridge."""
import socket
import sys
import threading


def forward():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(sys.argv[1])

        def receive():
            for line in connection.makefile("rb"):
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()

        reader = threading.Thread(target=receive)
        reader.start()
        for line in sys.stdin.buffer:
            connection.sendall(line)
        connection.shutdown(socket.SHUT_WR)
        reader.join()


if __name__ == "__main__":
    forward()
