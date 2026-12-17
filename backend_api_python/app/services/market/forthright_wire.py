"""Forthright quote TCP protocol. Only map fields consumed by the application."""
import lzma
import struct
import time

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_HEADER = struct.Struct("!IIHHHIIII")
_SCHEMA = descriptor_pb2.FileDescriptorProto(name="forthright.proto", syntax="proto2")
Field = descriptor_pb2.FieldDescriptorProto


def msg(name, fields):
    message = _SCHEMA.message_type.add(name=name)
    for spec in fields.split():
        number, field, kind = spec.split(":")
        repeated = kind.startswith("*")
        kind = kind.lstrip("*")
        primitive = getattr(Field, "TYPE_" + kind.upper(), None)
        descriptor = message.field.add(
            name=field, number=int(number), type=primitive or Field.TYPE_MESSAGE,
            label=Field.LABEL_REPEATED if repeated else Field.LABEL_OPTIONAL,
        )
        if not primitive:
            descriptor.type_name = "." + kind


msg('AuthReq', '1:appkey:string 2:appsecret:string 3:appname:string 4:appver:string 5:apptype:string 6:tag:string')
msg('AuthResp', '1:token:string 2:tag:string 3:appver:string')
msg('Err', '1:reqmsgid:uint32 2:code:uint32 3:message:string')
msg('Key', '1:marketid:uint32 2:code:string 3:precise:uint32 4:unit:uint32 5:name:string')
msg('Req', '1:key:Key 2:level:uint32 5:pushflag:bool 6:timestamp:bool')
msg('Level', '1:price:sint64 2:volume:uint64 3:orders:uint32')
msg('Book', '1:buy:*Level 2:sell:*Level')
msg('HQ', '1:date:uint32 2:time:uint32 3:status:uint32 4:yclose:sint64 5:open:sint64 6:high:sint64 '
    '7:low:sint64 8:newprice:sint64 9:amount:uint64 10:volume:uint64 19:book:Book 37:pct:sint32')
msg('US', '1:date:uint32 2:time:uint32 3:status:uint32 4:yclose:sint64 5:open:sint64 6:high:sint64 '
    '7:low:sint64 8:newprice:sint64 10:volume:uint64 15:book:Book 16:pre:sint64 18:prevol:uint64 19:post:sint64 '
    '22:session:uint32 31:before:Book 34:after:Book 38:pct:sint32')
msg('Combo', '1:today:US 2:prev:*US')
msg('Snap', '1:key:Key 2:hq:HQ')
msg('USnap', '1:key:Key 2:hq:Combo')
msg('His', '1:key:Key 2:period:uint32 3:begtime:uint64 4:endtime:uint64 5:num:uint32 6:adj:uint32 7:timestamp:bool')
msg('Reg', '1:key:Key 2:period:uint32 3:num:uint32 4:time:uint64 5:adj:uint32 7:timestamp:bool')
msg('Bar', '1:time:uint64 2:open:sint64 3:high:sint64 4:low:sint64 5:close:sint64 6:amount:uint64 7:volume:uint64')
msg('Bars', '1:key:Key 2:flag:uint32 3:period:uint32 4:data:*Bar')
msg('Market', '1:id:uint32 2:codes:*string')
msg('Markets', '1:data:*Market')
msg('Instrument', '1:id:uint32 2:code:string 3:name:string 7:precise:uint32 16:expiry:uint32')
msg('DictList', '1:data:*Instrument')
msg('MarketData', '1:id:uint32 3:datas:DictList')
msg('Dictionary', '1:data:*MarketData')
msg('Intraday', '1:key:Key 2:pushflag:bool 3:pantype:uint32 7:timestamp:bool')
msg('Point', '1:time:uint64 2:open:sint64 3:high:sint64 4:low:sint64 5:close:sint64 '
    '6:average:sint64 7:amount:uint64 8:volume:uint64')
