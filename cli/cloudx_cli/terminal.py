"""A command in a container, joined to this terminal. The first byte of every message says what it is (docs/container.md)."""
import json
import os
import select
import shutil
import signal
import sys
import threading

STDIN, STDOUT, STDERR, END, SIZE = range(5)


def run(url: str, tty: bool, verify: str | None = None) -> int:
    """Until the command ends; its exit code."""
    from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
    from websockets.sync.client import connect

    context = None
    if verify and url.startswith("wss:"):
        import ssl
        context = ssl.create_default_context(cafile=verify)
    try:
        ws = connect(url, max_size=None, compression=None, open_timeout=15, **({"ssl": context} if context else {}))
    except (OSError, TimeoutError, InvalidHandshake, InvalidURI) as exc:
        print(f"❌ Cannot reach {url.split('/')[2]}: {exc}", file=sys.stderr)
        return 1
    with ws:
        over = threading.Event()
        old = None

        def size(*_):
            cols, rows = shutil.get_terminal_size()
            try:
                ws.send(bytes([SIZE]) + json.dumps({"cols": cols, "rows": rows}).encode())
            except ConnectionClosed:
                pass

        def typed():
            fd = sys.stdin.fileno()
            try:
                while not over.is_set():
                    if not select.select([fd], [], [], 0.2)[0]:
                        continue
                    data = os.read(fd, 65536)
                    ws.send(bytes([STDIN]) + data)   # with no data: the input is over
                    if not data:
                        return
            except (ConnectionClosed, OSError, ValueError):   # the session, or the input, is closed
                pass

        if tty:
            import termios
            import tty as mode
            old = termios.tcgetattr(sys.stdin)
            mode.setraw(sys.stdin)
            signal.signal(signal.SIGWINCH, size)
            size()
        reader = threading.Thread(target=typed, daemon=True)
        reader.start()
        code = None
        try:
            for message in ws:
                if message[0] in (STDOUT, STDERR):
                    out = (sys.stdout if message[0] == STDOUT else sys.stderr).buffer
                    out.write(message[1:])
                    out.flush()
                elif message[0] == END:
                    code = json.loads(message[1:])["exit_code"]
        except ConnectionClosed:
            pass
        except KeyboardInterrupt:
            code = 130
        finally:
            over.set()
            if old is not None:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
        reader.join(1)
        if code is None:
            print(f"❌ {ws.close_reason or 'The connection ended before the command did'}", file=sys.stderr)
            return 1
        return code
