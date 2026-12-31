#!/usr/bin/env python3
"""
hmodem.py - HModem (HandyTerm 8.x, Ushamusoft 1990) fuer PyCGMS, Batch in beide Richtungen

Nach der Beschreibung des Autors und dem 6502-Code von HandyTerm 8.6 nachgebaut, gegen diesen Code getestet.
Zeichen: $05 = Ruf und "gut", $15 = "schlecht", 40 x $18 = Abbruch
Header:  Bloecke gesamt (Wort), Dateien (Byte), je Datei: Laenge, "NAME,P", Bloecke (Wort); dahinter 8-Bit-Summe
Block:   Pruefsumme (2 Byte) + bis zu 254 Datenbytes; nur der letzte Block einer Datei darf kuerzer sein,
         sein Ende erkennt der C64 an der Stille auf der Leitung
Ablauf:  immer 32 Bloecke am Stueck, erst danach kommt eine Antwort. Zwischendurch meldet sich der Empfaenger nur
         bei Fehlern ($15). Bloecke haben keine Nummer: welcher gemeint war, sagt allein der Zeitpunkt.
         Darum misst der Sender die Baudrate des C64 und rechnet mit, wie weit er gerade ist. Ist das nicht eindeutig,
         wird abgebrochen und keine kaputte Datei als fertig gemeldet.
"""
import os
import socket
import time

ENQ, NAK, CAN = 0x05, 0x15, 0x18
DATA, BLOCK, GROUP = 254, 256, 32
MAX_FILES = 80                          # HandyTerm hat 2 KB fuer den Header
MAX_BLOCKS = 65535
BAUD = (300, 600, 1200, 2400, 4800, 9600, 14400, 19200, 38400, 57600, 115200, 230400)
TYPES = {'.seq': 'S', '.txt': 'S', '.usr': 'U'}
EXT = {'S': '.seq', 'U': '.usr'}


class HAbort(Exception):
    pass


def crc(data):
    hi = lo = 0
    for b in data:
        hi, lo = (hi << 1 & 0xFF | lo >> 7) ^ b, lo << 1 & 0xFF | hi >> 7
    return bytes(0x19 if x == CAN else x for x in (hi, lo))


def make_block(data):
    return crc(data) + data


def c64_name(path):
    n, e = os.path.splitext(os.path.basename(path))
    if e.lower() not in ('.prg', '.seq', '.usr', '.txt'):
        n += e
    n = n.upper().encode('latin-1', 'replace')[:16]
    n = bytes(0x2D if c in b',:*?"=@$' or c < 32 else c for c in n).strip() or b'FILE'
    return n + b',' + TYPES.get(e.lower(), 'P').encode()


def safe_name(name):
    name = ''.join('_' if c in '<>:"/\\|?*' or ord(c) < 32 or 127 <= ord(c) < 160 else c for c in name).strip().rstrip('. ')
    return name or 'DOWNLOAD'