msg('Series', '1:key:Key 2:data:*Point')
msg('Trades', '1:key:Key 2:num:int32 3:timestamp:bool 4:pantype:uint32')
msg('TradePage', '1:key:Key 2:index:uint32 3:flag:uint32 4:num:uint32 5:timestamp:bool 6:pantype:uint32')
msg('Trade', '1:time:uint32 2:price:sint64 3:volume:uint64 4:side:uint32 5:number:uint64')
msg('Ticks', '1:key:Key 2:index:int32 4:data:*Trade')

_POOL = descriptor_pool.DescriptorPool()
_POOL.Add(_SCHEMA)
_TYPES = {m.name: message_factory.GetMessageClass(_POOL.FindMessageTypeByName(m.name))
          for m in _SCHEMA.message_type}
_RESPONSES = {92: "AuthResp", 100: "Dictionary", 201: "Snap", 202: "Snap", 203: "Snap",
              204: "USnap", 509: "Series", 701: "Bars", 703: "Bars", 801: "Ticks", 802: "Ticks"}


def pb(kind, **kwargs):
    return _TYPES[kind](**kwargs)


class QuoteError(Exception):
    def __init__(self, code=0):
        self.code = code
        super().__init__(f"Forthright quote error {code}")


class QuoteWire:
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.sequence = 0

    def _read(self, size):
        buf = bytearray()
        while len(buf) < size:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(size - len(buf))
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        return bytes(buf)

    def _receive(self):
        size, seq, mid, _, flags, raw, *_ = _HEADER.unpack(self._read(_HEADER.size))
        if size > 8 << 20 or raw > 32 << 20 or mid == 95:
            raise QuoteError()
        body = self._read(size)
        if flags & 2:
            decoder = lzma.LZMADecompressor(memlimit=128 << 20)
            body = decoder.decompress(body, max_length=raw + 1)
            if not decoder.eof or len(body) != raw:
                raise QuoteError()
        return seq, mid, flags, body

    def _frame(self, seq, mid, msg, flags=0):
        body = msg.SerializeToString() if msg is not None else b""
        sub = int(mid in (201, 202, 203, 204, 509, 701, 801))
        return _HEADER.pack(len(body), seq, mid, 100, flags, 0, sub, sub, seq * sub) + body

    def batch(self, entries):
        """Pipeline snapshots. Match by request ID and explicitly retire subscriptions."""
        pending = {}
        for label, (mid, message) in entries.items():
            self.sequence += 1
            pending[self.sequence] = label, mid, message
        if not pending:
            return {}
        self.sock.sendall(b"".join(self._frame(seq, mid, msg) for seq, (_, mid, msg) in pending.items()))
        result, parts = {}, {}
        size = 0
        while pending:
            seq, mid, flags, body = self._receive()
            if seq not in pending:
                continue
            label, expected, message = pending[seq]
            if mid == 99 or flags & 1:
                code = _TYPES["Err"].FromString(body).code if mid == 99 else 0
                if code == 1001 or len(entries) == 1:
                    raise QuoteError(code)
                pending.pop(seq)
                continue
            if mid != expected or flags & 4:
                raise QuoteError()
            size += len(body)
            if size > 48 << 20:
                raise QuoteError()
            if mid != 91:
                if seq not in parts:
                    parts[seq] = pb(_RESPONSES[mid])
                parts[seq].MergeFromString(body)
            if flags & 8:
                continue
            result[label] = parts.pop(seq, None)
            pending.pop(seq)
            if mid in (201, 202, 203, 204, 509, 701, 801):
                self.sock.sendall(self._frame(seq, mid, message, 32))
        return result

    def query(self, mid, message=None):
        return self.batch({0: (mid, message)})[0]

    def authenticate(self, app, token):
        response = self.query(92, pb("AuthReq", appkey=app, appsecret=token, appname="QuantDinger",
                                     appver="1.0.0", apptype="Python", tag="qd"))
        if response.tag != "qd":
            raise QuoteError()


