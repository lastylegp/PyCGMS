#!/usr/bin/env python3
"""
punter_c1.py - Punter C1 / Multi-Punter nach CCGMS 2021 (punter.s, multixfer.s)

Gemeinsamer Protokollkern fuer CBase-BBS (transfers.py) und PyCGMS
(file_transfer.py). Die Datei liegt in BEIDEN Programmordnern (identisch).

Nachgebaut nach dem Original-Quellcode CCGMS Term 2021 (alwyz):
  https://github.com/mist64/ccgmsterm/tree/ccgmsterm2021/src/punter.s

Blockformat: [add lo, add hi, cyc lo, cyc hi, next_size, num lo, num hi, data...]
  Pruefsummen ueber Bytes 4..Ende. Letzter Block: num hi = $FF.
  Max. Blockgroesse 255 (248 Nutzbytes).

Ablauf Empfaenger (rectype + receive):
  code=GOO ; loop: code ->  <- ACK   S/B ->  <- Block(size)
  size: Typblock 8, danach 7 (Header-Block), danach jeweils next_size
  Block ok -> GOO, Pruefsumme falsch -> BAD (gleiche Groesse nochmal)
  Ende: GOO ->  <- ACK   S/B ->  <- SYN   SYN ->  <- S/B

Ablauf Sender (trantype + transmit):
  Typphase: Sender schickt zuerst selbst GOO (specmode)
  <- GOO: naechster Block   <- BAD / S/B: gleichen Block nochmal
  dann: ACK ->  <- S/B   Block ->
  Ende: ACK ->  <- S/B   SYN ->  <- SYN   3x S/B ->

Multi-Punter:
  Header: 16x TAB + NAME(max 16) + ',' + Typ(P/S/U) + CR, dann Einzeltransfer
  Ende:   16x TAB + 16x EOT($04) + CR
  Empfaenger liest nach den TABs max. 18 Zeichen bis CR, ',' muss an
  vorletzter Stelle stehen, $04 als erstes Zeichen = Ende.
"""

import time

GOO = b'GOO'
BAD = b'BAD'
ACK = b'ACK'
SB = b'S/B'
SYN = b'SYN'
ALL_CODES = (GOO, BAD, ACK, SB, SYN)

MAX_BLOCK = 255
PAYLOAD = MAX_BLOCK - 7          # 248

FT_PRG, FT_SEQ, FT_USR = 1, 2, 3  # wie CCGMS upltyp: 0,'P','S','U'
FT_LETTER = {FT_PRG: 'P', FT_SEQ: 'S', FT_USR: 'U'}
LETTER_FT = {'P': FT_PRG, 'S': FT_SEQ, 'U': FT_USR}

C64_EXTS = ('.prg', '.seq', '.usr', '.rel', '.p00', '.s00', '.u00')


class PunterAbort(Exception):
    pass


def checksums(data):
    add = sum(data) & 0xFFFF
    cyc = 0
    for b in data:
        cyc ^= b
        cyc = ((cyc << 1) | (cyc >> 15)) & 0xFFFF
    return add, cyc


def make_block(payload, next_size, num):
    rest = bytes([next_size & 0xFF, num & 0xFF, (num >> 8) & 0xFF]) + bytes(payload)
    add, cyc = checksums(rest)
    return bytes([add & 0xFF, add >> 8, cyc & 0xFF, cyc >> 8]) + rest


def block_ok(blk):
    if len(blk) < 7:
        return False
    return checksums(blk[4:]) == (blk[0] | blk[1] << 8, blk[2] | blk[3] << 8)


def ftype_for_name(name):
    n = name.lower()
    if n.endswith(('.seq', '.s00', '.txt')):
        return FT_SEQ
    if n.endswith(('.usr', '.u00')):
        return FT_USR
    return FT_PRG


def c64_name(name):
    """PC-Dateiname -> C64-Name fuer den Multi-Header (ohne Endung, max 16)."""
    import os
    base, ext = os.path.splitext(os.path.basename(name))
    if ext.lower() in C64_EXTS:
        name = base
    else:
        name = os.path.basename(name)
    return name.upper()[:16]