class HModem:
    T_START = 120        # so lange darf der User sein Terminal starten
    T_REPLY = 60         # Antwort auf einen Ruf (Disk des C64)
    T_DATA = 20          # Pause im Datenstrom
    QUIET = 0.35         # ab da gilt die Leitung als still; der Sender am C64 wartet selbst 0.7 s
    LEAD = 1.5           # so viele Sekunden Daten liegen im Modem auf Vorrat, eine Luecke waere ein Fehler

    def __init__(self, conn, debug=False, live_name=None):
        self.c, self.debug = conn, debug
        self.out = getattr(conn, 'sendall_fast', None) or conn.sendall
        self.live_name = live_name or (lambda n, s=0: None)
        self.buf, self.pos = b'', 0
        self.rate, self.rtt = 240.0, 0.5
        self.soft = False                   # Gegenseite ist ein Programm mit Puffer (PyCGMS), kein C64 mit fester Baudrate
        self.files = []

    def log(self, m):
        if self.debug:
            print(f"[HModem] {m}")

    # ------------------------------------------------------------------ Leitung
    def _write(self, data):
        self.c.settimeout(120)              # gilt auch fuer sendall
        self.out(bytes(data))

    def _byte(self, timeout):
        if self.pos >= len(self.buf):
            self.c.settimeout(max(timeout, 0.005))
            try:
                self.buf, self.pos = self.c.recv(4096), 0
            except (socket.timeout, TimeoutError):
                self.buf, self.pos = b'', 0
                return None
            if not self.buf:
                raise ConnectionAbortedError("Verbindung getrennt")
        self.pos += 1
        return self.buf[self.pos - 1]

    def _unread(self, data):
        self.buf, self.pos = bytes(data) + self.buf[self.pos:], 0

    def _drain(self, first=b''):
        """alles bis zur Stille lesen: (Bytes, Dauer)"""
        got = bytearray(first)
        t0 = last = time.monotonic()
        while True:
            b = self._byte(self.QUIET)
            if b is None:
                break
            last = time.monotonic()
            got.append(b)
            if got[-8:] == bytes([CAN]) * 8:
                raise HAbort("vom User abgebrochen")
            if last - t0 > 60:
                raise HAbort("Leitung wird nicht still")
        return got, last - t0

    def _cancel(self):
        try:
            self._write(bytes([CAN]) * 40)
        except OSError:
            pass

    # ------------------------------------------------------------------ BBS -> C64
    def _call(self, timeout=None):
        """rufen, bis der Empfaenger antwortet; seine Antwort sind 255 gleiche Zeichen, daran misst man die Baudrate"""
        end = time.monotonic() + (timeout or self.T_REPLY)
        while time.monotonic() < end:
            t = time.monotonic()
            self._write([ENQ] * 4)
            while True:
                b = self._byte(t + 1.5 - time.monotonic())
                if b is None or b in (ENQ, NAK, CAN):
                    break
            if b is None:
                continue
            self.rtt = min(self.rtt, time.monotonic() - t)
            got, secs = self._drain([b])
            if len(got) > 100 and secs > 0:
                r = (len(got) - 1) / secs * 10
                s = min(BAUD, key=lambda x: abs(x / r - 1))
                self.rate = (s if abs(s / r - 1) < 0.15 else r) / 10
            elif len(got) <= 8:
                self.soft, self.rate = True, 1e6
            time.sleep(0.15)                # der Empfaenger wartet selbst noch das Ende der Rufe ab
            if CAN in got[:3] and got.count(CAN) > 3:
                raise HAbort("vom User abgebrochen")
            return b
        raise HAbort("keine Antwort")

    def send_batch(self, paths):
        paths = [p for p in paths if os.path.getsize(p)]            # leere Dateien kennt HModem nicht
        if not paths:
            return False
        if len(paths) > MAX_FILES:
            self.log(f"mehr als {MAX_FILES} Dateien")
            return False
        try:
            self._send(paths)
            return True
        except HAbort as e:
            self.log(f"Abbruch: {e}")
            self._cancel()
            return False

    def _send(self, paths):
        sizes = [(os.path.getsize(p) + DATA - 1) // DATA for p in paths]
        if sum(sizes) > MAX_BLOCKS:
            raise HAbort("zu gross")
        head = sum(sizes).to_bytes(2, 'little') + bytes([len(paths)])
        for p, n in zip(paths, sizes):
            name = c64_name(p)
            head += bytes([len(name)]) + name + n.to_bytes(2, 'little')
        head += bytes([sum(head) & 0xFF])
        wait, tries = self.T_START, 0
        while self._call(wait) != ENQ:
            tries += 1
            if tries > 10:
                raise HAbort("Header kommt nicht an")
            self._write(head)
            time.sleep(len(head) / self.rate + 0.8)
            wait = self.T_REPLY
        self.log(f"{len(paths)} Datei(en), {sum(sizes)} Bloecke, {self.rate * 10:.0f} Baud, {self.rtt * 1000:.0f} ms")
        for p, n in zip(paths, sizes):
            self.live_name(os.path.basename(p), os.path.getsize(p))
            self._call()                                            # C64 legt die Datei an
            with open(p, 'rb') as f:
                left = n
                while left:
                    self._call()                                    # C64 hat gespeichert, naechste Gruppe
                    group = []
                    for _ in range(min(GROUP, left)):
                        d = f.read(DATA)
                        if not d:
                            raise HAbort("Datei wurde waehrenddessen gekuerzt")
                        group.append(make_block(d))
                    self._send_group(group)
                    left -= len(group)
                if n % GROUP == 0:
                    self._call()                                    # volle Gruppe am Dateiende: zweite Antwort
            self.log(f"{os.path.basename(p)} fertig")

    def _send_group(self, blocks):
        i, fails, extra = 0, 0, 0.8
        if self.soft:
            extra = 0.05 if len(blocks[-1]) == BLOCK else 0.6
        while True:
            start = time.monotonic()
            ends, total = [], 0             # Ende jedes Blocks in diesem Lauf (Bytes)
            first, bad = i, None
            while bad is None:
                sent = time.monotonic() - start
                if i < len(blocks):
                    if total / self.rate - sent < self.LEAD:
                        self._write(blocks[i])
                        total += len(blocks[i])
                        ends.append(total)
                        i += 1
                        wait = 0
                    else:
                        wait = 0.05
                else:                       # alles unterwegs: warten, bis es beim C64 ist
                    wait = total / self.rate + self.rtt + extra - sent
                    if wait <= 0:
                        break
                    wait = min(wait, 0.2)
                b = self._byte(wait)
                if b == CAN:
                    self._drain([b])
                    raise HAbort("vom User abgebrochen")
                if b == ENQ:
                    raise HAbort("Blockzaehlung passt nicht mehr")
                if b == NAK:                # der Block, der gerade zu Ende war
                    at = (time.monotonic() - start - self.rtt) * self.rate
                    # gemeldet wird erst mit dem ersten Zeichen des naechsten Blocks, der zuletzt gesendete kann es nie sein
                    k = [n for n, e in enumerate(ends[:-1]) if e <= at + 48]
                    if not k or at - ends[k[-1]] > 170:
                        raise HAbort("Fehler nicht zuzuordnen")
                    bad = first + k[-1]
            if bad is None:
                if self._call() == ENQ:
                    return
                bad = i - 1                 # letzter Block
                extra = min(extra * 1.5, 4)
            else:
                self._call()                # der C64 verwirft dabei alles, was noch im Modem liegt
            fails += 1
            self.log(f"Block {bad + 1} defekt")
            if fails > 12:
                raise HAbort("zu viele Fehler")
            i = bad

    # ------------------------------------------------------------------ C64 -> BBS
    def _answer(self, code):
        """auf einen Ruf antworten und den Rest der Rufe abwarten"""
        self._write([code] * 3)
        cans, end = 0, time.monotonic() + 2.5
        while time.monotonic() < end:       # ruft er danach immer noch, ist das schon der naechste Ruf
            b = self._byte(self.QUIET)
            if b is None:
                return
            cans = cans + 1 if b == CAN else 0
            if cans >= 8:
                raise HAbort("vom User abgebrochen")
            if b not in (ENQ, CAN):         # schneller C64: es geht schon weiter
                self._unread([b])
                return

    def _called(self, timeout):
        """auf den Ruf des Senders warten"""
        end = time.monotonic() + timeout
        cans = 0
        while time.monotonic() < end:
            b = self._byte(1)
            if b == ENQ:
                return True
            cans = cans + 1 if b == CAN else 0 if b is not None else cans
            if cans >= 5:
                raise HAbort("vom User abgebrochen")
        return False

    def _expect_call(self):
        """nach dem letzten Block einer Gruppe muss er rufen; kommen Daten, stimmt die Zaehlung nicht mehr"""
        for _ in range(3):
            b = self._byte(self.T_REPLY)
            if b is None:
                raise HAbort("Sender meldet sich nicht")
            if b != ENQ:
                raise HAbort("Blockzaehlung passt nicht mehr")

    def receive_batch(self, target_dir):
        """Liste der fertig gespeicherten Dateien"""
        os.makedirs(target_dir, exist_ok=True)
        try:
            self._receive(target_dir)
        except HAbort as e:
            self.log(f"Abbruch: {e}")
            self._cancel()
        return self.files

    def _header(self):
        """Dateiliste [(Name, Bloecke)] oder None bei Pruefsummenfehler"""
        head = bytearray()

        def get(n):
            for _ in range(n):
                b = self._byte(3)
                if b is None:
                    raise EOFError
                head.append(b)
            return head[-n:]
        try:
            count = get(3)[2]
            out = []
            for _ in range(count):
                name = bytes(get(get(1)[0]))
                out.append((name, int.from_bytes(get(2), 'little')))
            s = sum(head) & 0xFF
            if get(1)[0] == s and out and sum(n for _, n in out) == int.from_bytes(head[:2], 'little'):
                return out
        except (EOFError, IndexError):
            pass
        return None

    def _receive(self, target_dir):
        if not self._called(self.T_START):
            raise HAbort("Sender meldet sich nicht")
        for _ in range(10):
            self._answer(NAK)
            files = self._header()
            if files is None:
                self._drain()
            if not self._called(self.T_REPLY):
                raise HAbort("Sender meldet sich nicht")
            if files:
                break
        else:
            raise HAbort("Header kommt nicht an")
        self._answer(ENQ)
        self.log(f"{len(files)} Datei(en), {sum(n for _, n in files)} Bloecke")
        files = [f for f in files if f[1]]
        for nr, (raw, n) in enumerate(files):
            name, _, typ = raw.partition(b',')
            name = bytes(c & 0x7F if 0xC1 <= c <= 0xDA else c for c in name)
            typ = typ[:1].decode('latin-1').upper()
            name = safe_name(name.decode('latin-1')) + EXT.get(typ, '.prg')
            self.live_name(name, n * DATA)
            if not self._called(self.T_REPLY):
                raise HAbort("Sender meldet sich nicht")
            self._answer(ENQ)
            path = os.path.join(target_dir, name)
            part = path + '.part'
            ok = False
            try:
                with open(part, 'wb') as f:
                    ok = self._file(f, n)
                if ok:
                    os.replace(part, path)
                    if path not in self.files:
                        self.files.append(path)
                    self.log(f"{name} fertig")
                else:
                    self.log(f"{name}: einziger Block defekt, HandyTerm schickt ihn nicht noch einmal")
            finally:
                if not ok:
                    try:
                        os.remove(part)
                    except OSError:
                        pass

    def _file(self, f, n):
        fails = done = calls = 0
        while done < n:
            end_of_group = done % GROUP == GROUP - 1 or done == n - 1
            b = self._byte(self.T_DATA)
            if b is None:
                if n == 1 and fails:
                    return False
                raise HAbort("Daten bleiben aus")
            self._unread([b])
            d, after = self._block(done == n - 1)
            if d is None and not after:                             # nur ein Ruf
                calls += 1
                if n == 1 and fails and calls > 1:
                    return False                                    # das war schon die naechste Datei
                if calls > 6:
                    raise HAbort("Blockzaehlung passt nicht mehr")
                self._answer(NAK)
                continue
            calls = 0
            if d is None:
                fails += 1
                self.log(f"Block {done + 1} defekt")
                if fails > 12 + n // 20:
                    raise HAbort("zu viele Fehler")
                if end_of_group:                                    # der Sender ruft jetzt von selbst
                    self._drain()
                    if not self._called(self.T_REPLY):
                        raise HAbort("Sender meldet sich nicht")
                    self._answer(NAK)
                    continue
                self._write([NAK] * 3)                              # Sender bricht seinen Block ab und ruft
                rest, _ = self._drain()
                while rest and rest[-1] == ENQ:
                    rest.pop()
                if len(rest) > BLOCK + 8:                           # er war schon einen Block zu weit
                    raise HAbort("Fehler nicht zuzuordnen")
                calls = 1
                continue
            f.write(d)
            done += 1
            if end_of_group:                                        # jetzt will der Sender ein "gut"
                self._expect_call()
                self._answer(ENQ)
        if n % GROUP == 0 and self._called(self.T_REPLY):
            self._answer(ENQ)                                       # volle Gruppe am Dateiende: er ruft zweimal
        return True

    def _block(self, last):
        """(Daten, True), (None, True) bei defektem Block oder (None, False), wenn es nur ein Ruf war"""
        got = bytearray()
        while len(got) < BLOCK:
            b = self._byte(self.QUIET)
            if b is None:
                if last and len(got) > 2 and crc(got[2:]) == got[:2]:
                    return bytes(got[2:]), True
                if got and got.count(ENQ) == len(got):
                    return None, False
                if got[:5] == bytes([CAN]) * 5:
                    raise HAbort("vom User abgebrochen")
                b = self._byte(3)                                   # nur eine Stockung im Netz?
                if b is None:
                    return None, True
            got.append(b)
            if len(got) > 60 and got.count(ENQ) == len(got):
                return None, False                                  # er ruft und ruft
            if len(got) >= 2 and got[1] == CAN and got[0] == CAN:
                raise HAbort("vom User abgebrochen")
        glued = False
        if last and got[-1] == ENQ:                                 # Rufe direkt hinter dem Blockende?
            b = self._byte(self.QUIET)
            if b is not None:
                self._unread([b])
                glued = b == ENQ
        # je 16 angehaengte $05 aendern die Pruefsumme nicht, darum zaehlt dann der kuerzeste passende Block
        if not glued and crc(got[2:]) == got[:2]:
            return bytes(got[2:]), True
        if glued:
            n = len(got)
            while n > 3 and got[n - 1] == ENQ:
                n -= 1
            for k in range(n, len(got) + 1):
                if crc(got[2:k]) == got[:2]:
                    self._unread(got[k:])
                    return bytes(got[2:k]), True
        return None, True


# ---------------------------------------------------------------------- Einstiege fuer PyCGMS
class _Line:
    """Socket-Ersatz ueber die PyCGMS-Verbindung; zaehlt nebenbei mit und reagiert auf Abbrechen"""

    def __init__(self, ft, callback):
        self.ft, self.c, self.cb = ft, ft.connection, callback
        self.timeout, self.name, self.total, self.done, self.up = 1.0, None, 0, 0, False

    def start(self, name, size, up):
        self.name, self.total, self.done, self.up = name, size, 0, up
        self.show()

    def show(self):
        if self.cb and self.name:
            n = min(self.done, self.total)
            try:
                self.cb(n, self.total, f"HModem {n // 1024} KB", self.name)
            except Exception:
                pass

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data):
        if self.ft.cancel_requested and data[:1] != bytes([CAN]):
            raise HAbort("abgebrochen")
        if not self.c.send_raw(bytes(data)):
            raise ConnectionAbortedError("Verbindung getrennt")
        if self.up and len(data) > 4:
            self.done += len(data) - 2
            self.show()

    def recv(self, n):
        end = time.monotonic() + (self.timeout if self.timeout is not None else 60)
        while True:
            if self.ft.cancel_requested:
                raise HAbort("abgebrochen")
            for buf in (self.ft.byte_buffer, getattr(self.c, 'read_buffer', b'')):
                if buf:
                    data = bytes(buf)
                    del buf[:]
                    break
            else:
                data = self.c.get_received_data(timeout=max(0.001, min(0.1, end - time.monotonic())))
            if data:
                if not self.up:
                    self.done += len(data) * 254 // 256
                    self.show()
                return bytes(data)
            if not getattr(self.c, 'connected', True):
                return b''
            if time.monotonic() >= end:
                raise TimeoutError