class Subscriptions:
    """Single socket reader. Retain the original IDs and request bytes for cancellation."""

    def __init__(self, wire):
        self.wire = wire
        self.active = {}
        self.pending = {}
        self.parts = {}
        self.latest = {}
        self.heartbeat = None
        self.beat_at = time.monotonic() + 10

    def send(self, entries):
        frames = []
        for label, (mid, request) in entries.items():
            self.wire.sequence += 1
            seq = self.wire.sequence
            self.active[seq] = label, mid, request
            self.pending[seq] = time.monotonic() + 15
            frames.append(self.wire._frame(seq, mid, request))
        if frames:
            self.wire.sock.sendall(b"".join(frames))

    def cancel(self, wanted):
        frames = []
        for seq, (label, mid, req) in list(self.active.items()):
            if label not in wanted:
                frames.append(self.wire._frame(seq, mid, req, 32))
                self.active.pop(seq)
                self.pending.pop(seq, None)
                self.parts.pop(seq, None)
                self.latest.pop(seq, None)
        if frames:
            self.wire.sock.sendall(b"".join(frames))

    def maintain(self, now):
        if any(now >= deadline for deadline in self.pending.values()):
            raise TimeoutError()
        if now < self.beat_at:
            return
        if self.heartbeat is not None:
            raise TimeoutError()
        self.wire.sequence += 1
        self.heartbeat = self.wire.sequence
        self.wire.sock.sendall(self.wire._frame(self.heartbeat, 91, None))
        self.beat_at = now + 15

    def receive(self):
        self.wire.deadline = time.monotonic() + 3
        seq, mid, flags, body = self.wire._receive()
        if mid == 91:
            if seq != self.heartbeat or flags or body:
                raise QuoteError()
            self.heartbeat = None
            self.beat_at = time.monotonic() + 10
            return None
        if mid == 99 or flags & 1:
            code = pb("Err").FromString(body).code if mid == 99 else 0
            if code == 1001 or seq not in self.active:
                raise QuoteError(code)
            self.pending.pop(seq, None)
            self.parts.pop(seq, None)
            self.latest.pop(seq, None)
            return None
        if seq not in self.active or flags & 32:
            return None
        label, expected, request = self.active[seq]
        if mid != expected:
            raise QuoteError()
        packet, size, delta = self.parts.pop(seq, (pb(_RESPONSES[mid]), 0, False))
        size += len(body)
        if size > 256 * 1024:
            raise QuoteError()
        packet.MergeFromString(body)
        delta = delta or bool(flags & 4)
        if flags & 8:
            self.pending.setdefault(seq, time.monotonic() + 15)
            self.parts[seq] = packet, size, delta
            return None
        self.pending.pop(seq, None)
        if mid == 701:
            # A pushed 701 message carries a replacement bar, not a book delta.
            if (packet.key.code != request.key.code or packet.key.marketid != request.key.marketid
                    or packet.period != request.period or packet.key.precise > 10 or not packet.data):
                return None
            latest = max(row.time for row in packet.data)
            if latest < self.latest.get(seq, 0):
                return None
            self.latest[seq] = latest
            return label, packet
        if delta:
            if seq not in self.latest:
                raise QuoteError()
            packet = _merge_snapshot(self.latest[seq], packet, mid)
        if (packet.key.code != request.key.code or packet.key.marketid != request.key.marketid
                or packet.key.precise > 10):
            raise QuoteError()
        quote = packet.hq.today if mid == 204 else packet.hq
        if seq in self.latest:
            prior = self.latest[seq].hq
            prior = prior.today if mid == 204 else prior
            if (quote.date, quote.time) < (prior.date, prior.time):
                return None
        self.latest[seq] = packet
        return label, packet


def _merge_snapshot(previous, update, mid):
    # Protobuf MergeFrom appends repeated fields. A new book replaces its levels.
    result = pb(_RESPONSES[mid])
    result.CopyFrom(previous)
    old, new = result.hq, update.hq
    if mid == 204:
        if new.prev:
            old.ClearField("prev")
        old, new = old.today, new.today
    if new.date and old.date != new.date:
        raise QuoteError()
    for name in (("book", "before", "after") if mid == 204 else ("book",)):
        if new.HasField(name):
            old.ClearField(name)
    result.MergeFrom(update)
    return result