class PunterC1:
    """
    Protokollkern. I/O ueber Callbacks:
      read_byte(timeout) -> int | None
      send(bytes)
      log(str)
      cancelled() -> bool
    """

    T_CODE = 1.5       # Wartezeit auf einen Code (CCGMS ~0.7s, hier TCP-Reserve)
    T_FIRST = 6.0      # Wartezeit auf erstes Blockbyte
    T_GAP = 2.0        # max. Pause zwischen Blockbytes
    T_DRAIN = 0.15     # Stille nach Code (CCGMS: Code gilt erst bei Stille)
    T_PHASE = 90.0     # max. Zeit ohne Fortschritt
    CODE_DELAY = 0.05  # kleine Pause vor jedem Code (CCGMS puntdelay)

    def __init__(self, read_byte, send, log=None, cancelled=None):
        self._rb = read_byte
        self._send = send
        self.log = log or (lambda m: None)
        self.cancelled = cancelled or (lambda: False)
        self.pushback = bytearray()

    # ------------------------------------------------------------------ I/O
    def read_byte(self, timeout):
        if self.pushback:
            return self.pushback.pop(0)
        if self.cancelled():
            raise PunterAbort("cancelled")
        return self._rb(timeout)

    def send_code(self, code):
        time.sleep(self.CODE_DELAY)
        self.log(f"    -> {code.decode()}")
        self._send(code)

    def send_raw(self, data):
        self._send(bytes(data))

    def accept(self, codes, timeout=None):
        """
        Wie CCGMS accept: ein Code gilt, wenn die letzten 3 Bytes vor einer
        Pause einem erwarteten Code entsprechen. Wiederholungen (GOOGOO,
        GOOACKACKACK) werden dabei geschluckt.
        """
        timeout = self.T_CODE if timeout is None else timeout
        end = time.time() + timeout
        win = b''
        matched = None
        while True:
            if matched:
                b = self.read_byte(self.T_DRAIN)
                if b is None:
                    self.log(f"    <- {matched.decode()}")
                    return matched
            else:
                rest = end - time.time()
                if rest <= 0:
                    return None
                b = self.read_byte(min(rest, 0.5))
                if b is None:
                    continue
            win = (win + bytes([b]))[-3:]
            matched = win if win in codes else None

    def read_block(self, size):
        """
        Wie CCGMS recmodem. Rueckgabe (status, bytes):
          'GOOD'   size Bytes gelesen
          'SHORT'  zu wenig Bytes (Pruefsumme entscheidet)
          'NODATA' nichts empfangen
          'ACK'    nur "ACK" empfangen (Sender wiederholt ACK) -> S/B erneut
        """
        buf = bytearray()
        b = self.read_byte(self.T_FIRST)
        if b is None:
            return 'NODATA', b''
        buf.append(b)
        while len(buf) < size:
            t = self.T_GAP
            if len(buf) == 3 and bytes(buf) == ACK:
                t = 0.4
            b = self.read_byte(t)
            if b is None:
                if bytes(buf) == ACK:
                    return 'ACK', b''
                return 'SHORT', bytes(buf)
            buf.append(b)
        return 'GOOD', bytes(buf)

    def _check_deadline(self, deadline, what):
        if time.time() > deadline:
            raise PunterAbort(f"timeout: {what}")

    # ------------------------------------------------------------ Empfang
    def _receive_block(self, code, size, endflag):
        """CCGMS receive_block. Rueckgabe: 'EOT' oder Blockbytes."""
        deadline = time.time() + self.T_PHASE
        while True:                                 # @loop1
            self.send_code(code)
            if self.accept((ACK,)) or self.accept((ACK,)):
                break
            self._check_deadline(deadline, "ACK")
        while True:                                 # @again
            self._check_deadline(deadline, "Block")
            self.send_code(SB)
            if endflag and code == GOO:             # @eot
                if not self.accept((SYN,)):
                    continue
                for _ in range(10):
                    self.send_code(SYN)
                    if self.accept((SB,)):
                        break
                return 'EOT'
            stat, data = self.read_block(size)
            if stat in ('NODATA', 'ACK'):
                continue
            if stat == 'SHORT':
                self.log(f"    <- Block kurz: {len(data)}/{size}")
            return data

    def receive_type(self):
        """Phase A: Dateityp-Block empfangen. Rueckgabe: Typ (1/2/3)."""
        self.log("Punter RX: Typblock")
        size, code, endflag, ftype = 8, GOO, False, FT_PRG
        while True:
            blk = self._receive_block(code, size, endflag)
            if blk == 'EOT':
                return ftype
            if block_ok(blk):
                if len(blk) > 7:
                    ftype = blk[7]
                endflag, code = True, GOO
            else:
                self.log("    Typblock BAD")
                code = BAD

    def receive_data(self, progress=None):
        """Phase B: Dateidaten empfangen. Rueckgabe: bytes."""
        self.log("Punter RX: Daten")
        size, code, endflag = 7, GOO, False
        out = bytearray()
        first = True
        nblk = 0
        while True:
            blk = self._receive_block(code, size, endflag)
            if blk == 'EOT':
                return bytes(out)
            if not block_ok(blk):
                self.log(f"    Block BAD ({len(blk)}/{size})")
                code = BAD
                continue
            if first and len(blk) == 7 and blk[4] == 0:
                # altes CBase: 8-Byte-Headerblock mit next=0 -> Restbyte weg,
                # erster Datenblock 255 (kurzer Block wird per Pruefsumme erkannt)
                self.read_byte(0.5)
                nxt = MAX_BLOCK
            else:
                nxt = blk[4]
            first = False
            if len(blk) > 7:
                out += blk[7:]
            nblk += 1
            if progress:
                progress(len(out), nblk)
            if blk[6] == 0xFF:
                endflag = True
            size = nxt if nxt >= 7 else MAX_BLOCK
            code = GOO

    def receive_file(self, progress=None):
        """Einzeldatei empfangen (Typ + Daten). Rueckgabe (ftype, data)."""
        ftype = self.receive_type()
        data = self.receive_data(progress)
        return ftype, data

    # -------------------------------------------------------------- Senden
    def _transmit(self, blocks, specmode, legacy_echo=False):
        """CCGMS transmit_block-Schleife fuer eine Blockliste."""
        idx = -1
        deadline = time.time() + self.T_PHASE
        while True:
            if specmode:
                self.send_code(GOO)
            code = self.accept((GOO, BAD, SB))
            if not code:
                self._check_deadline(deadline, "GOO")
                continue
            specmode = False
            deadline = time.time() + self.T_PHASE
            if code == GOO:
                if idx == len(blocks) - 1:
                    self._sender_eot()
                    return
                idx += 1
                if legacy_echo and idx == 0:
                    # altes CBase/PyCGMS erwartet GOO-Echo vor dem ACK;
                    # CCGMS-Empfaenger ignoriert das GOO
                    self._send(GOO)
            elif idx < 0:
                continue
            else:
                self.log("    Block wiederholen")
            while True:
                self.send_code(ACK)
                if self.accept((SB,)):
                    break
                self._check_deadline(deadline, "S/B")
            self.log(f"    -> Block {idx} ({len(blocks[idx])} B)")
            self.send_raw(blocks[idx])

    def _sender_eot(self):
        deadline = time.time() + self.T_PHASE
        while True:
            self.send_code(ACK)
            if self.accept((SB,)):
                break
            self._check_deadline(deadline, "S/B (Ende)")
        for _ in range(10):
            self.send_code(SYN)
            if self.accept((SYN,)):
                break
        for i in range(3):
            self.send_code(SB)
            if i < 2:
                time.sleep(0.4)

    @staticmethod
    def data_blocks(data):
        chunks = [data[i:i + PAYLOAD] for i in range(0, len(data), PAYLOAD)] or [b'']
        sizes = [len(c) + 7 for c in chunks]
        blocks = [make_block(b'', sizes[0], 0)]
        for i, c in enumerate(chunks):
            last = (i == len(chunks) - 1)
            nxt = sizes[i] if last else sizes[i + 1]
            num = 0xFFFF if last else i + 1
            blocks.append(make_block(c, nxt, num))
        return blocks

    def send_type(self, ftype, legacy_echo=False):
        self.log(f"Punter TX: Typblock ({ftype})")
        self._transmit([make_block(bytes([ftype]), 0, 0xFFFF)], True, legacy_echo)

    def send_data(self, data, progress=None):
        self.log(f"Punter TX: Daten ({len(data)} B)")
        blocks = self.data_blocks(data)
        if progress:
            orig = self.send_raw
            total = len(data)
            state = {'sent': 0}

            def send_raw(b):
                orig(b)
                state['sent'] = min(total, state['sent'] + max(0, len(b) - 7))
                progress(state['sent'], total)
            self.send_raw = send_raw
            try:
                self._transmit(blocks, False)
            finally:
                self.send_raw = orig
        else:
            self._transmit(blocks, False)

    def send_file(self, data, ftype, progress=None, legacy_echo=False):
        self.send_type(ftype, legacy_echo)
        self.send_data(data, progress)

    # --------------------------------------------------------- Multi-Punter
    def send_header(self, name, ftype_letter):
        self.log(f"    -> Header {name},{ftype_letter}")
        self.send_raw(b'\x09' * 16 + name.encode('latin-1', 'replace')[:16]
                      + b',' + ftype_letter.encode('latin-1') + b'\x0d')

    def send_end_marker(self):
        self.log("    -> Multi-Ende")
        self.send_raw(b'\x09' * 16 + b'\x04' * 16 + b'\x0d')

    def wait_header(self, timeout=60.0, first_byte=None):
        """
        Wie CCGMS cf3_multi_receive. Rueckgabe:
          (name, letter) | 'END' | None (Timeout)
        """
        end = time.time() + timeout
        b = first_byte
        while b != 0x09:                       # auf TAB warten
            if time.time() > end:
                return None
            b = self.read_byte(0.5)
        while b in (0x09, 0x00, None):         # TABs ueberspringen
            if time.time() > end:
                return None
            b = self.read_byte(0.5)
        s = bytearray()
        while True:
            if b == 0x0D:
                break
            if b != 0x00:
                s.append(b)
            if len(s) >= 18:
                break
            b = self.read_byte(0.5)
            while b is None:
                if time.time() > end:
                    return None
                b = self.read_byte(0.5)
        if not s or s[0] == 0x04 or len(s) < 3 or s[-2] != 0x2C:
            return 'END'
        return s[:-2].decode('latin-1'), chr(s[-1]).upper()