def send(ft, paths, callback=None):
    """ft: FileTransfer von PyCGMS; paths: Pfad oder Liste. True, wenn alles angekommen ist"""
    line = _Line(ft, callback)
    h = HModem(line, True, lambda n, s=0: line.start(n, s, True))
    h.log = lambda m: ft.log(f"[HModem] {m}")
    return h.send_batch([paths] if isinstance(paths, str) else list(paths))


def receive(ft, target_dir, callback=None):
    """Liste der empfangenen Dateien; bei Abbruch die, die schon fertig sind"""
    line = _Line(ft, callback)
    h = HModem(line, True, lambda n, s=0: line.start(n, s, False))
    h.log = lambda m: ft.log(f"[HModem] {m}")
    try:
        h.receive_batch(target_dir)
        if ft.cancel_requested:
            _rest(ft)
    except ConnectionError as e:
        h.log(str(e))
    return h.files


def _rest(ft):
    """nach einem Abbruch: was noch unterwegs war, soll nicht als Zeichenmuell im Terminal landen"""
    rest, end = b'', time.monotonic() + 15
    while time.monotonic() < end:
        data = ft.connection.get_received_data(timeout=1.0)
        if not data:
            break
        rest += data
    i = rest.rfind(bytes([CAN]) * 5)            # dahinter kommt schon wieder Text vom BBS
    if i >= 0 and rest[i + 5:] and hasattr(ft.connection, 'receive_queue'):
        ft.connection.receive_queue.put(rest[i + 5:])
